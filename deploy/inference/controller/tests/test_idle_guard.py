"""server/idle-guard.sh, run for real (bash, curl, an HTTP server) in an instrumented environment (guard_harness).

Two copies are exercised: the repository script and the one embedded in the generated cloudformation.yaml (what an
AWS host runs). The credential is a random synthetic one; assertions are booleans, so a failure never prints it.
Nothing powers anything off: CCE_GUARD_DRY_RUN=1, and the systemctl shim only records its arguments.
"""

from __future__ import annotations

import base64
import io
import re
import tarfile
from pathlib import Path

import pytest

from conftest import DEPLOY, SERVER, free_port
from guard_harness import GuardRun, ProcSampler, RecordingServer, files_under, run_guard, synthetic_key

NOW, UPTIME = 1_000_000, 10_000
BOOT = NOW - UPTIME
SIG = "llamacpp:tokens_predicted_total 42 "

# The metrics read of the guard before this change (deploy/inference/server/idle-guard.sh up to d386010), kept to
# prove that the harness detects the exposure it guards against: the key ends up in curl's argv.
LEAKY = """#!/usr/bin/env bash
set -euo pipefail
KEY_FILE=${CCE_API_KEY_FILE:-/etc/cce-inference/api-key}
URL=${CCE_GUARD_METRICS_URL:-http://127.0.0.1:8080/metrics}
metrics=""
if [ -s "$KEY_FILE" ]; then
  metrics=$(curl -fsS -m 5 -H "Authorization: Bearer $(head -n1 "$KEY_FILE")" "$URL" 2>/dev/null || true)
fi
printf '%s\\n' "$metrics" | grep -c llamacpp || true
"""


def bundled_guard(tmp: Path) -> Path:
    template = (DEPLOY / "aws" / "cloudformation.yaml").read_text()
    b64 = re.search(r"- Bundle: (\S+)", template)
    assert b64
    with tarfile.open(fileobj=io.BytesIO(base64.b64decode(b64.group(1))), mode="r:gz") as tar:
        member = tar.extractfile("server/idle-guard.sh")
        assert member is not None
        data = member.read()
    path = tmp / "bundled-idle-guard.sh"
    path.write_bytes(data)
    path.chmod(0o755)
    return path


@pytest.fixture(params=["repository", "bundled"])
def guard(request: pytest.FixtureRequest, tmp_path: Path) -> Path:
    return SERVER / "idle-guard.sh" if request.param == "repository" else bundled_guard(tmp_path)


@pytest.fixture
def key() -> str:
    return synthetic_key()


@pytest.fixture
def key_file(tmp_path: Path, key: str) -> Path:
    path = tmp_path / "secrets" / "api-key"
    path.parent.mkdir()
    path.write_text(key + "\n")  # as run-server.sh writes it from SSM (aws ... --output text)
    path.chmod(0o600)
    return path


def leaks(tmp: Path, secret: str, run: GuardRun, *, allow: tuple[Path, ...]) -> list[str]:
    """Where the secret appears: stdout, stderr, or any file under tmp except the allowed ones (names only)."""
    found = run.contains(secret)
    for path in files_under(tmp):
        if path in allow:
            continue
        if secret.encode() in path.read_bytes():
            found.append(str(path.relative_to(tmp)))
    return found


def state_of(path: Path) -> dict[str, str]:
    out = {}
    for line in path.read_text().splitlines():
        k, _, v = line.partition("=")
        out[k] = v
    return out


# --- the credential never leaves the key file except on curl's standard input ----------------------------------------


def test_harness_detects_the_previous_implementation_exposing_the_key(tmp_path: Path, key: str, key_file: Path):
    """Regression evidence: the former `curl -H "Authorization: Bearer $(head -n1 ...)"` puts the key in argv."""
    server = RecordingServer(key, delay_s=0.3)
    leaky = tmp_path / "leaky-guard.sh"
    leaky.write_text(LEAKY)
    try:
        run = run_guard(leaky, tmp_path, key_file=key_file, url=server.url, sample=True, secret=key)
    finally:
        server.stop()
    exposed_in_argv = any(key in " ".join(c) for c in run.curl_argv())
    assert run.rc == 0 and server.requests and server.requests[0]["auth_ok"]
    assert exposed_in_argv, "the harness must see the key in curl's argv for the previous implementation"
    if ProcSampler.available():
        assert any(h.startswith("curl:cmdline") for h in run.proc_hits), "the /proc sampler must see it too"


