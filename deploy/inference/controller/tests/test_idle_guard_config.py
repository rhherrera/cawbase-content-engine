"""EnableIdleGuard: server/configure-idle-guard.sh, its call from aws/bootstrap.sh and the template parameter.

The configuration script runs for real against a simulated systemctl (fake_systemctl.sh) in a temporary directory:
nothing is installed on the host, no unit is started, nothing powers off. Where a real systemctl exists (Linux), one
test also checks the [Install] symlinks with `systemctl --root=<tmp>` (offline: it touches only that directory).
The bootstrap is never run past its argument checks: every call here stops at the profile check, before any change.
"""

from __future__ import annotations

import base64
import io
import os
import re
import shutil
import subprocess
import sys
import tarfile
from dataclasses import dataclass
from pathlib import Path

import pytest

from conftest import DEPLOY, HERE, SERVER

TIMER = "cce-inference-idle-guard.timer"
GUARD_SERVICE = "cce-inference-idle-guard.service"
MAIN = "cce-inference.service"
TEMPLATE_SRC = (DEPLOY / "aws" / "cloudformation.template.yaml").read_text()
TEMPLATE = (DEPLOY / "aws" / "cloudformation.yaml").read_text()
BOOTSTRAP = DEPLOY / "aws" / "bootstrap.sh"


def bundle_files() -> dict[str, bytes]:
    b64 = re.search(r"- Bundle: (\S+)", TEMPLATE)
    assert b64
    with tarfile.open(fileobj=io.BytesIO(base64.b64decode(b64.group(1))), mode="r:gz") as tar:
        return {m.name: tar.extractfile(m).read() for m in tar.getmembers() if m.isfile()}  # type: ignore[union-attr]


@dataclass
class Host:
    root: Path
    conf: Path
    units: Path
    state: Path
    bindir: Path
    script: Path

    def env(self, **extra: str) -> dict[str, str]:
        return {
            "PATH": f"{self.bindir}:{os.environ['PATH']}",
            "HOME": str(self.root),
            "CCE_CONFIG_DIR": str(self.conf),
            "CCE_SYSTEMD_DIR": str(self.units),
            "FAKE_SYSTEMD_STATE": str(self.state),
            **extra,
        }

    def configure(self, *args: str, **extra: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", str(self.script), *args],
            capture_output=True,
            text=True,
            env=self.env(**extra),
            timeout=60,
            check=False,
        )

    def enabled(self, unit: str) -> bool:
        return (self.state / "enabled" / unit).exists()

    def active(self, unit: str) -> bool:
        return (self.state / "active" / unit).exists()

    def calls(self) -> list[str]:
        path = self.state / "calls"
        return path.read_text().splitlines() if path.exists() else []

    def reboot(self) -> None:
        """What a boot does: nothing is active, then every enabled unit is started (timers.target, multi-user)."""
        for f in (self.state / "active").glob("*"):
            f.unlink()
        for f in (self.state / "enabled").glob("*"):
            (self.state / "active" / f.name).touch()

    def previous_bootstrap(self) -> None:
        """A host provisioned before EnableIdleGuard: server and guard units installed, enabled and active."""
        for unit in (MAIN, GUARD_SERVICE, TIMER):
            shutil.copy(SERVER / unit, self.units / unit)
        (self.conf / "idle-guard.env").write_text("CCE_GUARD_IDLE_MIN=120\n")
        for unit in (MAIN, TIMER):
            (self.state / "enabled" / unit).touch()
            (self.state / "active" / unit).touch()
        (self.state / "loaded").mkdir(exist_ok=True)
        for unit in (MAIN, GUARD_SERVICE, TIMER):
            (self.state / "loaded" / unit).touch()


@pytest.fixture(params=["repository", "bundled"])
def host(request: pytest.FixtureRequest, tmp_path: Path) -> Host:
    if request.param == "repository":
        script = SERVER / "configure-idle-guard.sh"
    else:  # the copy an AWS host runs, with the units bundled beside it
        src = tmp_path / "bundle"
        for name, data in bundle_files().items():
            dest = src / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data)
        script = src / "server" / "configure-idle-guard.sh"
    root = tmp_path / "host"
    h = Host(
        root, root / "etc/cce-inference", root / "etc/systemd/system", root / "systemd-state", root / "bin", script
    )
    for d in (h.conf, h.units, h.bindir, h.state / "enabled", h.state / "active", h.state / "loaded"):
        d.mkdir(parents=True, exist_ok=True)
    fake = h.bindir / "systemctl"
    shutil.copy(HERE / "fake_systemctl.sh", fake)
    fake.chmod(0o755)
    assert shutil.which("systemctl", path=h.env()["PATH"]) == str(fake)  # never the real one
    return h


