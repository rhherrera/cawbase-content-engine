"""A simulated llama-server endpoint for the A09-2 tests (asyncio, in process, 127.0.0.1, random port).

It implements the subset of the OpenAI-compatible contract the adapter uses (/health, /v1/models, /apply-template,
/tokenize, /v1/chat/completions, /metrics). Completions are answered by a programmable ``model`` callable that
receives the parsed request (system prompt, the untrusted user JSON, schema) and returns what the model would
"say". It never decides anything by itself: SIMULATED evidence only, not model quality.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any


@dataclass
class Completion:
    """What a scripted model answers for one call."""

    content: Any = None  # dict -> JSON-encoded; str -> sent as is; None -> null content
    finish_reason: str = "stop"
    status: int = 200
    raw_body: bytes | None = None  # overrides the whole HTTP body
    delay_s: float = 0.0
    hang: bool = False  # never answer (until the client disconnects)
    drop: bool = False  # close the connection without answering
    error_type: str | None = None  # for status 400 bodies


@dataclass
class Call:
    system: str
    user: dict[str, Any]
    schema: dict[str, Any]
    body: dict[str, Any]
    headers: dict[str, str]


ModelFn = Callable[[Call], "Completion | Awaitable[Completion]"]


@dataclass
class FakeLlamaServer:
    model: ModelFn | None = None
    alias: str = "qwen3.6-27b-q8_0"
    api_key: str | None = "test-key-not-real"
    health_status: int = 200
    chars_per_token: int = 4
    calls: list[Call] = field(default_factory=list)
    paths: list[str] = field(default_factory=list)
    raw_requests: list[bytes] = field(default_factory=list)
    disconnects: int = 0
    active: int = 0
    max_active: int = 0
    predicted_tokens: int = 0
    host: str = "127.0.0.1"  # the A10 Compose smoke binds it on the container network
    port: int = 0
    _server: asyncio.base_events.Server | None = None

    @property
    def url(self) -> str:
        assert self._server is not None
        port = self._server.sockets[0].getsockname()[1]
        return f"http://127.0.0.1:{port}"

    async def start(self) -> FakeLlamaServer:
        self._server = await asyncio.start_server(self._handle, self.host, self.port)
        return self

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()

    async def __aenter__(self) -> FakeLlamaServer:
        return await self.start()

    async def __aexit__(self, *exc: Any) -> None:
        await self.stop()

    # --- HTTP -------------------------------------------------------------------------------------------------

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            head = await reader.readuntil(b"\r\n\r\n")
            lines = head.decode("latin-1").split("\r\n")
            method, path, _ = lines[0].split(" ", 2)
            headers = {}
            for line in lines[1:]:
                if ":" in line:
                    k, v = line.split(":", 1)
                    headers[k.strip().lower()] = v.strip()
            body = await reader.readexactly(int(headers.get("content-length", "0")))
            self.raw_requests.append(head + body)
            self.paths.append(path)
            await self._route(method, path, headers, body, reader, writer)
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()

    def _authorized(self, headers: dict[str, str]) -> bool:
        return self.api_key is None or headers.get("authorization") == f"Bearer {self.api_key}"

    async def _send(self, writer: asyncio.StreamWriter, status: int, body: bytes, *, chunked: bool = False) -> None:
        if chunked:
            payload = b"".join(f"{len(p):x}\r\n".encode() + p + b"\r\n" for p in (body[:7], body[7:]) if p)
            writer.write(
                f"HTTP/1.1 {status} X\r\nContent-Type: application/json\r\nTransfer-Encoding: chunked\r\n\r\n".encode()
                + payload
                + b"0\r\n\r\n"
            )
        else:
            writer.write(
                f"HTTP/1.1 {status} X\r\nContent-Type: application/json\r\nContent-Length: {len(body)}\r\n\r\n".encode()
                + body
            )
        await writer.drain()

    async def _route(self, method, path, headers, body, reader, writer) -> None:  # noqa: C901
        if path == "/health":
            ok = self.health_status == 200
            await self._send(writer, self.health_status, json.dumps({"status": "ok" if ok else "loading"}).encode())
            return
        if path == "/v1/models":
            await self._send(writer, 200, json.dumps({"object": "list", "data": [{"id": self.alias}]}).encode())
            return
        if not self._authorized(headers):
            await self._send(writer, 401, json.dumps({"error": {"code": 401, "type": "authentication_error"}}).encode())
            return
        req = json.loads(body or b"{}")
        if path == "/apply-template":
            prompt = "".join(f"<|{m['role']}|>{m['content']}" for m in req["messages"])
            await self._send(writer, 200, json.dumps({"prompt": prompt}, ensure_ascii=False).encode())
            return
        if path == "/tokenize":
            n = -(-len(req["content"]) // self.chars_per_token)
            await self._send(writer, 200, json.dumps({"tokens": list(range(n))}).encode(), chunked=True)
            return
        if path == "/metrics":
            text = f"llamacpp:tokens_predicted_total {self.predicted_tokens}\nllamacpp:prompt_tokens_total 0\n"
            writer.write(f"HTTP/1.1 200 OK\r\nContent-Length: {len(text)}\r\n\r\n{text}".encode())
            await writer.drain()
            return
        if path != "/v1/chat/completions":
            await self._send(writer, 404, b'{"error": {"code": 404}}')
            return
        msgs = req["messages"]
        call = Call(
            system=msgs[0]["content"],
            user=json.loads(msgs[1]["content"]),
            schema=req["response_format"]["json_schema"]["schema"],
            body=req,
            headers=headers,
        )
        self.calls.append(call)
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        try:
            res = self.model(call) if self.model else Completion(content={})
            if asyncio.iscoroutine(res):
                res = await res
            assert isinstance(res, Completion)
            if res.delay_s:
                await asyncio.sleep(res.delay_s)
            if res.hang:
                if not await reader.read(1):  # EOF: the client went away
                    self.disconnects += 1
                return
            if res.drop:
                writer.transport.abort()
                return
            if res.raw_body is not None:
                await self._send(writer, res.status, res.raw_body)
                return
            if res.status != 200:
                err = {"error": {"code": res.status, "type": res.error_type or "server_error", "message": "x"}}
                await self._send(writer, res.status, json.dumps(err).encode())
                return
            content = res.content
            if isinstance(content, dict):
                content = json.dumps(content, ensure_ascii=False)
            self.predicted_tokens += 10
            payload = {
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": res.finish_reason,
                        "message": {"role": "assistant", "content": content, "reasoning_content": "SECRET-REASONING"},
                    }
                ],
                "usage": {"prompt_tokens": 100, "completion_tokens": 10},
            }
            await self._send(writer, 200, json.dumps(payload, ensure_ascii=False).encode())
        finally:
            self.active -= 1


def answer(scores: dict[str, int] | None = None, findings: list[tuple[str, str]] | None = None) -> dict[str, Any]:
    """Model JSON in the adapter's schema."""
    out: dict[str, Any] = {}
    if scores is not None:
        out["classification"] = {"scores": scores}
    if findings is not None:
        out["detection"] = {"findings": [{"type_id": t, "text": x} for t, x in findings]}
    return out


def literal_model(
    values: dict[str, str], *, scores: Callable[[Call], dict[str, int]] | None = None
) -> Callable[[Call], Completion]:
    """A model that 'finds' each known value present in the segment it receives (``values``: fragment -> type).

    Classification scores: ``scores(call)`` or 50 for every category in the schema.
    """

    def fn(call: Call) -> Completion:
        doc = call.user["document"]
        props = call.schema["properties"]
        out: dict[str, Any] = {}
        if "classification" in props:
            ids = list(props["classification"]["properties"]["scores"]["properties"])
            out["classification"] = {"scores": scores(call) if scores else dict.fromkeys(ids, 50)}
        if "detection" in props:
            found = [(t, v) for v, t in values.items() if v in doc]
            out["detection"] = {"findings": [{"type_id": t, "text": v} for t, v in found]}
        return Completion(content=out)

    return fn
