"""Instrumented environment to run server/idle-guard.sh for real, without a GPU host, root or a real poweroff.

- Every external command the guard may run (curl, date, cut, grep, ..., systemctl) is reached through a shim directory
  first in PATH: each shim appends its argv and its environment to log files and then runs the real command, so the
  logs hold what any process created by the guard received. `date +%s` can be pinned (CCE_TEST_NOW) so that idle time
  is deterministic; so can `cut ... /proc/uptime` (CCE_TEST_UPTIME), which only the guard before Q-A09-12 read.
  The boot sources of the guard (btime of /proc/stat, the kernel boot_id) are files written by run_guard and passed
  through CCE_GUARD_PROC_STAT / CCE_GUARD_BOOT_ID, so the guard also runs where /proc is absent (macOS).
  The systemctl shim never runs the real one: it records the call and exits 0 (no real poweroff).
- RecordingServer is a minimal HTTP server that requires `Authorization: Bearer <key>` on /metrics and records the
  header names and the Authorization value of every request (compared in memory, never printed).
- On Linux, ProcSampler scans /proc/<pid>/cmdline and /proc/<pid>/environ of every process while the guard runs and
  reports the names of those whose argv or environment contained the secret.

Tests use a random synthetic credential and assert with booleans, so a failure never prints it.
"""

from __future__ import annotations

import os
import secrets
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

BOOT_ID = "6f1c2d3e-4a5b-4c6d-8e7f-0a1b2c3d4e5f"  # a well-formed synthetic boot_id

SHIMMED = ["curl", "date", "cut", "head", "grep", "sort", "tr", "awk", "mkdir", "dirname", "cat", "sed", "systemctl"]


def synthetic_key() -> str:
    """Unique, long and unmistakable: never a real credential."""
    return "cce-synthetic-test-key-" + secrets.token_hex(24)


def make_shims(bindir: Path, logdir: Path, names: list[str] = SHIMMED, custom: dict[str, str] | None = None) -> None:
    """custom: shell code run by the shim of that name after logging, in place of `exec <real> "$@"`."""
    bindir.mkdir(parents=True, exist_ok=True)
    (logdir / "procs").mkdir(parents=True, exist_ok=True)
    env_bin = shutil.which("env") or "/usr/bin/env"
    for name in names:
        real = shutil.which(name)
        if custom and name in custom:
            if real is None:
                continue
            run = custom[name].replace("{real}", real)
        elif name == "systemctl":
            run = f'printf "%s\\n" "$*" >> "{logdir}/systemctl"; exit 0'
        elif real is None:
            continue
        elif name == "date":
            run = f'if [ "$*" = "+%s" ] && [ -n "${{CCE_TEST_NOW:-}}" ]; then echo "$CCE_TEST_NOW"; exit 0; fi\nexec {real} "$@"'
        elif name == "cut":
            run = (
                f'if [ "$*" = "-d. -f1 /proc/uptime" ] && [ -n "${{CCE_TEST_UPTIME:-}}" ]; then '
                f'echo "$CCE_TEST_UPTIME"; exit 0; fi\nexec {real} "$@"'
            )
        else:
            run = f'exec {real} "$@"'
        shim = bindir / name
        shim.write_text(
            "#!/bin/bash\n"
            f'printf \'%s\\0\' {name} "$@" >> "{logdir}/argv"; printf \'\\n\' >> "{logdir}/argv"\n'
            f'{env_bin} -0 >> "{logdir}/env"; printf \'\\n\' >> "{logdir}/env"\n'
            # one pair of files per process too: concurrent processes interleave the shared logs above
            f'p="{logdir}/procs/$$-$RANDOM$RANDOM"; printf \'%s\\0\' {name} "$@" > "$p.argv"; {env_bin} -0 > "$p.env"\n'
            f"{run}\n"
        )
        shim.chmod(0o755)


def processes(logdir: Path) -> list[tuple[list[str], bytes]]:
    """(argv, environment) of every shimmed process, each pair recorded by that process alone (no order)."""
    out = []
    for argv_file in sorted((logdir / "procs").glob("*.argv")):
        argv = [a.decode(errors="replace") for a in argv_file.read_bytes().split(b"\0")[:-1]]
        out.append((argv, argv_file.with_suffix(".env").read_bytes()))
    return out


def argv_calls(logdir: Path) -> list[list[str]]:
    path = logdir / "argv"
    if not path.exists():
        return []
    out = []
    for rec in path.read_bytes().split(b"\0\n"):
        if rec:
            out.append([a.decode(errors="replace") for a in rec.split(b"\0")])
    return out


@dataclass
class RecordingServer:
    key: str
    metrics: str = "llamacpp:tokens_predicted_total 0\nllamacpp:requests_processing 0\nllamacpp:requests_deferred 0\n"
    redirect_to: str | None = None
    delay_s: float = 0.0
    requests: list[dict[str, Any]] = field(default_factory=list)

    def __post_init__(self) -> None:
        rec = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None:
                pass

            def do_GET(self) -> None:  # noqa: N802
                auth = self.headers.get_all("Authorization") or []
                rec.requests.append(
                    {
                        "path": self.path,
                        "header_names": sorted(k.lower() for k in self.headers.keys()),
                        "auth_ok": auth == [f"Bearer {rec.key}"],
                        "auth_count": len(auth),
                        "key_seen": any(rec.key in v for v in self.headers.values()),
                    }
                )
                if rec.delay_s:
                    time.sleep(rec.delay_s)
                if rec.redirect_to:
                    self.send_response(302)
                    self.send_header("Location", rec.redirect_to)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if not (len(auth) == 1 and auth[0] == f"Bearer {rec.key}"):
                    body = b'{"error":{"code":401,"message":"Invalid API Key"}}'
                    self.send_response(401)
                else:
                    body = rec.metrics.encode()
                    self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        class Server(ThreadingHTTPServer):
            def server_bind(self) -> None:
                import socketserver

                socketserver.TCPServer.server_bind(self)

        self._server = Server(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    @property
    def url(self) -> str:
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}/metrics"

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()


