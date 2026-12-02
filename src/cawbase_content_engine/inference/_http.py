"""Minimal asyncio HTTP/1.1 client for the inference endpoint (docs/inference-adapter.md, section 3).

Standard library only (no new dependency). One connection per call (``Connection: close``); the body is read with
``Content-Length``, ``chunked`` or until EOF, with bounded headers and body. On any failure or cancellation the
connection is aborted, so the server sees the client go away. Nothing here logs or formats request or response
content into exceptions.
"""

from __future__ import annotations

import asyncio
import ssl
from dataclasses import dataclass
from urllib.parse import urlsplit

_MAX_HEADER_BYTES = 64 * 1024
_MAX_LINE = 16 * 1024


class EndpointUnreachable(Exception):
    """The connection could not be established (refused, DNS, TLS, connect timeout)."""


class EndpointBroken(Exception):
    """The connection was established but the exchange did not complete (reset, EOF, malformed framing)."""


class ResponseTooLarge(Exception):
    """The response body exceeds the configured maximum."""


@dataclass(frozen=True)
class Endpoint:
    scheme: str
    host: str
    port: int
    base_path: str

    @classmethod
    def parse(cls, url: str) -> Endpoint:
        """Parse and validate a base URL. Raises ``ValueError`` (without echoing the URL) when invalid."""
        if not isinstance(url, str) or any(c in url for c in "\r\n\t ") or not url.isascii():
            raise ValueError("invalid url")
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise ValueError("invalid url")
        if parts.username is not None or parts.password is not None or parts.query or parts.fragment:
            raise ValueError("invalid url")
        try:
            port = parts.port or (443 if parts.scheme == "https" else 80)
        except ValueError:
            raise ValueError("invalid url") from None
        return cls(parts.scheme, parts.hostname, port, parts.path.rstrip("/"))

    @property
    def host_header(self) -> str:
        default = 443 if self.scheme == "https" else 80
        host = f"[{self.host}]" if ":" in self.host else self.host
        return host if self.port == default else f"{host}:{self.port}"


@dataclass(frozen=True)
class HttpResponse:
    status: int
    body: bytes


async def request(
    endpoint: Endpoint,
    method: str,
    path: str,
    *,
    body: bytes | None = None,
    headers: dict[str, str] | None = None,
    connect_timeout_s: float,
    max_response_bytes: int,
    ssl_context: ssl.SSLContext | None = None,
) -> HttpResponse:
    """One HTTP exchange. Cancellation propagates; the socket is aborted on any non-normal exit."""
    tls: ssl.SSLContext | None = None
    if endpoint.scheme == "https":
        tls = ssl_context or ssl.create_default_context()
    try:
        async with asyncio.timeout(connect_timeout_s):
            reader, writer = await asyncio.open_connection(endpoint.host, endpoint.port, ssl=tls, limit=_MAX_LINE)
    except (TimeoutError, OSError, ssl.SSLError):
        raise EndpointUnreachable() from None
    ok = False
    try:
        lines = [
            f"{method} {endpoint.base_path}{path} HTTP/1.1",
            f"Host: {endpoint.host_header}",
            "Accept: application/json",
            "Connection: close",
        ]
        for k, v in (headers or {}).items():
            lines.append(f"{k}: {v}")
        if body is not None:
            lines.append("Content-Type: application/json")
            lines.append(f"Content-Length: {len(body)}")
        writer.write(("\r\n".join(lines) + "\r\n\r\n").encode("ascii") + (body or b""))
        await writer.drain()
        status, resp_headers = await _read_head(reader)
        data = await _read_body(reader, resp_headers, max_response_bytes)
        ok = True
        return HttpResponse(status, data)
    except (ConnectionError, OSError, asyncio.IncompleteReadError, asyncio.LimitOverrunError, ValueError):
        raise EndpointBroken() from None
    finally:
        if ok:
            writer.close()
        else:
            writer.transport.abort()  # also on CancelledError: the server sees the disconnect


async def _read_head(reader: asyncio.StreamReader) -> tuple[int, dict[str, str]]:
    status_line = await reader.readuntil(b"\r\n")
    parts = status_line.decode("latin-1").split(" ", 2)
    if len(parts) < 2 or not parts[0].startswith("HTTP/1.") or not parts[1].isdigit():
        raise ValueError("bad status line")
    status = int(parts[1])
    headers: dict[str, str] = {}
    total = len(status_line)
    while True:
        line = await reader.readuntil(b"\r\n")
        total += len(line)
        if total > _MAX_HEADER_BYTES:
            raise ValueError("headers too large")
        if line == b"\r\n":
            return status, headers
        name, sep, value = line.decode("latin-1").partition(":")
        if not sep:
            raise ValueError("bad header")
        headers[name.strip().lower()] = value.strip()


async def _read_body(reader: asyncio.StreamReader, headers: dict[str, str], limit: int) -> bytes:
    if "chunked" in headers.get("transfer-encoding", "").lower():
        out = bytearray()
        while True:
            size_line = await reader.readuntil(b"\r\n")
            size = int(size_line.split(b";", 1)[0].strip() or b"x", 16)
            if size == 0:
                while (await reader.readuntil(b"\r\n")) != b"\r\n":  # trailers
                    pass
                return bytes(out)
            if len(out) + size > limit:
                raise ResponseTooLarge()
            out += await reader.readexactly(size)
            if await reader.readexactly(2) != b"\r\n":
                raise ValueError("bad chunk")
    length = headers.get("content-length")
    if length is not None:
        if not length.isdigit():
            raise ValueError("bad content-length")
        n = int(length)
        if n > limit:
            raise ResponseTooLarge()
        return await reader.readexactly(n)
    out = bytearray()
    while chunk := await reader.read(65536):
        out += chunk
        if len(out) > limit:
            raise ResponseTooLarge()
    return bytes(out)
