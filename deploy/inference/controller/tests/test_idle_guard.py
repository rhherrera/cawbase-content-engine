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
from dataclasses import dataclass
from pathlib import Path

import pytest

from conftest import DEPLOY, SERVER, free_port
from guard_harness import (
    BOOT_ID,
    GuardRun,
    ProcSampler,
    RecordingServer,
    argv_calls,
    files_under,
    processes,
    run_guard,
    synthetic_key,
)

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


# Variables the environment may already export: bash keeps the export attribute of such a name when the guard assigns
# the key to it, even as a function's local. Placeholders only; the key comes from the key file.
GUARD_TAINTED = {"key": "inherited", "nul": "inherited"}


@pytest.mark.parametrize(
    ("bash_args", "tainted"),
    [
        pytest.param((), True, id="exported-names"),
        pytest.param(("-x",), False, id="xtrace"),
        pytest.param(("-a",), False, id="allexport"),
        pytest.param(("-x", "-a"), True, id="xtrace-allexport-exported-names"),
    ],
)
def test_the_key_stays_private_whatever_the_starting_shell(
    tmp_path: Path, guard: Path, key: str, key_file: Path, bash_args: tuple[str, ...], tainted: bool
):
    server = RecordingServer(key, delay_s=0.2)
    try:
        run = run_guard(
            guard,
            tmp_path,
            key_file=key_file,
            url=server.url,
            bash_args=bash_args,
            extra_env=dict(GUARD_TAINTED) if tainted else None,
            sample=True,
            secret=key,
        )
    finally:
        server.stop()
    assert run.rc == 0 and len(server.requests) == 1 and server.requests[0]["auth_ok"]
    procs = processes(tmp_path / "logs")
    in_argv = any(key in " ".join(argv) for argv, _ in procs)
    in_env = [argv[0] for argv, env in procs if key.encode() in env]
    assert not in_argv, "key in a process argument"
    assert in_env == [], f"key in the environment of {in_env}"
    assert not run.proc_hits, f"key seen in /proc: {sorted(run.proc_hits)}"
    assert leaks(tmp_path, key, run, allow=(key_file,)) == []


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
    "content",
    [
        pytest.param(b"{key}\rX-Injected: 1\n", id="cr-header"),
        pytest.param(b"{key}\tX-Injected: 1\n", id="tab"),
        pytest.param(b"{key}\x1b[0m\n", id="escape"),
        pytest.param(b"{key}\x7f\n", id="del"),
        # bash's read drops NUL bytes: without a check these would reach the server as another, valid-looking key
        pytest.param(b"{key}\x00X-Injected: 1\n", id="nul-header"),
        pytest.param(b"{key}\x00\n", id="nul-end"),
        pytest.param(b"\x00{key}\n", id="nul-start"),
        pytest.param(b"cce-\x00{key}\n", id="nul-inside"),
        pytest.param(b"{key}\x00", id="nul-no-newline"),
        pytest.param(b"{key}\n\x00\n", id="nul-later-line"),
    ],
)
def test_a_malformed_key_is_not_sent(tmp_path: Path, guard: Path, key: str, content: bytes):
    path = tmp_path / "api-key"
    path.write_bytes(content.replace(b"{key}", key.encode()))
    server = RecordingServer(key)
    try:
        run = run_guard(guard, tmp_path, key_file=path, url=server.url)
    finally:
        server.stop()
    assert run.rc == 0 and run.out("busy=0")
    assert server.requests == [], "no HTTP request with a malformed key"
    no_curl = run.curl_argv() == []  # a boolean: a failure must not print an argv holding the key
    assert no_curl and run.err("API key file unusable")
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
    boot_id = kw.pop("state_boot_id", BOOT_ID)
    state.write_text(
        f"last_sig={bash_quoted(sig)}\nlast_change={NOW - idle_min * 60}\nlast_boot={boot}\n"
        + ("" if boot_id is None else f"last_boot_id={boot_id}\n")
    )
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
    assert st["last_change"] == str(NOW - 130 * 60) and st["last_boot"] == str(BOOT) and st["last_boot_id"] == BOOT_ID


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


OTHER_BOOT_ID = "0e9d8c7b-6a59-4483-9271-605f4e3d2c1b"


