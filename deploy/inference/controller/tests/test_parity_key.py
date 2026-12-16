"""bench/parity.sh: the API key reaches curl on its standard input and LOCAL_LLM_API_KEY only `benchmark.py ejecutar`.

parity.sh runs for real (bash, curl, python3) against a stand-in of the external results package written here: a
`benchmark.py` and a `proxy_esquema.py` that do, for the key, what the originals do (benchmark.py `ejecutar` sends
`Authorization: Bearer $LOCAL_LLM_API_KEY` when the variable is set; the proxy forwards Content-Type and
Authorization), and a local server that requires the key on /v1/models and on chat completions. The package's two
reference hashes are answered by a shasum shim, since the stand-in files cannot have them; the script and its checks
are unchanged. Every external command is reached through a logging shim (guard_harness), so the logs hold the argv and
the environment of every process parity.sh creates. The key is a random synthetic one; assertions are booleans.
"""

from __future__ import annotations

import json
import os
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from conftest import DEPLOY
from guard_harness import GuardRun, ProcSampler, argv_calls, files_under, make_shims, processes, synthetic_key

PARITY = DEPLOY / "bench" / "parity.sh"
MODEL = "qwen3.6-27b-q8_0"
PROMPT_SHA = "e0720bce7966d5cc7ec63817ad6dcee540e8104fa1954d38843741bbff1f866d"
INPUTS_SHA = "c0d20428bb552adf18e8b91053e25db91362360a6fbc75e35efb2ad89431c8a7"
NAMES = ["curl", "python3", "shasum", "sha256sum", "cut", "git", "mkdir", "cp", "grep", "seq", "sleep", "tee", "kill"]
SHA_SHIM = (
    'f="${!#}"; case "$(basename "$f")" in '
    f'prompt_sistema.txt) echo "{PROMPT_SHA}  $f";; evaluacion.jsonl) echo "{INPUTS_SHA}  $f";; '
    '*) exec {real} "$@";; esac'
)

FAKE_BENCHMARK = """import json, os, sys, urllib.request
cmd, args = sys.argv[1], dict(zip(sys.argv[2::2], sys.argv[3::2]))
if cmd == "ejecutar":  # as the original: the header only when LOCAL_LLM_API_KEY is set
    headers = {"Content-Type": "application/json"}
    if os.environ.get("LOCAL_LLM_API_KEY"):
        headers["Authorization"] = "Bearer " + os.environ["LOCAL_LLM_API_KEY"]
    body = json.dumps({"model": args["--model"], "messages": []}).encode()
    req = urllib.request.Request(args["--base-url"].rstrip("/") + "/chat/completions", data=body, headers=headers)
    with urllib.request.urlopen(req, timeout=10) as r:
        r.read()
    open(args["--output"], "w").write('{"id": "c1"}\\n')
elif cmd == "evaluar":
    json.dump({"casos": 1, "casos_completamente_correctos": 1.0}, open(args["--output"], "w"))
"""

FAKE_PROXY = """import argparse, urllib.error, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
ap = argparse.ArgumentParser()
ap.add_argument("--puerto", type=int); ap.add_argument("--destino"); ap.add_argument("--esquema")
a = ap.parse_args()
class H(BaseHTTPRequestHandler):
    def log_message(self, *x): pass
    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", 0) or 0))
        cab = {k: v for k, v in self.headers.items() if k.lower() in ("content-type", "authorization")}
        req = urllib.request.Request(a.destino.rstrip("/") + self.path, data=body, method="POST", headers=cab)
        try:
            with urllib.request.urlopen(req) as r:
                data, code = r.read(), r.status
        except urllib.error.HTTPError as e:
            data, code = e.read(), e.code
        self.send_response(code); self.send_header("Content-Length", str(len(data))); self.end_headers()
        self.wfile.write(data)
s = ThreadingHTTPServer(("127.0.0.1", a.puerto), H)
print("proxy listo", flush=True)
s.serve_forever()
"""