def test_metrics_are_read_with_the_key_on_stdin_only(tmp_path: Path, guard: Path, key: str, key_file: Path):
    metrics = "llamacpp:tokens_predicted_total 42\nllamacpp:requests_processing 1\nllamacpp:requests_deferred 0\n"
    server = RecordingServer(key, metrics=metrics, delay_s=0.3)
    try:
        run = run_guard(guard, tmp_path, key_file=key_file, url=server.url, sample=True, secret=key)
    finally:
        server.stop()
    assert run.rc == 0
    # authenticated for real: one request, exactly one Authorization header with the right value, nothing added
    assert len(server.requests) == 1
    req = server.requests[0]
    assert req["auth_ok"] and req["auth_count"] == 1
    assert set(req["header_names"]) <= {"host", "user-agent", "accept", "authorization"}
    assert run.out("busy=1") and state_of(run.state)["last_change"] == str(NOW)
    assert "tokens_predicted_total" in state_of(run.state)["last_sig"]
    # time limit kept, no redirect following
    curls = run.curl_argv()
    timeout_kept = len(curls) == 1 and curls[0][curls[0].index("-m") + 1] == "5"
    follows = any({"-L", "--location", "--location-trusted"} & set(c) for c in curls)
    assert timeout_kept and not follows
    # nowhere else: argv and environment of every process, output, state, files left behind
    in_argv = any(key in " ".join(c) for c in run.calls)
    in_env = key.encode() in (run.logdir / "env").read_bytes()
    assert not in_argv, "key in a process argument"
    assert not in_env, "key in a process environment"
    assert not run.proc_hits, f"key seen in /proc: {sorted(run.proc_hits)}"
    assert leaks(tmp_path, key, run, allow=(key_file,)) == []
    assert list((tmp_path / "tmpdir").iterdir()) == []  # no temporary file, sensitive or not
    if ProcSampler.available():
        assert run.proc_hits == set()


def test_shell_tracing_and_allexport_do_not_reveal_the_key(tmp_path: Path, guard: Path, key: str, key_file: Path):
    server = RecordingServer(key)
    try:
        run = run_guard(
            guard,
            tmp_path,
            key_file=key_file,
            url=server.url,
            bash_args=("-x",),
            extra_env={"SHELLOPTS": "allexport"},
            sample=True,
            secret=key,
        )
    finally:
        server.stop()
    assert run.rc == 0 and server.requests and server.requests[0]["auth_ok"]
    assert run.err("+ ")  # tracing was on
    in_env = key.encode() in (run.logdir / "env").read_bytes()
    assert not in_env, "key exported to a child process"
    assert leaks(tmp_path, key, run, allow=(key_file,)) == []
    assert not run.proc_hits


def test_a_crlf_key_file_still_authenticates(tmp_path: Path, guard: Path, key: str):
    path = tmp_path / "api-key"
    path.write_bytes(key.encode() + b"\r\n")
    server = RecordingServer(key)
    try:
        run = run_guard(guard, tmp_path, key_file=path, url=server.url)
    finally:
        server.stop()
    assert run.rc == 0 and len(server.requests) == 1 and server.requests[0]["auth_ok"]


def test_only_the_first_line_of_the_key_file_is_sent(tmp_path: Path, guard: Path, key: str):
    path = tmp_path / "api-key"
    path.write_text(f"{key}\nX-Injected: 1\n")
    server = RecordingServer(key)
    try:
        run = run_guard(guard, tmp_path, key_file=path, url=server.url)
    finally:
        server.stop()
    assert run.rc == 0 and len(server.requests) == 1
    assert server.requests[0]["auth_ok"] and "x-injected" not in server.requests[0]["header_names"]