def test_a_new_boot_resets_the_state(tmp_path: Path, guard: Path, key: str, key_file: Path):
    old = {"boot": BOOT - 86_400, "state_boot_id": OTHER_BOOT_ID}
    # metrics readable after the reboot: the reset signature differs, so the first run counts as activity
    run, st = guard_with(tmp_path, guard, key, key_file, QUIET, sig=SIG, idle_min=500, **old)
    assert st["last_boot"] == str(BOOT) and st["last_boot_id"] == BOOT_ID
    assert st["last_change"] == str(NOW) and not run.out("DRY RUN")
    # no metrics after the reboot: idle time counts from the boot (btime; uptime 10000 s = 166 min)
    run, st = guard_with(tmp_path, guard, key, key_file, None, sig=SIG, idle_min=500, **old)
    assert st["last_change"] == str(BOOT) and run.out("idle=166min") and run.out("DRY RUN: poweroff")


def test_without_dry_run_the_guard_calls_systemctl_poweroff(tmp_path: Path, guard: Path, key: str, key_file: Path):
    run, _ = guard_with(
        tmp_path, guard, key, key_file, QUIET, sig=SIG, idle_min=130, extra_env={"CCE_GUARD_DRY_RUN": None}
    )
    assert (tmp_path / "logs" / "systemctl").read_text() == "poweroff\n"  # the shim: nothing is powered off
    assert run.err("powering off")


# --- Q-A09-12: a stable boot identity (btime + boot_id) --------------------------------------------------------------
#
# The guard runs every 5 minutes; time is controlled (CCE_TEST_NOW), never waited for. The real boot instant is not a
# whole second: `date +%s` truncates now and `cut -d. -f1 /proc/uptime` truncates the uptime, so the former
# BOOT = NOW - uptime alternated between two values within one boot (measured in Ubuntu: 604 of 2000 samples).
# UPTIMES reproduces that alternation exactly; the guard of this change does not read /proc/uptime at all.

# The guard before Q-A09-12 (deploy/inference/server/idle-guard.sh at d386010, with its former key handling, run here
# only with a synthetic key): kept to reproduce the defect.
LEGACY_GUARD = """#!/usr/bin/env bash
set -euo pipefail
IDLE_MIN=${CCE_GUARD_IDLE_MIN:-120}
URL=${CCE_GUARD_METRICS_URL:-http://127.0.0.1:8080/metrics}
STATE=${CCE_GUARD_STATE:-/var/lib/cce-inference/idle-guard.state}
KEY_FILE=${CCE_API_KEY_FILE:-/etc/cce-inference/api-key}
NOW=$(date +%s)
BOOT=$(( NOW - $(cut -d. -f1 /proc/uptime) ))
metrics=""
if [ -s "$KEY_FILE" ]; then
  metrics=$(curl -fsS -m 5 -H "Authorization: Bearer $(head -n1 "$KEY_FILE")" "$URL" 2>/dev/null || true)
fi
sig=$(printf '%s\\n' "$metrics" | grep -E '^llamacpp:(tokens_predicted_total|prompt_tokens_total) ' | sort | tr '\\n' ' ' || true)
busy=$(printf '%s\\n' "$metrics" | awk '/^llamacpp:requests_(processing|deferred) /{s+=$2} END{print s+0}')
last_sig=""; last_change=$BOOT; last_boot=$BOOT
if [ -f "$STATE" ]; then
  . "$STATE"
fi
if [ "$last_boot" != "$BOOT" ]; then last_sig=""; last_change=$BOOT; fi  # new boot: reset
if [ "$busy" != "0" ] || { [ -n "$sig" ] && [ "$sig" != "$last_sig" ]; }; then
  last_change=$NOW
fi
mkdir -p "$(dirname "$STATE")"
printf 'last_sig=%q\\nlast_change=%q\\nlast_boot=%q\\n' "$sig" "$last_change" "$BOOT" > "$STATE"
idle=$(( (NOW - last_change) / 60 ))
echo "idle-guard: idle=${idle}min limit=${IDLE_MIN}min busy=$busy"
if [ "$idle" -ge "$IDLE_MIN" ]; then
  echo "idle-guard: no inference activity for ${idle} min; powering off" >&2
  if [ "${CCE_GUARD_DRY_RUN:-0}" = 1 ]; then echo "DRY RUN: poweroff"; exit 0; fi
  systemctl poweroff
fi
"""

T0 = 2_000_000  # first guard run of the observation (wall clock, s)
REAL_BOOT = T0 - 3_600  # the boot instant lies between REAL_BOOT and REAL_BOOT + 1: btime = REAL_BOOT


