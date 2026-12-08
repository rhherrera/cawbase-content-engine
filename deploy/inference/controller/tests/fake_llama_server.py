#!/usr/bin/env python3
"""Fake `llama-server` for tests (standard library only). It emulates the parts of the llama.cpp server contract the
controller and the test executor use; it does NOT run a model. Output is a minimal object shaped by the requested
JSON Schema, which is enough to exercise the transport, readiness, slots, context limits and error mapping.

In-process: `FakeLlama(...).start()`. As a process it accepts the llama-server flags written by
deploy/inference/server/run-server.sh (unknown flags are ignored), plus FAKE_LLAMA_LOAD_S (seconds before /health is
200), FAKE_LLAMA_GEN_S (seconds per completion) and FAKE_LLAMA_ENDLESS (a model that never closes its answer by itself)
from the environment.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import socketserver
import sys
import threading
import time
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from itertools import count, islice
from typing import Any

Responder = Callable[[dict[str, Any]], dict[str, Any]]


class _Server(ThreadingHTTPServer):
    daemon_threads = True

    def server_bind(self) -> None:  # skip HTTPServer's reverse DNS lookup (slow on some hosts)
        socketserver.TCPServer.server_bind(self)
        host, port = self.server_address[:2]
        self.server_name, self.server_port = str(host), int(port)


def shaped(schema: dict[str, Any]) -> Any:
    t = schema.get("type")
    if "enum" in schema:
        return schema["enum"][0]
    if t == "object":
        props = schema.get("properties", {})
        return {k: shaped(props[k]) for k in schema.get("required", list(props))}
    if t == "array":
        return []
    if t == "boolean":
        return True
    if t in ("integer", "number"):
        return 0
    return "x"


REASONING_BUDGET = 512


def longest(schema: dict[str, Any]) -> Iterator[str]:
    """The answer of a model that never closes a string or an array unless the grammar of the schema makes it, one
    token per character: endless when the schema has no maximum (checked against a real llama-server, report §2.18)."""
    t = schema.get("type")
    if "enum" in schema:
        yield from json.dumps(max(schema["enum"], key=len))
    elif t == "object":
        yield "{"
        for n, (key, value) in enumerate(schema.get("properties", {}).items()):
            yield from (", " if n else "") + json.dumps(key) + ": "
            yield from longest(value)
        yield "}"
    elif t == "array":
        yield "["
        for n in range(schema["maxItems"]) if "maxItems" in schema else count():
            yield from ", " if n else ""
            yield from longest(schema["items"])
        yield "]"
    elif t == "string":
        yield '"'
        for _ in range(schema["maxLength"]) if "maxLength" in schema else count():
            yield "a"
        yield '"'
    else:
        yield from json.dumps(shaped(schema))


class FakeLlama:
    def __init__(
        self,
        *,
        alias: str = "qwen3.6-27b-q4km",
        ctx_total: int = 8192,
        parallel: int = 1,
        api_key: str | None = None,
        load_s: float = 0.0,
        gen_s: float = 0.0,
        host: str = "127.0.0.1",
        port: int = 0,
    ) -> None:
        self.alias = alias
        self.ctx_total = ctx_total
        self.parallel = parallel
        self.api_key = api_key
        self.load_s = load_s
        self.gen_s = gen_s
        self.ready = threading.Event()
        self.hang = threading.Event()  # completions block while set
        self.responder: Responder | None = None
        self.endless = False  # reasons up to the budget and then writes the longest answer the schema admits
        self.slots = threading.BoundedSemaphore(parallel)
        self.lock = threading.Lock()
        self.in_flight = 0
        self.max_in_flight = 0
        self.counts: dict[str, int] = {}
        self.tokens_predicted = 0
        self.requests: list[dict[str, Any]] = []
        self._server = _Server((host, port), self._handler())
        self._thread: threading.Thread | None = None
        self._timer: threading.Timer | None = None

    @property
    def n_ctx_slot(self) -> int:
        return self.ctx_total // self.parallel

    @property
    def base_url(self) -> str:
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}"

    def start(self) -> FakeLlama:
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        if self.load_s <= 0:
            self.ready.set()
        else:
            self._timer = threading.Timer(self.load_s, self.ready.set)
            self._timer.daemon = True
            self._timer.start()
        return self

    def stop(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
        self.ready.clear()
        self._server.shutdown()
        self._server.server_close()

    @staticmethod
    def tokens(text: str) -> int:
        return max(1, math.ceil(len(text) / 4))

    def _count(self, key: str) -> None:
        with self.lock:
            self.counts[key] = self.counts.get(key, 0) + 1

    def _handler(self) -> type[BaseHTTPRequestHandler]:
        fake = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args: Any) -> None:
                pass

            def _send(self, status: int, body: Any, ctype: str = "application/json") -> None:
                data = body.encode() if isinstance(body, str) else json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def _authorized(self) -> bool:
                if not fake.api_key:
                    return True
                return self.headers.get("Authorization") == f"Bearer {fake.api_key}"

            def _body(self) -> Any:
                n = int(self.headers.get("Content-Length") or 0)
                return json.loads(self.rfile.read(n) or b"null")

            def _loading(self) -> bool:
                if not fake.ready.is_set():
                    self._send(503, {"error": {"code": 503, "message": "Loading model", "type": "unavailable_error"}})
                    return True
                return False

            def do_GET(self) -> None:  # noqa: N802
                path = self.path.split("?")[0]
                fake._count(f"GET {path}")
                if path in ("/health", "/v1/health"):
                    if not self._loading():
                        self._send(200, {"status": "ok"})
                    return
                if path in ("/v1/models", "/models"):
                    if not self._loading():
                        self._send(200, {"object": "list", "data": [{"id": fake.alias, "object": "model"}]})
                    return
                if not self._authorized():
                    self._send(
                        401, {"error": {"code": 401, "message": "Invalid API Key", "type": "authentication_error"}}
                    )
                    return
                if self._loading():
                    return
                if path == "/props":
                    self._send(
                        200, {"default_generation_settings": {"n_ctx": fake.n_ctx_slot}, "total_slots": fake.parallel}
                    )
                elif path == "/metrics":
                    text = (
                        f"llamacpp:tokens_predicted_total {fake.tokens_predicted}\n"
                        f"llamacpp:requests_processing {fake.in_flight}\nllamacpp:requests_deferred 0\n"
                    )
                    self._send(200, text, "text/plain; version=0.0.4")
                else:
                    self._send(404, {"error": {"code": 404, "message": "File Not Found", "type": "not_found_error"}})

            def do_POST(self) -> None:  # noqa: N802
                path = self.path.split("?")[0]
                fake._count(f"POST {path}")
                if not self._authorized():
                    self._send(
                        401, {"error": {"code": 401, "message": "Invalid API Key", "type": "authentication_error"}}
                    )
                    return
                if self._loading():
                    return
                body = self._body()
                if path == "/apply-template":
                    prompt = "".join(f"<|{m['role']}|>{m['content']}" for m in body["messages"])
                    self._send(200, {"prompt": prompt})
                elif path == "/tokenize":
                    self._send(200, {"tokens": list(range(fake.tokens(body["content"])))})
                elif path in ("/v1/chat/completions", "/chat/completions"):
                    self._chat(body)
                else:
                    self._send(404, {"error": {"code": 404, "message": "File Not Found", "type": "not_found_error"}})

            def _chat(self, body: dict[str, Any]) -> None:
                prompt = "".join(f"<|{m['role']}|>{m['content']}" for m in body["messages"])
                n_prompt = fake.tokens(prompt)
                if n_prompt > fake.n_ctx_slot:
                    self._send(
                        400,
                        {
                            "error": {
                                "code": 400,
                                "type": "exceed_context_size_error",
                                "message": "the request exceeds the available context size",
                                "n_prompt_tokens": n_prompt,
                                "n_ctx": fake.n_ctx_slot,
                            }
                        },
                    )
                    return
                with fake.lock:
                    fake.requests.append(body)
                with fake.slots:  # requests beyond the slots wait here, like the server's deferred queue
                    with fake.lock:
                        fake.in_flight += 1
                        fake.max_in_flight = max(fake.max_in_flight, fake.in_flight)
                    try:
                        while fake.hang.is_set():
                            time.sleep(0.01)
                        if fake.gen_s:
                            time.sleep(fake.gen_s)
                        rf = body.get("response_format") or {}
                        schema = rf.get("json_schema", {}).get("schema", {"type": "object"})
                        output = fake.responder(body) if fake.responder else shaped(schema)
                    finally:
                        with fake.lock:
                            fake.in_flight -= 1
                message = {"role": "assistant", "content": json.dumps(output)}
                n_gen, finish = 7, "stop"
                if fake.endless:
                    room = body["max_tokens"] - REASONING_BUDGET
                    text = "".join(islice(longest(schema), room + 1))
                    finish = "length" if len(text) > room else "stop"
                    message = {"role": "assistant", "content": text[:room], "reasoning_content": "r" * REASONING_BUDGET}
                    n_gen = REASONING_BUDGET + len(text[:room])
                with fake.lock:
                    fake.tokens_predicted += n_gen
                self._send(
                    200,
                    {
                        "choices": [
                            {
                                "index": 0,
                                "finish_reason": finish,
                                "message": message,
                            }
                        ],
                        "usage": {
                            "prompt_tokens": n_prompt,
                            "completion_tokens": n_gen,
                            "total_tokens": n_prompt + n_gen,
                        },
                        "timings": {"prompt_n": n_prompt, "predicted_n": n_gen, "predicted_per_second": 50.0},
                    },
                )

        return Handler


def load_log(model: str, level: int, key: str | None) -> str:
    """What llama-server b12329 logs from its start to `model loaded` at that level. At 3, its default, nothing says
    where the weights went. FAKE_LLAMA_OFFLOAD: "N/M" layers (65/65), "cpu" (no CUDA device: no `offloaded` line),
    "cpu-claimed" (`offloaded 65/65` with every weight in host memory, as `--device none`) or "silent"."""
    mode = os.environ.get("FAKE_LLAMA_OFFLOAD", "65/65")
    out = [f"0.00.111.112 I cmn  common_param: common_params_print_info: verbosity = {level} (adjust with -lv)"]
    if level >= 4 and key:
        out.append(f"0.00.111.200 I srv  init_listene: api_keys: ****{key[-4:]}")
    out.append(f"0.00.112.771 I srv    load_model: loading model '{model}'")
    if level >= 4:
        out += [f"0.00.113.000 I llama_model_loader: - kv {n:3d}: {'metadata ' * 20}" for n in range(200)]
        if mode != "silent":
            layers = "65/65" if mode == "cpu-claimed" else mode
            on_gpu = 0 if mode.startswith("cpu") else 25972.36 * int(layers.split("/")[0]) / 65
            if mode != "cpu":
                out.append(f"0.00.114.000 I load_tensors: offloaded {layers} layers to GPU")
            out.append(f"0.00.114.001 I load_tensors:   CPU_Mapped model buffer size = {27260.64 - on_gpu:8.2f} MiB")
            if on_gpu:
                out.append(f"0.00.114.002 I load_tensors:        CUDA0 model buffer size = {on_gpu:8.2f} MiB")
        out += [f"0.00.115.000 I print_info: {'detail ' * 20}" for _ in range(50)]
    return "\n".join([*out, "0.15.213.571 I srv  server_run_i: model loaded"])


def main(argv: list[str] | None = None) -> int:
    if "--list-devices" in (sys.argv if argv is None else argv):  # exit 0 also without devices, as the real one
        cpu = os.environ.get("FAKE_LLAMA_OFFLOAD") == "cpu"
        print("Available devices:\n  " + ("(none)" if cpu else "CUDA0: NVIDIA L40S (45589 MiB, 45020 MiB free)"))
        return 0
    ap = argparse.ArgumentParser()
    ap.add_argument("-m", "--model", required=True)
    ap.add_argument("-a", "--alias", default="model")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument("-c", "--ctx-size", type=int, default=8192)
    ap.add_argument("-np", "--parallel", type=int, default=1)
    ap.add_argument("--api-key-file")
    ap.add_argument("-lv", "--verbosity", type=int, default=3)
    args, _unknown = ap.parse_known_args(argv)
    if not os.path.exists(args.model):
        print("model file not found", file=sys.stderr)
        return 1
    key = None
    if args.api_key_file:
        key = next(line.strip() for line in open(args.api_key_file, encoding="utf-8") if line.strip())
    fake = FakeLlama(
        alias=args.alias,
        ctx_total=args.ctx_size,
        parallel=args.parallel,
        api_key=key,
        load_s=float(os.environ.get("FAKE_LLAMA_LOAD_S", "0")),
        gen_s=float(os.environ.get("FAKE_LLAMA_GEN_S", "0")),
        host=args.host,
        port=args.port,
    ).start()
    fake.endless = bool(os.environ.get("FAKE_LLAMA_ENDLESS"))
    level = int(os.environ.get("FAKE_LLAMA_LOG_LEVEL", args.verbosity))  # "3": the server as it ran before -lv 4
    print(load_log(args.model, level, key), flush=True)
    print(f"fake llama-server listening on {fake.base_url}", flush=True)
    stop = threading.Event()
    import signal

    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    stop.wait()
    fake.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
