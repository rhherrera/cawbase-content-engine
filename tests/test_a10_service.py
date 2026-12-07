"""A10: the standalone HTTP service composes the llama-server adapter from explicit operator settings
(AC-A10-17, AC-A10-18). The endpoint is SIMULATED (tests/a09_2_fake_server.py): engineering evidence only."""

from __future__ import annotations

import json
import logging
import os
import socket
import subprocess
import sys
import time
from contextlib import asynccontextmanager

import httpx
import pytest

from cawbase_content_engine import AdminPermission, ContentEngine, EngineConfig
from cawbase_content_engine.errors import InvalidConfigurationError
from cawbase_content_engine.http.service import ServiceSettings, build_inference_setup, create_service_app

from .a03_helpers import TEXT, build_profile
from .a09_2_fake_server import Completion, FakeLlamaServer, literal_model
from .helpers import issue

P = "CAWBASE_CONTENT_ENGINE_"
ALIAS = "qwen3.6-27b-q8_0"
KEY = "test-key-not-real"
CANARY = "sk-CANARY-never-logged-7f3a"
VALUES = {"Ana Ejemplo": "personal_data", "ana.ejemplo@example.test": "personal_data"}


def env_for(url: str, **extra: str) -> dict[str, str]:
    base = {
        P + "DATABASE_URL": "sqlite+aiosqlite:////tmp/never-opened.db",
        P + "INFERENCE_ADAPTER": "llama_server",
        P + "INFERENCE_LLAMA_URL": url,
        P + "INFERENCE_LLAMA_MODEL_ALIAS": ALIAS,
        P + "INFERENCE_LLAMA_API_KEY": KEY,
    }
    base.update({P + k: v for k, v in extra.items()})
    return base


class TestSettings:
    def test_llama_server_requires_url_alias_and_secret(self, tmp_path):
        ok = ServiceSettings.from_env(env_for("http://10.0.0.12:8080"))
        assert ok.inference_adapter == "llama_server" and ok.inference_timeout_s == 180.0  # P-A09-13 default
        setup = build_inference_setup(ok)
        assert setup.adapter.descriptor.kind == "model" and setup.adapter.descriptor.model_id == ALIAS
        assert setup.timeout_s == 180.0
        for missing in ("INFERENCE_LLAMA_URL", "INFERENCE_LLAMA_MODEL_ALIAS", "INFERENCE_LLAMA_API_KEY"):
            env = env_for("http://10.0.0.12:8080")
            env.pop(P + missing)
            with pytest.raises(InvalidConfigurationError):
                ServiceSettings.from_env(env)

    def test_secret_from_file_exclusive_and_never_echoed(self, tmp_path):
        f = tmp_path / "key"
        f.write_text(CANARY + "\n")
        env = env_for("http://10.0.0.12:8080")
        env.pop(P + "INFERENCE_LLAMA_API_KEY")
        s = ServiceSettings.from_env({**env, P + "INFERENCE_LLAMA_API_KEY_FILE": str(f)})
        assert s.inference_llama_api_key.get_secret_value() == CANARY
        assert CANARY not in repr(s) and CANARY not in str(s)
        assert CANARY not in repr(build_inference_setup(s).adapter)
        with pytest.raises(InvalidConfigurationError):  # both forms at once
            ServiceSettings.from_env({**env_for("http://h:1"), P + "INFERENCE_LLAMA_API_KEY_FILE": str(f)})
        with pytest.raises(InvalidConfigurationError):  # unreadable file
            ServiceSettings.from_env({**env, P + "INFERENCE_LLAMA_API_KEY_FILE": str(tmp_path / "nope")})

    @pytest.mark.parametrize(
        ("name", "value"),
        [
            ("INFERENCE_LLAMA_URL", f"http://user:{CANARY}@10.0.0.12:8080"),  # credentials in the URL
            ("INFERENCE_LLAMA_URL", "ftp://10.0.0.12"),
            ("INFERENCE_LLAMA_URL", "http://10.0.0.12:8080/?q=1"),
            ("INFERENCE_LLAMA_MODEL_ALIAS", "Not A Slug"),
            ("INFERENCE_LLAMA_API_KEY", CANARY + "\r\nX: y"),
            ("INFERENCE_LLAMA_CONTEXT_TOKENS", "12"),
            ("INFERENCE_LLAMA_CONTEXT_TOKENS", "many"),
            ("INFERENCE_LLAMA_MAX_CONCURRENCY", "0"),
            ("INFERENCE_LLAMA_MAX_OUTPUT_TOKENS", "999999999"),
            ("INFERENCE_LLAMA_MODEL_VERSION", "Bad Version"),
            ("INFERENCE_TIMEOUT_S", "601"),
        ],
    )
    def test_invalid_settings_fail_without_echoing_values(self, name, value):
        with pytest.raises(InvalidConfigurationError) as info:
            ServiceSettings.from_env({**env_for("http://10.0.0.12:8080"), P + name: value})
        assert CANARY not in str(info.value) and value not in str(info.value)

    def test_optional_settings_reach_the_adapter(self):
        s = ServiceSettings.from_env(
            env_for(
                "http://10.0.0.12:8080/llm/",
                INFERENCE_LLAMA_MODEL_VERSION="sha256-7cdc25ae00036f20",
                INFERENCE_LLAMA_CONTEXT_TOKENS="16384",
                INFERENCE_LLAMA_MAX_OUTPUT_TOKENS="2048",
                INFERENCE_LLAMA_MAX_CONCURRENCY="2",
                INFERENCE_TIMEOUT_S="240",
            )
        )
        cfg = build_inference_setup(s).adapter.config
        assert (cfg.context_tokens, cfg.max_output_tokens, cfg.max_concurrency) == (16384, 2048, 2)
        assert cfg.model_version == "sha256-7cdc25ae00036f20" and s.inference_timeout_s == 240.0

    def test_mock_and_none_are_unchanged(self, tmp_path):
        base = {P + "DATABASE_URL": "sqlite+aiosqlite:////tmp/x.db"}
        none = ServiceSettings.from_env(base)
        assert none.inference_adapter == "none" and none.inference_timeout_s == 30.0
        assert build_inference_setup(none) is None
        fx = tmp_path / "fx.json"
        fx.write_text(json.dumps({"fixtures": []}))
        mock = ServiceSettings.from_env(
            {**base, P + "INFERENCE_ADAPTER": "mock", P + "INFERENCE_MOCK_FIXTURES": str(fx)}
        )
        assert mock.inference_timeout_s == 30.0 and build_inference_setup(mock).adapter.descriptor.kind == "mock"
        for adapter in ("none", "mock"):  # llama settings never apply to another adapter
            env = {**base, P + "INFERENCE_ADAPTER": adapter, P + "INFERENCE_LLAMA_URL": "http://10.0.0.12:8080"}
            if adapter == "mock":
                env[P + "INFERENCE_MOCK_FIXTURES"] = str(fx)
            with pytest.raises(InvalidConfigurationError):
                ServiceSettings.from_env(env)