class Server:
    """llama-server stand-in: /v1/models and /v1/chat/completions, both requiring the key (compared, never kept)."""

    def __init__(self, key: str) -> None:
        self.requests: list[dict[str, Any]] = []
        rec = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None:
                pass

            def answer(self) -> None:
                auth = self.headers.get_all("Authorization") or []
                ok = auth == [f"Bearer {key}"]
                rec.requests.append(
                    {"path": self.path, "auth_ok": ok, "headers": sorted(k.lower() for k in self.headers)}
                )
                if self.command == "POST":
                    self.rfile.read(int(self.headers.get("Content-Length", 0) or 0))
                body = json.dumps({"data": [{"id": MODEL}]} if self.path.endswith("/models") else {"ok": True})
                self.send_response(200 if ok else 401)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body.encode())

            do_GET = do_POST = answer  # noqa: N815

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    @property
    def base(self) -> str:
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}"

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()


def package(tmp: Path) -> Path:
    pkg = tmp / "pkg"
    bench, night = pkg / "CAWbase_benchmark_v1.1", pkg / "corrida_nocturna"
    (night / "entradas").mkdir(parents=True)
    bench.mkdir()
    (bench / "prompt_sistema.txt").write_text("stand-in\n")
    (bench / "benchmark.py").write_text(FAKE_BENCHMARK)
    (night / "entradas" / "evaluacion.jsonl").write_text('{"id": "c1"}\n')
    (night / "proxy_esquema.py").write_text(FAKE_PROXY)
    (night / "esquema_salida.json").write_text("{}\n")
    return pkg


def free_port() -> int:
    import socket

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def run_parity(
    tmp: Path,
    key_file: Path,
    base: str,
    secret: str,
    *,
    bash_args: tuple[str, ...] = (),
    extra_env: dict[str, str] | None = None,
) -> GuardRun:
    """Assert through GuardRun's rc, out(), err(), contains(): a failure never prints parity.sh's output."""
    bindir, logdir = tmp / "shims", tmp / "logs"
    make_shims(bindir, logdir, NAMES, {"shasum": SHA_SHIM, "sha256sum": SHA_SHIM})
    out = tmp / "out"
    env = {"PATH": f"{bindir}:{os.environ['PATH']}", "HOME": str(tmp), "LANG": "C.UTF-8", "TMPDIR": str(tmp)}
    env.update(extra_env or {})
    cmd = ["bash", *bash_args, str(PARITY), "--pkg", str(package(tmp)), "--base-url", base, "--key-file", str(key_file)]
    cmd += ["--model", MODEL, "--out", str(out), "--reps", "1"]
    # PORT of the proxy is fixed in parity.sh (18767): the stand-in proxy binds it on 127.0.0.1 for this run only
    if ProcSampler.available():
        with ProcSampler(secret) as sampler:
            proc = subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=120, check=False, cwd=tmp)
        return GuardRun(proc, tmp / "logs", out, sampler.hits)
    proc = subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=120, check=False, cwd=tmp)
    return GuardRun(proc, tmp / "logs", out, set())


@pytest.fixture
def key() -> str:
    return synthetic_key()


def write_key(tmp: Path, data: bytes) -> Path:
    path = tmp / "secrets" / "api-key"
    path.parent.mkdir(exist_ok=True)
    path.write_bytes(data)
    path.chmod(0o600)
    return path


@pytest.mark.parametrize("ending", [b"\n", b"\r\n", b""], ids=["lf", "crlf", "no-newline"])
def test_parity_authenticates_without_the_key_in_any_argv(tmp_path: Path, key: str, ending: bytes):
    key_file = write_key(tmp_path, key.encode() + ending)
    server = Server(key)
    try:
        run = run_parity(tmp_path, key_file, server.base, key)
    finally:
        server.stop()
    assert run.rc == 0, "parity.sh failed"
    only_benchmark_gets_the_key(tmp_path, run, server, key)


def only_benchmark_gets_the_key(tmp_path: Path, run: GuardRun, server: Server, key: str) -> None:
    # authenticated for real: the model list (curl) and the run (benchmark.py through the proxy)
    paths = [(r["path"], r["auth_ok"]) for r in server.requests]
    assert paths == [("/v1/models", True), ("/v1/chat/completions", True)]
    assert server.requests[0]["headers"] == ["accept", "authorization", "host", "user-agent"]  # one header added
    procs = processes(tmp_path / "logs")
    curls = [argv for argv, _ in procs if argv[0] == "curl"]
    in_argv = any(key in " ".join(argv) for argv, _ in procs)
    assert not in_argv, "key in a process argument"
    header_on_stdin = len(curls) == 1 and "-H" in curls[0] and curls[0][curls[0].index("-H") + 1] == "@-"
    assert header_on_stdin
    # the environment: only `benchmark.py ejecutar` gets LOCAL_LLM_API_KEY, and with the key
    with_key = [argv for argv, env in procs if key.encode() in env]
    assert len(with_key) == 1 and with_key[0][0] == "python3"
    assert with_key[0][2].endswith("benchmark.py") and with_key[0][3] == "ejecutar"
    named = [argv for argv, env in procs if b"LOCAL_LLM_API_KEY=" in env]
    assert named == with_key
    # /proc: never in a command line; in an environment only benchmark.py ejecutar (python3) and the shim's own `env -0`
    # that records that process's environment (it inherits it); which process got it is checked exactly above
    assert not run.proc_hits - {"python3:environ", "env:environ"}, f"key seen in /proc: {sorted(run.proc_hits)}"
    # nowhere in the output or in the files parity.sh wrote
    assert run.contains(key) == []
    written = [p for p in files_under(tmp_path / "out") if key.encode() in p.read_bytes()]
    assert written == []