# --- true: the behaviour of every earlier host --------------------------------------------------------------------


def test_true_installs_enables_and_starts_the_timer(host: Host):
    r = host.configure("--enable", "true", "--idle-min", "120")
    assert r.returncode == 0 and r.stdout.strip() == "idle guard enabled (120 min)"
    assert (host.conf / "idle-guard.env").read_text() == "CCE_GUARD_IDLE_MIN=120\n"
    for unit in (GUARD_SERVICE, TIMER):
        assert (host.units / unit).read_bytes() == (SERVER / unit).read_bytes()
        assert (host.units / unit).stat().st_mode & 0o777 == 0o644
    assert host.enabled(TIMER) and host.active(TIMER) and not host.active(GUARD_SERVICE)
    calls = host.calls()
    assert calls.index("daemon-reload") < calls.index(f"enable --now {TIMER}")


def test_true_survives_a_reboot(host: Host):
    assert host.configure("--enable", "true", "--idle-min", "120").returncode == 0
    host.reboot()
    assert host.active(TIMER)


def test_the_timer_runs_the_guard_every_five_minutes_with_the_written_limit():
    timer = (SERVER / TIMER).read_text()
    service = (SERVER / GUARD_SERVICE).read_text()
    assert "OnBootSec=5min" in timer and "OnUnitActiveSec=5min" in timer and "WantedBy=timers.target" in timer
    assert "EnvironmentFile=-/etc/cce-inference/idle-guard.env" in service
    assert "ExecStart=/opt/cce-inference/src/server/idle-guard.sh" in service


# --- false: disabled for real ---------------------------------------------------------------------------------------


def test_false_installs_the_units_but_leaves_the_timer_disabled_and_stopped(host: Host):
    r = host.configure("--enable", "false", "--idle-min", "1440")
    assert r.returncode == 0 and r.stdout.strip() == "idle guard disabled"
    assert (host.conf / "idle-guard.env").read_text() == "CCE_GUARD_IDLE_MIN=1440\n"  # still valid, no effect
    assert (host.units / TIMER).exists() and (host.units / GUARD_SERVICE).exists()
    assert not host.enabled(TIMER) and not host.active(TIMER) and not host.active(GUARD_SERVICE)
    host.reboot()
    assert not host.active(TIMER) and not host.active(GUARD_SERVICE)


def test_false_on_a_host_whose_timer_was_enabled_and_running(host: Host):
    host.previous_bootstrap()
    (host.state / "active" / GUARD_SERVICE).touch()  # a guard run in progress during the reconfiguration
    r = host.configure("--enable", "false", "--idle-min", "120")
    assert r.returncode == 0
    assert not host.enabled(TIMER) and not host.active(TIMER) and not host.active(GUARD_SERVICE)
    calls = host.calls()
    assert calls.index(f"disable --now {TIMER}") < calls.index(f"stop {GUARD_SERVICE}")  # no new run in between
    host.reboot()
    assert not host.active(TIMER)


# --- idempotence and transitions -------------------------------------------------------------------------------------


@pytest.mark.parametrize("value", ["true", "false"])
def test_repeated_runs_are_idempotent(host: Host, value: str):
    first = host.configure("--enable", value, "--idle-min", "120")
    snapshot = sorted(p.relative_to(host.root).as_posix() for p in host.root.rglob("*") if "calls" not in p.name)
    second = host.configure("--enable", value, "--idle-min", "120")
    assert first.returncode == second.returncode == 0 and first.stdout == second.stdout
    again = sorted(p.relative_to(host.root).as_posix() for p in host.root.rglob("*") if "calls" not in p.name)
    assert snapshot == again
    assert host.enabled(TIMER) is host.active(TIMER) is (value == "true")


