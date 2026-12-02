"""Real ``InferenceAdapter`` for the OpenAI-compatible endpoint of llama.cpp ``llama-server`` (A09-2).

Contract: docs/inference-adapter.md. The host composes it with ``InferenceSetup`` and provides the URL, the model
alias and the API key; nothing is read from the environment. It talks to an *endpoint* only (never to AWS), never
falls back to anything, never retries, and its raw output goes through the strict A03 validation like any adapter.
Logs carry counts, codes and durations only: never the text, the context, fragments, prompts, responses or the key.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import ssl
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from ..errors import (
    InferenceOutputInvalidError,
    InferenceUnavailableError,
    InvalidConfigurationError,
)
from . import prompting
from ._http import Endpoint, EndpointBroken, EndpointUnreachable, HttpResponse, ResponseTooLarge, request
from .adapter import AdapterDescriptor, AdapterState, InferenceRequest, canonical_json
from .segmentation import Segment, locate, plan_segments, reconcile, split_segment, weighted_scores

log = logging.getLogger("cawbase_content_engine.inference.llama_server")

ADAPTER_ID = "cce-llama-server"
ADAPTER_VERSION = "1"
_SLUG = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_MAX_PROBLEMS = 20


class LlamaServerAuthenticationError(Exception):
    """The endpoint rejected the API key (HTTP 401/403). The engine reports ``internal_error`` (configuration)."""


class LlamaServerProtocolError(Exception):
    """The endpoint answered an unexpected 4xx (path, alias or schema rejected): a configuration problem."""


def _bad(name: str) -> InvalidConfigurationError:
    return InvalidConfigurationError(f"Invalid llama-server adapter setting '{name}'.")


def _int_in(value: Any, name: str, lo: int, hi: int) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or not lo <= value <= hi:
        raise _bad(name)


@dataclass(frozen=True)
class LlamaServerConfig:
    """Settings provided by the host (docs/inference-adapter.md, section 2). Validated on construction; no I/O."""

    base_url: str
    model_alias: str
    api_key: str | None = field(default=None, repr=False)
    model_version: str | None = None
    context_tokens: int = 8192
    max_output_tokens: int = 3072
    prompt_margin_tokens: int = 256
    max_segment_chars: int = 6000
    min_segment_chars: int = 500
    overlap_chars: int = 300
    max_segments: int = 16
    max_concurrency: int = 1
    exact_token_count: bool = True
    connect_timeout_s: float = 5.0
    max_response_bytes: int = 4 * 1024 * 1024
    ssl_context: ssl.SSLContext | None = field(default=None, repr=False, compare=False)

    def __post_init__(self) -> None:
        try:
            Endpoint.parse(self.base_url)
        except ValueError:
            raise _bad("base_url") from None
        if not isinstance(self.model_alias, str) or not _SLUG.fullmatch(self.model_alias):
            raise _bad("model_alias")
        key = self.api_key
        if key is not None and (
            not isinstance(key, str) or not key or not key.isascii() or any(not 0x21 <= ord(c) <= 0x7E for c in key)
        ):
            raise _bad("api_key")
        if self.model_version is not None and (
            not isinstance(self.model_version, str) or not _SLUG.fullmatch(self.model_version)
        ):
            raise _bad("model_version")
        _int_in(self.context_tokens, "context_tokens", 1024, 1_048_576)
        _int_in(self.max_output_tokens, "max_output_tokens", 64, self.context_tokens)
        _int_in(self.prompt_margin_tokens, "prompt_margin_tokens", 0, self.context_tokens)
        if self.prompt_budget < 512:
            raise _bad("context_tokens")
        _int_in(self.min_segment_chars, "min_segment_chars", 50, 1_000_000)
        _int_in(self.max_segment_chars, "max_segment_chars", 2 * self.min_segment_chars, 1_000_000)
        _int_in(self.overlap_chars, "overlap_chars", 0, self.min_segment_chars - 1)
        _int_in(self.max_segments, "max_segments", 1, 1024)
        _int_in(self.max_concurrency, "max_concurrency", 1, 64)
        _int_in(self.max_response_bytes, "max_response_bytes", 64 * 1024, 64 * 1024 * 1024)
        if not isinstance(self.exact_token_count, bool):
            raise _bad("exact_token_count")
        t = self.connect_timeout_s
        if isinstance(t, bool) or not isinstance(t, (int, float)) or not 0 < t <= 60:
            raise _bad("connect_timeout_s")
        if self.ssl_context is not None and not isinstance(self.ssl_context, ssl.SSLContext):
            raise _bad("ssl_context")

    @property
    def prompt_budget(self) -> int:
        """Prompt tokens admitted per call: the slot context minus the output budget and the margin."""
        return self.context_tokens - self.max_output_tokens - self.prompt_margin_tokens

    def configuration_id(self) -> str:
        """Identity of what changes inference (never the URL or the key)."""
        payload = {
            "adapter_version": ADAPTER_VERSION,
            "prompt_version": prompting.PROMPT_VERSION,
            "output_schema_version": prompting.OUTPUT_SCHEMA_VERSION,
            "model_alias": self.model_alias,
            "context_tokens": self.context_tokens,
            "max_output_tokens": self.max_output_tokens,
            "prompt_margin_tokens": self.prompt_margin_tokens,
            "max_segment_chars": self.max_segment_chars,
            "min_segment_chars": self.min_segment_chars,
            "overlap_chars": self.overlap_chars,
            "max_segments": self.max_segments,
            "exact_token_count": self.exact_token_count,
            "temperature": 0,
        }
        return "lls-" + hashlib.sha256(canonical_json(payload)).hexdigest()[:16]


class _Problems:
    def __init__(self) -> None:
        self.items: list[dict[str, str]] = []

    def add(self, code: str, capability: str | None = None, index: int | None = None) -> None:
        if len(self.items) < _MAX_PROBLEMS:
            item = {"code": code}
            if capability:
                item["capability"] = capability
            if index is not None:
                item["index"] = str(index)
            self.items.append(item)

    def raise_if_any(self) -> None:
        if self.items:
            raise InferenceOutputInvalidError(self.items)


def _invalid(code: str, capability: str | None = None) -> InferenceOutputInvalidError:
    item = {"code": code}
    if capability:
        item["capability"] = capability
    return InferenceOutputInvalidError([item])


def _reject_constant(_: str) -> Any:
    raise ValueError("non-finite number")


@dataclass
class _Parsed:
    scores: dict[str, int] | None
    findings: list[tuple[str, str]] | None


def parse_model_output(content: Any, request: InferenceRequest) -> _Parsed:
    """Strict check of the model's JSON against the schema sent (section 4). Nothing is repaired."""
    if not isinstance(content, str):
        raise _invalid("output_not_object")
    try:
        obj = json.loads(content, parse_constant=_reject_constant)
    except (ValueError, RecursionError):
        raise _invalid("output_not_object") from None
    if not isinstance(obj, dict):
        raise _invalid("output_not_object")
    pr = _Problems()
    caps = set(request.capabilities)
    if set(obj) - caps:
        pr.add("unknown_field")
    if caps - set(obj):
        pr.add("missing_field")
    pr.raise_if_any()
    scores: dict[str, int] | None = None
    findings: list[tuple[str, str]] | None = None
    if "classification" in caps:
        cap = "classification"
        part = obj["classification"]
        ids = [c.element_id for c in request.categories]
        if not isinstance(part, dict) or set(part) != {"scores"} or not isinstance(part["scores"], dict):
            pr.add("invalid_type" if isinstance(part, dict) and "scores" in part else "missing_field", cap)
        else:
            raw = part["scores"]
            if set(raw) - set(ids):
                pr.add("unknown_id", cap)
            if set(ids) - set(raw):
                pr.add("missing_field", cap)
            for i, k in enumerate(ids):
                v = raw.get(k)
                if k in raw and (isinstance(v, bool) or not isinstance(v, int) or not 0 <= v <= prompting.SCORE_MAX):
                    pr.add("invalid_score", cap, i)
            scores = {k: int(raw[k]) for k in ids if k in raw}
    if "detection" in caps:
        cap = "detection"
        part = obj["detection"]
        tids = {t.element_id for t in request.sensitive_types}
        if not isinstance(part, dict) or set(part) != {"findings"} or not isinstance(part["findings"], list):
            pr.add("invalid_type" if isinstance(part, dict) and "findings" in part else "missing_field", cap)
        elif len(part["findings"]) > request.limits.max_findings:
            pr.add("findings_limit_exceeded", cap)
        else:
            findings = []
            for i, f in enumerate(part["findings"]):
                if not isinstance(f, dict) or set(f) != {"type_id", "text"}:
                    pr.add("invalid_type" if not isinstance(f, dict) else "unknown_field", cap, i)
                elif not isinstance(f["type_id"], str) or f["type_id"] not in tids:
                    pr.add("unknown_id", cap, i)
                elif not isinstance(f["text"], str) or not f["text"]:
                    pr.add("invalid_type", cap, i)
                else:
                    findings.append((f["type_id"], f["text"]))
    pr.raise_if_any()
    return _Parsed(scores, findings)