def truncated_uptime(now: int, step: int) -> int:
    """What `cut -d. -f1 /proc/uptime` printed at `now` (also truncated) for a boot at REAL_BOOT + 0.4 s: the second
    depends on the fraction of `now`, which the steps alternate (0.2 s and 0.7 s past the whole second)."""
    return now - REAL_BOOT - (1 if step % 2 == 0 else 0)


@dataclass
class Step:
    minute: float  # since T0
    metrics: str | None = QUIET  # None: the server cannot be read
    boot_id: str = BOOT_ID
    btime: int = REAL_BOOT


@dataclass
class Observed:
    idle: int
    poweroff: bool
    state: dict[str, str]
    curl_calls: int


def observe(tmp: Path, script: Path, key: str, key_file: Path, steps: list[Step], **env: str | None) -> list[Observed]:
    """Run the guard once per step, against one metrics server whose answer the step sets."""
    server = RecordingServer(key)
    unreachable = f"http://127.0.0.1:{free_port()}/metrics"
    out = []
    try:
        for i, step in enumerate(steps):
            now = T0 + round(step.minute * 60)
            server.metrics = step.metrics or ""
            before = len([c for c in argv_calls(tmp / "logs") if c and c[0] == "curl"])
            run = run_guard(
                script,
                tmp,
                key_file=key_file,
                url=server.url if step.metrics is not None else unreachable,
                extra_env={"CCE_TEST_NOW": str(now), "CCE_TEST_UPTIME": str(truncated_uptime(now, i)), **env},
                btime=step.btime,
                boot_id=step.boot_id,
            )
            assert run.rc == 0
            m = re.search(r"idle=(\d+)min", run.proc.stdout)
            assert m
            out.append(
                Observed(
                    int(m.group(1)), run.out("DRY RUN: poweroff"), state_of(run.state), len(run.curl_argv()) - before
                )
            )
    finally:
        server.stop()
    return out


def every_five_minutes(until: float, **kw: object) -> list[Step]:
    return [Step(minute=m, **kw) for m in range(0, int(until) + 1, 5)]  # type: ignore[arg-type]


def test_the_former_boot_computation_reset_the_idle_time_within_one_boot(tmp_path: Path, key: str, key_file: Path):
    """The defect, reproduced: with quiet counters for 150 minutes the former guard never reaches its limit, because
    every one-second change of its computed boot instant is taken for a reboot, and the reset counts as activity."""
    legacy = tmp_path / "legacy-guard.sh"
    legacy.write_text(LEGACY_GUARD)
    seen = observe(tmp_path, legacy, key, key_file, every_five_minutes(150))
    boots = {o.state["last_boot"] for o in seen}
    assert boots == {str(REAL_BOOT), str(REAL_BOOT + 1)}, "the computed boot instant alternates"
    assert max(o.idle for o in seen) == 0 and not any(o.poweroff for o in seen), "idle time never accumulates"


def test_the_same_boot_keeps_one_identity_and_idle_time_accumulates(
    tmp_path: Path, guard: Path, key: str, key_file: Path
):
    """The same timeline (same alternating uptime) with this guard: one identity, idle 0, 5, 10, ... minutes."""
    seen = observe(tmp_path, guard, key, key_file, every_five_minutes(150))
    assert {(o.state["last_boot"], o.state["last_boot_id"]) for o in seen} == {(str(REAL_BOOT), BOOT_ID)}
    assert [o.idle for o in seen] == list(range(0, 151, 5))  # the first run sees the counters: activity at T0
    assert {o.state["last_change"] for o in seen} == {str(T0)}
    assert [o.poweroff for o in seen] == [m >= 120 for m in range(0, 151, 5)]
    assert not any(c and c[0] == "cut" for c in argv_calls(tmp_path / "logs")), "/proc/uptime is no longer read"


def test_the_limit_is_reached_exactly_after_120_quiet_minutes(tmp_path: Path, guard: Path, key: str, key_file: Path):
    steps = [Step(0), Step(60), Step(115), Step(119 + 59 / 60), Step(120), Step(125)]
    seen = observe(tmp_path, guard, key, key_file, steps)
    assert [o.idle for o in seen] == [0, 60, 115, 119, 120, 125]
    assert [o.poweroff for o in seen] == [False, False, False, False, True, True]