@asynccontextmanager
async def service(engine: ContentEngine, env: dict[str, str]):
    """The real service application (health, readiness gate, routes) over an engine composed from ``env``."""
    settings = ServiceSettings.from_env({**env, P + "DATABASE_URL": engine.config.database_url.get_secret_value()})
    eng = ContentEngine(
        EngineConfig(database_url=settings.config.database_url), inference=build_inference_setup(settings)
    )
    await eng.start()
    try:
        app = create_service_app(eng)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://svc") as client:
            yield client
    finally:
        await eng.aclose()


@pytest.fixture
async def keys(engine):
    await build_profile(engine)
    _, ae = await issue(engine, "ae", scopes={"a": ["analysis:execute"]})
    _, other = await issue(engine, "other", scopes={"a": ["scope:read"]})
    _, admin = await issue(engine, "adm", admin=list(AdminPermission))
    return {k: {"Authorization": f"Bearer {v.secret.get_secret_value()}"} for k, v in (("ae", ae), ("other", other))}


URL = "/v1/scopes/a/analyze-text"


class TestServiceWithLlamaServer:
    async def test_authenticated_analysis_health_and_readiness(self, engine, keys, caplog):
        caplog.set_level(logging.DEBUG, logger="cawbase_content_engine")
        async with FakeLlamaServer(model=literal_model(VALUES), api_key=KEY) as srv:
            endpoint = srv.url
            async with service(engine, env_for(endpoint)) as api:
                assert (await api.get("/livez")).status_code == 200
                assert (await api.get("/readyz")).json() == {"status": "ready"}
                assert (await api.post(URL, json={"text": TEXT})).status_code == 401
                assert (await api.post(URL, headers=keys["other"], json={"text": TEXT})).status_code == 403
                r = await api.post(URL, headers=keys["ae"], json={"text": TEXT})
        assert r.status_code == 200, r.text
        data = r.json()
        assert data["provenance"]["kind"] == "model" and data["provenance"]["simulated"] is False
        assert data["provenance"]["model"]["id"] == ALIAS
        assert {(f["type_id"], TEXT[f["start"] : f["end"]]) for f in data["detection"]["findings"]} >= {
            ("personal_data", "Ana Ejemplo")
        }
        logged = caplog.text
        assert KEY not in logged and endpoint not in logged and "Ana Ejemplo" not in logged

    async def test_endpoint_down_keeps_the_engine_ready_and_fails_the_request(self, engine, keys):
        with socket.socket() as s:  # a port nobody listens on: the endpoint is "stopped"
            s.bind(("127.0.0.1", 0))
            dead = f"http://127.0.0.1:{s.getsockname()[1]}"
        async with service(engine, env_for(dead, INFERENCE_LLAMA_MAX_CONCURRENCY="1")) as api:
            r = await api.post(URL, headers=keys["ae"], json={"text": TEXT})
            assert (r.status_code, r.json()["error"]["code"]) == (503, "inference_unavailable")
            assert (await api.get("/readyz")).status_code == 200  # readiness = engine + database (A03 §12.3)

    @pytest.mark.parametrize(
        ("completion", "server_key", "status", "code"),
        [
            (Completion(status=503), KEY, 503, "inference_unavailable"),  # loading
            (Completion(status=500), KEY, 503, "inference_unavailable"),  # transient failure
            (Completion(content="not json"), KEY, 502, "inference_output_invalid"),
            (Completion(content={"x": 1}), "another-key", 500, "internal_error"),  # credential rejected
            (Completion(hang=True), KEY, 504, "inference_timeout"),
        ],
    )
    async def test_adapter_failures_follow_the_contract(self, engine, keys, completion, server_key, status, code):
        async with FakeLlamaServer(model=lambda c: completion, api_key=server_key) as srv:
            async with service(engine, env_for(srv.url, INFERENCE_TIMEOUT_S="1")) as api:
                r = await api.post(URL, headers=keys["ae"], json={"text": TEXT})
                assert (r.status_code, r.json()["error"]["code"]) == (status, code), r.text
                assert KEY not in r.text and srv.url not in r.text
                assert (await api.get("/readyz")).status_code == 200


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _cli_env(tmp_path, **extra: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("CAWBASE")}
    env[P + "DATABASE_URL"] = f"sqlite+aiosqlite:///{tmp_path}/svc.db"
    env.update({P + k: v for k, v in extra.items()})
    return env