# Variables a caller may have exported before parity.sh runs: an exported name keeps its export attribute when the
# script assigns the key to it (also as a function's local), so without care the key would reach every child process.
# The values are placeholders; the key itself only comes from the key file.
TAINTED = {"KEY": "inherited", "whole": "inherited", "LOCAL_LLM_API_KEY": "inherited-placeholder"}


@pytest.mark.parametrize(
    ("bash_args", "tainted"),
    [
        pytest.param((), True, id="exported-names"),
        pytest.param(("-x",), False, id="xtrace"),
        pytest.param(("-a",), False, id="allexport"),
        pytest.param(("-x", "-a"), True, id="xtrace-allexport-exported-names"),
    ],
)
def test_parity_keeps_the_key_whatever_the_starting_shell(
    tmp_path: Path, key: str, bash_args: tuple[str, ...], tainted: bool
):
    key_file = write_key(tmp_path, key.encode() + b"\n")
    server = Server(key)
    try:
        run = run_parity(
            tmp_path, key_file, server.base, key, bash_args=bash_args, extra_env=TAINTED if tainted else None
        )
    finally:
        server.stop()
    assert run.rc == 0, "parity.sh failed"
    only_benchmark_gets_the_key(tmp_path, run, server, key)
    if "-x" in bash_args:
        assert run.err("+ "), "tracing was on"


@pytest.mark.parametrize(
    "data",
    [
        pytest.param(b"", id="empty"),
        pytest.param(b"\n{key}\n", id="empty-first-line"),
        pytest.param(b"{key}\rX-Injected: 1\n", id="cr-header"),
        pytest.param(b"{key}\tX\n", id="tab"),
        pytest.param(b"{key}\x1b[0m\n", id="escape"),
        pytest.param(b"{key}\x00X-Injected: 1\n", id="nul-header"),
        pytest.param(b"{key}\x00\n", id="nul-end"),
        pytest.param(b"\x00{key}\n", id="nul-start"),
    ],
)
def test_parity_rejects_a_malformed_key_before_any_request(tmp_path: Path, key: str, data: bytes):
    key_file = write_key(tmp_path, data.replace(b"{key}", key.encode()))
    server = Server(key)
    try:
        run = run_parity(tmp_path, key_file, server.base, key)
    finally:
        server.stop()
    assert run.rc == 2 and (run.err("--key-file: empty first line") or run.err("cannot read --key-file"))
    assert server.requests == [] and not any(c[0] in ("curl", "python3") for c in argv_calls(tmp_path / "logs"))
    assert run.contains(key) == []


def test_parity_with_a_missing_key_file_fails_before_any_request(tmp_path: Path, key: str):
    server = Server(key)
    try:
        run = run_parity(tmp_path, tmp_path / "absent", server.base, key)
    finally:
        server.stop()
    assert run.rc == 2 and run.err("cannot read --key-file") and server.requests == []


def test_parity_keeps_the_reference_methodology():
    """Only the key handling changed: hashes, parameters and the package's programs are the same."""
    code = "\n".join(line for line in PARITY.read_text().splitlines() if not line.lstrip().startswith("#"))
    for fixed in (PROMPT_SHA, INPUTS_SHA, "--max-tokens 3072 --timeout 180", "REPS=3", "reference-8k-1slot"):
        assert fixed in code
    assert 'LOCAL_LLM_API_KEY=$KEY python3 -I "$BENCH/benchmark.py" ejecutar' in code
    assert "export" not in code and "Bearer $" not in code and "head -n1" not in code