@pytest.mark.parametrize(
    "content",
    [
        pytest.param(None, id="missing"),
        pytest.param(b"", id="empty"),
        pytest.param(b"\n{key}\n", id="empty-first-line"),
    ],
)
def test_without_a_key_no_request_is_made_and_the_guard_goes_on(
    tmp_path: Path, guard: Path, key: str, content: bytes | None
):
    path = tmp_path / "api-key"
    if content is not None:
        path.write_bytes(content.replace(b"{key}", key.encode()))
    server = RecordingServer(key)
    try:
        run = run_guard(guard, tmp_path, key_file=path, url=server.url)
    finally:
        server.stop()
    assert run.rc == 0 and server.requests == [] and run.out("busy=0")
    assert state_of(run.state)["last_sig"] in ("''", "")
    assert leaks(tmp_path, key, run, allow=(path,)) == []


@pytest.mark.parametrize(
    "suffix",
    [
        pytest.param(b"\rX-Injected: 1", id="cr-header"),
        pytest.param(b"\x00X-Injected: 1", id="nul"),
        pytest.param(b"\tX-Injected: 1", id="tab"),
        pytest.param(b"\x1b[0m", id="escape"),
        pytest.param(b"\x7f", id="del"),
    ],
)
def test_a_malformed_key_is_not_sent(tmp_path: Path, guard: Path, key: str, suffix: bytes):
    path = tmp_path / "api-key"
    path.write_bytes(key.encode() + suffix + b"\n")
    server = RecordingServer(key)
    try:
        run = run_guard(guard, tmp_path, key_file=path, url=server.url)
    finally:
        server.stop()
    assert run.rc == 0 and run.out("busy=0")
    injected = any("x-injected" in r["header_names"] for r in server.requests)
    assert not injected
    if suffix != b"\x00X-Injected: 1":  # bash drops NUL bytes when reading: the remaining text has no control
        assert server.requests == [] and run.err("API key file unusable")
    assert leaks(tmp_path, key, run, allow=(path,)) == []


def test_a_rejected_key_is_an_unread_metric(tmp_path: Path, guard: Path, key: str, key_file: Path):
    server = RecordingServer("another-" + key[::-1])  # 401 for our key
    try:
        run = run_guard(guard, tmp_path, key_file=key_file, url=server.url)
    finally:
        server.stop()
    assert run.rc == 0 and len(server.requests) == 1 and run.out("busy=0")
    assert state_of(run.state)["last_sig"] in ("''", "")
    assert leaks(tmp_path, key, run, allow=(key_file,)) == []


def test_an_unreachable_server_is_an_unread_metric(tmp_path: Path, guard: Path, key: str, key_file: Path):
    run = run_guard(guard, tmp_path, key_file=key_file, url=f"http://127.0.0.1:{free_port()}/metrics")
    assert run.rc == 0 and run.out("busy=0")
    assert leaks(tmp_path, key, run, allow=(key_file,)) == []


def test_a_curl_failure_is_an_unread_metric(tmp_path: Path, guard: Path, key: str, key_file: Path):
    fake = tmp_path / "failing-bin"
    fake.mkdir()
    (fake / "curl").write_text("#!/bin/bash\ncat >/dev/null\necho 'curl: (28) Operation timed out' >&2\nexit 28\n")
    (fake / "curl").chmod(0o755)
    run = run_guard(
        guard,
        tmp_path,
        key_file=key_file,
        url="http://127.0.0.1:9/metrics",
        prepend_path=fake,
    )
    assert run.rc == 0 and run.out("busy=0")
    assert leaks(tmp_path, key, run, allow=(key_file,)) == []


def test_a_redirect_is_not_followed_with_the_key(tmp_path: Path, guard: Path, key: str, key_file: Path):
    elsewhere = RecordingServer(key)
    origin = RecordingServer(key, redirect_to=elsewhere.url)
    try:
        run = run_guard(guard, tmp_path, key_file=key_file, url=origin.url)
    finally:
        origin.stop()
        elsewhere.stop()
    assert run.rc == 0 and len(origin.requests) == 1 and elsewhere.requests == []


# --- idle logic: unchanged (activity, busy, missing metrics, reboot, state, limit, dry run) ---------------------------


def bash_quoted(sig: str) -> str:
    return "'" + sig + "'"