def test_without_metrics_idle_time_counts_from_the_boot(tmp_path: Path, guard: Path, key: str, key_file: Path):
    """No readable metrics (server down, key unusable): no activity; the first run, 5 minutes after a boot at
    T0 - 5 min, starts from btime, and the limit falls 120 minutes after the boot."""
    boot = T0 - 5 * 60
    steps = [Step(m, metrics=None, btime=boot) for m in (0, 60, 114, 114 + 59 / 60, 115, 130)]
    seen = observe(tmp_path, guard, key, key_file, steps)
    assert [o.idle for o in seen] == [5, 65, 119, 119, 120, 135]
    assert [o.poweroff for o in seen] == [False, False, False, False, True, True]
    assert {o.state["last_change"] for o in seen} == {str(boot)} and all(o.curl_calls == 1 for o in seen)


def test_activity_during_the_observation_restarts_the_count(tmp_path: Path, guard: Path, key: str, key_file: Path):
    later = QUIET.replace(" 42", " 57")  # tokens generated between minute 55 and 60
    busy = later.replace("requests_processing 0", "requests_processing 1")  # a request in progress, no new tokens yet
    steps = [Step(0), Step(55), Step(60, later), Step(100, busy), Step(219, later), Step(220, later)]
    seen = observe(tmp_path, guard, key, key_file, steps)
    assert [o.state["last_change"] for o in seen] == [str(T0 + m * 60) for m in (0, 0, 60, 100, 100, 100)]
    assert [o.idle for o in seen] == [0, 55, 0, 0, 119, 120]
    assert [o.poweroff for o in seen] == [False] * 5 + [True]


def test_health_probes_are_not_activity(tmp_path: Path, guard: Path, key: str, key_file: Path):
    """Probes of /health never decode: the token counters stay put while other lines may move; idle time accumulates."""
    steps = [
        Step(m, QUIET + f"llamacpp:n_busy_slots_per_decode {m % 2}\nprocess_uptime_seconds {m * 60}\n")
        for m in range(0, 125, 5)
    ]
    seen = observe(tmp_path, guard, key, key_file, steps)
    assert seen[-1].idle == 120 and seen[-1].poweroff and {o.state["last_change"] for o in seen} == {str(T0)}


def test_a_real_reboot_resets_the_state(tmp_path: Path, guard: Path, key: str, key_file: Path):
    """A reboot draws a new boot_id: the state is reset as the contract says. With metrics, the counters start again
    (a new signature: activity); without them, idle time counts from the new btime."""
    new_id, new_boot = OTHER_BOOT_ID, T0 + 100 * 60
    restarted = QUIET.replace(" 42", " 0")  # the counters of the new server process
    steps = [Step(0), Step(90), Step(105, restarted, new_id, new_boot), Step(110, restarted, new_id, new_boot)]
    seen = observe(tmp_path, guard, key, key_file, steps)
    assert seen[2].state["last_boot_id"] == new_id and seen[2].state["last_boot"] == str(new_boot)
    assert seen[2].state["last_change"] == str(T0 + 105 * 60) and seen[2].idle == 0
    assert seen[3].idle == 5  # signature unchanged since the reboot run

    quiet_boot = tmp_path / "no-metrics"
    quiet_boot.mkdir()
    steps = [Step(0), Step(90), Step(105, None, new_id, new_boot), Step(130, None, new_id, new_boot)]
    seen = observe(quiet_boot, guard, key, key_file, steps)
    assert seen[2].state["last_change"] == str(new_boot) and seen[2].idle == 5
    assert seen[3].idle == 30 and not any(o.poweroff for o in seen)


def test_a_step_of_the_wall_clock_is_not_a_reboot(tmp_path: Path, guard: Path, key: str, key_file: Path):
    """btime moves when the wall clock is stepped (NTP); the boot_id does not: same boot, idle time kept."""
    steps = [Step(0), Step(60, btime=REAL_BOOT + 3), Step(120, btime=REAL_BOOT - 2)]
    seen = observe(tmp_path, guard, key, key_file, steps)
    assert {o.state["last_change"] for o in seen} == {str(T0)} and seen[-1].idle == 120 and seen[-1].poweroff