class ProcSampler:
    """Linux only: names of the processes whose argv or environment contained the secret while sampling."""

    def __init__(self, secret: str) -> None:
        self.secret = secret.encode()
        self.hits: set[str] = set()
        self.samples = 0
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self.me = os.getpid()

    @staticmethod
    def available() -> bool:
        return sys.platform == "linux" and Path("/proc/self/cmdline").exists()

    def _scan(self) -> None:
        for pid in os.listdir("/proc"):
            if not pid.isdigit() or int(pid) == self.me:
                continue
            for part in ("cmdline", "environ"):
                try:
                    data = Path(f"/proc/{pid}/{part}").read_bytes()
                except OSError:
                    continue
                if self.secret in data:
                    try:
                        comm = Path(f"/proc/{pid}/comm").read_text().strip()
                    except OSError:
                        comm = "?"
                    self.hits.add(f"{comm}:{part}")

    def _run(self) -> None:
        while not self._stop.is_set():
            self._scan()
            self.samples += 1

    def __enter__(self) -> ProcSampler:
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._stop.set()
        self._thread.join()


@dataclass(repr=False)
class GuardRun:
    """Assert through rc, out() and err(): never on proc itself, whose repr would print the output in a failure."""

    proc: subprocess.CompletedProcess[str]
    logdir: Path
    state: Path
    proc_hits: set[str]

    def __repr__(self) -> str:
        return f"GuardRun(rc={self.proc.returncode})"

    @property
    def rc(self) -> int:
        return self.proc.returncode

    def out(self, text: str) -> bool:
        return text in self.proc.stdout

    def err(self, text: str) -> bool:
        return text in self.proc.stderr

    def contains(self, secret: str) -> list[str]:
        """Which of stdout, stderr carry the secret."""
        return [name for name, data in (("stdout", self.proc.stdout), ("stderr", self.proc.stderr)) if secret in data]

    @property
    def calls(self) -> list[list[str]]:
        return argv_calls(self.logdir)

    def curl_argv(self) -> list[list[str]]:
        return [c for c in self.calls if c and c[0] == "curl"]


def files_under(root: Path) -> Iterator[Path]:
    for p in root.rglob("*"):
        if p.is_file():
            yield p


def run_guard(
    script: Path,
    tmp: Path,
    *,
    key_file: Path,
    url: str,
    extra_env: dict[str, str | None] | None = None,
    bash_args: tuple[str, ...] = (),
    prepend_path: Path | None = None,
    sample: bool = False,
    secret: str = "",
    btime: int | None = None,
    boot_id: str = BOOT_ID,
) -> GuardRun:
    """btime defaults to CCE_TEST_NOW - CCE_TEST_UPTIME (the boot those two describe); both boot sources are written to
    files under tmp/proc for this run (extra_env can point the guard elsewhere)."""
    bindir, logdir, tmpdir = tmp / "shims", tmp / "logs", tmp / "tmpdir"
    if not bindir.exists():
        make_shims(bindir, logdir)
    tmpdir.mkdir(exist_ok=True)
    state = tmp / "state" / "idle-guard.state"
    now = int((extra_env or {}).get("CCE_TEST_NOW") or 1000000)
    uptime = int((extra_env or {}).get("CCE_TEST_UPTIME") or 10000)
    proc = tmp / "proc"
    proc.mkdir(exist_ok=True)
    (proc / "stat").write_text(
        f"cpu  1 2 3 4 5 6 7 0 0 0\nintr 1 0\nctxt 99\nbtime {now - uptime if btime is None else btime}\nprocesses 7\n"
    )
    (proc / "boot_id").write_text(boot_id + "\n")
    full: dict[str, str | None] = {
        "PATH": (f"{prepend_path}:" if prepend_path else "") + f"{bindir}:{os.environ['PATH']}",
        "HOME": str(tmp),
        "TMPDIR": str(tmpdir),
        "LANG": "C.UTF-8",
        "CCE_GUARD_METRICS_URL": url,
        "CCE_GUARD_STATE": str(state),
        "CCE_API_KEY_FILE": str(key_file),
        "CCE_GUARD_DRY_RUN": "1",
        "CCE_GUARD_IDLE_MIN": "120",
        "CCE_TEST_NOW": "1000000",
        "CCE_TEST_UPTIME": "10000",
        "CCE_GUARD_PROC_STAT": str(proc / "stat"),
        "CCE_GUARD_BOOT_ID": str(proc / "boot_id"),
        **(extra_env or {}),
    }
    env = {k: v for k, v in full.items() if v is not None}  # None in extra_env removes a variable
    cmd = ["bash", *bash_args, str(script)]
    if sample and secret and ProcSampler.available():
        with ProcSampler(secret) as sampler:
            done = subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=60, check=False)
        hits = sampler.hits
    else:
        done = subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=60, check=False)
        hits = set()
    return GuardRun(done, logdir, state, hits)