@dataclass
class _Stats:
    calls: int = 0
    counts: int = 0
    splits: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0


class LlamaServerAdapter:
    """``InferenceAdapter`` for llama-server. Reentrant; at most ``max_concurrency`` completions at a time."""

    def __init__(self, config: LlamaServerConfig) -> None:
        if not isinstance(config, LlamaServerConfig):
            raise InvalidConfigurationError("The llama-server adapter needs a LlamaServerConfig.")
        self._config = config
        self._endpoint = Endpoint.parse(config.base_url)
        self._slots = asyncio.Semaphore(config.max_concurrency)
        self._descriptor = AdapterDescriptor(
            kind="model",
            adapter_id=ADAPTER_ID,
            adapter_version=ADAPTER_VERSION,
            configuration_id=config.configuration_id(),
            model_id=config.model_alias,
            model_version=config.model_version,
        )

    def __repr__(self) -> str:
        return f"LlamaServerAdapter(model_alias={self._config.model_alias!r})"

    @property
    def descriptor(self) -> AdapterDescriptor:
        return self._descriptor

    @property
    def config(self) -> LlamaServerConfig:
        return self._config

    # --- transport ---------------------------------------------------------------------------------------------

    async def _http(self, method: str, path: str, body: Any = None) -> HttpResponse:
        headers = {}
        if self._config.api_key:
            headers["Authorization"] = f"Bearer {self._config.api_key}"
        data = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
        failure: Exception
        try:
            return await request(
                self._endpoint,
                method,
                path,
                body=data,
                headers=headers,
                connect_timeout_s=self._config.connect_timeout_s,
                max_response_bytes=self._config.max_response_bytes,
                ssl_context=self._config.ssl_context,
            )
        except EndpointUnreachable:
            failure = InferenceUnavailableError("unreachable")
        except EndpointBroken:
            failure = InferenceUnavailableError("transient_failure")
        except ResponseTooLarge:
            failure = _invalid("output_too_large")
        raise failure

    @staticmethod
    def _check_status(resp: HttpResponse) -> None:
        """Map non-200 statuses onto the closed A03 protocol (section 8). 400 is handled by the caller."""
        if resp.status == 200:
            return
        if resp.status in (401, 403):
            raise LlamaServerAuthenticationError()
        if resp.status == 503:
            raise InferenceUnavailableError("loading")
        if resp.status in (429, 500, 502, 504):
            raise InferenceUnavailableError("transient_failure")
        raise LlamaServerProtocolError()

    @staticmethod
    def _json(resp: HttpResponse) -> Any:
        try:
            return json.loads(resp.body)
        except (ValueError, UnicodeDecodeError, RecursionError):
            return None

    # --- probe -------------------------------------------------------------------------------------------------

    async def probe(self) -> AdapterState:
        """``/health`` + alias in ``/v1/models``; never decodes (section 3)."""
        try:
            health = await self._http("GET", "/health")
            if health.status == 503:
                return AdapterState.LOADING
            if health.status != 200:
                return AdapterState.UNAVAILABLE
            models = await self._http("GET", "/v1/models")
        except (InferenceUnavailableError, InferenceOutputInvalidError):
            return AdapterState.UNAVAILABLE
        body = self._json(models)
        if models.status != 200 or not isinstance(body, dict) or not isinstance(body.get("data"), list):
            return AdapterState.UNAVAILABLE
        ids = {m.get("id") for m in body["data"] if isinstance(m, dict)}
        return AdapterState.READY if self._config.model_alias in ids else AdapterState.UNAVAILABLE

    # --- inference ---------------------------------------------------------------------------------------------

    async def _count_tokens(self, messages: list[dict[str, str]], stats: _Stats) -> int:
        stats.counts += 1
        tpl = await self._http("POST", "/apply-template", {"messages": messages})
        self._check_status(tpl)
        body = self._json(tpl)
        if not isinstance(body, dict) or not isinstance(body.get("prompt"), str):
            raise LlamaServerProtocolError()
        tok = await self._http(
            "POST", "/tokenize", {"content": body["prompt"], "add_special": True, "parse_special": True}
        )
        self._check_status(tok)
        tbody = self._json(tok)
        if not isinstance(tbody, dict) or not isinstance(tbody.get("tokens"), list):
            raise LlamaServerProtocolError()
        return len(tbody["tokens"])

    async def _complete(self, messages: list[dict[str, str]], schema: dict[str, Any], stats: _Stats) -> tuple[str, Any]:
        """One structured completion -> ``("ok", content)``, ``("context", None)`` or ``("length", None)``."""
        body = {
            "model": self._config.model_alias,
            "messages": messages,
            "temperature": 0,
            "max_tokens": self._config.max_output_tokens,
            "response_format": {
                "type": "json_schema",
                "json_schema": {"name": prompting.SCHEMA_NAME, "strict": True, "schema": schema},
            },
        }
        started = time.monotonic()
        async with self._slots:
            resp = await self._http("POST", "/v1/chat/completions", body)
        stats.calls += 1
        parsed = self._json(resp)
        finish = None
        if resp.status == 200 and isinstance(parsed, dict):
            usage = parsed.get("usage")
            if isinstance(usage, dict):
                stats.prompt_tokens += _nonneg(usage.get("prompt_tokens"))
                stats.completion_tokens += _nonneg(usage.get("completion_tokens"))
        if resp.status == 400:
            err = parsed.get("error") if isinstance(parsed, dict) else None
            if isinstance(err, dict) and err.get("type") == "exceed_context_size_error":
                self._log_call(resp.status, "context", started)
                return "context", None
            raise LlamaServerProtocolError()
        self._check_status(resp)
        try:
            choice = parsed["choices"][0]
            content = choice["message"]["content"]
            finish = choice.get("finish_reason")
        except (KeyError, IndexError, TypeError):
            raise _invalid("output_not_object") from None
        self._log_call(resp.status, finish if isinstance(finish, str) else None, started)
        if finish == "length":
            return "length", None
        return "ok", content

    @staticmethod
    def _log_call(status: int, finish: str | None, started: float) -> None:
        log.debug(
            "llama_server_call",
            extra={
                "http_status": status,
                "finish_reason": finish,
                "duration_ms": int((time.monotonic() - started) * 1000),
            },
        )

    async def infer(self, request: InferenceRequest) -> Mapping[str, Any]:
        started = time.monotonic()
        stats = _Stats()
        try:
            out, segments_done, partial, n_findings = await self._infer(request, stats)
        except asyncio.CancelledError:
            log.info("llama_server_cancelled", extra={"request_id": request.request_id, "calls": stats.calls})
            raise
        except Exception as exc:
            code = getattr(exc, "code", None) or type(exc).__name__
            log.info(
                "llama_server_failed",
                extra={
                    "request_id": request.request_id,
                    "error": code,
                    "calls": stats.calls,
                    "duration_ms": int((time.monotonic() - started) * 1000),
                },
            )
            raise
        log.info(
            "llama_server_infer",
            extra={
                "request_id": request.request_id,
                "segments": segments_done,
                "calls": stats.calls,
                "token_counts": stats.counts,
                "splits": stats.splits,
                "partial": partial,
                "findings": n_findings,
                "prompt_tokens": stats.prompt_tokens,
                "completion_tokens": stats.completion_tokens,
                "duration_ms": int((time.monotonic() - started) * 1000),
            },
        )
        return out

    async def _infer(self, request: InferenceRequest, stats: _Stats) -> tuple[dict[str, Any], int, bool, int]:
        cfg = self._config
        text = request.text
        n = len(text)
        system = prompting.system_message(request)
        schema = prompting.output_schema(request)
        pending = plan_segments(text, cfg.max_segment_chars, cfg.overlap_chars)
        done: list[tuple[Segment, _Parsed]] = []
        partial = False
        max_calls = 4 * cfg.max_segments
        while pending:
            if len(done) >= cfg.max_segments or stats.calls >= max_calls:
                partial = True
                break
            seg = pending.pop(0)
            msgs = prompting.messages(
                system,
                text[seg.start : seg.end],
                request.auxiliary_context,
                len(done) + 1,
                len(done) + 1 + len(pending),
            )
            if cfg.exact_token_count and await self._count_tokens(msgs, stats) > cfg.prompt_budget:
                outcome: tuple[str, Any] = ("context", None)
            else:
                outcome = await self._complete(msgs, schema, stats)
            kind, content = outcome
            if kind in ("context", "length"):
                halves = split_segment(text, seg, cfg.overlap_chars, cfg.min_segment_chars)
                if halves is None:
                    if kind == "length":
                        raise _invalid("output_not_object")
                    partial = True
                    break
                stats.splits += 1
                pending[0:0] = list(halves)
                continue
            done.append((seg, parse_model_output(content, request)))
        return self._build(request, done, partial, n)

    def _build(
        self, request: InferenceRequest, done: list[tuple[Segment, _Parsed]], partial: bool, n: int
    ) -> tuple[dict[str, Any], int, bool, int]:
        text = request.text
        region_end = n if not partial else (done[-1][0].end if done else 0)
        out: dict[str, Any] = {"contract_version": 1}
        status = "inconclusive" if partial else "completed"
        reason = "partial_coverage" if partial else None

        def coverage(ids: list[str]) -> dict[str, Any]:
            if region_end <= 0:
                return {"groups": []}
            return {"groups": [{"ids": sorted(ids), "regions": [{"start": 0, "end": region_end}]}]}

        n_findings = 0
        if "classification" in request.capabilities:
            ids = [c.element_id for c in request.categories]
            per_seg = [(seg, p.scores) for seg, p in done if p.scores is not None]
            scores = weighted_scores(per_seg, prompting.SCORE_MAX) if per_seg else {}
            out["classification"] = {
                "status": status,
                "reason": reason,
                "coverage": coverage(ids),
                "scores": [{"category_id": k, "score": scores[k]} for k in ids if k in scores],
            }
        if "detection" in request.capabilities:
            tids = [t.element_id for t in request.sensitive_types]
            segments = [seg for seg, _ in done]
            candidates: list[tuple[str, int, int, int]] = []
            pr = _Problems()
            index = 0
            for si, (seg, parsed) in enumerate(done):
                seg_text = text[seg.start : seg.end]
                for type_id, fragment in parsed.findings or ():
                    spans = locate(seg_text, fragment)
                    if not spans:
                        pr.add("fragment_mismatch", "detection", index)
                    candidates.extend((type_id, seg.start + s, seg.start + e, si) for s, e in spans)
                    index += 1
            pr.raise_if_any()
            findings = reconcile(candidates, segments, n)
            n_findings = len(findings)
            out["detection"] = {
                "status": status,
                "reason": reason,
                "coverage": coverage(tids),
                "findings": [{"type_id": t, "start": s, "end": e, "text": text[s:e]} for t, s, e in findings],
            }
        return out, len(done), partial, n_findings


def _nonneg(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0