def test_serve_rejects_an_invalid_llama_configuration_before_listening(tmp_path):  # AC-A10-17
    port = _free_port()
    env = _cli_env(
        tmp_path,
        INFERENCE_ADAPTER="llama_server",
        INFERENCE_LLAMA_URL=f"http://user:{CANARY}@10.0.0.12:8080",
        INFERENCE_LLAMA_MODEL_ALIAS=ALIAS,
        INFERENCE_LLAMA_API_KEY=CANARY,
    )
    r = subprocess.run(
        [sys.executable, "-m", "cawbase_content_engine", "serve", "--port", str(port)],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert r.returncode == 2 and CANARY not in r.stdout + r.stderr and "Traceback" not in r.stderr
    assert not (tmp_path / "svc.db").exists()  # nothing migrated, nothing listened


def test_serve_with_llama_server_starts_without_the_endpoint(tmp_path):  # AC-A10-17, AC-A10-18
    port = _free_port()
    env = _cli_env(
        tmp_path,
        INFERENCE_ADAPTER="llama_server",
        INFERENCE_LLAMA_URL="http://127.0.0.1:9",
        INFERENCE_LLAMA_MODEL_ALIAS=ALIAS,
        INFERENCE_LLAMA_API_KEY=CANARY,
    )
    proc = subprocess.Popen(
        [sys.executable, "-m", "cawbase_content_engine", "serve", "--port", str(port)],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        deadline = time.monotonic() + 40
        while time.monotonic() < deadline:
            try:
                if httpx.get(f"http://127.0.0.1:{port}/readyz", timeout=1).status_code == 200:
                    break
            except httpx.HTTPError:
                time.sleep(0.2)
        else:
            raise AssertionError("not ready")
        assert httpx.get(f"http://127.0.0.1:{port}/livez", timeout=2).status_code == 200
        assert httpx.post(f"http://127.0.0.1:{port}{URL}", json={"text": TEXT}, timeout=5).status_code == 401
    finally:
        proc.terminate()
        out, _ = proc.communicate(timeout=20)
    assert '"event": "inference_adapter_configured"' in out and '"adapter_kind": "llama_server"' in out
    assert CANARY not in out and "127.0.0.1:9" not in out