def test_true_then_false_then_true(host: Host):
    assert host.configure("--enable", "true", "--idle-min", "120").returncode == 0
    assert host.enabled(TIMER) and host.active(TIMER)
    assert host.configure("--enable", "false", "--idle-min", "120").returncode == 0
    assert not host.enabled(TIMER) and not host.active(TIMER)
    host.reboot()
    assert not host.active(TIMER)
    assert host.configure("--enable", "true", "--idle-min", "300").returncode == 0
    assert host.enabled(TIMER) and host.active(TIMER)
    assert (host.conf / "idle-guard.env").read_text() == "CCE_GUARD_IDLE_MIN=300\n"
    host.reboot()
    assert host.active(TIMER)


def test_the_inference_server_is_not_touched(host: Host):
    host.previous_bootstrap()
    before = (host.units / MAIN).read_bytes()
    for value in ("false", "true", "false"):
        assert host.configure("--enable", value, "--idle-min", "120").returncode == 0
        assert host.enabled(MAIN) and host.active(MAIN)
    assert (host.units / MAIN).read_bytes() == before
    assert not any(MAIN in c for c in host.calls())


# --- invalid input: rejected before any change --------------------------------------------------------------------


@pytest.mark.parametrize(
    "args",
    [
        ["--enable", "", "--idle-min", "120"],
        ["--enable", "TRUE", "--idle-min", "120"],
        ["--enable", "False", "--idle-min", "120"],
        ["--enable", "yes", "--idle-min", "120"],
        ["--enable", "no", "--idle-min", "120"],
        ["--enable", "0", "--idle-min", "120"],
        ["--enable", "1", "--idle-min", "120"],
        ["--enable", "false ", "--idle-min", "120"],
        ["--enable", "disabled", "--idle-min", "120"],
        ["--idle-min", "120"],
        ["--idle-min", "120", "--enable"],
        ["--enable", "false"],
        ["--enable", "false", "--idle-min", ""],
        ["--enable", "false", "--idle-min", "abc"],
        ["--enable", "false", "--idle-min", "-5"],
        ["--enable", "true", "--idle-min", "1e3"],
        ["--enable", "true", "--idle-min", "120", "--other"],
    ],
)
def test_invalid_arguments_change_nothing(host: Host, args: list[str]):
    r = host.configure(*args)
    assert r.returncode == 2
    assert list(host.conf.iterdir()) == [] and list(host.units.iterdir()) == [] and host.calls() == []


def test_invalid_value_on_an_enabled_host_keeps_the_guard(host: Host):
    host.previous_bootstrap()
    assert host.configure("--enable", "off", "--idle-min", "120").returncode == 2
    assert host.enabled(TIMER) and host.active(TIMER) and host.calls() == []


# --- systemctl failures are failures ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "verb"),
    [
        ("true", "daemon-reload"),
        ("true", "enable"),
        ("true", "is-enabled"),
        ("false", "daemon-reload"),
        ("false", "disable"),
        ("false", "stop"),
    ],
)
def test_a_systemctl_failure_fails_the_configuration(host: Host, value: str, verb: str):
    if value == "false":
        host.previous_bootstrap()
    r = host.configure("--enable", value, "--idle-min", "120", FAKE_SYSTEMCTL_FAIL=verb)
    assert r.returncode != 0 and "idle guard enabled" not in r.stdout and "idle guard disabled" not in r.stdout


@pytest.mark.parametrize(
    ("value", "verb", "message"), [("true", "enable", "not enabled"), ("false", "disable", "not disabled")]
)
def test_a_systemctl_that_does_nothing_is_caught(host: Host, value: str, verb: str, message: str):
    if value == "false":
        host.previous_bootstrap()
    r = host.configure("--enable", value, "--idle-min", "120", FAKE_SYSTEMCTL_NOOP=verb)
    assert r.returncode == 1 and f"idle guard {message}" in r.stderr


# A query whose answer is not the required state fails the configuration, whatever its exit status: is-enabled and
# is-active exit non-zero both for "disabled"/"inactive" and for an error, so the status alone proves nothing.
QUERY_FAILURES = [
    pytest.param("1", "", id="no-bus"),  # error on stderr, nothing on stdout
    pytest.param("4", "", id="query-error"),
    pytest.param("1", "unknown", id="unknown"),
    pytest.param("0", "masked", id="unexpected-0"),
    pytest.param("1", "masked", id="unexpected-1"),
]