def guard_with(
    tmp: Path, guard: Path, key: str, key_file: Path, metrics: str | None, *, sig: str, idle_min: int, **kw: object
) -> tuple[GuardRun, dict[str, str]]:
    state = tmp / "state" / "idle-guard.state"
    state.parent.mkdir(parents=True, exist_ok=True)
    boot = kw.pop("boot", BOOT)
    state.write_text(f"last_sig={bash_quoted(sig)}\nlast_change={NOW - idle_min * 60}\nlast_boot={boot}\n")
    if metrics is None:
        url = f"http://127.0.0.1:{free_port()}/metrics"
        server = None
    else:
        server = RecordingServer(key, metrics=metrics)
        url = server.url
    try:
        run = run_guard(guard, tmp, key_file=key_file, url=url, **kw)  # type: ignore[arg-type]
    finally:
        if server:
            server.stop()
    assert run.rc == 0
    return run, state_of(state)


QUIET = "llamacpp:tokens_predicted_total 42\nllamacpp:requests_processing 0\nllamacpp:requests_deferred 0\n"


def test_unchanged_counters_above_the_limit_power_off(tmp_path: Path, guard: Path, key: str, key_file: Path):
    run, st = guard_with(tmp_path, guard, key, key_file, QUIET, sig=SIG, idle_min=130)
    assert run.out("idle=130min limit=120min busy=0") and run.out("DRY RUN: poweroff")
    assert st["last_change"] == str(NOW - 130 * 60) and st["last_boot"] == str(BOOT)


def test_unchanged_counters_below_the_limit_do_nothing(tmp_path: Path, guard: Path, key: str, key_file: Path):
    run, st = guard_with(tmp_path, guard, key, key_file, QUIET, sig=SIG, idle_min=60)
    assert run.out("idle=60min") and not run.out("DRY RUN")
    assert st["last_change"] == str(NOW - 60 * 60)


def test_changed_counters_are_activity(tmp_path: Path, guard: Path, key: str, key_file: Path):
    metrics = QUIET.replace(" 42", " 43")
    run, st = guard_with(tmp_path, guard, key, key_file, metrics, sig=SIG, idle_min=130)
    assert run.out("idle=0min") and not run.out("DRY RUN")
    assert st["last_change"] == str(NOW) and "43" in st["last_sig"]


@pytest.mark.parametrize("gauge", ["requests_processing", "requests_deferred"])
def test_requests_in_progress_are_activity(tmp_path: Path, guard: Path, key: str, key_file: Path, gauge: str):
    metrics = QUIET.replace(f"{gauge} 0", f"{gauge} 2")
    run, st = guard_with(tmp_path, guard, key, key_file, metrics, sig=SIG, idle_min=130)
    assert run.out("busy=2") and not run.out("DRY RUN") and st["last_change"] == str(NOW)


def test_missing_metrics_are_no_activity(tmp_path: Path, guard: Path, key: str, key_file: Path):
    run, st = guard_with(tmp_path, guard, key, key_file, None, sig=SIG, idle_min=130)
    assert run.out("busy=0") and run.out("DRY RUN: poweroff")
    assert st["last_change"] == str(NOW - 130 * 60)


def test_a_new_boot_resets_the_state(tmp_path: Path, guard: Path, key: str, key_file: Path):
    # metrics readable after the reboot: the reset signature differs, so the first run counts as activity
    run, st = guard_with(tmp_path, guard, key, key_file, QUIET, sig=SIG, idle_min=500, boot=BOOT - 86_400)
    assert st["last_boot"] == str(BOOT) and st["last_change"] == str(NOW) and not run.out("DRY RUN")
    # no metrics after the reboot: idle time counts from the boot (uptime 10000 s = 166 min)
    run, st = guard_with(tmp_path, guard, key, key_file, None, sig=SIG, idle_min=500, boot=BOOT - 86_400)
    assert st["last_change"] == str(BOOT) and run.out("idle=166min") and run.out("DRY RUN: poweroff")


def test_without_dry_run_the_guard_calls_systemctl_poweroff(tmp_path: Path, guard: Path, key: str, key_file: Path):
    run, _ = guard_with(
        tmp_path, guard, key, key_file, QUIET, sig=SIG, idle_min=130, extra_env={"CCE_GUARD_DRY_RUN": None}
    )
    assert (tmp_path / "logs" / "systemctl").read_text() == "poweroff\n"  # the shim: nothing is powered off
    assert run.err("powering off")