@pytest.mark.parametrize("metrics", [QUIET, None], ids=["metrics", "no-metrics"])
def test_a_state_of_the_former_guard_never_brings_a_poweroff_forward(
    tmp_path: Path, guard: Path, key: str, key_file: Path, metrics: str | None
):
    """A state written by the former guard (no last_boot_id) belongs to an unknown boot: it is reset and idle time
    counts from now, even without metrics on a host up for longer than the limit."""
    run, st = guard_with(tmp_path, guard, key, key_file, metrics, sig=SIG, idle_min=10, state_boot_id=None)
    assert st["last_change"] == str(NOW) and st["last_boot_id"] == BOOT_ID
    assert run.out("idle=0min") and not run.out("DRY RUN")


BAD_SOURCES = [
    pytest.param("stat", None, id="stat-missing"),
    pytest.param("stat", "cpu  1 2 3\nctxt 9\n", id="no-btime"),
    pytest.param("stat", "btime \n", id="btime-empty"),
    pytest.param("stat", "btime abc\n", id="btime-text"),
    pytest.param("stat", "btime -5\n", id="btime-negative"),
    pytest.param("stat", "btime 990000\nbtime 990001\n", id="btime-twice"),
    pytest.param("stat", "btime 9$(touch pwned)\n", id="btime-injection"),
    pytest.param("boot_id", None, id="boot-id-missing"),
    pytest.param("boot_id", "", id="boot-id-empty"),
    pytest.param("boot_id", "not-a-boot-id\n", id="boot-id-malformed"),
    pytest.param("boot_id", "6F1C2D3E-4A5B-4C6D-8E7F-0A1B2C3D4E5F\n", id="boot-id-uppercase"),
    pytest.param("boot_id", BOOT_ID + "0\n", id="boot-id-long"),
]


@pytest.mark.parametrize(("source", "content"), BAD_SOURCES)
def test_an_unreadable_boot_source_does_nothing(
    tmp_path: Path, guard: Path, key: str, key_file: Path, source: str, content: str | None
):
    """Exit 1 before reading metrics: the state is not touched and nothing powers off, even far past the limit and
    without a dry run (the systemctl shim would record a poweroff)."""
    bad = tmp_path / "bad" / source
    bad.parent.mkdir()
    if content is not None:
        bad.write_text(content)
    state = tmp_path / "state" / "idle-guard.state"
    state.parent.mkdir()
    before = f"last_sig={bash_quoted(SIG)}\nlast_change={NOW - 999 * 60}\nlast_boot={BOOT}\nlast_boot_id={BOOT_ID}\n"
    state.write_text(before)
    variable = "CCE_GUARD_PROC_STAT" if source == "stat" else "CCE_GUARD_BOOT_ID"
    server = RecordingServer(key, metrics=QUIET)
    try:
        run = run_guard(
            guard,
            tmp_path,
            key_file=key_file,
            url=server.url,
            extra_env={variable: str(bad), "CCE_GUARD_DRY_RUN": None},
        )
    finally:
        server.stop()
    assert run.rc == 1 and run.err("boot time or boot id unreadable; nothing done")
    no_curl = run.curl_argv() == []
    assert state.read_text() == before and server.requests == [] and no_curl
    assert not (tmp_path / "logs" / "systemctl").exists() and not (tmp_path / "pwned").exists()


@pytest.mark.skipif(not Path("/proc/sys/kernel/random/boot_id").exists(), reason="needs Linux /proc (boot_id, btime)")
def test_real_proc_gives_one_identity_over_many_runs(tmp_path: Path, guard: Path, key: str, key_file: Path):
    """The check that found Q-A09-12, now on the guard of this change: real /proc, real clock, quiet counters, 300 runs.
    The former guard changed last_boot in 92 of 300 such runs (Ubuntu 24.04, Docker)."""
    server = RecordingServer(key, metrics=QUIET)
    env: dict[str, str | None] = {
        "CCE_TEST_NOW": None,
        "CCE_GUARD_PROC_STAT": "/proc/stat",
        "CCE_GUARD_BOOT_ID": "/proc/sys/kernel/random/boot_id",
    }
    states = []
    try:
        for _ in range(300):
            run = run_guard(guard, tmp_path, key_file=key_file, url=server.url, extra_env=env)
            assert run.rc == 0
            states.append(state_of(run.state))
    finally:
        server.stop()
    assert len({(s["last_boot"], s["last_boot_id"]) for s in states}) == 1
    assert len({s["last_change"] for s in states}) == 1  # no run after the first counted as activity