@pytest.mark.parametrize(("rc", "answer"), QUERY_FAILURES)
@pytest.mark.parametrize(
    ("verb", "unit"),
    [("is-enabled", TIMER), ("is-active", TIMER), ("is-active", GUARD_SERVICE)],
    ids=["timer-enabled", "timer-active", "service-active"],
)
def test_false_fails_when_a_state_query_does_not_confirm_it(host: Host, verb: str, unit: str, rc: str, answer: str):
    host.previous_bootstrap()
    r = host.configure("--enable", "false", "--idle-min", "120", FAKE_SYSTEMCTL_ANSWER=f"{verb} {unit} {rc} {answer}")
    assert r.returncode == 1 and "idle guard disabled" not in r.stdout
    assert "idle guard not disabled" in r.stderr and f"{unit}" in r.stderr


@pytest.mark.parametrize(
    ("verb", "unit", "answer"),
    [
        ("is-enabled", TIMER, "0 enabled"),
        ("is-active", TIMER, "0 active"),
        ("is-active", TIMER, "3 activating"),
        ("is-active", GUARD_SERVICE, "0 active"),
        ("is-active", GUARD_SERVICE, "3 deactivating"),
    ],
)
def test_false_fails_when_systemd_reports_the_guard_still_on(host: Host, verb: str, unit: str, answer: str):
    host.previous_bootstrap()
    r = host.configure("--enable", "false", "--idle-min", "120", FAKE_SYSTEMCTL_ANSWER=f"{verb} {unit} {answer}")
    assert r.returncode == 1 and "idle guard not disabled" in r.stderr


@pytest.mark.parametrize("unit", [TIMER, GUARD_SERVICE])
def test_false_accepts_a_failed_unit_as_not_running(host: Host, unit: str):
    """A guard run that failed leaves the unit "failed" after stop: it is not running, so the guard is off."""
    host.previous_bootstrap()
    r = host.configure("--enable", "false", "--idle-min", "120", FAKE_SYSTEMCTL_ANSWER=f"is-active {unit} 3 failed")
    assert r.returncode == 0 and r.stdout.strip() == "idle guard disabled"


@pytest.mark.parametrize(("rc", "answer"), QUERY_FAILURES)
@pytest.mark.parametrize("verb", ["is-enabled", "is-active"])
def test_true_fails_when_a_state_query_does_not_confirm_it(host: Host, verb: str, rc: str, answer: str):
    r = host.configure("--enable", "true", "--idle-min", "120", FAKE_SYSTEMCTL_ANSWER=f"{verb} {TIMER} {rc} {answer}")
    assert r.returncode == 1 and "idle guard not enabled" in r.stderr and "idle guard enabled" not in r.stdout


def test_the_script_ignores_no_systemctl_error():
    code = (SERVER / "configure-idle-guard.sh").read_text()
    assert "|| true" not in code and "2>/dev/null" not in code


# --- real [Install] semantics, offline (Linux with systemctl) ------------------------------------------------------


REAL_SYSTEMCTL = shutil.which("systemctl")


@pytest.mark.skipif(
    REAL_SYSTEMCTL is None or sys.platform != "linux", reason="needs a real systemctl (Linux); --root, offline"
)
def test_real_systemctl_writes_and_removes_the_boot_symlink(host: Host):
    assert REAL_SYSTEMCTL is not None
    root = host.root
    extra = {"FAKE_SYSTEMCTL_ROOT": str(root), "FAKE_SYSTEMCTL_REAL": REAL_SYSTEMCTL}
    link = host.units / "timers.target.wants" / TIMER

    def real_enabled() -> bool:
        r = subprocess.run([REAL_SYSTEMCTL, f"--root={root}", "is-enabled", TIMER], capture_output=True, text=True)
        return r.stdout.strip() == "enabled"

    for value, expect in (("true", True), ("true", True), ("false", False), ("false", False), ("true", True)):
        r = host.configure("--enable", value, "--idle-min", "120", **extra)
        assert r.returncode == 0, r.stderr
        assert link.is_symlink() is expect and real_enabled() is expect


