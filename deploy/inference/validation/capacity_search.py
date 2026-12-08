#!/usr/bin/env python3
"""A09-1 capacity search: tries the authorized combinations (purchase option, region, Availability Zone, subnet,
instance type) one at a time until EC2 launches a GPU, and runs the existing validation (aws_validation.py) on it. It
runs in the FOREGROUND of the operator's machine: no daemon, nothing scheduled anywhere to start it.
Contract: docs/a09-1-aws-validation-automation.md §12. Entry point: deploy/inference/bin/a09-capacity-search.

    a09-capacity-search check [--config F]                 offline: the order of the attempts and their limits (no AWS)
    a09-capacity-search plan  --config F [--profile P]     read-only: identity, network, quotas, prices, base stacks
    a09-capacity-search run   --config F [--profile P]     the search: it SPENDS when EC2 accepts a launch

One attempt = one combination = one `aws_validation.py run` with its own generated request (unique id, so its own claim,
stack and idempotency token). EC2's answer to the launch is what confirms capacity. After an attempt and its VERIFIED
cleanup the interval starts; then the next eligible combination, and after the last one the first again.

Only these outcomes continue the search, always with the cleanup verified: a launch rejected for capacity, Spot price,
quota or throttling (confirmed by the stack's events), an explicitly transient AWS answer before anything was created,
and a verified Spot interruption. A validation that finished ends the search with its result; anything else (identity,
IAM, template, bootstrap, cleanup) stops it with the evidence.

Configuration, state and evidence are local and outside Git: the configuration is a file outside the checkout; the rest
lives in $XDG_STATE_HOME (or ~/.local/state) `cce-inference/a09-capacity/<session_id>/`: state.json, session.log,
requests/ and attempts/<id>/. Running the same session again first resolves any attempt that was left unverified.

Ctrl-C (also SIGTERM and SIGHUP): no new launch; an active attempt is cancelled and its bounded cleanup is awaited.

Exit status of `run`: 0 validated; 1 the validation failed, or an unexpected error stopped the search; 2 refused
(configuration, identity, network, base stack, finished session); 3 another process holds the session or a base stack;
4 the session budget does not cover another attempt; 5 a cleanup is NOT verified; 6 the validation has its result but a
base stack is NOT restored (the same session only restores it, then exits 0 or 1); 130 interrupted (cleanup verified).
`check` and `plan`: 0, or 2 when something must be fixed first.

Overrides (tests only): CCE_SEARCH_INTERVAL_S and those of aws_validation.py.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import secrets
import signal
import subprocess
import sys
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import aws_validation as av

EXAMPLE_CONFIG = av.HERE / "capacity-search.example.json"
VALIDATOR = av.HERE / "aws_validation.py"
SESSION_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,18}[a-z0-9])?$")
SECTIONS = {"on-demand": "on_demand", "spot": "spot"}
# refusals that another combination or another moment can solve (aws_validation.Refused.code; `budget` is this one's)
INELIGIBLE = ("quota", "not_offered", "spot_role", "transient", "budget")
FINISHED = ("validated", "validation_failed")  # the session has its result: a new search is a new session_id
RESTORE_PENDING = 6  # exit: there is a validation result, but a base stack is not back at its initial parameters
CLEANUP_HOURS = 1.0  # associated resources: allowance for the creation and the bounded deletion around the run
HOURS_PER_MONTH = 730


class ConfigError(Exception):
    pass


class End(Exception):
    """The search ends: status (state.json), exit code and reason."""

    def __init__(self, status: str, code: int, reason: str) -> None:
        super().__init__(reason)
        self.status, self.code, self.reason = status, code, reason


@dataclass(frozen=True)
class Combo:
    purchase_option: str
    region: str
    availability_zone: str
    vpc_id: str
    subnet_id: str
    assign_public_ip: bool
    instance_type: str

    @property
    def key(self) -> str:
        return "/".join((self.purchase_option, self.availability_zone, self.subnet_id, self.instance_type))

    def __str__(self) -> str:
        return f"{self.purchase_option} {self.instance_type} in {self.availability_zone} ({self.subnet_id})"


# --- configuration (offline) -----------------------------------------------------------------------------------------


def combos(cfg: dict[str, Any]) -> list[Combo]:
    """Every attempt of one round, in order: the purchase options as `search.modes` says, each with its own list."""
    out = []
    for mode in cfg["search"]["modes"]:
        for entry in cfg[SECTIONS[mode]]:
            place = {k: v for k, v in entry.items() if k != "instance_types"}
            out += [Combo(purchase_option=mode, instance_type=t, **place) for t in entry["instance_types"]]
    return out


def base_stack(cfg: dict[str, Any], region: str) -> str:
    """One base stack per region: `aws.base_stack` is one name for all of them or an object region -> name."""
    given = cfg["aws"].get("base_stack", av.BASE_STACK_DEFAULT)
    return str(given.get(region, av.BASE_STACK_DEFAULT) if isinstance(given, dict) else given)


def build_request(cfg: dict[str, Any], combo: Combo, rid: str) -> dict[str, Any]:
    """The request of one attempt, as an operator would write it for aws_validation.py."""
    auth, run = cfg["authorization"], cfg["run"]
    ami = run.get("ami", "resolve-latest")
    return {
        "schema_version": 2,
        "id": rid,
        "purpose": f"{cfg['purpose']} [capacity search {cfg['session_id']}: {combo}]",
        "authorization": {
            "spend_approved": auth["spend_approved"],
            "network_approved": auth["network_approved"],
            "approved_by": auth["approved_by"],
            "approved_on": auth["approved_on"],
            "max_spend_usd": auth["max_spend_usd_per_run"],
        },
        "aws": {
            "account_id": cfg["aws"]["account_id"],
            "region": combo.region,
            "instance_type": combo.instance_type,
            "purchase_option": combo.purchase_option,
            "base_stack": base_stack(cfg, combo.region),
        },
        "model": av.manifest()["targets"]["aws"],
        "network": {
            "vpc_id": combo.vpc_id,
            "subnet_id": combo.subnet_id,
            "availability_zone": combo.availability_zone,
            "assign_public_ip": combo.assign_public_ip,
        },
        "ami": ami.get(combo.region, "resolve-latest") if isinstance(ami, dict) else ami,
        "stack": {
            "name": f"cce-inference-{rid}",
            "mode": "create",
            "after_run": "delete" if combo.purchase_option == "spot" else run["after_run"],
        },
        "limits": run["limits"],
        "validation": run.get("validation", {}),
        "parity": run.get("parity"),
        "evaluation": run.get("evaluation"),
    }


def validate_config(doc: Any) -> list[str]:
    """Offline. The shape is checked here; what an attempt means (network, types, limits, spend ceiling per run) is
    checked by the validator's own rules on the request each combination generates."""
    e: list[str] = []
    top = av._keys(
        doc,
        "config",
        {"schema_version", "session_id", "purpose", "authorization", "aws", "search", "run"},
        set(SECTIONS.values()),
        e,
    )
    if e:
        return e
    if top["schema_version"] != 1:
        e.append("schema_version: must be 1")
    if not isinstance(top["session_id"], str) or not SESSION_RE.match(top["session_id"]):
        e.append("session_id: 1-20 characters [a-z0-9-], starting and ending with a letter or digit")
    auth = av._keys(
        top["authorization"],
        "authorization",
        {
            "spend_approved",
            "network_approved",
            "base_stack_update_approved",
            "approved_by",
            "approved_on",
            "max_spend_usd_per_run",
            "max_spend_usd_session",
        },
        set(),
        e,
    )
    if auth.get("base_stack_update_approved") is not True:
        e.append(
            "authorization.base_stack_update_approved: must be true (the search points the base stack's execution role "
            "at the subnet and type of each attempt, and restores it at the end)"
        )
    total = auth.get("max_spend_usd_session")
    if not isinstance(total, int | float) or isinstance(total, bool) or not 0 < total <= 1000:
        e.append("authorization.max_spend_usd_session: number in (0, 1000]")
    base = av._keys(top["aws"], "aws", {"account_id"}, {"base_stack"}, e).get("base_stack", av.BASE_STACK_DEFAULT)
    names = list(base.values()) if isinstance(base, dict) else [base]
    if isinstance(base, dict) and set(base) - set(av.supported_regions()):
        e.append(f"aws.base_stack: an object maps regions of {av.supported_regions()} to stack names")
    elif any(not isinstance(n, str) or not av.BASE_STACK_RE.match(n) for n in names):
        e.append("aws.base_stack: a CloudFormation stack name, or an object region -> name")
    search = av._keys(top["search"], "search", {"modes", "interval_minutes"}, set(), e)
    modes = search.get("modes")
    if (
        not isinstance(modes, list)
        or not modes
        or any(m not in SECTIONS for m in modes)
        or len(set(modes)) < len(modes)
    ):
        e.append(f"search.modes: the purchase options to try, in order, from {sorted(SECTIONS)}, without repeating")
        modes = []
    minutes = search.get("interval_minutes")
    if not isinstance(minutes, int | float) or isinstance(minutes, bool) or not 1 <= minutes <= 1440:
        e.append("search.interval_minutes: number between 1 and 1440 (from the end of an attempt's cleanup)")
    run = av._keys(top["run"], "run", {"after_run", "limits"}, {"ami", "validation", "parity", "evaluation"}, e)
    if isinstance(run.get("ami"), dict) and set(run["ami"]) - set(av.supported_regions()):
        e.append(f"run.ami: an object maps regions of {av.supported_regions()} to ami-… ids")
    for mode in modes:
        section = top.get(SECTIONS[mode])
        if not isinstance(section, list) or not section:
            e.append(f"{SECTIONS[mode]}: non-empty ordered list (search.modes includes {mode})")
            continue
        for n, entry in enumerate(section):
            where = f"{SECTIONS[mode]}[{n}]"
            keys = {"region", "availability_zone", "vpc_id", "subnet_id", "assign_public_ip", "instance_types"}
            types = av._keys(entry, where, keys, set(), e).get("instance_types")
            if not isinstance(types, list) or not types or any(t not in av.instance_types() for t in types):
                e.append(f"{where}.instance_types: ordered list from {sorted(av.instance_types())}")
    if e:
        return e
    found = combos(top)
    keys_seen = [c.key for c in found]
    if len(set(keys_seen)) < len(keys_seen):
        e.append("the same combination (purchase option, zone, subnet, type) is listed twice")
    for combo in found:
        errors = av.validate_request(build_request(top, combo, f"{top['session_id']}-000-0000"))
        e += [f"{combo}: {err}" for err in errors]
    return list(dict.fromkeys(e))


