"""Independent service: validate -> migrate -> verify with runtime credentials -> only then listen.

While preparation runs the process does not listen at all (no /livez, no /readyz). Any failure
logs a sanitized error and exits non-zero; there is no mode that stays up after a failed start.
Workers never migrate; each one only verifies compatibility before serving.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import sys
import tempfile
import time
import uuid
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any

from fastapi import FastAPI
from pydantic import SecretStr

from ..config import ENV_PREFIX, EngineConfig, read_secret
from ..engine import ContentEngine
from ..errors import (
    EngineError,
    InvalidConfigurationError,
    MigrationError,
    SchemaIncompatibleError,
    SchemaMissingError,
)
from .router import create_health_router, create_router

log = logging.getLogger("cawbase_content_engine.service")

EXIT_OTHER, EXIT_CONFIG, EXIT_MIGRATION, EXIT_COMPAT = 1, 2, 3, 4

#: Internal launcher->worker channel (not configuration): a private directory where a worker that
#: fails to initialize records the exit code the service must report. Uvicorn itself reports its own
#: code 3 ("startup failure") for every kind of worker failure, which would be indistinguishable from
#: a migration failure (also 3 in this service); and a multi-worker launcher would otherwise return 0
#: after the supervisor stops because a worker could not start.
_STATE_ENV = "_CCE_WORKER_STATE_DIR"
_FAILED_MARKER = "worker-startup-failed"


def _record_worker_failure(exc: BaseException) -> None:
    code = exit_code_for(exc)
    log.error(
        "worker_startup_failed",
        extra={
            "event": "worker_startup_failed",
            "error_code": getattr(exc, "code", None),
            "exit_code": code,
            "error_class": type(exc).__name__,
        },
    )
    directory = os.environ.get(_STATE_ENV)
    if directory:
        try:
            with open(os.path.join(directory, _FAILED_MARKER), "w") as fh:
                fh.write(str(code))
        except OSError:
            pass


def _bool(env: Mapping[str, str], name: str, default: bool) -> bool:
    raw = env.get(ENV_PREFIX + name)
    if raw is None:
        return default
    if raw.lower() in ("1", "true", "yes", "on"):
        return True
    if raw.lower() in ("0", "false", "no", "off"):
        return False
    raise InvalidConfigurationError(f"{ENV_PREFIX}{name} must be a boolean.")


@dataclass(frozen=True)
class ServiceSettings:
    config: EngineConfig
    migrate_on_start: bool = True
    migration_url: SecretStr | None = field(default=None, repr=False)
    host: str = "127.0.0.1"
    port: int = 8080
    workers: int = 1
    enable_openapi: bool = False
    log_level: str = "INFO"
    log_format: str = "json"
    inference_adapter: str = "none"  # "none" | "mock" (development/testing only) | "llama_server" (A09-2, A10)
    inference_mock_fixtures: str | None = None
    inference_timeout_s: float = 30.0
    # llama_server (A10, E-A10-01): explicit private endpoint, served alias and secret, all from the operator
    inference_llama_url: str | None = None
    inference_llama_model_alias: str | None = None
    inference_llama_api_key: SecretStr | None = field(default=None, repr=False)
    inference_llama_model_version: str | None = None
    inference_llama_context_tokens: int | None = None
    inference_llama_max_output_tokens: int | None = None
    inference_llama_max_concurrency: int | None = None

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None, **overrides: Any) -> ServiceSettings:
        env = os.environ if environ is None else environ
        migrate = _bool(env, "MIGRATE_ON_START", True)
        murl = read_secret(env, "MIGRATION_DATABASE_URL")
        try:
            values: dict[str, Any] = dict(
                host=env.get(ENV_PREFIX + "HOST", "127.0.0.1"),
                port=int(env.get(ENV_PREFIX + "PORT", "8080")),
                workers=int(env.get(ENV_PREFIX + "WORKERS", "1")),
            )
        except ValueError:
            raise InvalidConfigurationError("PORT and WORKERS must be integers.") from None
        values.update(
            enable_openapi=_bool(env, "ENABLE_OPENAPI", False),
            log_level=env.get(ENV_PREFIX + "LOG_LEVEL", "INFO").upper(),
            log_format=env.get(ENV_PREFIX + "LOG_FORMAT", "json"),
        )
        adapter = env.get(ENV_PREFIX + "INFERENCE_ADAPTER", "none").lower()
        # The mock and "none" keep their 30 s default; llama_server defaults to 180 s (P-A09-13) until measured.
        default_timeout = "180" if adapter == "llama_server" else "30"
        try:
            values.update(
                inference_adapter=adapter,
                inference_mock_fixtures=env.get(ENV_PREFIX + "INFERENCE_MOCK_FIXTURES"),
                inference_timeout_s=float(env.get(ENV_PREFIX + "INFERENCE_TIMEOUT_S", default_timeout)),
            )
        except ValueError:
            raise InvalidConfigurationError("INFERENCE_TIMEOUT_S must be a number.") from None
        llama_key = read_secret(env, "INFERENCE_LLAMA_API_KEY")
        values.update(
            inference_llama_url=env.get(ENV_PREFIX + "INFERENCE_LLAMA_URL"),
            inference_llama_model_alias=env.get(ENV_PREFIX + "INFERENCE_LLAMA_MODEL_ALIAS"),
            inference_llama_api_key=SecretStr(llama_key) if llama_key is not None else None,
            inference_llama_model_version=env.get(ENV_PREFIX + "INFERENCE_LLAMA_MODEL_VERSION"),
        )
        for name in ("CONTEXT_TOKENS", "MAX_OUTPUT_TOKENS", "MAX_CONCURRENCY"):
            raw = env.get(ENV_PREFIX + "INFERENCE_LLAMA_" + name)
            if raw is not None:
                try:
                    values["inference_llama_" + name.lower()] = int(raw)
                except ValueError:
                    raise InvalidConfigurationError(f"INFERENCE_LLAMA_{name} must be an integer.") from None
        values.update({k: v for k, v in overrides.items() if v is not None})
        config = EngineConfig.from_env(env, migration_mode="on_start" if migrate else "external")
        s = cls(config=config, migrate_on_start=migrate, migration_url=SecretStr(murl) if murl else None, **values)
        s.validate()
        return s

    def validate(self) -> None:
        if not (1 <= self.port <= 65535) or not (1 <= self.workers <= 64):
            raise InvalidConfigurationError("PORT or WORKERS out of range.")
        if self.log_level not in ("DEBUG", "INFO", "WARNING", "ERROR") or self.log_format not in ("json", "text"):
            raise InvalidConfigurationError("Invalid log level or format.")
        if self.config.async_engine is not None:
            raise InvalidConfigurationError("The standalone service builds its own engine from a URL.")
        if self.inference_adapter not in ("none", "mock", "llama_server"):
            raise InvalidConfigurationError("INFERENCE_ADAPTER must be 'none', 'mock' or 'llama_server'.")
        if (self.inference_adapter == "mock") != (self.inference_mock_fixtures is not None):
            raise InvalidConfigurationError("INFERENCE_MOCK_FIXTURES applies to, and is required by, the mock adapter.")
        llama = (
            self.inference_llama_url,
            self.inference_llama_model_alias,
            self.inference_llama_api_key,
            self.inference_llama_model_version,
            self.inference_llama_context_tokens,
            self.inference_llama_max_output_tokens,
            self.inference_llama_max_concurrency,
        )
        if self.inference_adapter == "llama_server":
            if self.inference_llama_url is None or self.inference_llama_model_alias is None:
                raise InvalidConfigurationError("INFERENCE_LLAMA_URL and INFERENCE_LLAMA_MODEL_ALIAS are required.")
            if self.inference_llama_api_key is None:
                raise InvalidConfigurationError("INFERENCE_LLAMA_API_KEY (or _FILE) is required by llama_server.")
            self.llama_server_config()  # validates every field without I/O; never echoes the values
        elif any(v is not None for v in llama):
            raise InvalidConfigurationError("INFERENCE_LLAMA_* settings apply only to the llama_server adapter.")
        if not (0 < self.inference_timeout_s <= 600):
            raise InvalidConfigurationError("INFERENCE_TIMEOUT_S is out of range.")
        if self.migration_url is not None and not self.migrate_on_start:
            raise InvalidConfigurationError("A migration URL has no effect with migrate_on_start=false.")

    def llama_server_config(self) -> Any:
        """The ``LlamaServerConfig`` of the llama_server adapter (lazy import; validation only, no I/O)."""
        from ..inference import LlamaServerConfig

        assert self.inference_llama_url is not None and self.inference_llama_model_alias is not None
        assert self.inference_llama_api_key is not None
        optional: dict[str, Any] = {
            "context_tokens": self.inference_llama_context_tokens,
            "max_output_tokens": self.inference_llama_max_output_tokens,
            "max_concurrency": self.inference_llama_max_concurrency,
        }
        return LlamaServerConfig(
            base_url=self.inference_llama_url,
            model_alias=self.inference_llama_model_alias,
            api_key=self.inference_llama_api_key.get_secret_value(),
            model_version=self.inference_llama_model_version,
            **{k: v for k, v in optional.items() if v is not None},
        )


class _JsonFormatter(logging.Formatter):
    _EXTRA = ("request_id", "error_class", "error_code", "event", "exit_code", "status", "adapter_kind", "duration_ms")

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {"level": record.levelname, "logger": record.name, "event": record.getMessage()}
        for key in self._EXTRA:
            if hasattr(record, key):
                payload[key] = getattr(record, key)
        return json.dumps(payload)


def configure_logging(settings: ServiceSettings) -> None:
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(
        _JsonFormatter() if settings.log_format == "json" else logging.Formatter("%(levelname)s %(name)s %(message)s")
    )
    # The service also routes uvicorn's own (error/lifecycle) logger through this handler: supervisor
    # messages ("Child process ... died") become visible, and the formatter prints only the message
    # (never ``exc_info``), so worker start-up tracebacks cannot leak into the service log.
    for name in ("cawbase_content_engine", "uvicorn", "uvicorn.error"):
        target = logging.getLogger(name)
        target.handlers[:] = [handler]
        target.setLevel(settings.log_level)
        target.propagate = False


def _a05_kwargs() -> dict[str, Any]:
    from ..jobs.setup_env import a05_kwargs

    return a05_kwargs()


def build_inference_setup(settings: ServiceSettings) -> Any:
    """Operator-chosen adapter (never a request parameter). ``None`` when inference is not configured.

    ``llama_server`` composes the A09-2 adapter exactly as a Python host would: no I/O here (the endpoint may be
    stopped by the A09-1 controller); availability is reported per request and by ``inference_status()``.
    """
    if settings.inference_adapter == "llama_server":
        from ..inference import InferenceSetup, LlamaServerAdapter

        llama = LlamaServerAdapter(settings.llama_server_config())
        return InferenceSetup(llama, timeout_s=settings.inference_timeout_s)
    if settings.inference_adapter != "mock":
        return None
    from ..inference import InferenceSetup, MockInferenceAdapter

    assert settings.inference_mock_fixtures is not None
    adapter = MockInferenceAdapter.from_file(settings.inference_mock_fixtures, acknowledge_simulated=True)
    return InferenceSetup(adapter, timeout_s=settings.inference_timeout_s)


async def prepare(settings: ServiceSettings) -> None:
    """Steps 1-3. Raises a typed EngineError; never starts listening."""
    from ..migrations import upgrade  # extra 'migrations'

    settings.validate()
    if build_inference_setup(settings) is not None:  # a bad fixtures file or adapter setting fails before listening
        if settings.inference_adapter == "mock":
            log.warning("inference_mock_enabled", extra={"event": "inference_mock_enabled", "adapter_kind": "mock"})
        else:  # never the URL, the alias or the key
            log.info(
                "inference_adapter_configured",
                extra={"event": "inference_adapter_configured", "adapter_kind": settings.inference_adapter},
            )
    if settings.migrate_on_start:
        log.info("migration_started", extra={"event": "migration_started"})
        report = await upgrade(settings.config, migration_url=settings.migration_url)
        log.info("migration_finished", extra={"event": "migration_finished"})
        _ = report
    probe = ContentEngine(settings.config)  # runtime credentials only
    await probe.start()  # SchemaMissing / SchemaIncompatible / DatabaseUnavailable
    await probe.aclose()


def exit_code_for(exc: BaseException) -> int:
    if isinstance(exc, InvalidConfigurationError):
        return EXIT_CONFIG
    if isinstance(exc, MigrationError):
        return EXIT_MIGRATION
    if isinstance(exc, (SchemaMissingError, SchemaIncompatibleError)):
        return EXIT_COMPAT
    if isinstance(exc, EngineError) and exc.code == "database_unavailable":
        return EXIT_COMPAT
    return EXIT_OTHER


def create_service_app(engine: ContentEngine, *, enable_openapi: bool = False) -> FastAPI:
    """Application around an engine. It never migrates; lifespan only verifies compatibility."""
    state = {"stopping": False}
    cache: dict[str, Any] = {"at": 0.0, "value": (False, "not_started")}

    async def readiness() -> tuple[bool, str]:
        if state["stopping"]:
            return False, "stopping"
        if time.monotonic() - cache["at"] > 2.0:
            report = await engine.readiness()
            cache.update(at=time.monotonic(), value=(report.ready, report.state))
        return cache["value"]  # type: ignore[no-any-return]

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        try:
            await engine.start()
        except BaseException as exc:
            _record_worker_failure(exc)
            raise
        try:
            yield
        finally:
            state["stopping"] = True
            await engine.aclose()

    app = FastAPI(
        lifespan=lifespan,
        docs_url="/docs" if enable_openapi else None,
        redoc_url=None,
        openapi_url="/openapi.json" if enable_openapi else None,
    )
    app.include_router(create_health_router(readiness))
    inner = create_router(engine)

    @app.middleware("http")
    async def gate(request: Any, call_next: Any) -> Any:
        if request.url.path.startswith("/v1/"):
            ready, state_name = await readiness()
            if not ready:
                from fastapi.responses import JSONResponse

                code = (
                    "database_unavailable"
                    if state_name == "degraded_database"
                    else ("schema_incompatible" if state_name == "schema_incompatible" else "engine_not_ready")
                )
                request_id = uuid.uuid4().hex
                return JSONResponse(
                    {"error": {"code": code, "message": "The service is not ready.", "request_id": request_id}},
                    status_code=503,
                    headers={"X-Request-ID": request_id},
                )
        return await call_next(request)

    app.include_router(inner)
    return app


def app_factory() -> FastAPI:
    """Uvicorn ``--factory`` entry point for workers: reads the environment; does NOT migrate."""
    settings = ServiceSettings.from_env()
    configure_logging(settings)
    return create_service_app(
        ContentEngine(settings.config, inference=build_inference_setup(settings), **_a05_kwargs()),
        enable_openapi=settings.enable_openapi,
    )


def serve(settings: ServiceSettings) -> int:
    """Prepare, then listen. Returns a process exit code only on failure."""
    import uvicorn

    configure_logging(settings)
    try:
        asyncio.run(prepare(settings))
    except EngineError as exc:
        code = exit_code_for(exc)
        log.error("startup_failed", extra={"error_code": exc.code, "exit_code": code})
        return code
    except Exception as exc:  # sanitized
        log.error("startup_failed", extra={"error_class": type(exc).__name__, "exit_code": EXIT_OTHER})
        return EXIT_OTHER
    # Best-effort only: closing the DDL connection/engine does not erase credentials from this
    # process's memory. Strict privilege separation requires external migrations.
    for name in ("MIGRATION_DATABASE_URL", "MIGRATION_DATABASE_URL_FILE"):
        os.environ.pop(ENV_PREFIX + name, None)
    os.environ[ENV_PREFIX + "MIGRATE_ON_START"] = "false"  # workers must never migrate
    state_dir = tempfile.mkdtemp(prefix="cce-service-")  # private (0700)
    os.environ[_STATE_ENV] = state_dir
    returncode = 0
    try:
        try:
            uvicorn.run(
                "cawbase_content_engine.http.service:app_factory",
                factory=True,
                host=settings.host,
                port=settings.port,
                workers=settings.workers,
                log_config=None,
                access_log=False,
            )
        except SystemExit as exc:  # single worker: uvicorn exits with its own code 3 on startup failure
            returncode = exc.code if isinstance(exc.code, int) else (0 if exc.code is None else EXIT_OTHER)
        marker = os.path.join(state_dir, _FAILED_MARKER)
        if os.path.exists(marker):
            try:
                with open(marker) as fh:
                    returncode = int(fh.read().strip())
            except (OSError, ValueError):
                returncode = EXIT_OTHER
            log.error("service_stopped_after_worker_startup_failure", extra={"exit_code": returncode})
    finally:
        os.environ.pop(_STATE_ENV, None)
        shutil.rmtree(state_dir, ignore_errors=True)
    return returncode