# --- bootstrap: the argument, validated before any change ---------------------------------------------------------


def bootstrap(*extra: str) -> subprocess.CompletedProcess[str]:
    # a profile that cannot exist: even with valid arguments the bootstrap stops at its profile check, before writing
    args = ["--volume-id", "vol-1", "--region", "r", "--api-key-param", "/p", "--model", "m", "--profile", "no-such-x"]
    return subprocess.run(["bash", str(BOOTSTRAP), *args, *extra], capture_output=True, text=True, timeout=30)


@pytest.fixture
def safe_bootstrap() -> None:
    if Path("/opt/cce-inference/src").exists():
        pytest.skip("an installed host: the bootstrap is not run here")


@pytest.mark.parametrize(
    "extra",
    [[], ["--enable-idle-guard", "true"], ["--enable-idle-guard", "false"], ["--guard-idle-min", "1440"]],
    ids=["omitted", "true", "false", "minutes-only"],
)
def test_bootstrap_accepts_the_guard_values(safe_bootstrap: None, extra: list[str]):
    r = bootstrap(*extra)
    assert r.returncode == 2 and r.stderr.strip() == "unknown profile no-such-x"  # past the guard checks


@pytest.mark.parametrize("value", ["", "TRUE", "yes", "0", "off", "false "])
def test_bootstrap_rejects_other_values_first(safe_bootstrap: None, value: str):
    r = bootstrap("--enable-idle-guard", value)
    assert r.returncode == 2 and r.stderr.strip() == "bad --enable-idle-guard"


@pytest.mark.parametrize("value", ["", "abc", "-1"])
def test_bootstrap_rejects_a_non_numeric_limit(safe_bootstrap: None, value: str):
    r = bootstrap("--guard-idle-min", value)
    assert r.returncode == 2 and r.stderr.strip() == "bad --guard-idle-min"


def test_bootstrap_configures_the_guard_after_the_server_and_stops_on_failure():
    boot = (BOOTSTRAP).read_text()
    code = "\n".join(line for line in boot.splitlines() if not line.lstrip().startswith("#"))
    assert "GUARD=true" in code and "--enable-idle-guard) GUARD=$2" in code
    # the server unit alone; the guard units only through the configuration script
    assert "systemctl enable cce-inference.service\n" in code and "idle-guard.timer" not in code
    assert "idle-guard.env" not in code and "idle-guard.service" not in code
    restart = code.index("systemctl restart cce-inference.service")
    configure = code.index('guard=$("$SRC/server/configure-idle-guard.sh" --enable "$GUARD" --idle-min "$GUARD_MIN")')
    assert restart < configure < code.index('mark "units installed; server started"')
    # the validation's completion marker is unchanged (aws_validation.BOOT_DONE)
    assert 'BOOT_DONE = "units installed; server started"' in (DEPLOY / "validation" / "aws_validation.py").read_text()


# --- template ---------------------------------------------------------------------------------------------------------


def param_block(text: str, name: str) -> str:
    m = re.search(rf"^  {name}:\n((?:    .*\n|      .*\n)+)", text, re.M)
    assert m, name
    return m.group(1)


def test_template_parameter_defaults_to_true_and_keeps_the_idle_limits():
    for text in (TEMPLATE_SRC, TEMPLATE):
        block = param_block(text, "EnableIdleGuard")
        assert "Type: String" in block and 'Default: "true"' in block and 'AllowedValues: ["true", "false"]' in block
        assert "billed" in block and "orchestrator" in block
        minutes = param_block(text, "GuardIdleMinutes")
        assert "Default: 120" in minutes and "MinValue: 90" in minutes and "MaxValue: 1440" in minutes


def test_template_passes_the_value_to_the_bootstrap_only():
    resources = TEMPLATE.split("\nResources:\n", 1)[1]
    assert resources.count("EnableIdleGuard") == 1
    assert "--guard-idle-min ${GuardIdleMinutes} --enable-idle-guard ${EnableIdleGuard}\n" in resources
    conditions = TEMPLATE.split("\nConditions:\n", 1)[1].split("\nResources:\n", 1)[0]
    assert "EnableIdleGuard" not in conditions  # no resource depends on it: watchdog, Spot, volumes unchanged