def load_config(path: Path) -> dict[str, Any]:
    if path.resolve() != EXAMPLE_CONFIG and av.inside_checkout(path):
        raise ConfigError(
            f"{path}: it holds the account, the networks and the budget: keep it OUTSIDE the checkout "
            "(e.g. ~/.config/cce-inference/a09-capacity/<session_id>.json)"
        )
    try:
        doc = json.loads(path.expanduser().read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ConfigError(f"{path.name}: not readable JSON ({exc})") from exc
    errors = validate_config(doc)
    if errors:
        raise ConfigError(f"{path.name}: " + "; ".join(errors))
    cfg: dict[str, Any] = doc
    return cfg


# --- estimates -------------------------------------------------------------------------------------------------------


def cents_up(usd: float) -> float:
    return math.ceil(round(usd * 100, 6)) / 100


def template_default(name: str) -> int:
    text = av.TEMPLATE.read_text(encoding="utf-8")
    m = re.search(rf"^  {name}:\n(?:    .*\n)*?    Default: (\d+)$", text, flags=re.M)
    assert m, name
    return int(m.group(1))


def associated_usd(combo: Combo, hours: float, *, instance: bool) -> float:
    """Upper bound of what an attempt costs besides the instance during `hours`: both gp3 volumes, the public IPv4
    address and, if the instance booted, the NAT processing of its downloads (subnets without a public address) and an
    allowance for traffic and API calls. A NAT gateway's own hours are not the attempt's."""
    table = av.manifest()["aws"]["associated_costs"]
    price = table["regions"][combo.region]
    gib = template_default("RootVolumeGiB") + template_default("WeightsVolumeGiB")
    extra_mibps = max(0, template_default("WeightsVolumeThroughput") - 125)  # gp3 includes 125 MiB/s
    monthly = gib * price["gp3_usd_per_gib_month"] + extra_mibps * price["gp3_usd_per_mibps_month"]
    usd = monthly / HOURS_PER_MONTH * hours
    if combo.assign_public_ip:
        usd += price["public_ipv4_usd_per_hour"] * math.ceil(hours)
    if instance:
        usd += float(table["other_usd_per_attempt"])
        if not combo.assign_public_ip:
            usd += price["nat_usd_per_gb"] * table["bootstrap_download_gb"]
    return float(usd)


def estimate(cfg: dict[str, Any], combo: Combo, usd_per_hour: float | None = None) -> dict[str, float]:
    """The reserve of one attempt: the instance running until the watchdog's first action after the time limit, at its
    on-demand price (the maximum price given to EC2 with Spot), plus the associated resources."""
    price = usd_per_hour or float(av.aws_target(combo.region, combo.instance_type)["usd_per_hour"])
    ceiling = av.hourly_ceiling(price, combo.purchase_option)
    minutes = cfg["run"]["limits"]["max_runtime_minutes"] + av.WATCHDOG_GRACE_MIN + av.WATCHDOG_RATE_MIN
    instance = cents_up(ceiling * minutes / 60)
    other = cents_up(associated_usd(combo, minutes / 60 + CLEANUP_HOURS, instance=True))
    return {
        "usd_per_hour_ceiling": ceiling,
        "instance_usd": instance,
        "associated_usd": other,
        "reserve_usd": round(instance + other, 2),
    }


def estimate_text(cfg: dict[str, Any]) -> str:
    minutes = cfg["run"]["limits"]["max_runtime_minutes"]
    margin = av.WATCHDOG_GRACE_MIN + av.WATCHDOG_RATE_MIN
    return (
        f"What is estimated: before each launch the session must still cover its worst case: the instance during "
        f"{minutes} + {margin} min (time limit and AWS-side watchdog) at the on-demand price, also the maximum price "
        "with Spot, plus the gp3 volumes, the public IPv4 or the NAT traffic of the downloads, and a small allowance. "
        "Afterwards the attempt is charged its elapsed time at that price (no instance: only the associated cents, "
        "rounded up). These are upper bounds computed here, not the AWS bill; taxes, and the volumes of an instance "
        "kept stopped, are apart."
    )


def local_time(ts: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S %Z", time.localtime(ts))


# --- the session: state, children, search --------------------------------------------------------------------------


class Session:
    def __init__(self, cfg: dict[str, Any], profile: str | None, tunnel_port: int) -> None:
        self.cfg = cfg
        self.profile = profile
        self.tunnel_port = tunnel_port
        self.id: str = cfg["session_id"]
        self.dir = av.state_root() / "a09-capacity" / self.id
        self.state_file = self.dir / "state.json"
        self.combos = combos(cfg)
        self.base_stacks = {r: base_stack(cfg, r) for r in av.supported_regions()}
        self.stop: str | None = None  # the signal that asked to stop
        self.locks: dict[str, int] = {}
        self.state: dict[str, Any] = {}

    # --- console and state ---

    def say(self, msg: str) -> None:
        line = f"[{time.strftime('%H:%M:%S')}] {msg}"
        try:
            print(line, flush=True)
        except OSError:
            pass  # the terminal is gone: the log and the cleanup go on
        with (self.dir / "session.log").open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")

    def save(self) -> None:
        """Atomic and durable: what a later run needs to recover is on disk before the action it describes."""
        self.state["updated_at"] = av.iso(av.now())
        tmp = self.state_file.with_suffix(".tmp")
        with tmp.open("w", encoding="utf-8") as fh:
            json.dump(self.state, fh, indent=2, ensure_ascii=False)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, self.state_file)
        fd = os.open(self.dir, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    def load(self) -> None:
        if self.state_file.exists():
            self.state = json.loads(self.state_file.read_text(encoding="utf-8"))
            used = {a["combination"]["region"] for a in self.state["attempts"]} | set(self.state["base_initial"])
            moved = any(self.state["base_stacks"][r] != self.base_stacks[r] for r in used)
            if self.state["account_id"] != self.cfg["aws"]["account_id"] or moved:
                raise End("refused", 2, f"session {self.id} belongs to another account or base stack: new session_id")
            self.state["base_stacks"] = self.base_stacks
            return
        self.state = {
            "schema_version": 1,
            "session_id": self.id,
            "account_id": self.cfg["aws"]["account_id"],
            "base_stacks": self.base_stacks,
            "created_at": av.iso(av.now()),
            "status": "new",
            "next_combination": self.combos[0].key,
            "interval_from": None,  # end of the last attempt and its cleanup (or of a round with nothing eligible)
            "next_attempt_at": None,
            "base_initial": {},  # parameters of each base stack before the search changed it
            "attempts": [],
        }

    def aws(self, region: str) -> av.Aws:
        return av.Aws(self.profile, region=region)

    def spent(self) -> float:
        """Attempts with a known end count their upper bound; an unresolved one keeps its whole reserve."""
        return round(sum(float(a.get("charged_usd", a["reserve_usd"])) for a in self.state["attempts"]), 2)

    def remaining(self) -> float:
        return round(float(self.cfg["authorization"]["max_spend_usd_session"]) - self.spent(), 2)

    def interval_s(self) -> float:
        return float(os.environ.get("CCE_SEARCH_INTERVAL_S") or self.cfg["search"]["interval_minutes"] * 60)

    # --- one process at a time ---

    def acquire(self) -> None:
        self.dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        account = self.cfg["aws"]["account_id"]
        regions = {c.region for c in self.combos}
        if self.state_file.exists():  # what an earlier run of the session left in a region no longer listed
            old = json.loads(self.state_file.read_text(encoding="utf-8"))
            regions |= set(old.get("base_initial", {})) | {a["combination"]["region"] for a in old["attempts"]}
        paths = [
            self.dir / "session.lock",
            *(av.base_lock_path(account, r, self.base_stacks[r]) for r in sorted(regions)),
        ]
        for path in paths:
            self.locks[str(path)] = av.acquire_lock(path, f"capacity search {self.id}")

    def on_signal(self, signum: int, _frame: Any) -> None:
        self.stop = self.stop or signal.Signals(signum).name  # acted on by the loops; nothing is cut half-way

    def pause(self, until: float) -> None:
        while not self.stop and av.now() < until:
            time.sleep(min(0.5, max(0.0, until - av.now())))
        self.check_stop()

    def check_stop(self) -> None:
        if self.stop:
            raise End("interrupted", 130, f"{self.stop}: no new launch")

    # --- children: the existing validator, in its own session ---

    def child(self, cmd: str, att: dict[str, Any], *extra: str, forward: bool = False) -> int:
        """`aws_validation.py CMD` for an attempt. Its output goes to a file (it survives this process) and is shown
        here. It runs in its own session, so the terminal's Ctrl-C reaches only this process, which forwards ONE
        SIGINT to a `run` (its own cancellation and bounded cleanup follow) and waits for it to end."""
        base = Path(att["directory"])
        ev = base / (cmd if cmd != "cleanup" else f"cleanup-{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}")
        argv = [sys.executable, str(VALIDATOR), cmd, "--request", att["request"], "--evidence", str(ev), *extra]
        argv += ["--profile", self.profile] if self.profile else []
        env = {**os.environ, av.LOCK_FDS_ENV: json.dumps(self.locks), "PYTHONUNBUFFERED": "1"}
        log_path = base / f"{ev.name}.log"
        sent = False
        with log_path.open("ab") as out, log_path.open("rb") as tail:
            tail.seek(0, os.SEEK_END)
            p = subprocess.Popen(
                argv,
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=subprocess.STDOUT,
                env=env,
                start_new_session=True,
                pass_fds=tuple(self.locks.values()),
            )
            pending = b""
            while True:
                done = p.poll() is not None
                pending = self.relay(pending + tail.read(), att, flush=done)
                if done:
                    return int(p.returncode)
                if self.stop and not sent:
                    sent = True
                    if forward:
                        self.say(f"{self.stop}: cancelling the attempt; waiting for its bounded cleanup")
                        p.send_signal(signal.SIGINT)
                    else:
                        self.say(f"{self.stop}: waiting for `{cmd}` to end")
                time.sleep(0.2)

    def relay(self, data: bytes, att: dict[str, Any], *, flush: bool) -> bytes:
        *lines, rest = data.split(b"\n")
        if flush and rest:
            lines, rest = [*lines, rest], b""
        for raw in lines:
            text = raw.decode("utf-8", "replace")
            self.say(f"  | {text}")
            if av.LAUNCH_ACCEPTED in text and not att.get("launch_accepted"):
                att["launch_accepted"] = text.split(f"{av.LAUNCH_ACCEPTED}: ", 1)[-1]
                self.save()
                self.say(f"CAPACITY FOUND, search suspended: {att['launch_accepted']}. Running the validation on it")
        return rest

    # --- eligibility (read-only) ---

    def eligible(self, combo: Combo, seen: dict[str, Any]) -> dict[str, Any]:
        """Identity, quota of the purchase option, network, offering, price, base stack and budget of one combination,
        now. `seen` keeps the answers shared by the combinations of the same round. Raises av.Refused: with a code of
        INELIGIBLE (every such reason is listed) the search goes on without it; otherwise something must be fixed."""
        aws, mode, itype = self.aws(combo.region), combo.purchase_option, combo.instance_type
        soft: list[av.Refused] = []

        def ask(key: str, fn: Any, *args: Any) -> Any:
            if key not in seen:
                seen[key] = fn(*args)
            return seen[key]

        def solvable(fn: Any, *args: Any) -> Any:
            try:
                return fn(*args)
            except av.Refused as exc:
                if exc.code not in INELIGIBLE:
                    raise
                soft.append(exc)
                return {}

        ident = ask(combo.region, av.verify_identity, aws, sys.executable, self.cfg["aws"]["account_id"])
        place = (combo.vpc_id, combo.subnet_id, combo.availability_zone, itype)
        outbound = solvable(av.check_network, aws, *place).get("outbound")
        if outbound == "igw" and not combo.assign_public_ip:
            raise av.Refused(f"{combo.subnet_id} goes out through an internet gateway: assign_public_ip must be true")
        # the search only re-points a base stack that `setup --apply` created: anything structural is the operator's
        base = av.base_stack_state(aws, build_request(self.cfg, combo, f"{self.id}-plan"))
        broken = ("to_add", "to_remove", "federated_trust", "iam_conflicts", "region_mismatch")
        status = str(base["status"])
        if any(base.get(k) for k in broken) or not status.endswith("_COMPLETE") or status.startswith("DELETE"):
            raise av.Refused(av.base_not_ready(base))
        quota = ask(f"{combo.region}/{mode}", av.g_quota, aws, mode)
        solvable(av.require_quota, quota, itype)
        price = ask(f"{combo.region}/{itype}", av.verify_price, aws, itype)
        info: dict[str, Any] = {
            "identity": ident["arn"],
            "outbound": outbound,
            "vcpu_free": quota["vcpu_free"],
            "base_stack": {k: base.get(k) for k in ("status", "action", "parameters_changed", "template_matches")},
            **estimate(self.cfg, combo, price["usd_per_hour_used"]),
        }
        if mode == "spot":
            info |= solvable(av.spot_prerequisites, aws, itype, combo.availability_zone)
        if info["reserve_usd"] > self.remaining():
            why = f"budget: its reserve is {info['reserve_usd']:.2f} USD, the session has {self.remaining():.2f}"
            soft.append(av.Refused(why, "budget"))
        if soft:
            raise av.Refused("; ".join(str(x) for x in soft), soft[0].code)
        return info

    def why_not(self, combo: Combo, seen: dict[str, Any]) -> tuple[str, str, dict[str, Any]]:
        """(code, reason, info): code "" when eligible, "error" when the operator must fix something."""
        try:
            return "", "", self.eligible(combo, seen)
        except (av.Refused, av.AwsError, subprocess.TimeoutExpired) as exc:
            self.check_stop()  # Ctrl-C also reaches the aws CLI this process was waiting for
            code = "transient" if av.transient(exc) else getattr(exc, "code", "")
            return (code if code in INELIGIBLE else "error"), str(exc), {}

    def pick(self) -> tuple[int, Combo, dict[str, Any]] | None:
        """The next combination to launch, from the saved position on; None when none is eligible now."""
        left = self.remaining()
        cheapest = min(estimate(self.cfg, c)["reserve_usd"] for c in self.combos)
        if cheapest > left:
            limit = self.cfg["authorization"]["max_spend_usd_session"]
            raise End(
                "budget",
                4,
                f"session budget: {left:.2f} USD left of {limit} ({self.spent():.2f} used or reserved); "
                f"the cheapest attempt needs {cheapest:.2f} USD reserved",
            )
        keys = [c.key for c in self.combos]
        start = keys.index(self.state["next_combination"]) if self.state["next_combination"] in keys else 0
        seen: dict[str, Any] = {}
        for i in range(len(self.combos)):
            self.check_stop()
            idx = (start + i) % len(self.combos)
            combo = self.combos[idx]
            code, why, info = self.why_not(combo, seen)
            if not code:
                return idx, combo, info
            if code == "error":
                raise End("refused", 2, f"{combo}: {why}")
            self.say(f"not eligible now ({code}): {combo}: {why}")
        return None

    # --- one attempt ---

    def attempt(self, idx: int, combo: Combo, info: dict[str, Any]) -> None:
        seq = len(self.state["attempts"]) + 1
        rid = f"{self.id}-{seq:03d}-{secrets.token_hex(2)}"
        directory = self.dir / "attempts" / rid
        directory.mkdir(parents=True)
        request = self.dir / "requests" / f"{rid}.json"
        request.parent.mkdir(exist_ok=True)
        doc = build_request(self.cfg, combo, rid)
        request.write_text(json.dumps(doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        att: dict[str, Any] = {
            "seq": seq,
            "id": rid,
            "combination": asdict(combo),
            "stack": doc["stack"]["name"],
            "after_run": doc["stack"]["after_run"],
            "request": str(request),
            "directory": str(directory),
            "eligibility": info,
            "reserve_usd": info["reserve_usd"],
            "status": "preparing",  # nothing of it can exist in AWS yet
            "created_at": av.iso(av.now()),
        }
        self.state["attempts"].append(att)
        self.state |= {"status": "searching", "interval_from": None, "next_attempt_at": None}
        self.state["next_combination"] = self.combos[(idx + 1) % len(self.combos)].key
        self.save()
        self.say(
            f"ATTEMPT {seq} ({rid}): {combo.purchase_option.upper()} {combo.instance_type}, {combo.availability_zone}, "
            f"{combo.subnet_id}; reserve {info['reserve_usd']:.2f} of {self.remaining() + info['reserve_usd']:.2f} USD "
            f"left (instance at most {info['usd_per_hour_ceiling']:.4f} USD/h)"
        )
        try:
            self.point_base_stack(att, doc)
            self.check_stop()
        except End:
            att |= {"status": "resolved", "result": "not launched", "charged_usd": 0.0}
            self.save()
            raise
        att |= {"status": "running", "started_at": av.iso(av.now()), "started_ts": av.now()}
        self.save()
        rc = self.child("run", att, "--tunnel-port", str(self.tunnel_port), forward=True)
        self.conclude(att, rc)

    def point_base_stack(self, att: dict[str, Any], doc: dict[str, Any]) -> None:
        """The execution role launches only in the base stack's subnet and type: `setup --apply` (the validator's own)
        when they are not this attempt's. The parameters found the first time are kept to restore them at the end."""
        region = doc["aws"]["region"]
        aws = self.aws(region)
        before = av.base_stack_state(aws, doc)
        if before["ready"] and before["action"] == "none":
            return
        if region not in self.state["base_initial"]:
            stack = aws.stack(doc["aws"]["base_stack"]) or {}
            params = {p["ParameterKey"]: p["ParameterValue"] for p in stack.get("Parameters", [])}
            self.state["base_initial"][region] = {k: params[k] for k in ("VpcId", "SubnetId", "InstanceType")}
            self.save()
        self.say(f"base stack in {region}: pointing it at {doc['network']['subnet_id']}, {doc['aws']['instance_type']}")
        rc = self.child("setup", att, "--apply")
        if rc != 0:
            raise End("error", 1, f"the base stack could not be updated (setup exit {rc}); see {att['directory']}")
        self.pause(av.now() + float(os.environ.get("CCE_IAM_SETTLE_S", "30")))  # IAM is eventually consistent

    def read(self, att: dict[str, Any], name: str) -> dict[str, Any]:
        try:
            doc = json.loads((Path(att["directory"]) / "run" / name).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return doc if isinstance(doc, dict) else {}

    def settle(
        self, att: dict[str, Any], result: str, *, instance: bool, cap: bool = False, kept: bool = False
    ) -> None:
        """The attempt is over and verified: its upper bound replaces the reserve. `cap`: a lost process; the watchdog
        bounds the instance, not the time until the recovery."""
        combo = Combo(**att["combination"])
        hours = max(0.0, av.now() - att["started_ts"]) / 3600
        usd = associated_usd(combo, hours, instance=instance)
        if instance:
            compute = att["eligibility"]["usd_per_hour_ceiling"] * hours
            usd += min(compute, att["eligibility"]["instance_usd"]) if cap else compute
        att |= {"status": "resolved", "result": result, "charged_usd": max(0.01, cents_up(usd)), "kept": kept}
        att |= {"ended_at": av.iso(av.now()), "cleanup": "verified"}
        self.state["interval_from"] = av.now()

    def read_validation(self, att: dict[str, Any]) -> dict[str, Any]:
        """The validator's final record or, if it was lost during its cleanup, what it saved before starting it."""
        return self.read(att, "outcome.json") or self.read(att, "validation.json")

    def validation_result(self, att: dict[str, Any], out: dict[str, Any]) -> End | None:
        """The end of the search when the validation ran to a result (a Spot interruption is not one). It goes into
        the state, which the caller saves together with the end of the attempt: from then on nothing is launched."""
        if out.get("gpu_validation_exit") in (None, 2, 130) or (out.get("interruption") or {}).get("verified"):
            return None
        passed = out.get("validation") == "validated"
        where = f"{(out.get('launch') or {}).get('instance_id')} ({Combo(**att['combination'])})"
        att["result"] = "validated" if passed else "validation failed"
        reason = f"{out.get('validation')} on {where}; cleanup verified"
        end = End("validated" if passed else "validation_failed", 0 if passed else 1, reason)
        record = {"status": end.status, "exit": end.code, "reason": reason, "attempt": att["id"]}
        self.state["validation_result"] = record
        return end

    def conclude(self, att: dict[str, Any], rc: int) -> None:
        """What the attempt means for the search. Returns only when the search may go on."""
        out, clean = self.read(att, "outcome.json"), self.read(att, "cleanup-run.json")
        att["exit"] = rc
        if not out:  # the process ended without its record: nothing is assumed, the cleanup verifies
            self.recover(att)
            self.check_stop()
            raise End("error", 1, f"attempt {att['id']} ended (exit {rc}) without its outcome; see {att['directory']}")
        launch, rejection = out.get("launch") or {}, out.get("launch_rejection") or {}
        att |= {"validation": out.get("validation"), "instance_id": launch.get("instance_id")}
        att["stack_id"] = clean.get("stack_id")
        if rc == 5 or out.get("cleanup_in_run") == "FAILED":
            att |= {"status": "cleanup_failed", "cleanup": "FAILED"}  # its whole reserve stays
            self.save()
            raise End("cleanup_failed", 5, self.recovery_hint(att))
        instance = bool(launch) or bool(clean.get("instance"))
        kept = bool(clean.get("kept"))
        if rc == 2:
            code = str(out.get("refusal", "error"))
            self.settle(att, f"refused: {code}", instance=False)
            att["charged_usd"] = 0.0  # nothing was created
            ok, why = code in INELIGIBLE, str(out.get("reason"))
        elif rejection.get("confirmed"):
            self.settle(att, f"rejected: {rejection['kind']}", instance=instance)
            ok, why = True, str(rejection["reason"])
        elif (out.get("interruption") or {}).get("verified"):
            self.settle(att, "incomplete: Spot interruption", instance=True)
            ok, why = True, str(out["validation"])
        elif end := self.validation_result(att, out):
            self.settle(att, att["result"], instance=True, kept=kept)
            self.save()
            raise end
        else:
            self.settle(att, f"{out.get('validation')}"[:300], instance=instance, kept=kept)
            ok, why = False, str(out.get("validation"))
        self.save()
        self.say(
            f"RESULT of attempt {att['seq']}: {att['result']}: {why[:400]}. Cleanup verified; charged at most "
            f"{att['charged_usd']:.2f} USD, {self.remaining():.2f} left"
        )
        self.check_stop()
        if not ok:
            raise End("error", 1, f"unexpected failure of attempt {att['id']}: {why}")

    # --- recovery ---

    def recovery_hint(self, att: dict[str, Any]) -> str:
        return (
            f"the cleanup of attempt {att['id']} ({att['stack']}, {att['combination']['region']}) is NOT verified; run "
            f"this session again, or `a09-aws-validation cleanup --request {att['request']}`"
        )

    def recover(self, att: dict[str, Any]) -> None:
        """The validator's idempotent cleanup of an attempt whose end is unknown or unverified."""
        self.say(f"resolving attempt {att['id']} ({att['stack']}, {att['combination']['region']}) first")
        rc = self.child("cleanup", att)
        if rc not in (0, 1):  # 1: verified, but the base stack's type was not restored (this session restores it)
            att |= {"status": "cleanup_failed", "cleanup": "FAILED"}
            self.save()
            raise End("cleanup_failed", 5, self.recovery_hint(att))
        last = sorted(Path(att["directory"]).glob("cleanup-*/cleanup.json"))[-1]
        rec = json.loads(last.read_text(encoding="utf-8"))
        att["stack_id"] = rec.get("stack_id") or att.get("stack_id")
        # the record may no longer say whether there was an instance: charged as if there had been one
        unclaimed = str(rec.get("ownership", "")).startswith("not_claimed")
        self.settle(att, "recovered: cleanup verified", instance=not unclaimed, cap=True, kept=bool(rec.get("kept")))
        end = self.validation_result(att, self.read_validation(att))
        self.save()
        self.say(f"attempt {att['id']} verified clean; charged at most {att['charged_usd']:.2f} USD")
        if end:  # its validation had finished: only its cleanup was missing
            raise end

    def resolve_pending(self) -> None:
        """Before any launch: every attempt an earlier run left without a verified end."""
        for att in self.state["attempts"]:
            if att["status"] == "resolved":
                continue
            if att["status"] == "preparing":  # the search was lost before launching anything
                att |= {"status": "resolved", "result": "not launched", "charged_usd": 0.0}
                self.save()
                continue
            aws = self.aws(att["combination"]["region"])
            try:
                av.verify_identity(aws, sys.executable, self.cfg["aws"]["account_id"])
            except (av.Refused, av.AwsError, subprocess.TimeoutExpired) as exc:
                self.check_stop()
                raise End("cleanup_failed", 5, f"{exc}; {self.recovery_hint(att)}") from exc
            out = self.read(att, "outcome.json")
            if att["status"] == "running" and out.get("cleanup_in_run") in ("verified", "not_needed"):
                # only this process was lost: the validator finished on its own
                self.say(f"attempt {att['id']} had finished on its own: reading its result")
                att["started_ts"] += max(0.0, av.now() - self.finished_at(att))  # charged until it really ended
                self.conclude(att, int(out["exit"]))  # an unexpected failure stops here too, as if seen live
            else:
                self.recover(att)

    def finished_at(self, att: dict[str, Any]) -> float:
        return (Path(att["directory"]) / "run" / "outcome.json").stat().st_mtime

    def kept_stacks(self) -> list[dict[str, Any]]:
        out = []
        for att in self.state["attempts"]:
            if att.get("kept") and att.get("stack_id"):
                stack = self.aws(att["combination"]["region"]).stack(att["stack_id"])
                if stack is not None:
                    out.append(att)
        return out

    def restore_base_stacks(self) -> list[str]:
        """At the end: each base stack back at the parameters the session found, unless something still depends on
        the current ones (an unverified attempt, or a kept instance: its stack is deleted or reused through them).
        Returns the regions that should be back and are NOT; why, in state.json `restore_pending`."""
        failed: dict[str, dict[str, Any]] = {}
        for region, params in list(self.state["base_initial"].items()):
            mine = [a for a in self.state["attempts"] if a["combination"]["region"] == region]
            if any(a["status"] != "resolved" for a in mine):
                self.say(f"base stack in {region}: not restored while an attempt is unverified")
                continue
            try:
                aws, itype = self.aws(region), params["InstanceType"]
                av.verify_identity(aws, sys.executable, self.cfg["aws"]["account_id"])  # before any write
                if any(a in mine for a in self.kept_stacks()):
                    self.say(f"base stack in {region}: left at the kept instance's subnet and type (found: {params})")
                    continue
                req = {
                    "aws": {"account_id": self.cfg["aws"]["account_id"], "base_stack": self.base_stacks[region]},
                    "network": {"vpc_id": params["VpcId"], "subnet_id": params["SubnetId"]},
                }
                state = av.base_stack_state(aws, req, instance_type=itype)
                if not state["ready"]:
                    self.say(f"base stack in {region}: restoring {params}")
                    av.deploy_base(aws, req, itype)
                    state = av.base_stack_state(aws, req, instance_type=itype)
                if not state["ready"]:
                    raise av.Refused(av.base_not_ready(state))
            except Exception as exc:  # noqa: BLE001 - whatever it is, the restoration stays pending and recorded
                failed[region] = {"base_stack": self.base_stacks[region], "parameters": params, "error": str(exc)[:600]}
                self.say(f"base stack in {region} NOT restored to {params}: {exc}")
                continue
            del self.state["base_initial"][region]
            self.save()
            self.say(f"base stack in {region}: back at its initial parameters (verified)")
        self.state.pop("restore_pending", None)
        if failed:
            self.state["restore_pending"] = failed
        self.save()
        return list(failed)

    def finish(self, end: End) -> int:
        """Records how the search ended and restores the base stacks. A validation result is final (its status and its
        exit) only once they are restored; until then the session is `restore_pending` and only restores."""
        result = self.state.get("validation_result")
        pending = bool(result) and bool(self.state["base_initial"])  # saved first: this process may be lost restoring
        self.state |= {
            "status": "restore_pending" if pending else end.status,
            "reason": end.reason,
            "exit": RESTORE_PENDING if pending else end.code,
            "ended_at": av.iso(av.now()),
        }
        self.state["next_attempt_at"] = None
        self.save()
        failed = self.restore_base_stacks()
        status, code, reason = end.status, end.code, end.reason
        if failed:
            where = ", ".join(failed)
            reason += f"; base stack NOT restored in {where}: run this session again"
            if result:
                status, code = "restore_pending", RESTORE_PENDING
                reason += f" (it only restores, then exits {end.code}; no new attempt)"
        self.state |= {"status": status, "reason": reason, "exit": code}
        self.save()
        self.say(f"SEARCH ENDED: {status} (exit {code}): {reason}")
        for att in self.state["attempts"]:
            combo = Combo(**att["combination"])
            cost = att.get("charged_usd", att["reserve_usd"])
            self.say(f"  {att['seq']}. {combo}: {att.get('result', att['status'])}; at most {cost:.2f} USD")
        residual = (
            " (the volumes of the kept instance are apart)"
            if any(a.get("kept") for a in self.state["attempts"])
            else ""
        )
        self.say(f"  counted: {self.spent():.2f} USD, left: {self.remaining():.2f} USD{residual}; evidence: {self.dir}")
        return code

    # --- the search ---

    def show_order(self) -> None:
        for n, combo in enumerate(self.combos, 1):
            self.say(f"  {n}. {combo}: reserve {estimate(self.cfg, combo)['reserve_usd']:.2f} USD")

    def search(self) -> None:
        auth = self.cfg["authorization"]
        self.say(
            f"capacity search {self.id}: {len(self.combos)} combination(s), one attempt at a time, "
            f"{self.interval_s() / 60:g} min after each verified cleanup; at most {auth['max_spend_usd_per_run']} USD "
            f"of instance per run and {auth['max_spend_usd_session']} USD in the session "
            f"({self.spent():.2f} already counted)"
        )
        self.show_order()
        self.say(estimate_text(self.cfg))
        self.resolve_pending()
        kept = self.kept_stacks()
        if kept:
            raise End(
                "refused",
                2,
                f"attempt {kept[0]['id']} left its instance stopped ({kept[0]['stack']}) for diagnosis: set stack."
                f"after_run to delete in {kept[0]['request']} and run `a09-aws-validation cleanup --request` with it",
            )
        while True:
            since = self.state["interval_from"]
            at = since + self.interval_s() if since else 0.0
            if at > av.now():
                self.state |= {"status": "waiting", "next_attempt_at": av.iso(at)}
                self.save()
                keys = {c.key: c for c in self.combos}
                upcoming = keys.get(self.state["next_combination"], self.combos[0])
                self.say(
                    f"NEXT ATTEMPT at {local_time(at)} (in {(at - av.now()) / 60:.1f} min): {upcoming}, if eligible"
                )
                self.pause(at)
            self.check_stop()
            found = self.pick()
            if found:
                self.attempt(*found)
            else:
                self.say("no combination is eligible now: checking again after the interval")
                self.state["interval_from"] = av.now()

    def run(self) -> int:
        try:
            self.acquire()
        except av.LockBusy as exc:
            print(f"BUSY (nothing read or written in AWS): {exc}", file=sys.stderr)
            return 3
        for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            signal.signal(sig, self.on_signal)
        self.load()
        result = self.state.get("validation_result")
        if result:  # never another attempt: at most the restoration that is still pending
            if self.state["status"] in FINISHED and not self.state["base_initial"]:
                self.say(f"session {self.id} already has its result ({result['reason']}): use a new session_id")
                return 2
            self.say(
                f"session {self.id} already has its validation result ({result['reason']}): no new attempt, only the "
                "base stack restoration"
            )
            return self.finish(End(result["status"], result["exit"], result["reason"]))
        av.save(self.dir, "config.json", self.cfg)
        self.save()
        try:
            self.search()
            raise AssertionError("the search only ends by raising End")
        except End as exc:
            end = exc
        except Exception as exc:  # noqa: BLE001 - recorded; an attempt in course stays unresolved for the next run
            interrupted = bool(self.stop)
            end = End("interrupted", 130, str(self.stop)) if interrupted else End("error", 1, f"unexpected: {exc!r}")
        if any(a["status"] in ("running", "cleanup_failed") for a in self.state["attempts"]) and end.code != 5:
            end = End("cleanup_failed", 5, f"{end.reason}; an attempt is not verified: run this session again")
        elif result := self.state.get("validation_result"):  # also if something failed after it was recorded
            end = End(result["status"], result["exit"], result["reason"])
        return self.finish(end)

    # --- check and plan: nothing is created and the loop never starts ---

    def check(self) -> int:
        auth = self.cfg["authorization"]
        print(
            f"session {self.id}: one attempt at a time, {self.cfg['search']['interval_minutes']:g} min after each "
            "verified cleanup"
        )
        for n, combo in enumerate(self.combos, 1):
            est = estimate(self.cfg, combo)
            print(
                f"  {n}. {combo}: reserve {est['reserve_usd']:.2f} USD (instance {est['instance_usd']:.2f} at "
                f"{est['usd_per_hour_ceiling']:.4f} USD/h + associated {est['associated_usd']:.2f})"
            )
        print("  then from 1 again, until a launch is accepted, the budget ends or it is interrupted")
        print(
            f"limits: {auth['max_spend_usd_per_run']} USD of instance per run, {auth['max_spend_usd_session']} USD in "
            f"the session, {self.cfg['run']['limits']['max_runtime_minutes']} min per run"
        )
        print(estimate_text(self.cfg))
        cheapest = min(estimate(self.cfg, c)["reserve_usd"] for c in self.combos)
        if cheapest > auth["max_spend_usd_session"]:
            print(f"INVALID: the session budget does not cover one attempt ({cheapest:.2f} USD)", file=sys.stderr)
            return 2
        return 0

    def plan(self) -> int:
        self.load()
        code = self.check()
        seen: dict[str, Any] = {}
        rows = []
        print("now in AWS (read-only):")
        for n, combo in enumerate(self.combos, 1):
            status, why, info = self.why_not(combo, seen)
            rows.append({"order": n, **asdict(combo), "status": status or "eligible", "reason": why, **info})
            spot = info.get("spot_usd_per_hour_now")
            extra = f"; Spot price now {spot} USD/h" if spot else ""
            if info.get("base_stack", {}).get("action", "none") != "none":
                extra += "; the base stack would be updated first"
            print(f"  {n}. {combo}: {f'NOT ELIGIBLE ({status}): {why}' if status else 'eligible'}{extra}")
        pending = [a["id"] for a in self.state["attempts"] if a["status"] != "resolved"]
        if pending:
            print(f"unresolved attempts, resolved first by `run`: {pending}")
        if result := self.state.get("validation_result"):
            regions = sorted(self.state["base_initial"])
            then = f"`run` only restores the base stack in {regions}" if regions else "use a new session_id"
            print(f"this session already has its result ({result['status']}): {then}")
            code = 2
        ok = [r for r in rows if r["status"] == "eligible"]
        errors = [r for r in rows if r["status"] == "error"]
        print(
            f"{len(ok)} eligible, {len(rows) - len(ok)} not; nothing was created. An eligible combination is not "
            "capacity: only EC2's answer to the launch is"
        )
        stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
        av.save(self.dir, f"plan-{stamp}.json", {"combinations": rows, "unresolved": pending})
        return 2 if errors else code


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("check", "plan", "run"):
        p = sub.add_parser(name)
        p.add_argument("--config", required=name != "check", help="local configuration, outside the checkout")
        if name != "check":
            p.add_argument("--profile", help="named AWS profile (default: the standard credential chain)")
            p.add_argument("--tunnel-port", type=int, default=18080)
    a = ap.parse_args(argv)
    try:
        cfg = load_config(Path(a.config) if a.config else EXAMPLE_CONFIG)
        if a.cmd != "check":
            if Path(a.config).resolve() == EXAMPLE_CONFIG:
                raise ConfigError("the example is fictitious: copy it outside the checkout and complete it")
            av.aws_env(a.profile, combos(cfg)[0].region)  # an ambiguous identity is refused before anything
    except (ConfigError, av.Refused) as exc:
        print(f"INVALID CONFIGURATION (nothing read or written in AWS): {exc}", file=sys.stderr)
        return 2
    session = Session(cfg, getattr(a, "profile", None), getattr(a, "tunnel_port", 18080))
    if a.cmd == "check":
        return session.check()
    if av.inside_checkout(session.dir):
        print("REFUSED: the state directory must be outside the checkout", file=sys.stderr)
        return 2
    try:
        return session.plan() if a.cmd == "plan" else session.run()
    except End as end:
        print(f"{end.status}: {end.reason}", file=sys.stderr)
        return end.code


if __name__ == "__main__":
    sys.exit(main())