def test_watchdog_spot_and_shutdown_behaviour_are_unchanged():
    resources = TEMPLATE.split("\nResources:\n", 1)[1]
    assert "InstanceInitiatedShutdownBehavior: !If [IsSpot, terminate, stop]" in resources
    watchdog = resources.split("\n  Watchdog:\n", 1)[1].split("\n  WeightsAttachment:\n", 1)[0]
    assert "Condition: HasWatchdog" in watchdog and "ScheduleExpression: rate(10 minutes)" in watchdog
    assert "ec2:stopInstances" in watchdog and "ec2:terminateInstances" in watchdog
    assert "SpotInstanceType: one-time" in resources and "InstanceInterruptionBehavior: terminate" in resources
    assert "DeleteOnTermination: true" in resources


def test_validation_tools_leave_the_guard_at_its_default():
    for tool in ("aws_validation.py", "capacity_search.py"):
        assert "EnableIdleGuard" not in (DEPLOY / "validation" / tool).read_text(), tool


def test_worst_case_user_data_includes_the_longest_value_and_fits():
    sys.path.insert(0, str(DEPLOY / "aws"))
    try:
        import build_template as build
    finally:
        sys.path.pop(0)
    assert build.WORST_CASE["EnableIdleGuard"] == "false"
    report = build.report()
    assert report["user_data_worst_case_bytes"] <= report["user_data_limit_bytes"] == 16384
    assert build.render() == build.render() == TEMPLATE  # deterministic and up to date


def test_the_bundle_is_exactly_the_transformed_sources():
    sys.path.insert(0, str(DEPLOY / "aws"))
    try:
        import build_template as build
    finally:
        sys.path.pop(0)
    files = bundle_files()
    assert sorted(files) == sorted(build.FILES)
    for rel in build.FILES:
        if rel == "manifest.json":
            expected = build.host_manifest()
        else:
            data = (DEPLOY / rel).read_bytes()
            expected = build.host_script(rel, data) if rel.endswith(".sh") else data
        assert files[rel] == expected, rel
    guard = files["server/idle-guard.sh"].decode()
    assert "-H @-" in guard and "Bearer $(head" not in guard
    assert "read -r -d ''" in guard and "/proc/sys/kernel/random/boot_id" in guard and "/proc/uptime" not in guard
    configure = files["server/configure-idle-guard.sh"].decode()
    assert 'is is-enabled "$T" disabled' in configure and "--quiet" not in configure
    assert "server/configure-idle-guard.sh" in files
    assert "--enable-idle-guard) GUARD=$2" in files["aws/bootstrap.sh"].decode()


def test_bundled_scripts_lose_only_comment_lines():
    """The bundle drops whole-line comments to save user data: every other line is kept, in order; a dropped line is
    never inside a here-document or a quoted string, and every bundled script still parses (bash -n)."""
    files = bundle_files()
    for rel, data in files.items():
        if not rel.endswith(".sh"):
            continue
        source = (DEPLOY / rel).read_text().split("\n")
        bundled = data.decode().split("\n")
        assert bundled[0] == source[0] and bundled[1].startswith(f"# deploy/inference/{rel} in the repository")
        kept = iter(bundled[2:])
        heredoc_end: str | None = None
        quotes = 0
        for i, line in enumerate(source[1:], 1):
            comment = line.lstrip().startswith("#") and not line.lstrip().startswith("# shellcheck")
            if heredoc_end is None and comment:
                assert quotes % 2 == 0, f"{rel}:{i + 1}: dropped inside a quoted string"
                continue
            if i <= 2 and line.startswith("#"):
                continue  # rest of the documentation header
            assert next(kept) == line, f"{rel}:{i + 1}: code line changed"
            if heredoc_end is not None:
                heredoc_end = None if line.strip() == heredoc_end else heredoc_end
                continue
            quotes += line.split(" #", 1)[0].count("'") if "<<" not in line else 0
            m = re.search(r"<<-?\s*['\"]?(\w+)['\"]?\s*$", line)
            heredoc_end = m.group(1) if m else None
        assert list(kept) == [], rel
        check = subprocess.run(["bash", "-n"], input=data, capture_output=True, check=False)
        assert check.returncode == 0, rel
