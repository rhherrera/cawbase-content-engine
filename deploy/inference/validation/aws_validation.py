#!/usr/bin/env python3
"""A09-1 validation on AWS run LOCALLY by an operator with their own AWS identity (standard library only; AWS through
the `aws` CLI, plus a boto3 identity probe in the controller interpreter). No GitHub, no OIDC, no CI identity.
Contract: docs/a09-1-aws-validation-automation.md. Entry point: deploy/inference/bin/a09-aws-validation.

    a09-aws-validation check [FILE...]                     offline validation of request files (no AWS)
    a09-aws-validation plan    --request F [--profile P]   read-only: identity, base stack, preflight of the run
    a09-aws-validation setup   --request F [--profile P] [--apply]
                                                           base stack (execution role, host boundary, watchdog):
                                                           plan by default; --apply creates or updates it
    a09-aws-validation run     --request F [--profile P] [--parity-zip ZIP]
                                                           the whole campaign: preflight, claim, step A, step B, cleanup
    a09-aws-validation cleanup --request F [--profile P]   the same cleanup, idempotent (after a lost process)

The request is a LOCAL file outside the checkout (it holds the account, the network and the budget); the evidence and
the work directory are local too (default: $XDG_STATE_HOME or ~/.local/state, `cce-inference/a09-validation/<id>/`).
AWS credentials come from the standard chain (environment, AWS_PROFILE, SSO, temporary credentials) or `--profile`;
the same identity and the request's `aws.region` (the single source of the region: us-east-1 or us-west-2, the keys
of manifest.json aws.instance_types.<primary>.on_demand_usd_per_hour.regions) are passed to the AWS CLI, to boto3 and
to every child process (SSM, CloudFormation, EventBridge Scheduler, the controller, gpu-validation.py). The one call
outside that region is the read of the AWS Price List API, whose endpoint is us-east-1 and whose filter is the
request's region. Before any write, STS must report the same identity through the CLI and through boto3, in the
request's `aws.account_id` and region; the plan refuses a VPC, subnet, Availability Zone, AMI or stack of another
region.

`run`: preflight with no side effects (identity, account and region, base stack, quota, network, AMI, configuration,
regional price and spend ceiling, optional parity ZIP) -> claim the id -> step A (stack with its AWS-side watchdog,
bootstrap, SSM, first load with every layer on the GPU, instance STOPPED) -> step B (bench/gpu-validation.py through
an SSM tunnel) -> cleanup as the request says (keep-stopped | delete) and its verification, also after a failure or an
interruption. Neither the quota nor the preflight guarantee capacity: a launch can still fail for lack of it (the
failure is reported from the stack's events, read by StackId).

`aws.purchase_option: spot` launches ONE one-time Spot Instance (never a persistent request). It cannot be stopped, so
step B starts with it running, the demand start and the final stop stay NOT COVERED, the cleanup terminates it and
deletes the stack, and an interruption by EC2 leaves the run `incomplete` (exit 1, `interruption` in outcome.json).
`run`, `cleanup` and `setup --apply` hold a local lock per account, region and base stack (busy: exit 2). The search
for capacity over several zones and purchase options is capacity_search.py (bin/a09-capacity-search).

Exit status of `run`: 0 validated; 1 validation failed or incomplete (also a failed provisioning); 2 refused before any
write (invalid request, identity, account, preflight: nothing claimed, nothing created); 3 request id already claimed
(no new spend); 130 interrupted; 5 CLEANUP FAILED (whatever the validation said: resources not verified). The
validation result and the cleanup result are printed and recorded apart (`outcome.json`, `cleanup-run.json`).
`cleanup`: 0 cleanup verified; 1 verified, but the base stack's type was not restored; 5 CLEANUP FAILED.
`plan`/`setup`: 0 ready (or plan written); 2 refused; 1 setup not verified.

Tool overrides (tests only): CCE_AWS_BIN, CCE_POLL_S, CCE_CI_CONTROLLER_TEMPLATE, CCE_CI_HOST_<NAME>_CMD,
CCE_SERVER_LOG_CMD, CCE_MANIFEST, CCE_DELETE_WAIT_S, CCE_IAM_SETTLE_S. Needs Python >= 3.11; the wrapper runs it in the
controller environment (boto3).
"""

from __future__ import annotations

import argparse
import datetime as dt
import fcntl
import hashlib
import importlib.util
import ipaddress
import json
import math
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import time
import urllib.parse
import zipfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
DEPLOY = HERE.parent  # deploy/inference
REPO = DEPLOY.parent.parent
MANIFEST = DEPLOY / "manifest.json"
PROFILES_DIR = DEPLOY / "server" / "profiles"
TEMPLATE = DEPLOY / "aws" / "cloudformation.yaml"
BASE_TEMPLATE = DEPLOY / "aws" / "validation-base.yaml"
BUILD_TEMPLATE = DEPLOY / "aws" / "build_template.py"
GPU_VALIDATION = DEPLOY / "bench" / "gpu-validation.py"
EVALUATE = DEPLOY / "eval" / "evaluate.py"
SSM_RUN = DEPLOY / "bench" / "ssm-run.sh"
HOST_SRC = os.environ.get("CCE_HOST_SRC", "/opt/cce-inference/src")  # this checkout's host files; override: tests
CONTROLLER_EXAMPLE = DEPLOY / "controller" / "controller.aws.example.toml"
EXAMPLE_REQUEST = HERE / "request.example.json"

PRICING_REGION = "us-east-1"  # endpoint of the AWS Price List API (a catalogue read; filtered by the request's region)
# The base stack's IAM names are global (one account, every region): us-east-1 keeps the names it was deployed with,
# any other region gets them suffixed with the region, so both regions' base stacks coexist (validation-base.yaml).
UNSUFFIXED_REGION = "us-east-1"
BASE_IAM_NAMES = {
    "CfnExecutionRole": "cce-a09-cfn-execution",
    "WatchdogRole": "cce-a09-watchdog",
    "HostPermissionsBoundary": "cce-a09-host-boundary",
}
BASE_STACK_DEFAULT = "cce-a09-validation-base"
BASE_OUTPUTS = ("CfnExecutionRoleArn", "WatchdogRoleArn", "WatchdogScheduleGroup", "HostPermissionsBoundaryArn")
LEDGER_PREFIX = "/cce/inference/validation-runs/"
API_KEY_PREFIX = "/cce/inference/validation/"
OWNER_PREFIX = "/cce/inference/validation-stacks/"  # which request owns each stack (created it, or adopted it by reuse)
AMI_PARAM = "/aws/service/deeplearning/ami/x86_64/base-oss-nvidia-driver-gpu-ubuntu-24.04/latest/ami-id"
AMI_NAME = "Deep Learning Base OSS Nvidia Driver GPU AMI (Ubuntu 24.04)"
PURCHASE_OPTIONS = ("on-demand", "spot")
G_QUOTA_CODES = {  # vCPU; each purchase option has its own quota
    "on-demand": "L-DB2E81BA",  # Running On-Demand G and VT instances
    "spot": "L-3819A6DF",  # All G and VT Spot Instance Requests
}
SPOT_ROLE = "AWSServiceRoleForEC2Spot"  # service-linked role EC2 needs to launch Spot Instances (once per account)
# Spot request status codes: EC2 took the instance back (interruption), or announced it (two-minute notice)
SPOT_INTERRUPTED = (
    "instance-terminated-no-capacity",
    "instance-terminated-by-price",
    "instance-terminated-capacity-oversubscribed",
)
SPOT_WARNED = "marked-for-termination"
LOCK_FDS_ENV = "CCE_LOCK_FDS"  # {lock file: inherited descriptor}, from the capacity search to its children
WATCHDOG_GRACE_MIN = 15  # the watchdog starts this long after the run's time limit
WATCHDOG_RATE_MIN = 10
WATCHDOG_WINDOW_H = 3
CLEANUP_RESERVE_S = 25 * 60  # kept out of the gpu-validation budget for the in-run cleanup
EVAL_MARGIN_S = 10 * 60  # the A09-2 evaluation is cut this long before that budget ends: the validation still closes
SPOT_INTERRUPTION_WAIT_S = 300  # bound of the wait for an announced interruption to happen (the notice is 2 minutes)
LAUNCH_ACCEPTED = "EC2 accepted the launch"  # log line; the capacity search suspends the search on it
MIN_VALIDATION_S = 600  # gpu-validation.py needs at least this long (see Run.gpu_validation)
DELETE_WAIT_S = 2400  # bound of each wait for a stack deletion (ours or the one CloudFormation started)
# a stack the cleanup may KEEP (after_run keep-stopped): its creation finished, so its instance is whole
KEEPABLE = ("CREATE_COMPLETE", "UPDATE_COMPLETE", "UPDATE_ROLLBACK_COMPLETE")
BOOT_DONE = "units installed; server started"
DEFAULT_PROFILES = ["reference-8k-1slot", "candidate-16k-1slot", "candidate-16k-2slot"]
CREDENTIAL_ENV = ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN")

ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,30}[a-z0-9]$")
STACK_RE = re.compile(r"^cce-inference-[a-z0-9](?:[a-z0-9-]{0,34}[a-z0-9])?$")
VPC_RE = re.compile(r"^vpc-[0-9a-f]{8,17}$")
SUBNET_RE = re.compile(r"^subnet-[0-9a-f]{8,17}$")
SG_RE = re.compile(r"^sg-[0-9a-f]{8,17}$")
AMI_RE = re.compile(r"^ami-[0-9a-f]{8,17}$")
REGION_RE = re.compile(r"^[a-z]{2}(-[a-z]+)+-[0-9]$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
ACCOUNT_RE = re.compile(r"^[0-9]{12}$")
BASE_STACK_RE = re.compile(r"^[A-Za-z][A-Za-z0-9-]{0,127}$")
SHA_RE = re.compile(r"^[0-9a-f]{64}$")

# host-side commands (run as root through SSM Run Command); each is overridable for tests: CCE_CI_HOST_<NAME>_CMD
HOST_CMDS = {
    "BOOTSTRAP": "cat /var/lib/cce-inference/bootstrap.log 2>/dev/null || true",
    "CLOUD_INIT": "cloud-init status --long 2>&1 || true",
    "SERVICE": "systemctl is-active cce-inference 2>&1 || true",
    "HEALTH": "curl -s -o /dev/null -w '%{http_code}' -m 5 http://127.0.0.1:8080/health || true",
}
# parity outputs that reproduce the private corpus content: moved out of the evidence (hash recorded)
WITHHELD = re.compile(r"(^|/)parity-[^/]+/(evaluacion-r\d+-i\d+\.jsonl|proxy\.log)$")


class RequestError(Exception):
    pass


class Refused(Exception):
    """Refused before any write. `code` names the reasons another moment or combination can solve (quota,
    not_offered, spot_role); empty: the request, the identity or the account must be fixed."""

    def __init__(self, message: str, code: str = "") -> None:
        super().__init__(message)
        self.code = code


class Duplicate(Exception):
    pass


class ValidationFailed(Exception):
    pass


class StackCreationFailed(ValidationFailed):
    """The stack's creation failed (rollback, failure, deletion); `failure` holds its status and events."""

    def __init__(self, message: str, failure: dict[str, Any]) -> None:
        super().__init__(message)
        self.failure = failure


class SpotInterrupted(ValidationFailed):
    """EC2 took the Spot Instance back, or announced it."""


class Interrupted(BaseException):
    pass


class AwsError(Exception):
    def __init__(self, argv: list[str], rc: int, stderr: str) -> None:
        m = re.search(r"\(([A-Za-z0-9.]+)\)", stderr)
        self.code = m.group(1) if m else ""
        self.rc = rc
        super().__init__(f"aws {' '.join(argv[:2])}: exit {rc}: {stderr.strip()[-400:]}")


# explicit transient answers of AWS (throttling, service unavailable) or no answer at all (the operator's network)
TRANSIENT_RE = re.compile(
    r"Throttl|RequestLimitExceeded|Rate exceeded|TooManyRequests|ServiceUnavailable|Service Unavailable"
    r"|Could not connect to the endpoint|Connection was closed before|(Read|Connect) timeout on endpoint"
)


def transient(exc: BaseException | None) -> bool:
    """An AWS call (or a refusal caused by one) that failed for an explicitly transient reason."""
    while exc is not None:
        if isinstance(exc, subprocess.TimeoutExpired) or (isinstance(exc, AwsError) and TRANSIENT_RE.search(str(exc))):
            return True
        exc = exc.__cause__
    return False


@contextmanager
def signals_deferred() -> Iterator[None]:
    """SIGINT, SIGTERM and SIGHUP wait until the block ends: CreateStack (run in its own session, out of reach of the
    terminal's Ctrl-C) is never cut between AWS accepting it and this process learning the StackId."""
    pending: list[int] = []
    sigs = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
    old = {s: signal.signal(s, lambda n, _f: pending.append(n)) for s in sigs}
    try:
        yield
    finally:
        for s in sigs:
            signal.signal(s, old[s])
        if pending:
            signal.raise_signal(pending[0])


def _raise_interrupted(signum: int, _frame: Any) -> None:
    raise Interrupted(signal.Signals(signum).name)


def now() -> float:
    return time.time()


def iso(ts: float) -> str:
    return dt.datetime.fromtimestamp(ts, dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def schedule_date(ts: float) -> str:
    """StartDate and EndDate of a schedule: AWS::Scheduler::Schedule refuses a date without the three digits of
    milliseconds (yyyy-MM-ddTHH:mm:ss.SSSZ). The instant is the one of `iso`, to the second."""
    return dt.datetime.fromtimestamp(ts, dt.UTC).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def log(msg: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def save(ev: Path, name: str, data: Any) -> None:
    ev.mkdir(parents=True, exist_ok=True)
    (ev / name).write_text(json.dumps(data, indent=2, ensure_ascii=False, default=str) + "\n", encoding="utf-8")


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


# --- manifest and request ---------------------------------------------------------------------------------------


def manifest() -> dict[str, Any]:
    data: dict[str, Any] = json.loads(Path(os.environ.get("CCE_MANIFEST", str(MANIFEST))).read_text(encoding="utf-8"))
    return data


def instance_types() -> dict[str, dict[str, Any]]:
    """The instance types a validation may launch (manifest.json aws.instance_types): the primary target and its
    capacity alternative, same GPU, model and profile."""
    types: dict[str, dict[str, Any]] = manifest()["aws"]["instance_types"]
    return types


def primary_type() -> str:
    return str(manifest()["aws"]["instance_type"])


def capacity_sequence() -> list[str]:
    """The only sequence a request may declare (manifest.json aws.capacity_fallback): the primary first, then the
    alternative launched only after a confirmed EC2 capacity rejection of the primary."""
    return [str(t) for t in manifest()["aws"]["capacity_fallback"]]


def regional_prices(instance_type: str | None = None) -> dict[str, dict[str, Any]]:
    """Linux on-demand price of an instance type (default: the primary) per supported region (manifest.json); the
    primary's keys are the regions the validation supports (validation-base.yaml allows the same ones)."""
    prices: dict[str, dict[str, Any]] = instance_types()[instance_type or primary_type()]["on_demand_usd_per_hour"][
        "regions"
    ]
    return prices


def supported_regions() -> list[str]:
    return sorted(regional_prices())


def request_types(req: dict[str, Any]) -> list[str]:
    """The instance types of a request, in launch order: `aws.instance_types` (the declared capacity sequence) or
    the single `aws.instance_type`."""
    aws = req["aws"]
    return list(aws["instance_types"]) if aws.get("instance_types") else [aws["instance_type"]]


def purchase_option(req: dict[str, Any]) -> str:
    return str(req["aws"].get("purchase_option", "on-demand"))


def hourly_ceiling(usd_per_hour: float, option: str) -> float:
    """The most an hour of the instance can cost: its on-demand price or, with Spot, the maximum price given to EC2:
    the on-demand price rounded up to the four decimals of the Spot price (which can equal it, rounded)."""
    return math.ceil(round(usd_per_hour * 10_000, 6)) / 10_000 if option == "spot" else usd_per_hour


def aws_target(region: str | None = None, instance_type: str | None = None) -> dict[str, Any]:
    """An AWS target of the manifest (default: the primary type); with a supported `region`, also its hourly price."""
    m = manifest()
    itype = instance_type or primary_type()
    target: dict[str, Any] = {
        "instance_type": itype,
        "vcpu": int(instance_types()[itype]["vcpu"]),
        "model": m["targets"]["aws"],
    }
    prices = regional_prices(itype)
    if region in prices:
        target |= {"region": region, "usd_per_hour": float(prices[region]["value"])}
    return target


def base_iam_names(region: str) -> dict[str, str]:
    """Physical names of the base stack's global IAM resources in `region` (validation-base.yaml, condition
    UnsuffixedIamNames)."""
    return {k: v if region == UNSUFFIXED_REGION else f"{v}-{region}" for k, v in BASE_IAM_NAMES.items()}


def arn_region(arn: str) -> str:
    """The region field of an ARN (empty for global services such as IAM)."""
    parts = str(arn).split(":")
    return parts[3] if len(parts) > 5 and parts[0] == "arn" else ""


def az_matches(region: str, az: Any) -> bool:
    return isinstance(az, str) and re.fullmatch(re.escape(region) + "[a-z]", az) is not None


def profile_names() -> set[str]:
    return {p.stem for p in PROFILES_DIR.glob("*.env")}


def _keys(obj: Any, where: str, required: set[str], optional: set[str], errors: list[str]) -> dict[str, Any]:
    if not isinstance(obj, dict):
        errors.append(f"{where}: must be an object")
        return {}
    missing = required - set(obj)
    unknown = set(obj) - required - optional
    if missing:
        errors.append(f"{where}: missing {sorted(missing)}")
    if unknown:
        errors.append(f"{where}: unknown keys {sorted(unknown)}")
    return obj


def _int(obj: dict[str, Any], key: str, lo: int, hi: int, where: str, errors: list[str]) -> None:
    v = obj.get(key)
    if v is not None and (not isinstance(v, int) or isinstance(v, bool) or not lo <= v <= hi):
        errors.append(f"{where}.{key}: integer between {lo} and {hi}")


def worst_case_usd(req: dict[str, Any], usd_per_hour: float | None = None, instance_type: str | None = None) -> float:
    """Instance cost if it ran until the watchdog's first stop after the run's time limit (EBS apart), at the price of
    `instance_type` (default: the request's first) in the request's region (or `usd_per_hour`, the one the preflight
    verified against AWS). For a later attempt this bounds its cost from above: it starts after the run did, and the
    time limit and the watchdog are those of the run (never reset)."""
    minutes = int(req["limits"]["max_runtime_minutes"]) + WATCHDOG_GRACE_MIN + WATCHDOG_RATE_MIN
    itype = instance_type or request_types(req)[0]
    price = usd_per_hour if usd_per_hour is not None else float(aws_target(req["aws"]["region"], itype)["usd_per_hour"])
    return round(hourly_ceiling(price, purchase_option(req)) * minutes / 60, 2)


def validate_request(doc: Any) -> list[str]:
    """Offline validation (no AWS). Every key is explicit; nothing about spend or cleanup has a silent default."""
    e: list[str] = []
    top = _keys(
        doc,
        "request",
        {"schema_version", "id", "purpose", "authorization", "aws", "model", "network", "ami", "stack", "limits"},
        {"validation", "parity", "evaluation"},
        e,
    )
    if not top:
        return e
    target = aws_target()
    if top.get("schema_version") != 2:
        e.append("schema_version: must be 2 (local request: aws.account_id, parity.zip_path)")
    rid = top.get("id")
    if not isinstance(rid, str) or not ID_RE.match(rid):
        e.append("id: 3-32 characters [a-z0-9-], starting and ending with a letter or digit")
    if not isinstance(top.get("purpose"), str) or not top["purpose"].strip():
        e.append("purpose: non-empty text")
    auth = _keys(
        top.get("authorization"),
        "authorization",
        {"spend_approved", "network_approved", "approved_by", "approved_on", "max_spend_usd"},
        set(),
        e,
    )
    if auth:
        if auth.get("spend_approved") is not True or auth.get("network_approved") is not True:
            e.append("authorization: spend_approved and network_approved must both be true")
        if not isinstance(auth.get("approved_by"), str) or not auth["approved_by"].strip():
            e.append("authorization.approved_by: non-empty text")
        if not isinstance(auth.get("approved_on"), str) or not DATE_RE.match(auth["approved_on"]):
            e.append("authorization.approved_on: YYYY-MM-DD")
        spend = auth.get("max_spend_usd")
        if not isinstance(spend, int | float) or isinstance(spend, bool) or not 0 < spend <= 100:
            e.append("authorization.max_spend_usd: number in (0, 100]")
    optional = {"base_stack", "instance_type", "instance_types", "purchase_option"}
    aws = _keys(top.get("aws"), "aws", {"account_id", "region"}, optional, e)
    sequence_ok = False
    if aws:
        if not isinstance(aws.get("account_id"), str) or not ACCOUNT_RE.match(aws["account_id"]):
            e.append(
                "aws.account_id: the 12 digits of the expected account, as text (checked with STS before any write)"
            )
        base = aws.get("base_stack", BASE_STACK_DEFAULT)
        if not isinstance(base, str) or not BASE_STACK_RE.match(base):
            e.append("aws.base_stack: a CloudFormation stack name")
        if aws.get("region") not in supported_regions():
            e.append(
                f"aws.region: one of {supported_regions()} "
                "(manifest.json aws.instance_types.<type>.on_demand_usd_per_hour.regions)"
            )
        if aws.get("purchase_option", "on-demand") not in PURCHASE_OPTIONS:
            e.append(f"aws.purchase_option: one of {list(PURCHASE_OPTIONS)} (default on-demand)")
        known_types = sorted(instance_types())
        if ("instance_type" in aws) == ("instance_types" in aws):
            e.append(
                f"aws: exactly one of instance_type (one of {known_types}) or instance_types "
                f"(the capacity sequence {capacity_sequence()})"
            )
        elif "instance_type" in aws:
            if aws["instance_type"] not in known_types:
                e.append(f"aws.instance_type: one of {known_types} (manifest.json aws.instance_types)")
            else:
                sequence_ok = True
        elif aws["instance_types"] != capacity_sequence():
            e.append(
                f"aws.instance_types: exactly {capacity_sequence()} in that order (manifest.json aws.capacity_fallback:"
                " the alternative is launched only after a confirmed capacity rejection of the first)"
            )
        else:
            sequence_ok = True
        if sequence_ok and aws.get("region") in supported_regions():
            for itype in request_types(top):
                if aws["region"] not in regional_prices(itype):
                    e.append(f"aws.instance_types: no price of {itype} in {aws['region']} in manifest.json")
                    sequence_ok = False
    if top.get("model") != target["model"]:
        e.append(f"model: must be {target['model']} (manifest.json targets.aws)")
    net = _keys(
        top.get("network"),
        "network",
        {"vpc_id", "subnet_id", "availability_zone", "assign_public_ip"},
        {"client_cidr", "client_security_group_id"},
        e,
    )
    if net:
        for key, rx in (("vpc_id", VPC_RE), ("subnet_id", SUBNET_RE)):
            if not isinstance(net.get(key), str) or not rx.match(net[key]):
                e.append(f"network.{key}: invalid ({rx.pattern})")
        region = (aws or {}).get("region")
        if region in supported_regions() and not az_matches(region, net.get("availability_zone")):
            e.append(f"network.availability_zone: an Availability Zone of aws.region {region} ({region}a, …)")
        if not isinstance(net.get("assign_public_ip"), bool):
            e.append("network.assign_public_ip: true or false")
        cidr = net.get("client_cidr", "")
        if cidr:
            try:
                ok = isinstance(cidr, str) and ipaddress.ip_network(cidr).is_private
            except ValueError:
                ok = False
            if not ok:
                e.append("network.client_cidr: empty or a private CIDR (the endpoint is never public)")
        sg = net.get("client_security_group_id", "")
        if sg and (not isinstance(sg, str) or not SG_RE.match(sg)):
            e.append("network.client_security_group_id: empty or sg-…")
    ami = top.get("ami")
    if not (ami == "resolve-latest" or (isinstance(ami, str) and AMI_RE.match(ami))):
        e.append('ami: "resolve-latest" or a pinned ami-… id')
    stack = _keys(top.get("stack"), "stack", {"name", "mode", "after_run"}, set(), e)
    if stack:
        if not isinstance(stack.get("name"), str) or not STACK_RE.match(stack["name"]):
            e.append("stack.name: cce-inference-[a-z0-9-] (the IAM policies are scoped to that prefix), ≤ 50 chars")
        if stack.get("mode") not in ("create", "reuse"):
            e.append('stack.mode: "create" (new stack) or "reuse" (an existing stopped stack)')
        if stack.get("after_run") not in ("keep-stopped", "delete"):
            e.append('stack.after_run: "keep-stopped" (kept for A09-2) or "delete" (removed after the run)')
        if aws and "instance_types" in aws and stack.get("mode") == "reuse":
            e.append("aws.instance_types: only with stack.mode create (a reused stack already has its instance type)")
        if aws and aws.get("purchase_option") == "spot":
            if stack.get("mode") != "create" or stack.get("after_run") != "delete":
                e.append(
                    "aws.purchase_option spot: only with stack.mode create and after_run delete (a one-time Spot "
                    "Instance cannot be stopped, kept or reused)"
                )
            if "instance_types" in aws:
                e.append("aws.purchase_option spot: one aws.instance_type (no capacity sequence inside the run)")
    limits = _keys(top.get("limits"), "limits", {"max_runtime_minutes"}, {"bootstrap_timeout_minutes"}, e)
    if limits:
        _int(limits, "max_runtime_minutes", 60, 480, "limits", e)
        _int(limits, "bootstrap_timeout_minutes", 15, 120, "limits", e)
        if not isinstance(limits.get("max_runtime_minutes"), int):
            e.append("limits.max_runtime_minutes: required")
        elif limits.get("bootstrap_timeout_minutes", 60) >= limits["max_runtime_minutes"]:
            e.append("limits.bootstrap_timeout_minutes: must be below max_runtime_minutes")
    val = _keys(
        top.get("validation", {}),
        "validation",
        set(),
        {"profiles", "server_profile", "requests", "prompt_tokens"},
        e,
    )
    known = profile_names()
    profiles = val.get("profiles", DEFAULT_PROFILES)
    if not isinstance(profiles, list) or not profiles or not all(isinstance(p, str) for p in profiles):
        e.append("validation.profiles: non-empty list of profile names (the first one is the reference)")
    else:
        bad = [p for p in profiles if p not in known] + [p for p in [val.get("server_profile")] if p and p not in known]
        if bad:
            e.append(f"validation: unknown profiles {bad} (defined: {sorted(known)})")
        if len(set(profiles)) != len(profiles):
            e.append("validation.profiles: duplicated profile")
    _int(val, "requests", 1, 200, "validation", e)
    _int(val, "prompt_tokens", 100, 6000, "validation", e)
    if "parity" in top and top["parity"] is not None:
        par = _keys(top["parity"], "parity", {"zip_path"}, {"sha256"}, e)
        if par:
            zp = par.get("zip_path")
            if not isinstance(zp, str) or not zp.endswith(".zip") or not Path(zp).expanduser().is_absolute():
                e.append("parity.zip_path: absolute local path of the results ZIP (outside Git)")
            sha = par.get("sha256")
            if sha is not None and (not isinstance(sha, str) or not SHA_RE.match(sha)):
                e.append("parity.sha256: 64 lowercase hex characters (optional)")
    if top.get("evaluation") is not None:
        ev = _keys(top["evaluation"], "evaluation", {"thresholds_path", "thresholds_sha256"}, {"reps", "long"}, e)
        if ev:
            tp, sha = ev.get("thresholds_path"), ev.get("thresholds_sha256")
            if not isinstance(tp, str) or not Path(tp).expanduser().is_absolute():
                e.append("evaluation.thresholds_path: absolute local path of the A09-2 thresholds (outside Git)")
            if not isinstance(sha, str) or not SHA_RE.match(sha):
                e.append("evaluation.thresholds_sha256: 64 lowercase hex characters")
            _int(ev, "reps", 1, 5, "evaluation", e)
            _int(ev, "long", 0, 10, "evaluation", e)
        if not top.get("parity"):
            e.append("evaluation: needs parity.zip_path (the benchmark is in the same ZIP)")
    if not e and auth and limits and sequence_ok:
        first = request_types(top)[0]
        cost = worst_case_usd(top, instance_type=first)
        if cost > auth["max_spend_usd"]:
            e.append(
                f"authorization.max_spend_usd: {auth['max_spend_usd']} is below the worst case of the time limit "
                f"({cost} USD of {first} in {top['aws']['region']} until the watchdog stops it)"
            )
    return e


def inside_checkout(path: Path) -> bool:
    repo = REPO.resolve()
    p = path.expanduser().resolve()
    return p == repo or repo in p.parents


def load_request(path: Path, *, local: bool = True) -> dict[str, Any]:
    """A request file. `local`: it must live outside the checkout (it names the account and the network); only the
    fictitious example inside the repository is checked with local=False."""
    if local and inside_checkout(path):
        raise RequestError(
            f"{path}: requests hold the account, network and budget: keep them OUTSIDE the checkout "
            "(e.g. ~/.config/cce-inference/a09-validation/<id>.json)"
        )
    try:
        doc = json.loads(path.expanduser().read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RequestError(f"{path.name}: not readable JSON ({exc})") from exc
    errors = validate_request(doc)
    if errors:
        raise RequestError(f"{path.name}: " + "; ".join(errors))
    req: dict[str, Any] = doc
    req.setdefault("validation", {})
    req["aws"].setdefault("base_stack", BASE_STACK_DEFAULT)
    req["limits"].setdefault("bootstrap_timeout_minutes", 60)
    req["network"].setdefault("client_cidr", "")
    req["network"].setdefault("client_security_group_id", "")
    req.setdefault("parity", None)
    req.setdefault("evaluation", None)
    return req


# --- AWS through the CLI ---------------------------------------------------------------------------------------


def aws_env(profile: str | None, region: str, base: dict[str, str] | None = None) -> dict[str, str]:
    """The environment of every AWS call and child process: the standard credential chain (environment credentials,
    AWS_PROFILE, SSO, temporary credentials), or the named `profile`, always in the request's `region` (it overrides
    any region of the shell or of the profile's configuration). A profile together with credentials in the
    environment is ambiguous (the CLI's --profile and boto3's profile_name would disagree with the plain chain):
    refused instead of guessing."""
    if region not in supported_regions():
        raise Refused(f"region {region!r} is not supported ({supported_regions()})")
    env = dict(os.environ if base is None else base)
    if profile:
        present = [k for k in CREDENTIAL_ENV if env.get(k)]
        if present:
            raise Refused(f"--profile {profile} with {present} in the environment: ambiguous identity; unset one")
        env["AWS_PROFILE"] = profile
        env.pop("AWS_DEFAULT_PROFILE", None)
    env.update(AWS_REGION=region, AWS_DEFAULT_REGION=region, AWS_PAGER="")
    return env


class Aws:
    """The AWS CLI bound to one identity and ONE region (the request's): every call and child process uses it."""

    def __init__(self, profile: str | None = None, *, region: str) -> None:
        self.bin = os.environ.get("CCE_AWS_BIN", "aws")
        self.profile = profile or None
        self.region = region
        self.env = aws_env(self.profile, region)

    def raw(self, *args: str, timeout: float = 120, own_session: bool = False) -> str:
        argv = [self.bin, *args]
        r = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            env=self.env,
            timeout=timeout,
            check=False,
            start_new_session=own_session,
        )
        if r.returncode != 0:
            raise AwsError(list(args), r.returncode, r.stderr)
        return r.stdout

    def json(self, *args: str, timeout: float = 120, own_session: bool = False) -> Any:
        out = self.raw(*args, "--output", "json", timeout=timeout, own_session=own_session).strip()
        return json.loads(out) if out else {}

    # --- helpers used by run and cleanup ---

    def stack_any(self, ref: str) -> dict[str, Any] | None:
        """describe-stacks by name or StackId. By StackId it also returns a DELETED stack (DELETE_COMPLETE, kept by
        CloudFormation for 90 days); by name a deleted stack does not exist."""
        try:
            stacks = self.json("cloudformation", "describe-stacks", "--stack-name", ref).get("Stacks", [])
        except AwsError as exc:
            if "does not exist" in str(exc):
                return None
            raise
        s: dict[str, Any] | None = stacks[0] if stacks else None
        return s

    def stack(self, name: str) -> dict[str, Any] | None:
        s = self.stack_any(name)
        return None if s is None or s.get("StackStatus") == "DELETE_COMPLETE" else s

    def stack_events(self, ref: str) -> list[dict[str, Any]]:
        """Every event of a stack, oldest first. Use the StackId: after a deletion (e.g. --on-failure DELETE) the
        name no longer resolves, the StackId still does."""
        events = self.json("cloudformation", "describe-stack-events", "--stack-name", ref).get("StackEvents", [])
        keep = ("Timestamp", "LogicalResourceId", "ResourceType", "PhysicalResourceId", "ResourceStatus")
        out = [{k: e.get(k) for k in (*keep, "ResourceStatusReason")} for e in events]
        return sorted(out, key=lambda e: str(e.get("Timestamp") or ""))

    @staticmethod
    def outputs(stack: dict[str, Any]) -> dict[str, str]:
        return {o["OutputKey"]: o["OutputValue"] for o in stack.get("Outputs", [])}

    def instance(self, iid: str) -> dict[str, Any] | None:
        try:
            res = self.json("ec2", "describe-instances", "--instance-ids", iid)
        except AwsError as exc:
            if exc.code.startswith("InvalidInstanceID"):
                return None
            raise
        insts: list[dict[str, Any]] = [i for r in res.get("Reservations", []) for i in r.get("Instances", [])]
        return insts[0] if insts else None

    def instance_state(self, iid: str) -> str:
        inst = self.instance(iid)
        return str(inst["State"]["Name"]) if inst else "absent"

    def get_param(self, name: str, decrypt: bool = False) -> str | None:
        try:
            args = ["ssm", "get-parameter", "--name", name, *(["--with-decryption"] if decrypt else [])]
            return str(self.json(*args)["Parameter"]["Value"])
        except AwsError as exc:
            if exc.code == "ParameterNotFound":
                return None
            raise

    def put_param(self, name: str, value_file: Path, *, secure: bool = False, overwrite: bool = False) -> None:
        args = ["ssm", "put-parameter", "--name", name, "--value", f"file://{value_file}"]
        args += ["--type", "SecureString" if secure else "String"]
        self.raw(*args, *(["--overwrite"] if overwrite else []))

    def delete_param(self, name: str) -> bool:
        try:
            self.raw("ssm", "delete-parameter", "--name", name)
            return True
        except AwsError as exc:
            if exc.code == "ParameterNotFound":
                return False
            raise


def boto3_identity() -> dict[str, Any]:
    """Run inside the controller interpreter (hidden subcommand): who boto3 is, with this process's environment."""
    import boto3  # only the controller environment has it

    session = boto3.Session()
    ident = session.client("sts", region_name=session.region_name).get_caller_identity()
    return {"account": ident["Account"], "arn": ident["Arn"], "region": session.region_name}


def verify_identity(aws: Aws, python: str, expected_account: str) -> dict[str, Any]:
    """Read-only, BEFORE any write: the AWS CLI and boto3 (the controller's interpreter, as the children will run it)
    must resolve the same identity, in the request's region, in the request's account. Raises Refused otherwise."""
    try:
        cli = aws.json("sts", "get-caller-identity")
    except AwsError as exc:
        raise Refused(f"no usable AWS identity for the CLI (log in first, e.g. `aws sso login`): {exc}") from exc
    probe = subprocess.run(
        [python, str(Path(__file__).resolve()), "_boto3-identity"],
        capture_output=True,
        text=True,
        env=aws.env,
        timeout=120,
        check=False,
    )
    if probe.returncode != 0:
        raise Refused(f"boto3 in {python} cannot resolve an identity: {probe.stderr.strip()[-300:]}")
    b3 = json.loads(probe.stdout)
    ident = {
        "account": str(cli.get("Account", "")),
        "arn": str(cli.get("Arn", "")),
        "boto3_arn": b3.get("arn"),
        "boto3_region": b3.get("region"),
        "profile": aws.profile or os.environ.get("AWS_PROFILE") or "(default chain)",
        "region": aws.region,
    }
    if b3.get("arn") != ident["arn"] or b3.get("account") != ident["account"]:
        raise Refused(f"the AWS CLI is {ident['arn']} but boto3 is {b3.get('arn')}: different identities")
    if b3.get("region") != aws.region:
        raise Refused(f"boto3 resolves region {b3.get('region')!r}, the request says {aws.region}")
    if ident["account"] != expected_account:
        raise Refused(
            f"the active identity is in account {ident['account']}, the request expects {expected_account}: "
            "nothing was written"
        )
    return ident


def verify_price(aws: Aws, instance_type: str) -> dict[str, Any]:
    """Read-only: the Linux on-demand price of `instance_type` in the request's region, from the AWS Price List API
    (endpoint us-east-1, filtered by regionCode), against the manifest's. A higher AWS price would understate the
    spend ceiling: refused. The ceiling uses the higher of the two."""
    manifest_price = float(aws_target(aws.region, instance_type)["usd_per_hour"])
    filters = {
        "instanceType": instance_type,
        "regionCode": aws.region,
        "operatingSystem": "Linux",
        "tenancy": "Shared",
        "preInstalledSw": "NA",
        "capacitystatus": "Used",
        "licenseModel": "No License required",
    }
    args = [f"Type=TERM_MATCH,Field={k},Value={v}" for k, v in filters.items()]
    try:
        out = aws.json(
            "pricing", "get-products", "--region", PRICING_REGION, "--service-code", "AmazonEC2", "--filters", *args
        )
    except AwsError as exc:
        raise Refused(
            f"cannot read the {instance_type} price in {aws.region} from the AWS Price List API: {exc}"
        ) from exc
    found: set[float] = set()
    effective: set[str] = set()
    for raw in out.get("PriceList", []):
        product = json.loads(raw) if isinstance(raw, str) else raw
        for term in product.get("terms", {}).get("OnDemand", {}).values():
            effective.add(str(term.get("effectiveDate", "")))
            for dim in term.get("priceDimensions", {}).values():
                if dim.get("unit") == "Hrs" and float(dim.get("pricePerUnit", {}).get("USD", 0)) > 0:
                    found.add(float(dim["pricePerUnit"]["USD"]))
    if len(found) != 1:
        raise Refused(
            f"AWS Price List API: expected one Linux on-demand price of {instance_type} in {aws.region}, "
            f"got {sorted(found)}"
        )
    live = found.pop()
    rec = {
        "region": aws.region,
        "instance_type": instance_type,
        "usd_per_hour_aws": live,
        "usd_per_hour_manifest": manifest_price,
        "effective": sorted(effective),
        "usd_per_hour_used": max(live, manifest_price),
    }
    if live > manifest_price + 1e-9:
        raise Refused(
            f"{instance_type} costs {live} USD/h in {aws.region} (AWS Price List API), more than the manifest's "
            f"{manifest_price}: update manifest.json aws.instance_types.{instance_type}.on_demand_usd_per_hour "
            "before spending"
        )
    return rec


# --- base stack (execution role, host boundary, watchdog): read-only state and its setup ---------------------------


def template_resources(text: str) -> dict[str, str]:
    """Logical id -> type of the top-level Resources of a YAML template (two-space indentation, as ours)."""
    body = text.split("\nResources:\n", 1)[1].split("\nOutputs:\n", 1)[0]
    found = re.findall(r"^  ([A-Za-z0-9]+):\n    Type: (\S+)", body, flags=re.M)
    return dict(found)


def base_parameters(req: dict[str, Any], instance_type: str | None = None) -> dict[str, str]:
    """The base stack's parameters for the request: its network and the instance type the CloudFormation execution
    role may launch (default: the request's first type; a run switches it to the type of each attempt)."""
    net = req["network"]
    itype = instance_type or request_types(req)[0]
    return {"VpcId": net["vpc_id"], "SubnetId": net["subnet_id"], "InstanceType": itype}


def federated_trust(doc: Any) -> list[str]:
    if isinstance(doc, str):
        doc = json.loads(urllib.parse.unquote(doc))
    out = []
    for st in doc.get("Statement", []) if isinstance(doc, dict) else []:
        principal = st.get("Principal", {})
        if isinstance(principal, dict) and principal.get("Federated"):
            out.append(str(principal["Federated"]))
        if "AssumeRoleWithWebIdentity" in json.dumps(st.get("Action", "")):
            out.append("sts:AssumeRoleWithWebIdentity")
    return out


def iam_exists(aws: Aws, kind: str, name: str, account: str) -> bool:
    try:
        if kind == "role":
            aws.json("iam", "get-role", "--role-name", name)
        else:
            aws.json("iam", "get-policy", "--policy-arn", f"arn:aws:iam::{account}:policy/{name}")
        return True
    except AwsError as exc:
        if exc.code == "NoSuchEntity":
            return False
        raise


def iam_conflicts(aws: Aws, req: dict[str, Any], have: dict[str, Any]) -> list[str]:
    """IAM names are global: a base-stack name of this region already used by something that is NOT this region's
    base stack (e.g. the other region's) would make `setup --apply` fail or, worse, adopt nothing. Read-only."""
    out = []
    for logical, name in base_iam_names(aws.region).items():
        current = str((have.get(logical) or {}).get("PhysicalResourceId") or "")
        if current in (name, f"arn:aws:iam::{req['aws']['account_id']}:policy/{name}"):
            continue  # this base stack owns it
        kind = "policy" if logical == "HostPermissionsBoundary" else "role"
        if iam_exists(aws, kind, name, req["aws"]["account_id"]):
            out.append(f"{kind} {name} exists outside base stack {req['aws']['base_stack']} in {aws.region}")
    return out


def base_outputs_mismatch(region: str, outputs: dict[str, str]) -> list[str]:
    """The base stack's outputs must name THIS region's IAM resources (never the other region's)."""
    names = base_iam_names(region)
    wanted = {
        "CfnExecutionRoleArn": f":role/{names['CfnExecutionRole']}",
        "WatchdogRoleArn": f":role/{names['WatchdogRole']}",
        "HostPermissionsBoundaryArn": f":policy/{names['HostPermissionsBoundary']}",
    }
    return [
        f"{k}={outputs.get(k)} (expected …{suffix})"
        for k, suffix in wanted.items()
        if outputs.get(k) and not str(outputs[k]).endswith(suffix)
    ]


def base_stack_state(
    aws: Aws, req: dict[str, Any], instance_type: str | None = None, accept_types: list[str] | None = None
) -> dict[str, Any]:
    """Read-only, in the request's region. `ready` only if the base stack is complete, is in that region, has exactly
    the resources of validation-base.yaml (so no federated/CI role is left), no role of it trusts a federated
    principal, its outputs are there and name that region's IAM resources, its network is the request's, its
    instance type is `instance_type` (default: the request's first) or one of `accept_types` (the preflight of a
    capacity sequence: the run sets it to each attempt's type), and no IAM name it needs is taken by something else.
    The template body is compared too (fixed by `setup --apply`)."""
    name = req["aws"]["base_stack"]
    want = template_resources(BASE_TEMPLATE.read_text(encoding="utf-8"))
    state: dict[str, Any] = {
        "name": name,
        "region": aws.region,
        "parameters_wanted": base_parameters(req, instance_type),
        "iam_names": base_iam_names(aws.region),
    }
    stack = aws.stack(name)
    if stack is None:
        conflicts = iam_conflicts(aws, req, {})
        return state | {
            "status": "absent",
            "ready": False,
            "action": "create",
            "to_add": sorted(want),
            "iam_conflicts": conflicts,
        }
    status = str(stack.get("StackStatus"))
    stack_region = arn_region(str(stack.get("StackId", "")))
    outputs = aws.outputs(stack)
    current = {p["ParameterKey"]: p["ParameterValue"] for p in stack.get("Parameters", [])}
    summaries = aws.json("cloudformation", "list-stack-resources", "--stack-name", name).get(
        "StackResourceSummaries", []
    )
    have = {r["LogicalResourceId"]: r for r in summaries if r.get("ResourceStatus") != "DELETE_COMPLETE"}
    federated = {}
    for logical, r in have.items():
        if r.get("ResourceType") == "AWS::IAM::Role" and r.get("PhysicalResourceId"):
            role = aws.json("iam", "get-role", "--role-name", r["PhysicalResourceId"])["Role"]
            trust = federated_trust(role.get("AssumeRolePolicyDocument", {}))
            if trust:
                federated[logical] = {"role": r["PhysicalResourceId"], "trust": sorted(set(trust))}
    try:
        body = aws.json("cloudformation", "get-template", "--stack-name", name, "--template-stage", "Original")
        tbody = body.get("TemplateBody")
        template_matches = isinstance(tbody, str) and tbody.strip() == BASE_TEMPLATE.read_text(encoding="utf-8").strip()
    except AwsError:
        template_matches = False
    accepted = {"InstanceType": set(accept_types or [])}
    params_changed = sorted(
        k
        for k, v in state["parameters_wanted"].items()
        if current.get(k) != v and current.get(k) not in accepted.get(k, ())
    )
    state["instance_type"] = current.get("InstanceType")
    extra_params = sorted(set(current) - set(state["parameters_wanted"]))
    to_add = sorted(set(want) - set(have))
    to_remove = sorted(
        f"{lid} ({have[lid].get('ResourceType')} {have[lid].get('PhysicalResourceId')})"
        for lid in set(have) - set(want)
    )
    missing_outputs = [k for k in BASE_OUTPUTS if not outputs.get(k)]
    network = {"vpc_id": outputs.get("AllowedVpcId"), "subnet_id": outputs.get("AllowedSubnetId")}
    complete = status.endswith("_COMPLETE") and "ROLLBACK" not in status and not status.startswith("DELETE")
    wrong_region = [] if stack_region == aws.region else [f"StackId in {stack_region!r}"]
    wrong_region += base_outputs_mismatch(aws.region, outputs)
    conflicts = iam_conflicts(aws, req, have)
    ready = (
        complete
        and not to_add
        and not to_remove
        and not federated
        and not missing_outputs
        and not params_changed
        and not wrong_region
        and not conflicts
        and network == {"vpc_id": req["network"]["vpc_id"], "subnet_id": req["network"]["subnet_id"]}
    )
    changes = bool(to_add or to_remove or params_changed or extra_params or not template_matches)
    return state | {
        "status": status,
        "ready": ready,
        "action": "update" if changes else "none",
        "template_matches": template_matches,
        "parameters_changed": params_changed,
        "parameters_dropped": extra_params,
        "to_add": to_add,
        "to_remove": to_remove,
        "federated_trust": federated,
        "missing_outputs": missing_outputs,
        "region_mismatch": wrong_region,
        "iam_conflicts": conflicts,
        "network": network,
        "outputs": {k: outputs.get(k) for k in BASE_OUTPUTS},
    }


def base_not_ready(state: dict[str, Any]) -> str:
    why = []
    if state.get("status") == "absent":
        why.append("it does not exist")
    for key in ("to_add", "to_remove", "parameters_changed", "missing_outputs", "region_mismatch", "iam_conflicts"):
        if state.get(key):
            why.append(f"{key}={state[key]}")
    if state.get("federated_trust"):
        why.append(f"roles trusted by a federated principal (CI/OIDC) {state['federated_trust']}")
    if state.get("status") not in (None, "absent") and not str(state["status"]).endswith("_COMPLETE"):
        why.append(f"status {state['status']}")
    return (
        f"base stack {state['name']} is not ready ({'; '.join(why) or 'network differs: ' + str(state.get('network'))})"
        ": review `setup` and apply it with `setup --apply`"
    )


def check_network(aws: Aws, vpc_id: str, subnet_id: str, az: str, instance_type: str) -> dict[str, Any]:
    """Read-only, in the request's region: the VPC exists there, the subnet is in it and in the AZ (an AZ of that
    region), the instance type is offered there and the subnet has an active default route (the bootstrap downloads
    28.6 GB over HTTPS). VPC and subnet ids are regional: one of another region is not found. Raises Refused."""
    region = aws.region
    if not az_matches(region, az):
        raise Refused(f"Availability Zone {az} is not in the request's region {region}")
    hint = f"not found in {region} (VPC and subnet ids are regional: is it from another region?)"
    try:
        vpcs = aws.json("ec2", "describe-vpcs", "--vpc-ids", vpc_id).get("Vpcs")
    except AwsError as exc:
        if exc.code.startswith("InvalidVpcID"):
            raise Refused(f"VPC {vpc_id} {hint}") from exc
        raise
    if not vpcs:
        raise Refused(f"VPC {vpc_id} {hint}")
    try:
        subnets = aws.json("ec2", "describe-subnets", "--subnet-ids", subnet_id).get("Subnets", [])
    except AwsError as exc:
        if exc.code.startswith("InvalidSubnetID"):
            raise Refused(f"subnet {subnet_id} {hint}") from exc
        raise
    if not subnets:
        raise Refused(f"subnet {subnet_id} {hint}")
    sn = subnets[0]
    if sn.get("SubnetArn") and arn_region(sn["SubnetArn"]) != region:
        raise Refused(f"subnet {subnet_id} is in {arn_region(sn['SubnetArn'])}, the request says {region}")
    if sn.get("VpcId") != vpc_id or sn.get("AvailabilityZone") != az:
        raise Refused(
            f"subnet {subnet_id} is in {sn.get('VpcId')}/{sn.get('AvailabilityZone')}, the request says {vpc_id}/{az}"
        )
    if not type_offered(aws, instance_type, az):
        raise Refused(f"{instance_type} is not offered in {az}", "not_offered")
    rts = aws.json("ec2", "describe-route-tables", "--filters", f"Name=association.subnet-id,Values={subnet_id}").get(
        "RouteTables", []
    )
    if not rts:
        rts = aws.json(
            "ec2",
            "describe-route-tables",
            "--filters",
            f"Name=vpc-id,Values={vpc_id}",
            "Name=association.main,Values=true",
        ).get("RouteTables", [])
    default = [
        r
        for t in rts
        for r in t.get("Routes", [])
        if r.get("DestinationCidrBlock") == "0.0.0.0/0" and r.get("State", "active") == "active"
    ]
    via = "igw" if any(str(r.get("GatewayId", "")).startswith("igw-") for r in default) else ""
    via = via or ("nat" if any(r.get("NatGatewayId") for r in default) else "")
    if not via:
        raise Refused(f"subnet {subnet_id}: no active 0.0.0.0/0 route (bootstrap needs outbound HTTPS)")
    return {"region": region, "vpc_id": vpc_id, "subnet_id": subnet_id, "availability_zone": az, "outbound": via}


def type_offered(aws: Aws, instance_type: str, az: str) -> bool:
    """Read-only: EC2 offers `instance_type` in `az` (an offering is not capacity)."""
    offers = aws.json(
        "ec2",
        "describe-instance-type-offerings",
        "--location-type",
        "availability-zone",
        "--filters",
        f"Name=instance-type,Values={instance_type}",
        f"Name=location,Values={az}",
    ).get("InstanceTypeOfferings", [])
    return bool(offers)


def g_quota(aws: Aws, option: str = "on-demand") -> dict[str, Any]:
    """Read-only, in the request's region: the G and VT vCPU quota of the purchase option and what counts against it
    now: its instances (pending, running, stopping) and, for Spot, also the open requests."""
    quota = float(
        aws.json("service-quotas", "get-service-quota", "--service-code", "ec2", "--quota-code", G_QUOTA_CODES[option])[
            "Quota"
        ]["Value"]
    )
    res = aws.json(
        "ec2",
        "describe-instances",
        "--filters",
        "Name=instance-state-name,Values=pending,running,stopping",
        "Name=instance-type,Values=g*,vt*",
    )
    insts = [
        i
        for r in res.get("Reservations", [])
        for i in r.get("Instances", [])
        if (i.get("InstanceLifecycle") == "spot") == (option == "spot")
    ]
    used = [{"id": i["InstanceId"], "type": i["InstanceType"], "state": i["State"]["Name"]} for i in insts]
    vcpu_used = sum(
        int(i.get("CpuOptions", {}).get("CoreCount", 2)) * int(i.get("CpuOptions", {}).get("ThreadsPerCore", 2))
        for i in insts
    )
    if option == "spot":
        for sir in spot_requests(aws, "Name=state,Values=open"):
            itype = str(sir.get("LaunchSpecification", {}).get("InstanceType", ""))
            if itype.startswith(("g", "vt")):
                used.append({"id": sir["SpotInstanceRequestId"], "type": itype, "state": "open request"})
                vcpu_used += int(instance_types().get(itype, {}).get("vcpu", 8))
    return {
        "purchase_option": option,
        "g_vt_vcpu_quota": quota,
        "vcpu_in_use": vcpu_used,
        "vcpu_free": quota - vcpu_used,
        "instances_in_use": used,
    }


def require_quota(q: dict[str, Any], instance_type: str) -> None:
    vcpu = int(instance_types()[instance_type]["vcpu"])
    if q["vcpu_free"] < vcpu:
        raise Refused(
            f"quota: {q['g_vt_vcpu_quota']:g} vCPU of G/VT {q['purchase_option']} with {q['vcpu_in_use']} in use "
            f"({q['instances_in_use']}); {instance_type} needs {vcpu}: wait for the other run or raise the quota",
            "quota",
        )


def spot_requests(aws: Aws, *filters: str) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = aws.json("ec2", "describe-spot-instance-requests", "--filters", *filters).get(
        "SpotInstanceRequests", []
    )
    return found


def spot_prerequisites(aws: Aws, instance_type: str, az: str) -> dict[str, Any]:
    """Read-only: the service-linked role EC2 Spot needs (CloudFormation's execution role cannot create it) and the
    current Spot price in the zone. The price only informs: the launch is what confirms price and capacity."""
    try:
        aws.json("iam", "get-role", "--role-name", SPOT_ROLE)
    except AwsError as exc:
        if exc.code != "NoSuchEntity":
            raise
        raise Refused(
            f"Spot: the account has no {SPOT_ROLE} role; create it once with "
            "`aws iam create-service-linked-role --aws-service-name spot.amazonaws.com`",
            "spot_role",
        ) from exc
    history = aws.json(
        "ec2",
        "describe-spot-price-history",
        "--instance-types",
        instance_type,
        "--availability-zone",
        az,
        "--product-descriptions",
        "Linux/UNIX",
        "--start-time",
        iso(now()),
    ).get("SpotPriceHistory", [])
    return {"role": SPOT_ROLE, "spot_usd_per_hour_now": float(history[0]["SpotPrice"]) if history else None}


# EC2's answer when an Availability Zone has no capacity of a type, as CloudFormation reports it in the Host's event
CAPACITY_RE = re.compile(
    r"InsufficientInstanceCapacity|We currently do not have sufficient (?P<type>[a-z0-9]+\.[a-z0-9]+) capacity"
    r"(?: in the Availability Zone you requested \((?P<az>[a-z0-9-]+)\))?"
)


def capacity_rejection(failure: dict[str, Any], instance_type: str, az: str) -> tuple[bool, str]:
    """(True, reason) only when the failed creation is an EC2 launch rejected for lack of capacity of `instance_type`
    in `az`, as the stack's events (read by StackId) say: every CREATE_FAILED that is not a cancellation is the Host
    instance, each with EC2's capacity message for that type (and that AZ when it names one). Anything else (IAM,
    network, AMI, no events, a mix of causes, another type or AZ) is (False, why): never a reason to try another
    size."""
    if failure.get("events_error"):
        return False, f"the stack's events could not be read ({failure['events_error']})"
    causes = [
        e
        for e in failure.get("failed_events", [])
        if e.get("ResourceStatus") == "CREATE_FAILED"
        and "cancelled" not in str(e.get("ResourceStatusReason", "")).lower()
    ]
    if not causes:
        return False, "no CREATE_FAILED event with a cause"
    for ev in causes:
        reason = str(ev.get("ResourceStatusReason") or "")
        where = f"{ev.get('LogicalResourceId')} {ev.get('ResourceType')}"
        if ev.get("LogicalResourceId") != "Host" or ev.get("ResourceType") != "AWS::EC2::Instance":
            return False, f"{where} failed: {reason[:300]}"
        m = CAPACITY_RE.search(reason)
        if not m:
            return False, f"the Host failed for another reason: {reason[:300]}"
        if m.group("type") and m.group("type") != instance_type:
            return False, f"capacity message about {m.group('type')}, the attempt launched {instance_type}"
        if m.group("az") and m.group("az") != az:
            return False, f"capacity message about {m.group('az')}, the request's Availability Zone is {az}"
    return True, f"EC2 has no {instance_type} capacity in {az} (Host CREATE_FAILED, confirmed by the stack's events)"


# Other explicit answers of EC2 to a launch that another moment can solve, as CloudFormation reports them
REJECTIONS = (
    ("capacity", re.compile(r"There is no Spot capacity available that matches your request", re.I)),
    ("spot_price", re.compile(r"SpotMaxPriceTooLow|Spot request price .{0,80} is (?:lower|less) than", re.I)),
    (
        "quota",
        re.compile(
            r"VcpuLimitExceeded|requested more vCPU capacity than your current vCPU limit"
            r"|MaxSpotInstanceCountExceeded|Max spot instance count exceeded",
            re.I,
        ),
    ),
    ("throttling", re.compile(r"RequestLimitExceeded|Request limit exceeded|Rate exceeded|Throttling", re.I)),
)


def launch_rejection(failure: dict[str, Any], instance_type: str, az: str) -> dict[str, Any]:
    """Why EC2 did not launch the Host, from the stack's events: kind capacity | spot_price | quota | throttling, with
    `confirmed` true only when every cause is the Host's and all have the same kind. Anything else is kind None: an
    unexpected failure."""
    confirmed, why = capacity_rejection(failure, instance_type, az)
    if confirmed:
        return {"kind": "capacity", "confirmed": True, "reason": why}
    causes = [
        e
        for e in failure.get("failed_events", [])
        if e.get("ResourceStatus") == "CREATE_FAILED"
        and "cancelled" not in str(e.get("ResourceStatusReason", "")).lower()
    ]
    kinds = set()
    for ev in causes:
        host = ev.get("LogicalResourceId") == "Host" and ev.get("ResourceType") == "AWS::EC2::Instance"
        reason = str(ev.get("ResourceStatusReason") or "")
        kinds.add(next((k for k, rx in REJECTIONS if rx.search(reason)), None) if host else None)
    if failure.get("events_error") or len(kinds) != 1 or None in kinds:
        return {"kind": None, "confirmed": False, "reason": why}
    reason = str(causes[0].get("ResourceStatusReason"))[:300]
    return {"kind": kinds.pop(), "confirmed": True, "reason": f"EC2 rejected {instance_type} in {az}: {reason}"}


def poll_s() -> float:
    return float(os.environ.get("CCE_POLL_S", "15"))


def wait_for(what: str, fn: Any, timeout: float, *, deadline: float | None = None) -> Any:
    """Call fn() until it returns a truthy value; a ValidationFailed it raises stops the wait."""
    end = time.monotonic() + timeout
    if deadline is not None:
        end = min(end, time.monotonic() + max(0.0, deadline - now()))
    while True:
        value = fn()
        if value:
            return value
        if time.monotonic() >= end:
            raise ValidationFailed(f"timed out waiting for {what} ({timeout:.0f}s)")
        time.sleep(poll_s())


# --- local inputs: parity ZIP, tools, checkout ---------------------------------------------------------------------


def check_parity_zip(par: dict[str, Any]) -> dict[str, Any]:
    """Read-only: the local results ZIP exists, matches its SHA-256 (if the request pins one), has only safe member
    paths and contains CAWbase_benchmark_v1.1/ and corrida_nocturna/. Raises Refused otherwise."""
    zpath = Path(par["zip_path"]).expanduser()
    if not zpath.is_file():
        raise Refused(f"parity ZIP not found: {zpath}")
    if inside_checkout(zpath):
        raise Refused("parity ZIP inside the checkout: keep it outside Git")
    got = sha256_file(zpath)
    if par.get("sha256") and got != par["sha256"]:
        raise Refused(f"parity ZIP sha256 {got} does not match the request")
    try:
        with zipfile.ZipFile(zpath) as zf:
            names = zf.namelist()
    except zipfile.BadZipFile as exc:
        raise Refused(f"parity ZIP is not a ZIP: {exc}") from exc
    for name in names:
        parts = Path(name).parts
        if name.startswith("/") or ".." in parts:
            raise Refused(f"parity ZIP: unsafe path {name!r}")
    dirs = {str(Path(n).parent) if not n.endswith("/") else n.rstrip("/") for n in names}
    candidates = {""} | {str(Path(d).parent) for d in dirs if Path(d).name == "CAWbase_benchmark_v1.1"}
    for cand in sorted(candidates, key=len):
        prefix = f"{cand}/" if cand and cand != "." else ""
        if all(
            any(n.startswith(f"{prefix}{sub}/") for n in names)
            for sub in ("CAWbase_benchmark_v1.1", "corrida_nocturna")
        ):
            return {"file": zpath.name, "sha256": got, "package_dir": prefix.rstrip("/")}
    raise Refused("parity ZIP: no directory with CAWbase_benchmark_v1.1/ and corrida_nocturna/")


def check_thresholds(ev: dict[str, Any]) -> dict[str, Any]:
    """Read-only: the A09-2 thresholds are the pinned file, outside the checkout, and who approved them is explicit."""
    path = Path(ev["thresholds_path"]).expanduser()
    if not path.is_file():
        raise Refused(f"evaluation thresholds not found: {path}")
    if inside_checkout(path):
        raise Refused("evaluation thresholds inside the checkout: copy them outside Git")
    got = sha256_file(path)
    if got != ev["thresholds_sha256"]:
        raise Refused(f"evaluation thresholds sha256 {got} does not match the request")
    try:
        approved = json.loads(path.read_text(encoding="utf-8")).get("approved_by_user") is True
    except (ValueError, AttributeError) as exc:
        raise Refused(f"evaluation thresholds are not a JSON object: {exc}") from exc
    return {"file": path.name, "sha256": got, "approved_by_user": approved}


def local_tools(aws: Aws, python: str) -> dict[str, str]:
    def version(argv: list[str]) -> str:
        try:
            r = subprocess.run(argv, capture_output=True, text=True, env=aws.env, timeout=60, check=False)
            return (
                (r.stdout or r.stderr).strip().splitlines()[0]
                if (r.stdout or r.stderr).strip()
                else f"exit {r.returncode}"
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return f"missing: {exc}"

    return {
        "aws": version([aws.bin, "--version"]),
        "session-manager-plugin": version(["session-manager-plugin", "--version"]),
        "python": version([python, "--version"]),
    }


def checkout_commit() -> dict[str, Any]:
    def git(*args: str) -> str:
        r = subprocess.run(["git", "-C", str(REPO), *args], capture_output=True, text=True, check=False)
        return r.stdout.strip() if r.returncode == 0 else ""

    return {"commit": git("rev-parse", "HEAD"), "dirty": bool(git("status", "--porcelain", "--untracked-files=no"))}


# --- the run ----------------------------------------------------------------------------------------------------


class Run:
    def __init__(
        self,
        req: dict[str, Any],
        ev: Path,
        workdir: Path | None = None,
        python: str | None = None,
        profile: str | None = None,
    ) -> None:
        self.req = req
        self.ev = ev.resolve()
        self.workdir = (workdir or ev.parent / f"{ev.name}-work").resolve()
        self.python = python or sys.executable
        self.region: str = req["aws"]["region"]  # the single source of the region
        self.option: str = purchase_option(req)
        self.spot: bool = self.option == "spot"
        self.aws = Aws(profile, region=self.region)
        self.id: str = req["id"]
        self.stack_name: str = req["stack"]["name"]
        self.stack_id: str | None = None  # learned from CreateStack (or the reused stack): events survive a deletion
        self.ledger = LEDGER_PREFIX + self.id
        self.key_param = f"{API_KEY_PREFIX}{self.stack_name}/api-key"
        self.schedule = f"cce-a09-{self.id}"
        self.t0 = now()
        self.deadline = self.t0 + req["limits"]["max_runtime_minutes"] * 60
        self.access: dict[str, str] = {}  # outputs of the base stack
        self.identity: dict[str, Any] = {}
        self.iid: str | None = None
        self.key_file = self.workdir / "secrets" / "api-key"
        # the instance types in launch order: one, or the declared capacity sequence (primary, then alternative)
        self.types: list[str] = request_types(req)
        self.itype: str = self.types[0]  # the type of the current attempt
        self.attempts: list[dict[str, Any]] = []  # one summary per launched attempt (evidence: attempts/<n>-<type>/)
        self.attempt: dict[str, Any] = {}
        self.alternative: dict[str, Any] | None = None  # what happened to the alternative of a capacity sequence
        self.base_switched = False  # the run changed the base stack's InstanceType (restored at the end)
        self.planned: list[dict[str, Any]] = []  # the preflight's plan of each attempt (prices, quota, budget)
        self.record: dict[str, Any] = {
            "id": self.id,
            "region": self.region,
            "stack": self.stack_name,
            "after_run": req["stack"]["after_run"],
            "purchase_option": self.option,
            "instance_types": self.types,
            "attempts": self.attempts,
        }
        self.parity_pkg: Path | None = None
        self.eval_python = os.environ.get("CCE_EVAL_PYTHON", str(REPO / ".venv" / "bin" / "python"))
        self.token = secrets.token_hex(16)

    # --- small utilities ---

    def host_cmd(self, name: str) -> str:
        return os.environ.get(f"CCE_CI_HOST_{name}_CMD", HOST_CMDS[name])

    def on_host(self, command: str, timeout: int = 120) -> str:
        assert self.iid
        r = subprocess.run(
            [str(SSM_RUN), self.iid, command, str(timeout)],
            capture_output=True,
            text=True,
            env={**self.aws.env, "CCE_AWS_BIN": self.aws.bin},
            timeout=timeout + 180,
            check=False,
        )
        if r.returncode != 0:
            raise ValidationFailed(f"SSM command failed (exit {r.returncode}): {r.stderr.strip()[-300:]}")
        return r.stdout

    def ledger_update(self, **fields: Any) -> None:
        """Best effort: the claim record says how far the run got (never blocks the cleanup)."""
        try:
            current = json.loads(self.aws.get_param(self.ledger) or "{}")
            if current.get("run_id") != self.record.get("run_id"):
                return  # another run's claim is never touched
            current.update(fields, updated_at=iso(now()))
            path = self.workdir / "ledger.json"
            path.write_text(json.dumps(current, separators=(",", ":")), encoding="utf-8")
            self.aws.put_param(self.ledger, path, overwrite=True)
        except Exception as exc:  # noqa: BLE001 - recorded only
            log(f"ledger update failed: {exc}")

    # --- 0. preflight (read-only: nothing is created) ---

    def preflight(self) -> dict[str, Any]:
        req, net, target = self.req, self.req["network"], aws_target(self.region, self.types[0])
        pre: dict[str, Any] = {"region": self.region, "target": target, "instance_types": self.types, "checks": {}}
        checks = pre["checks"]
        if inside_checkout(self.ev) or inside_checkout(self.workdir):
            raise Refused("evidence and work directories must be outside the repository checkout")
        if self.aws.region != self.region:
            raise Refused(f"the AWS session is bound to {self.aws.region}, the request says {self.region}")
        # who we are, before anything else touches AWS: CLI and boto3 agree, the request's region and account
        self.identity = pre["identity"] = verify_identity(self.aws, self.python, req["aws"]["account_id"])
        checks["identity"] = True
        if self.aws.get_param(self.ledger) is not None:
            raise Duplicate(self.ledger)  # first: a retry reports the earlier claim, whatever changed since
        stale = subprocess.run([sys.executable, str(BUILD_TEMPLATE), "--check"], capture_output=True, text=True)
        if stale.returncode != 0:
            raise Refused(f"cloudformation.yaml is stale: {stale.stderr.strip()}")
        pre["template_sha256"] = sha256_file(TEMPLATE)
        checks["template_up_to_date"] = True
        # base stack (setup): execution role, host boundary, watchdog and the network the roles were scoped to
        # (a capacity sequence accepts the base stack at any of its types: the run sets each attempt's type)
        accept = self.types if len(self.types) > 1 else None
        base = pre["base_stack"] = base_stack_state(self.aws, req, accept_types=accept)
        if not base["ready"]:
            raise Refused(base_not_ready(base))
        self.access = {k: str(v) for k, v in base["outputs"].items()}
        checks["base_stack"] = True
        checks["network_matches_base_stack"] = True
        # quota (not capacity): the first type must fit in the free vCPU of G/VT now; the alternative is planned below
        q = pre["quota"] = g_quota(self.aws, self.option)
        require_quota(q, target["instance_type"])
        checks["quota"] = True
        pre["network"] = check_network(
            self.aws, net["vpc_id"], net["subnet_id"], net["availability_zone"], target["instance_type"]
        )
        if pre["network"]["outbound"] == "igw" and not net["assign_public_ip"]:
            raise Refused("subnet routes through an internet gateway: assign_public_ip must be true for egress")
        checks["instance_type_offered"] = checks["network"] = True
        # AMI pinned or resolved now in the request's region (recorded): the DLAMI with the NVIDIA driver. AMI ids
        # are regional: a pinned id of another region is not found here
        ami = self.req["ami"]
        if ami == "resolve-latest":
            ami = self.aws.json("ssm", "get-parameter", "--name", AMI_PARAM)["Parameter"]["Value"]
        try:
            images = self.aws.json("ec2", "describe-images", "--image-ids", ami).get("Images", [])
        except AwsError as exc:
            if exc.code.startswith("InvalidAMIID"):
                raise Refused(f"AMI {ami} not found in {self.region} (AMI ids are regional)") from exc
            raise
        if not images:
            raise Refused(f"AMI {ami} not found in {self.region} (AMI ids are regional)")
        img = images[0]
        # DescribeImages names the owner alias `ImageOwnerAlias` (there is no `OwnerAlias` field)
        fields = ("ImageId", "Name", "ImageOwnerAlias", "OwnerId", "Public", "State", "Architecture", "CreationDate")
        pre["ami"] = {k: img.get(k) for k in fields} | {"region": self.region}
        if not (
            img.get("State") == "available"
            and img.get("ImageOwnerAlias") == "amazon"
            and AMI_NAME in str(img.get("Name"))
            and img.get("Architecture") == "x86_64"
        ):
            raise Refused(f"AMI {ami} is not an available Amazon '{AMI_NAME}' x86_64 image: {pre['ami']}")
        self.record["ami"] = ami
        checks["ami"] = True
        # the stack, as the request says
        stack = self.aws.stack(self.stack_name)
        mode = req["stack"]["mode"]
        if mode == "create" and stack:
            raise Refused(f"stack {self.stack_name} exists ({stack['StackStatus']}); use a new name or mode reuse")
        if mode == "reuse":
            if not stack or stack.get("StackStatus") not in ("CREATE_COMPLETE", "UPDATE_COMPLETE"):
                raise Refused(f"stack {self.stack_name} does not exist or is not complete: nothing to reuse")
            if arn_region(str(stack.get("StackId"))) != self.region:
                raise Refused(f"stack {self.stack_name} ({stack.get('StackId')}) is not in {self.region}")
            tags = {t["Key"]: t["Value"] for t in stack.get("Tags", [])}
            if tags.get("cce:template-sha256") != pre["template_sha256"]:
                raise Refused("stack was created from another cloudformation.yaml: reuse needs the same template")
            owner = owner_record(self.aws, self.stack_name)
            iid = self.aws.outputs(stack).get("InstanceId", "")
            if not owner or owner.get("stack_id") != stack.get("StackId") or owner.get("instance_id") != iid:
                raise Refused(
                    f"stack {self.stack_name} has no matching ownership record ({OWNER_PREFIX}{self.stack_name}): "
                    "only a stack created by a validation request can be adopted with mode reuse"
                )
            stack_type = {p["ParameterKey"]: p["ParameterValue"] for p in stack.get("Parameters", [])}.get(
                "InstanceType"
            )
            if stack_type != self.itype:
                raise Refused(
                    f"stack {self.stack_name} runs {stack_type}, the request says aws.instance_type {self.itype}"
                )
            pre["adopt_from"] = {k: owner.get(k) for k in ("owner_id", "stack_id", "instance_id")}
            state = self.aws.instance_state(iid)
            if state != "stopped":
                raise Refused(f"reused instance {iid} must be stopped (found {state})")
            if self.aws.get_param(self.key_param) is None:
                raise Refused(f"API key parameter {self.key_param} missing for the reused stack")
        checks["stack"] = mode
        # cost ceiling at the regional Linux on-demand price, checked against AWS, and the local tools
        pre["price"] = verify_price(self.aws, target["instance_type"])
        pre["worst_case_instance_usd"] = worst_case_usd(req, pre["price"]["usd_per_hour_used"])
        if pre["worst_case_instance_usd"] > req["authorization"]["max_spend_usd"]:
            raise Refused(
                f"spend ceiling: worst case {pre['worst_case_instance_usd']} USD in {self.region} exceeds "
                f"authorization.max_spend_usd {req['authorization']['max_spend_usd']}"
            )
        checks["price"] = True
        pre["purchase_option"] = self.option
        if self.spot:
            if not base.get("template_matches"):  # its roles must allow the launch template and the termination
                raise Refused(
                    f"Spot: base stack {base['name']} was deployed from another validation-base.yaml: "
                    "apply it with `setup --apply`"
                )
            pre["spot"] = spot_prerequisites(self.aws, target["instance_type"], net["availability_zone"])
            pre["spot"]["max_usd_per_hour"] = hourly_ceiling(pre["price"]["usd_per_hour_used"], "spot")
            checks["spot"] = True
        pre["attempts"] = self.planned = self.plan_attempts(pre)
        pre["tools"] = local_tools(self.aws, self.python)
        if shutil.which("session-manager-plugin") is None:
            raise Refused("session-manager-plugin is not installed on this machine (needed for the SSM tunnel)")
        checks["local_tools"] = True
        if req.get("parity"):
            pre["parity"] = {"status": "configured", **check_parity_zip(req["parity"])}
        else:
            pre["parity"] = {"status": "pending", "reason": "no parity ZIP given (parity.zip_path or --parity-zip)"}
        if req.get("evaluation"):
            pre["evaluation"] = {"status": "configured", **check_thresholds(req["evaluation"])}
        return pre

    def plan_attempts(self, pre: dict[str, Any]) -> list[dict[str, Any]]:
        """Read-only: order, quota, regional price and estimated worst case of each attempt. The first one was already
        enforced by the preflight (it refuses otherwise); an alternative can be `blocked` (quota, offering, price or
        budget) without refusing the run: before launching it the run checks the quota, the time and the remaining
        budget again."""
        az, budget = self.req["network"]["availability_zone"], self.req["authorization"]["max_spend_usd"]
        out = []
        for n, itype in enumerate(self.types, 1):
            vcpu = int(instance_types()[itype]["vcpu"])
            att: dict[str, Any] = {"order": n, "instance_type": itype, "vcpu": vcpu}
            att["launch"] = "first" if n == 1 else "only after a confirmed EC2 capacity rejection of the previous type"
            blocked: list[str] = []
            price: dict[str, Any] | None = pre["price"] if n == 1 else None
            if n > 1:
                if not type_offered(self.aws, itype, az):
                    blocked.append(f"offering: {itype} is not offered in {az}")
                try:
                    price = verify_price(self.aws, itype)
                except Refused as exc:
                    blocked.append(f"price: {exc}")
            free = pre["quota"]["vcpu_free"]
            att["quota"] = {"vcpu_free": free, "vcpu_needed": vcpu, "enough_now": free >= vcpu}
            if free < vcpu:
                blocked.append(
                    f"quota: {free:g} vCPU of G/VT free ({pre['quota']['g_vt_vcpu_quota']:g} quota, "
                    f"{pre['quota']['vcpu_in_use']} in use); {itype} needs {vcpu}"
                )
            if price:
                att["price"] = price
                att["worst_case_usd"] = worst_case_usd(self.req, price["usd_per_hour_used"], itype)
                if att["worst_case_usd"] > budget:
                    blocked.append(f"budget: worst case {att['worst_case_usd']} USD > max_spend_usd {budget}")
            att["status"] = "blocked" if blocked else "ready"
            att["blocked"] = blocked
            if n > 1:
                att["rechecked_before_launch"] = ["quota", "time limit", "remaining budget (with the watchdog margin)"]
            out.append(att)
        return out

    def unpack_parity(self) -> Path:
        """The optional results ZIP (outside Git), verified again and unpacked in the work directory, outside the
        evidence. Done after the preflight and before the claim: a mismatch refuses the run before anything exists."""
        info = check_parity_zip(self.req["parity"])
        zpath = Path(self.req["parity"]["zip_path"]).expanduser()
        out = self.workdir / "parity" / "unpacked"
        with zipfile.ZipFile(zpath) as zf:
            zf.extractall(out)  # noqa: S202 - every member path was checked by check_parity_zip
        pkg = out / info["package_dir"] if info["package_dir"] else out
        if self.req.get("evaluation"):  # the interpreter has the engine and the benchmark is the pinned one
            argv = [self.eval_python, "-c", "import cawbase_content_engine.protection.types, aiosqlite"]
            for cmd in (argv, [self.eval_python, str(EVALUATE), "inventory", "--bench", str(pkg)]):
                try:
                    r = subprocess.run(cmd, capture_output=True, text=True, timeout=120, check=False)
                except OSError as exc:
                    raise Refused(f"evaluation: no interpreter with the engine ({exc}); run `uv sync` first") from exc
                if r.returncode != 0:
                    raise Refused(f"evaluation: {r.stderr.strip()[-300:]}")
        return pkg

    # --- claim ---

    def claim(self) -> None:
        ctx = {
            "id": self.id,
            "region": self.region,
            "stack": self.stack_name,
            "run_id": f"local-{int(self.t0)}-{os.getpid()}",
            "operator": self.identity.get("arn", ""),
            "checkout": checkout_commit(),
            "claimed_at": iso(self.t0),
            "status": "claimed",
            "mode": self.req["stack"]["mode"],
            "token": self.token,  # tags what this claim creates; ownership is checked against it
        }
        self.record["run_id"] = ctx["run_id"]
        path = self.workdir / "ledger.json"
        path.write_text(json.dumps(ctx, separators=(",", ":")), encoding="utf-8")
        try:
            self.aws.put_param(self.ledger, path, overwrite=False)  # atomic: fails if the id was ever claimed
        except AwsError as exc:
            if exc.code == "ParameterAlreadyExists":
                raise Duplicate(self.ledger) from exc
            raise
        save(self.ev, "claim.json", ctx)
        log(f"request {self.id} claimed ({self.ledger})")

    # --- ownership ---

    def write_owner(self, **fields: Any) -> None:
        """The stack's ownership record: this claim (id + token) owns it. Written BEFORE CreateStack (create) or at
        adoption (reuse, overwriting the previous owner), then completed with the stack and instance ids."""
        current = owner_record(self.aws, self.stack_name) or {}
        if current.get("owner_id") != self.id or current.get("token") != self.token:
            current = {"stack_name": self.stack_name, "stack_id": None, "instance_id": None}
        current.update(fields, owner_id=self.id, token=self.token, updated_at=iso(now()))
        path = self.workdir / "owner.json"
        path.write_text(json.dumps(current, separators=(",", ":")), encoding="utf-8")
        self.aws.put_param(OWNER_PREFIX + self.stack_name, path, overwrite=True)
        self.record["owner"] = {k: v for k, v in current.items() if k != "token"}

    # --- A. provisioning: stack, watchdog, bootstrap, first load, instance stopped ---

    def api_key(self) -> None:
        self.key_file.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if self.req["stack"]["mode"] == "reuse":
            value = self.aws.get_param(self.key_param, decrypt=True) or ""
        else:
            value = secrets.token_hex(32)
        fd = os.open(self.key_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as fh:
            fh.write(value + "\n")
        if self.req["stack"]["mode"] == "create":
            self.aws.put_param(self.key_param, self.key_file, secure=True, overwrite=True)  # never printed
        self.record["api_key_parameter"] = self.key_param

    def create_stack(self, pre: dict[str, Any]) -> None:
        net = self.req["network"]
        params = {
            "VpcId": net["vpc_id"],
            "SubnetId": net["subnet_id"],
            "AvailabilityZone": net["availability_zone"],
            "AssignPublicIp": "true" if net["assign_public_ip"] else "false",
            "ClientSecurityGroupId": net["client_security_group_id"],
            "ClientCidr": net["client_cidr"],
            "ImageId": self.record["ami"],
            "InstanceType": self.itype,  # the attempt's type: the base stack's execution role may launch only it
            "PurchaseOption": self.option,
            "SpotMaxPrice": f"{hourly_ceiling(self.attempt_price(), 'spot'):.4f}" if self.spot else "",
            "ServerProfile": self.req["validation"].get("server_profile", "reference-8k-1slot"),
            "ApiKeyParameterName": self.key_param,
            "HostPermissionsBoundaryArn": self.access["HostPermissionsBoundaryArn"],
            # the AWS-side stop is created by CloudFormation with the instance: no local process in between
            "WatchdogStart": schedule_date(self.deadline + WATCHDOG_GRACE_MIN * 60),
            "WatchdogEnd": schedule_date(self.deadline + WATCHDOG_GRACE_MIN * 60 + WATCHDOG_WINDOW_H * 3600),
            "WatchdogRoleArn": self.access["WatchdogRoleArn"],
            "WatchdogScheduleGroup": self.access["WatchdogScheduleGroup"],
        }
        tags = {
            "cce:claim-token": self.token,
            "cce:validation-id": self.id,
            "cce:template-sha256": pre["template_sha256"],
            "cce:after-run": self.req["stack"]["after_run"],
            "cce:instance-type": self.itype,
            "cce:purchase-option": self.option,  # on the instance too: the watchdog may terminate only Spot ones
        }
        self.record["stack_parameters"] = params
        wd = {
            "kind": "in_stack",
            "name": f"{self.stack_name}-watchdog",
            "group": params["WatchdogScheduleGroup"],
            "first_stop_at": params["WatchdogStart"],
            "until": params["WatchdogEnd"],
            "every_minutes": WATCHDOG_RATE_MIN,
            "action": "terminate" if self.spot else "stop",
        }
        self.record["watchdog"] = wd
        save(self.ev, "watchdog.json", wd)
        # before CreateStack: a lost process leaves a record to clean by. A later attempt resets the ids of the
        # previous (deleted) stack, so a lost process finds the new stack by its claim-token tag
        self.write_owner(created_by=self.id, stack_id=None, instance_id=None, instance_type=self.itype)
        with signals_deferred():
            out = self.aws.json(
                "cloudformation",
                "create-stack",
                "--stack-name",
                self.stack_name,
                "--template-body",
                f"file://{TEMPLATE}",
                "--capabilities",
                "CAPABILITY_IAM",
                "--role-arn",
                self.access["CfnExecutionRoleArn"],
                "--on-failure",
                "DELETE",
                "--client-request-token",  # a repeated request of this attempt never creates a second stack
                f"{self.token}-{self.attempt.get('order', 1)}",
                "--parameters",
                json.dumps([{"ParameterKey": k, "ParameterValue": v} for k, v in params.items()]),
                "--tags",
                json.dumps([{"Key": k, "Value": v} for k, v in tags.items()]),
                own_session=True,
            )
            self.record["timeline"]["create_stack"] = now()
            self.stack_id = str(out.get("StackId") or "") or None
            self.record["stack_id"] = self.stack_id
            if self.stack_id and self.alternative and self.attempt["order"] > 1:
                self.alternative["status"] = "launched"
            self.write_owner(stack_id=self.stack_id)
        if self.stack_id and arn_region(self.stack_id) != self.region:
            raise ValidationFailed(f"stack {self.stack_id} was created outside {self.region}")
        log(
            f"stack {self.stack_name} requested ({self.stack_id}): {self.option} {self.itype} in "
            f"{self.req['network']['availability_zone']}"
        )

    @property
    def stack_ref(self) -> str:
        """The StackId once known (it still resolves after the stack was deleted), else the name."""
        return self.stack_id or self.stack_name

    def stack_failed(self, stack: dict[str, Any] | None) -> None:
        """If the stack failed (rollback, failure, deletion), record WHY from its events and raise. The events are read
        by StackId: with --on-failure DELETE the stack is gone by name (`DELETE_COMPLETE []` was all one could see)."""
        if stack is None and self.stack_id:
            stack = self.aws.stack_any(self.stack_id)  # DELETE_COMPLETE included
        status = str(stack.get("StackStatus")) if stack else "DELETE_COMPLETE"
        if stack is not None and not ("ROLLBACK" in status or "FAILED" in status or status.startswith("DELETE")):
            return
        failure: dict[str, Any] = {"status": status, "stack_ref": self.stack_ref}
        if stack and stack.get("StackStatusReason"):
            failure["status_reason"] = stack["StackStatusReason"]
        try:
            events = self.aws.stack_events(self.stack_ref)
            save(self.ev, "stack-events.json", {"stack_ref": self.stack_ref, "events": events})
            save(self.attempt_dir, "stack-events.json", {"stack_ref": self.stack_ref, "events": events})
            failed = [e for e in events if "FAILED" in str(e.get("ResourceStatus"))]
            causes = [e for e in failed if "cancelled" not in str(e.get("ResourceStatusReason", "")).lower()]
            failure["failed_events"] = failed[:20]
            failure["root_cause"] = causes[0] if causes else (failed[0] if failed else None)
        except AwsError as exc:
            failure["events_error"] = str(exc)
            failure["failed_events"] = []
            failure["root_cause"] = None
        self.record["stack_failure"] = failure
        cause = failure["root_cause"]
        why = (
            f"{cause['LogicalResourceId']} {cause['ResourceStatus']}: {cause.get('ResourceStatusReason')}"
            if cause
            else f"no failed event found ({failure.get('events_error', 'see stack-events.json')})"
        )
        raise StackCreationFailed(f"stack {self.stack_name} ({self.itype}): {status}; {why}", failure)

    def host_id(self) -> str | None:
        try:
            res = self.aws.json(
                "cloudformation",
                "describe-stack-resource",
                "--stack-name",
                self.stack_ref,
                "--logical-resource-id",
                "Host",
            )
        except AwsError:
            res = {}
        pid = str(res.get("StackResourceDetail", {}).get("PhysicalResourceId") or "")
        if pid.startswith("i-"):
            return pid
        # CloudFormation can return the failed Host resource without a physical ID.
        self.stack_failed(self.aws.stack_any(self.stack_ref))
        return None

    def arm_watchdog(self) -> None:
        """A recurring stop of THIS instance, run by EventBridge Scheduler in AWS from the run's time limit on: it
        does not depend on this process. The cleanup deletes it only after it verified the instance stopped."""
        assert self.iid
        start = self.deadline + WATCHDOG_GRACE_MIN * 60
        end = start + WATCHDOG_WINDOW_H * 3600
        target = {
            "Arn": "arn:aws:scheduler:::aws-sdk:ec2:stopInstances",
            "RoleArn": self.access["WatchdogRoleArn"],
            "Input": json.dumps({"InstanceIds": [self.iid]}),
            "RetryPolicy": {"MaximumRetryAttempts": 5, "MaximumEventAgeInSeconds": 3600},
        }
        self.aws.raw(
            "scheduler",
            "create-schedule",
            "--name",
            self.schedule,
            "--group-name",
            self.access["WatchdogScheduleGroup"],
            "--schedule-expression",
            f"rate({WATCHDOG_RATE_MIN} minutes)",
            "--schedule-expression-timezone",
            "UTC",
            "--start-date",
            schedule_date(start),
            "--end-date",
            schedule_date(end),
            "--flexible-time-window",
            json.dumps({"Mode": "OFF"}),
            "--target",
            json.dumps(target),
            "--action-after-completion",
            "DELETE",
        )
        wd: dict[str, Any] = {"kind": "runner", "name": self.schedule, "group": self.access["WatchdogScheduleGroup"]}
        wd |= {
            "instance_id": self.iid,
            "first_stop_at": schedule_date(start),
            "until": schedule_date(end),
            "every_minutes": WATCHDOG_RATE_MIN,
        }
        self.record["watchdog"] = wd
        save(self.ev, "watchdog.json", wd)
        log(f"watchdog armed in AWS: stop {self.iid} every {WATCHDOG_RATE_MIN} min from {iso(start)}")

    # --- Spot: what EC2 launched and whether it took it back ---

    def launch_accepted(self) -> None:
        """EC2 accepted the launch: recorded with the purchase option EC2 reports, which must be the requested one."""
        inst = self.aws.instance(str(self.iid)) or {}
        rec = {
            "instance_id": self.iid,
            "instance_type": self.itype,
            "availability_zone": self.req["network"]["availability_zone"],
            "purchase_option": self.option,
            "lifecycle": inst.get("InstanceLifecycle", "on-demand") if inst else None,  # not visible yet
            "spot_request_id": inst.get("SpotInstanceRequestId"),
            "accepted_at": iso(now()),
        }
        self.record["launch"] = rec
        save(self.ev, "launch.json", rec)
        if inst and (rec["lifecycle"] == "spot") != self.spot:
            raise ValidationFailed(f"EC2 launched {self.iid} as {rec['lifecycle']}, the request says {self.option}")
        log(
            f"{LAUNCH_ACCEPTED}: {self.iid}, {self.option} {self.itype} in {rec['availability_zone']}"
            + (f" ({rec['spot_request_id']})" if self.spot else "")
        )

    def spot_state(self) -> dict[str, Any]:
        """Read-only: the instance and its Spot request, and what they say about an interruption."""
        inst = self.aws.instance(str(self.iid)) or {}
        rid = inst.get("SpotInstanceRequestId") or self.record.get("launch", {}).get("spot_request_id")
        found = spot_requests(self.aws, f"Name=spot-instance-request-id,Values={rid}") if rid else []
        status = found[0].get("Status", {}) if found else {}
        rec = {
            "instance_id": self.iid,
            "instance_state": inst.get("State", {}).get("Name", "absent"),
            "state_reason": inst.get("StateReason", {}).get("Code"),
            "spot_request_id": rid,
            "request_status": status.get("Code"),
            "request_message": status.get("Message"),
            "checked_at": iso(now()),
        }
        rec["announced"] = rec["request_status"] == SPOT_WARNED
        rec["interrupted"] = (
            rec["request_status"] in SPOT_INTERRUPTED or rec["state_reason"] == "Server.SpotInstanceTermination"
        )
        return rec

    def check_interruption(self) -> None:
        """While waiting on a Spot Instance: stop waiting as soon as EC2 says it took it back (or will)."""
        if not (self.spot and self.iid):
            return
        try:
            rec = self.spot_state()
        except (AwsError, subprocess.TimeoutExpired) as exc:
            if transient(exc):
                return  # asked again at the next poll
            raise
        if rec["interrupted"] or rec["announced"]:
            raise SpotInterrupted(f"Spot interruption of {self.iid}: {rec['request_status'] or rec['state_reason']}")

    def verify_interruption(self) -> dict[str, Any] | None:
        """After a failure on Spot, before the cleanup touches anything: was it an interruption? An announced one is
        awaited (EC2 gives two minutes). `verified` only with EC2's own reason and the instance gone; None when the
        instance shows no sign of it."""
        if not (self.spot and self.iid):
            return None
        end = time.monotonic() + SPOT_INTERRUPTION_WAIT_S
        try:
            while True:
                rec = self.spot_state()
                going = rec["instance_state"] in ("shutting-down", "terminated", "absent")
                rec["verified"] = bool(rec["interrupted"] and going)
                if rec["verified"] or not (rec["announced"] or rec["interrupted"] or going):
                    return rec if rec["verified"] else None
                if time.monotonic() >= end:
                    return rec
                time.sleep(poll_s())
        except (AwsError, subprocess.TimeoutExpired) as exc:
            return {"instance_id": self.iid, "verified": False, "error": str(exc)}

    def bootstrap_done(self) -> bool:
        self.check_interruption()
        text = self.on_host(self.host_cmd("BOOTSTRAP"), timeout=60)
        (self.ev / "bootstrap.log").write_text(text, encoding="utf-8")
        if BOOT_DONE in text:
            return True
        status = self.on_host(self.host_cmd("CLOUD_INIT"), timeout=60)
        if re.search(r"status:\s*(error|degraded)", status):
            (self.ev / "cloud-init-status.txt").write_text(status, encoding="utf-8")
            last = (text.strip().splitlines() or ["no bootstrap.log"])[-1]
            raise ValidationFailed(f"bootstrap failed on the host: {last[:600]}; {status.strip()[-300:]}")
        return False

    def server_healthy(self) -> bool:
        self.check_interruption()
        service = self.on_host(self.host_cmd("SERVICE"), timeout=60).strip()
        if service in ("failed",):
            raise ValidationFailed("cce-inference.service failed after the bootstrap")
        return service == "active" and self.on_host(self.host_cmd("HEALTH"), timeout=60).strip() == "200"

    def provision(self, pre: dict[str, Any]) -> None:
        tl: dict[str, float] = {}
        self.record["timeline"] = tl
        boot_timeout = self.req["limits"]["bootstrap_timeout_minutes"] * 60
        self.api_key()
        if self.req["stack"]["mode"] == "reuse":
            stack = self.aws.stack(self.stack_name)
            assert stack
            self.stack_id = str(stack["StackId"])
            self.iid = self.aws.outputs(stack)["InstanceId"]
            prev = owner_record(self.aws, self.stack_name) or {}
            # explicit adoption: from now on this claim owns the stack; an older request's retry preserves it
            self.write_owner(stack_id=stack["StackId"], instance_id=self.iid, adopted_from=prev.get("owner_id"))
            self.arm_watchdog()  # the instance is stopped: armed before anything can start it
            save(self.ev, "provision.json", self.record)
            return
        self.create_stack(pre)
        self.ledger_update(status="provisioning", instance_type=self.itype, attempt=self.attempt.get("order", 1))
        self.iid = wait_for("the instance of the stack", self.host_id, 1200, deadline=self.deadline)
        tl["instance_created"] = now()
        self.write_owner(instance_id=self.iid)
        self.launch_accepted()

        def complete() -> bool:
            self.check_interruption()
            stack = self.aws.stack(self.stack_ref)
            if stack and stack.get("StackStatus") == "CREATE_COMPLETE":
                self.record["outputs"] = self.aws.outputs(stack)
                return True
            if not stack or not str(stack.get("StackStatus")).endswith("_IN_PROGRESS"):
                self.stack_failed(stack)
            return False

        wait_for("CREATE_COMPLETE", complete, 1800, deadline=self.deadline)
        tl["stack_complete"] = now()
        # evidence: the schedule CloudFormation created with the instance targets exactly this instance
        wd = self.record["watchdog"]
        sched = self.aws.json("scheduler", "get-schedule", "--name", wd["name"], "--group-name", wd["group"])
        target = json.loads(sched.get("Target", sched.get("target", {})).get("Input", "{}"))
        wd["targets"] = target.get("InstanceIds")
        if wd["targets"] != [self.iid]:
            raise ValidationFailed(f"in-stack watchdog does not target {self.iid}: {sched}")
        save(self.ev, "watchdog.json", wd)

        def ssm_online() -> bool:
            self.check_interruption()
            info = self.aws.json(
                "ssm", "describe-instance-information", "--filters", f"Key=InstanceIds,Values={self.iid}"
            ).get("InstanceInformationList", [])
            return bool(info) and info[0].get("PingStatus") == "Online"

        wait_for("SSM agent online", ssm_online, boot_timeout, deadline=self.deadline)
        tl["ssm_online"] = now()
        try:
            self.first_load(tl, boot_timeout)
        except SpotInterrupted:
            raise  # the instance is leaving: nothing to diagnose on it
        except ValidationFailed as exc:
            self.save_gpu_diagnostic(str(exc))  # the cleanup deletes the host
            raise
        if self.spot:  # a one-time Spot Instance cannot be stopped: the validation starts with it running
            save(self.ev, "provision.json", self.record)
            log(f"step A done: {self.iid} bootstrapped, first load verified on the GPU (Spot: left running)")
            return
        # the validation starts from `stopped` (gpu-validation.py refuses anything else)
        self.aws.raw("ec2", "stop-instances", "--instance-ids", self.iid)
        wait_for("instance stopped", lambda: self.aws.instance_state(str(self.iid)) == "stopped", 900)
        tl["stopped_for_validation"] = now()
        save(self.ev, "provision.json", self.record)
        log(f"step A done: {self.iid} bootstrapped, first load verified on the GPU, instance stopped")

    def gpu_evidence(self, mode: str, timeout: int = 60) -> str:
        return self.on_host(f"{HOST_SRC}/bench/gpu-evidence.sh {mode}", timeout=timeout)

    def save_gpu_diagnostic(self, why: str) -> None:
        """gpu-diagnostic.txt, best effort: the failure that asked for it and the cleanup go on without it."""
        offload = self.record.get("first_load_gpu_offload")
        try:
            text = gpu_validation_module().gpu_diagnostic(why, offload, lambda m: self.gpu_evidence(m, 120))
            (self.ev / "gpu-diagnostic.txt").write_text(text, encoding="utf-8")
            log("GPU diagnostic saved before the cleanup: gpu-diagnostic.txt")
        except Exception as exc:  # noqa: BLE001 - recorded only
            log(f"GPU diagnostic not saved: {exc}")

    def first_load(self, tl: dict[str, float], boot_timeout: float) -> None:
        """The bootstrap, the server healthy and its first load proven to be on the GPU."""
        wait_for("bootstrap (download, SHA-256, units)", self.bootstrap_done, boot_timeout, deadline=self.deadline)
        tl["bootstrap_done"] = now()
        wait_for("first load of the model (/health 200)", self.server_healthy, boot_timeout, deadline=self.deadline)
        tl["first_load_healthy"] = now()
        (self.ev / "cloud-init-status.txt").write_text(self.on_host(self.host_cmd("CLOUD_INIT")), encoding="utf-8")
        (self.ev / "bootstrap-server-journal.log").write_text(self.gpu_evidence("log"), encoding="utf-8")
        offload = gpu_validation_module().gpu_offload(self.gpu_evidence("loads"))
        save(self.ev, "bootstrap-gpu-offload.json", offload)
        self.record["first_load_gpu_offload"] = offload
        if not offload["all_layers_on_gpu"]:
            raise ValidationFailed(f"first load not proven on the GPU: {offload['status']}: {offload['reason']}")

    # --- A'. attempts: the declared capacity sequence (primary, then alternative) or the single type ---

    @property
    def attempt_dir(self) -> Path:
        """attempts/<n>-<type>/: what belongs to one attempt (its stack events, base stack switch, pre-launch checks,
        provisioning record and cleanup), apart from the other attempt's."""
        return self.ev / "attempts" / f"{self.attempt.get('order', 1)}-{self.itype}"

    def start_attempt(self, n: int, itype: str) -> None:
        self.itype = itype
        self.attempt = {"order": n, "instance_type": itype, "started_at": iso(now())}
        self.attempts.append(self.attempt)
        self.stack_id = self.iid = None
        for key in ("stack_failure", "outputs", "first_load_gpu_offload", "stack_id", "stack_parameters", "watchdog"):
            self.record.pop(key, None)
        self.record |= {"instance_type": itype, "attempt": n}
        self.attempt_dir.mkdir(parents=True, exist_ok=True)
        if len(self.types) > 1:
            log(f"attempt {n}/{len(self.types)}: {itype} in {self.req['network']['availability_zone']}")

    def end_attempt(self) -> None:
        self.attempt |= {"ended_at": iso(now()), "stack_id": self.stack_id, "instance_id": self.iid}
        self.attempt["timeline"] = dict(self.record.get("timeline", {}))
        save(self.attempt_dir, "provision.json", {k: v for k, v in self.record.items() if k != "attempts"})

    def provision_attempts(self, pre: dict[str, Any]) -> None:
        """Step A for each type in order, at most once each. The next type is launched ONLY when the previous
        creation was an EC2 launch rejected for lack of capacity (confirmed by the stack's events, read by StackId),
        that attempt is verified clean (stack deleted, no instance or volume left), and the quota, the run's time
        limit and its remaining budget (watchdog margin included; never reset) still allow it. Any other failure
        stops the run (the cleanup of the run follows, as for a single type)."""
        az = self.req["network"]["availability_zone"]
        for n, itype in enumerate(self.types, 1):
            self.start_attempt(n, itype)
            try:
                if len(self.types) > 1:
                    self.ensure_base_type(itype)
                if n > 1:
                    blocked = self.alternative_blocked(n, itype, pre)
                    if blocked:
                        raise ValidationFailed(f"alternative {itype} omitted: {'; '.join(blocked)}")
                self.provision(pre)
                self.attempt["result"] = "provisioned"
                return
            except StackCreationFailed as exc:
                self.attempt["result"] = "creation_failed"
                self.attempt["failure"] = {k: exc.failure.get(k) for k in ("status", "status_reason", "root_cause")}
                self.attempt["launch_rejection"] = launch_rejection(exc.failure, itype, az)
                if n == len(self.types):
                    raise
                nxt = self.types[n]
                capacity, why = capacity_rejection(exc.failure, itype, az)
                self.attempt["capacity_rejection"] = {"confirmed": capacity, "reason": why}
                if not capacity:
                    self.alternative = {
                        "instance_type": nxt,
                        "status": "omitted",
                        "reason": f"not a capacity rejection: {why}",
                    }
                    raise
                final = self.clean_failed_attempt()  # raises when not verified: the alternative is not launched
                capacity, why = capacity_rejection(final, itype, az)  # confirmed again on the final events
                self.attempt["capacity_rejection"] = {"confirmed": capacity, "reason": why}
                if not capacity:
                    self.alternative = {
                        "instance_type": nxt,
                        "status": "omitted",
                        "reason": f"not a capacity rejection: {why}",
                    }
                    raise
                blocked = self.alternative_blocked(n + 1, nxt, pre)
                if blocked:
                    self.alternative = {"instance_type": nxt, "status": "omitted", "reason": "; ".join(blocked)}
                    raise ValidationFailed(f"{exc}; alternative {nxt} omitted: {'; '.join(blocked)}") from exc
                self.alternative = {"instance_type": nxt, "status": "not_launched", "after": f"{itype}: {why}"}
                log(f"{itype} rejected for capacity in {az}; attempt {n} verified clean: preparing {nxt}")
            except BaseException as exc:
                self.attempt.setdefault("result", f"failed: {exc}"[:300])
                if n > 1 and self.alternative and self.alternative["status"] == "not_launched":
                    self.alternative.update(status="omitted", reason=str(exc)[:400])
                if n < len(self.types) and self.alternative is None:
                    self.alternative = {
                        "instance_type": self.types[n],
                        "status": "omitted",
                        "reason": f"{itype} did not fail for capacity at its launch: {exc}"[:400],
                    }
                raise
            finally:
                self.end_attempt()

    def clean_failed_attempt(self) -> dict[str, Any]:
        """Before another attempt: the failed stack (deleted by --on-failure DELETE) must reach DELETE_COMPLETE by its
        StackId, no instance or volume of it may be left in any state but terminated, and its name must be free. Its
        final events and this verification are saved in the attempt's directory. Returns the failure as the final
        events show it; raises ValidationFailed when the cleanup is not verified."""
        sid, n = self.stack_id, self.attempt["order"]
        rec: dict[str, Any] = {"attempt": n, "instance_type": self.itype, "stack_id": sid}
        errors: list[str] = []
        final: dict[str, Any] = {"events_error": "StackId unknown"}
        if not sid:
            errors.append("StackId unknown: the attempt's stack cannot be verified")
        else:

            def settled() -> str | bool:
                s = self.aws.stack_any(sid)
                st = str(s.get("StackStatus")) if s else "absent"
                return False if st.endswith("_IN_PROGRESS") else st

            try:
                rec["stack_status"] = wait_for(f"deletion of {sid}", settled, 1800, deadline=self.deadline)
            except ValidationFailed as exc:
                rec["stack_status"] = f"not settled: {exc}"
            if rec["stack_status"] != "DELETE_COMPLETE":
                errors.append(f"stack {sid}: {rec['stack_status']} (expected DELETE_COMPLETE)")
            try:
                events = self.aws.stack_events(sid)
                save(self.attempt_dir, "stack-events.json", {"stack_ref": sid, "events": events})
                final = {"failed_events": [e for e in events if "FAILED" in str(e.get("ResourceStatus"))]}
                deletes = [e for e in final["failed_events"] if e.get("ResourceStatus") == "DELETE_FAILED"]
                if deletes:
                    errors.append(f"deletion failures: {[e.get('LogicalResourceId') for e in deletes]}")
            except AwsError as exc:
                final = {"events_error": str(exc)}
                errors.append(f"events not readable: {exc}")
            tag = f"Name=tag:aws:cloudformation:stack-id,Values={sid}"
            res = self.aws.json("ec2", "describe-instances", "--filters", tag)
            insts = [i for r in res.get("Reservations", []) for i in r.get("Instances", [])]
            rec["instances"] = [{"id": i["InstanceId"], "state": i["State"]["Name"]} for i in insts]
            left = [i for i in rec["instances"] if i["state"] != "terminated"]
            if left:
                errors.append(f"instances of the attempt left: {left}")
            vols = self.aws.json("ec2", "describe-volumes", "--filters", tag).get("Volumes", [])
            rec["volumes_left"] = [v["VolumeId"] for v in vols]
            if vols:
                errors.append(f"volumes of the attempt left: {rec['volumes_left']}")
            other = self.aws.stack(self.stack_name)
            if other is not None:
                errors.append(f"stack name {self.stack_name} is taken ({other.get('StackId')})")
        tl = self.record.get("timeline", {})
        if tl.get("create_stack"):  # conservative: as if the instance had been billed from CreateStack until now
            price = float(self.attempt_price())
            self.attempt["charged_usd_upper_bound"] = round(price * (now() - tl["create_stack"]) / 3600, 4)
        rec["errors"] = errors
        rec["outcome"] = "verified" if not errors else "FAILED"
        rec["verified_at"] = iso(now())
        save(self.attempt_dir, "cleanup.json", rec)
        self.attempt["cleanup"] = rec["outcome"]
        if errors:
            self.alternative = {
                "instance_type": self.types[n],
                "status": "omitted",
                "reason": f"cleanup of attempt {n} ({self.itype}) not verified",
            }
            raise ValidationFailed(f"cleanup of attempt {n} ({self.itype}) not verified: {'; '.join(errors)}")
        log(f"attempt {n} ({self.itype}) verified clean: stack DELETE_COMPLETE, no instance, no volume")
        return final

    def attempt_price(self, itype: str | None = None) -> float:
        """USD/h of a type in the request's region: the one the preflight verified, else the manifest's."""
        itype = itype or self.itype
        for att in self.planned:
            if att["instance_type"] == itype and att.get("price"):
                return float(att["price"]["usd_per_hour_used"])
        return float(aws_target(self.region, itype)["usd_per_hour"])

    def alternative_blocked(self, n: int, itype: str, pre: dict[str, Any]) -> list[str]:
        """Read-only, right before launching the alternative: what the plan found blocking it for good (offering,
        price), then the G/VT quota now (its vCPU free), the run's time limit (bootstrap, minimum validation and the
        cleanup reserve must fit before it) and the remaining budget: what the earlier attempts may have cost (upper
        bound) plus the alternative running until the watchdog's first stop after the SAME time limit must stay within
        max_spend_usd. Saved as attempts/<n>-<type>/precheck.json."""
        planned = next(a for a in pre["attempts"] if a["instance_type"] == itype)
        blocked = [b for b in planned["blocked"] if not b.startswith(("quota:", "budget:"))]
        rec: dict[str, Any] = {"attempt": n, "instance_type": itype, "checked_at": iso(now())}
        vcpu = int(instance_types()[itype]["vcpu"])
        q = rec["quota"] = g_quota(self.aws, self.option)
        if q["vcpu_free"] < vcpu:
            blocked.append(
                f"quota: {q['vcpu_free']:g} vCPU of G/VT free ({q['g_vt_vcpu_quota']:g} quota, {q['vcpu_in_use']} "
                f"in use); {itype} needs {vcpu}"
            )
        left = self.deadline - now()
        need = self.req["limits"]["bootstrap_timeout_minutes"] * 60 + MIN_VALIDATION_S + CLEANUP_RESERVE_S
        rec["time"] = {"deadline": iso(self.deadline), "seconds_left": round(left), "seconds_needed": need}
        if left < need:
            blocked.append(
                f"time: {left / 60:.0f} min left until the run's limit, {itype} needs {need / 60:.0f} "
                "(bootstrap, validation, cleanup)"
            )
        budget = float(self.req["authorization"]["max_spend_usd"])
        spent = round(sum(float(a.get("charged_usd_upper_bound", 0)) for a in self.attempts), 4)
        until = self.deadline + (WATCHDOG_GRACE_MIN + WATCHDOG_RATE_MIN) * 60
        price = (planned.get("price") or {}).get("usd_per_hour_used")
        worst = round(float(price) * max(0.0, until - now()) / 3600, 2) if price else None
        rec["budget"] = {
            "max_spend_usd": budget,
            "earlier_attempts_usd_upper_bound": spent,
            "remaining_usd": round(budget - spent, 2),
            "usd_per_hour": price,
            "worst_case_until": iso(until),
            "worst_case_usd": worst,
        }
        if worst is None:
            blocked.append(f"budget: no verified price of {itype}")
        elif spent + worst > budget:
            blocked.append(
                f"budget: {worst} USD worst case of {itype} until the watchdog ({iso(until)}) + {spent} USD of the "
                f"earlier attempts > max_spend_usd {budget}"
            )
        rec["blocked"] = blocked
        rec["decision"] = "launch" if not blocked else "omit"
        save(self.ev / "attempts" / f"{n}-{itype}", "precheck.json", rec)
        return blocked

    def ensure_base_type(self, itype: str) -> None:
        """The base stack's execution role may launch only one instance type: before an attempt of a capacity
        sequence it must be the attempt's. If not, `cloudformation deploy` of the same template with the request's
        network and that type (as `setup --apply` does), then the change is VERIFIED (ready, type) before launching.
        Recorded as attempts/<n>-<type>/base-stack.json."""
        state = base_stack_state(self.aws, self.req, instance_type=itype)
        rec: dict[str, Any] = {"instance_type": itype, "before": state.get("instance_type")}
        self.attempt["base_stack"] = rec
        if state["ready"] and state.get("instance_type") == itype:
            rec["change"] = "none"
            save(self.attempt_dir, "base-stack.json", rec)
            return
        self.base_switched = True  # before the change: a lost process leaves it in the claim, `cleanup` restores it
        self.ledger_update(base_switched=True)
        try:
            rec["deploy"] = deploy_base(self.aws, self.req, itype)
        except AwsError as exc:
            rec["change"] = f"FAILED: {exc}"
            save(self.attempt_dir, "base-stack.json", rec)
            raise ValidationFailed(f"base stack switch to {itype} failed: {exc}") from exc
        after = base_stack_state(self.aws, self.req, instance_type=itype)
        rec["after"] = {k: after.get(k) for k in ("status", "ready", "instance_type", "parameters_changed")}
        rec["change"] = "verified" if after["ready"] and after.get("instance_type") == itype else "NOT VERIFIED"
        save(self.attempt_dir, "base-stack.json", rec)
        if rec["change"] != "verified":
            raise ValidationFailed(f"base stack switch to {itype} not verified: {base_not_ready(after)}")
        self.access = {k: str(v) for k, v in after["outputs"].items()}
        settle = float(os.environ.get("CCE_IAM_SETTLE_S", "30"))  # IAM is eventually consistent
        log(f"base stack {after['name']}: execution role now limited to {itype} (verified); waiting {settle:.0f}s")
        time.sleep(settle)

    def restore_base_type(self, cleanup_ok: bool) -> str:
        """After the run: back to the request's first type (the state `setup --apply` leaves), only once the cleanup
        was verified; otherwise the claim keeps `base_switched` and a verified `cleanup` restores it."""
        if not cleanup_ok:
            return f"skipped: cleanup not verified; a verified `cleanup` restores {self.types[0]}"
        result = restore_base(self.aws, self.req)
        if result.startswith("verified"):
            self.ledger_update(base_switched=False)
        return result

    def attempts_outcome(self, validation: Any) -> dict[str, Any]:
        """The summary of the attempts: the type provisioned (and validated), each attempt apart, and for a capacity
        sequence what happened to the alternative and why."""
        done = next((a for a in self.attempts if a.get("result") == "provisioned"), None)
        keys = (
            "order",
            "instance_type",
            "result",
            "stack_id",
            "capacity_rejection",
            "launch_rejection",
            "cleanup",
            "cleanup_run",
            "charged_usd_upper_bound",
        )
        out: dict[str, Any] = {
            "instance_types": self.types,
            "instance_type": done["instance_type"] if done else None,
            "validated_instance_type": done["instance_type"] if done and validation == "validated" else None,
            "attempts": [{k: a[k] for k in keys if k in a} for a in self.attempts],
        }
        if len(self.types) > 1:
            if self.alternative:
                out["alternative"] = self.alternative
            elif done and done["order"] == 1:
                out["alternative"] = {
                    "instance_type": self.types[1],
                    "status": "not_needed",
                    "reason": f"{self.types[0]} was launched",
                }
            else:
                out["alternative"] = {
                    "instance_type": self.types[1],
                    "status": "not_launched",
                    "reason": "the run stopped before the first attempt's launch was decided",
                }
        return out

    # --- B. validation through gpu-validation.py ---

    def controller_config(self) -> Path:
        assert self.iid
        tpl = Path(os.environ.get("CCE_CI_CONTROLLER_TEMPLATE", str(CONTROLLER_EXAMPLE))).read_text(encoding="utf-8")
        state = self.workdir / f"controller-state-{self.id}.db"  # fresh per request
        values = {
            "db_path": str(state),
            "base_url": f"http://127.0.0.1:{self.tunnel_port}",
            "api_key_file": str(self.key_file),
            "instance_id": self.iid,
            "region": self.region,
            "profile": "",  # the standard chain of the environment this process passes on (AWS_PROFILE, SSO, keys)
        }
        out = []
        for line in tpl.splitlines():
            key = line.split("=", 1)[0].strip()
            out.append(f"{key} = {json.dumps(values[key])}" if "=" in line and key in values else line)
        cfg = self.workdir / "controller.toml"
        cfg.write_text("\n".join(out) + "\n", encoding="utf-8")
        shutil.copy(cfg, self.ev / "controller.toml")  # paths only, no secret
        return cfg

    tunnel_port = 18080

    def gpu_validation(self) -> int:
        cfg = self.controller_config()
        val = self.req["validation"]
        out = self.ev / "gpu-validation"
        argv = [
            self.python,
            str(GPU_VALIDATION),
            "--config",
            str(cfg),
            "--instance-id",
            str(self.iid),
            "--key-file",
            str(self.key_file),
            "--evidence",
            str(out),
            "--tunnel-port",
            str(self.tunnel_port),
            "--base-url",
            f"http://127.0.0.1:{self.tunnel_port}",
            "--profiles",
            " ".join(val.get("profiles", DEFAULT_PROFILES)),
            "--purchase-option",
            self.option,
        ]
        if "requests" in val:
            argv += ["--requests", str(val["requests"])]
        if "prompt_tokens" in val:
            argv += ["--prompt-tokens", str(val["prompt_tokens"])]
        if self.parity_pkg:
            argv += ["--parity-pkg", str(self.parity_pkg)]
        budget = self.deadline - now() - CLEANUP_RESERVE_S
        if budget < 600:
            raise ValidationFailed(f"no time left for the validation ({budget:.0f}s within max_runtime_minutes)")
        if self.req.get("evaluation"):
            ev = self.req["evaluation"]
            argv += ["--eval-thresholds", str(Path(ev["thresholds_path"]).expanduser())]
            argv += ["--eval-python", self.eval_python, "--eval-deadline", str(int(budget - EVAL_MARGIN_S))]
            argv += ["--eval-reps", str(ev.get("reps", 3)), "--eval-long", str(ev.get("long", 3))]
        env = {**self.aws.env, "CCE_PYTHON": self.python, "CCE_AWS_BIN": self.aws.bin}
        log(f"step B: gpu-validation.py (budget {budget / 60:.0f} min)")
        with open(self.ev / "gpu-validation.log", "wb") as fh:
            p = subprocess.Popen(argv, stdout=fh, stderr=subprocess.STDOUT, env=env)
            try:
                return self.wait_validation(p, budget)
            except SpotInterrupted:
                p.send_signal(signal.SIGTERM)
                try:
                    p.wait(timeout=900)
                except subprocess.TimeoutExpired:
                    p.kill()
                raise
            except subprocess.TimeoutExpired:
                log("gpu-validation.py exceeded its budget: SIGTERM (its own cleanup stops the instance)")
                p.send_signal(signal.SIGTERM)
                try:
                    p.wait(timeout=900)
                except subprocess.TimeoutExpired:
                    p.kill()
                return 124
            except Interrupted:
                p.send_signal(signal.SIGTERM)
                try:
                    p.wait(timeout=600)
                except subprocess.TimeoutExpired:
                    p.kill()
                raise

    def wait_validation(self, p: subprocess.Popen[bytes], budget: float) -> int:
        """gpu-validation.py's exit status; raises TimeoutExpired after `budget`, or SpotInterrupted meanwhile."""
        if not self.spot:
            return p.wait(timeout=budget)
        end = time.monotonic() + budget
        while True:
            left = end - time.monotonic()
            try:
                return p.wait(timeout=max(0.0, min(left, poll_s())))
            except subprocess.TimeoutExpired:
                if left <= 0:
                    raise
            self.check_interruption()

    def final_rejection(self) -> dict[str, Any]:
        """The rejected launch classified again on the stack's FINAL events (the cleanup has finished)."""
        try:
            events = self.aws.stack_events(self.stack_ref)
            failure: dict[str, Any] = {"failed_events": [e for e in events if "FAILED" in str(e.get("ResourceStatus"))]}
        except (AwsError, subprocess.TimeoutExpired) as exc:
            failure = {"events_error": str(exc), "failed_events": []}
        return launch_rejection(failure, self.itype, self.req["network"]["availability_zone"])

    def parity_status(self) -> dict[str, Any]:
        if not self.req.get("parity"):
            return {
                "status": "pending",
                "reason": "parity ZIP not configured in the request: Q8_0 quality with the reference methodology "
                "(AC-A09-1-19 quality, AC-A09-1-26) stays pending; the run gives the rest of the evidence",
            }
        dirs = sorted((self.ev / "gpu-validation").glob("parity-*"))
        summaries = {
            d.name: json.loads((d / "summary.json").read_text()) for d in dirs if (d / "summary.json").exists()
        }
        return {"status": "ran" if summaries else "not_run", "summaries": summaries}

    def evaluation_status(self, steps: dict[str, Any]) -> dict[str, Any]:
        if not self.req.get("evaluation"):
            return {"status": "not_configured"}
        done = steps.get("evaluation") or {}
        return {"status": (done.get("evaluacion") or {}).get("status", "not_run"), **done}

    # --- the whole run ---

    def main(self) -> int:
        self.ev.mkdir(parents=True, exist_ok=True)
        self.workdir.mkdir(parents=True, exist_ok=True)
        save(self.ev, "request.json", self.req)
        outcome: dict[str, Any] = {
            "id": self.id,
            "region": self.region,
            "stack": self.stack_name,
            "after_run": self.req["stack"]["after_run"],
            "purchase_option": self.option,
        }
        try:
            pre = self.preflight()
            if self.req.get("parity"):
                self.parity_pkg = self.unpack_parity()  # local only; before the claim
        except Duplicate:
            dup = json.loads(self.aws.get_param(self.ledger) or "{}")
            save(self.ev, "duplicate.json", {"ledger": self.ledger, "claim": dup})
            outcome |= {"validation": "not_run_duplicate", "exit": 3, "claimed_by": dup, "cleanup_in_run": "not_run"}
            save(self.ev, "outcome.json", outcome)
            print(
                f"DUPLICATE: request {self.id} was already claimed by {dup.get('run_id')} "
                f"(status {dup.get('status')}): no new spend. Use a new id to run again; "
                "`cleanup` re-verifies the old run's resources.",
                file=sys.stderr,
            )
            report(self.ev, outcome)
            return 3
        except (Refused, AwsError, subprocess.TimeoutExpired) as exc:
            save(self.ev, "preflight.json", {"refused": str(exc), "identity": self.identity or None})
            outcome |= {"validation": "refused", "exit": 2, "reason": str(exc), "cleanup_in_run": "not_needed"}
            outcome["refusal"] = "transient" if transient(exc) else getattr(exc, "code", "") or "error"
            save(self.ev, "outcome.json", outcome)
            print(f"REFUSED (nothing claimed or created): {exc}", file=sys.stderr)
            report(self.ev, outcome)
            return 2
        except KeyboardInterrupt:
            outcome |= {"validation": "interrupted before any write", "exit": 130, "cleanup_in_run": "not_needed"}
            save(self.ev, "outcome.json", outcome)
            report(self.ev, outcome)
            return 130
        save(self.ev, "preflight.json", pre)
        for sig in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
            signal.signal(sig, _raise_interrupted)
        code = 1
        try:
            self.claim()
            self.provision_attempts(pre)
            self.ledger_update(status="validating", instance_id=self.iid, instance_type=self.itype)
            rc = self.gpu_validation()
            code = {0: 0, 130: 130}.get(rc, 1)
            outcome["gpu_validation_exit"] = rc
            outcome["validation"] = {0: "validated", 130: "interrupted"}.get(rc, "failed")
        except Duplicate:
            outcome |= {"validation": "not_run_duplicate"}
            code = 3
        except Interrupted as exc:
            outcome["validation"] = f"interrupted: {exc}"
            code = 130
        except Exception as exc:  # noqa: BLE001 - recorded; the cleanup below still runs
            outcome["validation"] = f"failed: {exc}"
            print(f"FAILED: {exc}", file=sys.stderr)
            code = 1
            if self.stack_id is None and transient(exc):  # AWS never accepted the stack, for a transient reason
                outcome["launch_rejection"] = {"kind": "transient", "confirmed": True, "reason": str(exc)[:400]}
        finally:
            for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
                signal.signal(sig, signal.SIG_IGN)  # never abort the cleanup half-way
            if code == 1:
                interruption = self.verify_interruption()
                if interruption:
                    outcome["interruption"] = interruption
                    save(self.ev, "interruption.json", interruption)
                if interruption and interruption["verified"]:
                    why = interruption["request_status"] or interruption["state_reason"]
                    outcome["validation"] = f"incomplete: Spot interruption ({why})"
            save(self.ev, "provision.json", self.record)
            if "gpu_validation_exit" in outcome:  # durable before the cleanup, which can take long and be cut off
                keys = ("gpu_validation_exit", "validation", "interruption")
                done = {k: outcome.get(k) for k in keys} | {"launch": self.record.get("launch")}
                save(self.ev, "validation.json", done)
            if code != 3:
                cleaned = Cleanup(self.req, self.ev, aws=self.aws).main(name="cleanup-run.json")
                outcome["cleanup_in_run"] = "verified" if cleaned == 0 else "FAILED"
                if self.attempts and (self.ev / "cleanup-run.json").exists():
                    # the run's cleanup is the last attempt's; if that attempt already had its own (verified before an
                    # alternative, and not verified), the run's retry is kept beside it
                    last = self.attempts[-1]
                    own = "cleanup" in last
                    last["cleanup_run" if own else "cleanup"] = outcome["cleanup_in_run"]
                    target = "cleanup-run.json" if own else "cleanup.json"
                    shutil.copy(self.ev / "cleanup-run.json", self.attempt_dir / target)
                if self.base_switched:
                    outcome["base_stack_restore"] = self.restore_base_type(cleaned == 0)
            if self.attempts and self.attempts[-1].get("result") == "creation_failed":
                outcome["launch_rejection"] = self.final_rejection()
            outcome["launch"] = self.record.get("launch")
            outcome |= self.attempts_outcome(outcome.get("validation"))
            save(self.ev, "attempts.json", {k: outcome.get(k) for k in ATTEMPT_KEYS})
            outcome["parity"] = self.parity_status()
            outcome["evaluation"] = self.evaluation_status({})
            summary = self.ev / "gpu-validation" / "summary.json"
            if summary.exists():
                gv = json.loads(summary.read_text())
                outcome["gpu_validation"] = {
                    k: gv.get(k)
                    for k in ("outcome", "exit", "verdicts", "escalation", "profile", "final", "not_covered")
                }
                outcome["gpu_offload"] = gv.get("steps", {}).get("gpu_offload")
                outcome["evaluation"] = self.evaluation_status(gv.get("steps", {}))
            outcome["exit"] = code
            if code != 3:
                self.ledger_update(status=str(outcome.get("validation"))[:200], cleanup=outcome.get("cleanup_in_run"))
            withhold(self.ev, self.workdir / "withheld")
            save(self.ev, "outcome.json", outcome)
            redact(self.ev, [self.key_file])
        report(self.ev, outcome)
        # the cleanup decides the exit status when it failed: resources may still be there
        return 5 if outcome.get("cleanup_in_run") == "FAILED" else code


ATTEMPT_KEYS = (
    "instance_types",
    "instance_type",
    "validated_instance_type",
    "attempts",
    "alternative",
    "base_stack_restore",
)


def report(ev: Path, outcome: dict[str, Any]) -> None:
    """The two results, apart: the validation (tests) and the cleanup; and which instance type got there."""
    clean_file = ev / "cleanup-run.json"
    clean = json.loads(clean_file.read_text()) if clean_file.exists() else {}
    lines = [
        f"== A09-1 AWS validation {outcome.get('id')} "
        f"({outcome.get('region')}, stack {outcome.get('stack')}, after_run {outcome.get('after_run')})",
        f"   VALIDATION (tests): {outcome.get('validation')} (exit {outcome.get('exit')})",
        f"   CLEANUP:            {outcome.get('cleanup_in_run')}"
        + (f" instance={clean.get('instance')} stack={clean.get('stack_status')}" if clean else ""),
        f"   PARITY:             {(outcome.get('parity') or {}).get('status', 'pending')}",
        f"   PURCHASE OPTION:    {outcome.get('purchase_option')}",
    ]
    quality = outcome.get("evaluation") or {}
    if quality.get("status", "not_configured") != "not_configured":
        verdict = (quality.get("evaluacion") or {}).get("verdict", "no verdict")
        lines.insert(4, f"   A09-2 EVALUATION:   {quality['status']}: {verdict}")
    for item in (outcome.get("gpu_validation") or {}).get("not_covered") or []:
        lines.append(f"   NOT COVERED:        {item}")
    if (outcome.get("launch_rejection") or {}).get("confirmed"):
        rejection = outcome["launch_rejection"]
        lines.append(f"   LAUNCH REJECTED:    {rejection['kind']}: {rejection['reason']}"[:400])
    if outcome.get("attempts"):
        tried = " -> ".join(f"{a['instance_type']}: {a.get('result')}" for a in outcome["attempts"])
        lines.append(
            f"   INSTANCE TYPE:      {outcome.get('instance_type') or 'none provisioned'}"
            f" (validated: {outcome.get('validated_instance_type') or 'none'}; {tried})"
        )
    alt = outcome.get("alternative")
    if alt:
        why = alt.get("reason") or alt.get("after", "")
        lines.append(f"   ALTERNATIVE:        {alt['instance_type']} {alt['status']}: {why}"[:400])
    if outcome.get("base_stack_restore"):
        lines.append(f"   BASE STACK TYPE:    restore {outcome['base_stack_restore']}")
    lines.append(f"   evidence:           {ev}")
    if outcome.get("cleanup_in_run") == "FAILED":
        lines.append("   CLEANUP FAILED: repeat `a09-aws-validation cleanup --request …` (the AWS-side watchdog")
        lines.append("   keeps stopping the instance meanwhile); see cleanup-run.json for what is left")
    print("\n".join(lines), flush=True)


# --- cleanup (idempotent; also `cleanup` after a lost process) ---------------------------------------------------


def owner_record(aws: Aws, stack_name: str) -> dict[str, Any] | None:
    raw = aws.get_param(OWNER_PREFIX + stack_name)
    try:
        doc = json.loads(raw) if raw else None
    except ValueError:
        return None
    return doc if isinstance(doc, dict) else None


def tags_of(obj: dict[str, Any]) -> dict[str, str]:
    return {t["Key"]: t["Value"] for t in obj.get("Tags", [])}


class Cleanup:
    """Stops or removes ONLY what this request owns: the request must be claimed, the stack's ownership record must name
    this claim (id and token: it created the stack or adopted it with reuse), the stack must be that one (StackId, or
    the claim token tag if the process was lost before learning the id), and only the concrete instance of that stack
    is touched. Anything else is preserved and reported. keep-stopped keeps a whole stack with its instance stopped;
    with `delete`, or when the creation failed or never finished, the stack is removed and the removal verified."""

    def __init__(self, req: dict[str, Any], ev: Path, aws: Aws | None = None) -> None:
        self.req = req
        self.ev = ev
        self.aws = aws or Aws(region=req["aws"]["region"])
        if self.aws.region != req["aws"]["region"]:
            raise Refused(f"cleanup bound to {self.aws.region}, the request says {req['aws']['region']}")
        self.base_stack: str = req["aws"]["base_stack"]
        self.id: str = req["id"]
        self.stack_name: str = req["stack"]["name"]
        self.after: str = req["stack"]["after_run"]
        self.spot: bool = purchase_option(req) == "spot"
        self.key_param = f"{API_KEY_PREFIX}{self.stack_name}/api-key"
        self.schedule = f"cce-a09-{req['id']}"
        self.ledger = LEDGER_PREFIX + req["id"]

    def ownership(self, rec: dict[str, Any]) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        """(owner record, owned stack or None) when this claim owns the stack; (None, None) when nothing here is
        this request's (the reason is in rec['ownership'])."""
        raw = self.aws.get_param(self.ledger)
        claim = json.loads(raw) if raw else None
        if not isinstance(claim, dict) or not claim.get("token"):
            rec["ownership"] = "not_claimed: this request never reserved its id; nothing is stopped or deleted"
            return None, None
        owner = owner_record(self.aws, self.stack_name)
        rec["owner_record"] = {k: v for k, v in (owner or {}).items() if k != "token"}
        if not owner or owner.get("owner_id") != self.id or owner.get("token") != claim["token"]:
            who = (owner or {}).get("owner_id")
            rec["ownership"] = (
                f"not_owned: stack owned by {who!r} (adopted or created by another request)"
                if who
                else "not_owned: this request created or adopted nothing (or its cleanup already finished)"
            )
            return None, None
        stack = self.aws.stack(owner["stack_id"] or self.stack_name)
        if stack is not None:
            same = (
                stack.get("StackId") == owner["stack_id"]
                if owner.get("stack_id")
                else tags_of(stack).get("cce:claim-token") == claim["token"]
            )
            if not same:
                rec["ownership"] = f"not_owned: {self.stack_name} is another stack ({stack.get('StackId')})"
                return None, None
            if not owner.get("stack_id"):  # the process was lost before it learned the id: recover it from the tag
                owner["stack_id"] = stack["StackId"]
        rec["ownership"] = "owned" + (f" (adopted from {owner['adopted_from']})" if owner.get("adopted_from") else "")
        if stack is None and owner.get("stack_id"):
            other = self.aws.stack(self.stack_name)
            if other is not None and other.get("StackId") != owner["stack_id"]:
                rec["ownership"] += f"; the owned stack is gone and {self.stack_name} is another stack: preserved"
        return owner, stack

    def instance_of(self, owner: dict[str, Any], stack: dict[str, Any] | None) -> str | None:
        iid = owner.get("instance_id")
        if not iid and stack is not None:
            try:
                res = self.aws.json(
                    "cloudformation",
                    "describe-stack-resource",
                    "--stack-name",
                    stack["StackId"],
                    "--logical-resource-id",
                    "Host",
                )
                iid = res.get("StackResourceDetail", {}).get("PhysicalResourceId") or None
            except AwsError:
                iid = None
        return str(iid) if iid else None

    def owned_state(self, iid: str, stack_id: str, rec: dict[str, Any]) -> str | None:
        """The state of the recorded instance if it is the owned stack's (`absent` once EC2 forgot it); None when it
        belongs to another stack: preserved, neither stopped nor counted as left over."""
        inst = self.aws.instance(iid)
        state = str(inst["State"]["Name"]) if inst else "absent"
        rec["instance"] = {"id": iid, "state": state}
        if inst and inst.get("InstanceLifecycle") == "spot":
            rec["instance"]["lifecycle"] = "spot"
        if inst and tags_of(inst).get("aws:cloudformation:stack-id") not in (None, stack_id):
            rec["instance"]["preserved"] = "belongs to another stack"
            return None
        return state

    def stop_owned(self, iid: str, stack_id: str, rec: dict[str, Any], errors: list[str]) -> bool:
        state = self.owned_state(iid, stack_id, rec)
        if state is None or state == "absent":
            return True
        # a one-time Spot Instance cannot be stopped: it is terminated
        verb = "terminate" if rec["instance"].get("lifecycle") == "spot" else "stop"
        if state in ("pending", "running"):
            try:
                self.aws.raw("ec2", f"{verb}-instances", "--instance-ids", iid)
                rec["terminated_by_cleanup" if verb == "terminate" else "stopped_by_cleanup"] = iid
            except AwsError as exc:
                errors.append(f"{verb}_instances_failed {iid}: {exc}")
        try:
            final = wait_for(
                f"{iid} stopped",
                lambda: (st := self.aws.instance_state(iid)) in ("stopped", "terminated", "absent") and st,
                900,
            )
        except ValidationFailed:
            final = self.aws.instance_state(iid)
            errors.append(f"instance_not_stopped {iid}: {final}")
        rec["instance"] = {"id": iid, "state": final}
        return final in ("stopped", "terminated", "absent")

    def delete_stack(self, stack_id: str, rec: dict[str, Any], errors: list[str]) -> bool:
        """Delete by StackId (never by name: a stack recreated with the same name is not this one)."""
        for attempt in (1, 2):
            stack = self.aws.stack(stack_id)
            if stack is None:
                break
            if not str(stack.get("StackStatus")).startswith("DELETE_IN_PROGRESS"):
                try:
                    self.aws.raw("cloudformation", "delete-stack", "--stack-name", stack_id)
                except AwsError as exc:
                    errors.append(f"delete_stack_failed: {exc}")
                    return False

            def gone() -> str | bool:
                try:
                    s = self.aws.stack(stack_id)
                except (AwsError, subprocess.TimeoutExpired) as exc:
                    if transient(exc):
                        return False  # asked again at the next poll, within the same bound
                    raise
                if s is None:
                    return "deleted"
                return "failed" if str(s.get("StackStatus")) == "DELETE_FAILED" else False

            try:
                result = wait_for(
                    f"the deletion of {stack_id}", gone, float(os.environ.get("CCE_DELETE_WAIT_S", DELETE_WAIT_S))
                )
            except ValidationFailed as exc:
                errors.append(str(exc))
                rec["stack_status"] = str((self.aws.stack(stack_id) or {}).get("StackStatus", "DELETE_COMPLETE"))
                return False
            if result == "deleted":
                break
            rec.setdefault("delete_failed_attempts", []).append(attempt)
        stack = self.aws.stack(stack_id)
        rec["stack_status"] = stack.get("StackStatus") if stack else "DELETE_COMPLETE"
        if stack is not None:
            errors.append(f"stack_not_deleted: {rec['stack_status']}")
            return False
        return True

    def volumes_left(self, stack_id: str) -> list[str]:
        res = self.aws.json(
            "ec2", "describe-volumes", "--filters", f"Name=tag:aws:cloudformation:stack-id,Values={stack_id}"
        )
        return [v["VolumeId"] for v in res.get("Volumes", [])]

    def instances_left(self, stack_id: str) -> list[dict[str, str]]:
        """Instances of the stack (by its StackId tag) in any state but terminated."""
        tag = f"Name=tag:aws:cloudformation:stack-id,Values={stack_id}"
        res = self.aws.json("ec2", "describe-instances", "--filters", tag)
        insts = [i for r in res.get("Reservations", []) for i in r.get("Instances", [])]
        return [
            {"id": i["InstanceId"], "state": i["State"]["Name"]} for i in insts if i["State"]["Name"] != "terminated"
        ]

    def spot_requests_of(self, stack_id: str, iid: str | None) -> list[dict[str, Any]]:
        """Open or active Spot requests of the owned stack: those of its security group (only this stack uses it; its
        id is in the events, also after the deletion) and the one that launched its instance."""
        live = "Name=state,Values=open,active"
        groups = {
            str(e["PhysicalResourceId"])
            for e in self.aws.stack_events(stack_id)
            if e.get("LogicalResourceId") == "EndpointSecurityGroup"
            and str(e.get("PhysicalResourceId") or "").startswith("sg-")
        }
        found = [
            r
            for g in sorted(groups)
            for r in spot_requests(self.aws, f"Name=network-interface.group-id,Values={g}", live)
        ]
        if iid:
            found += spot_requests(self.aws, f"Name=instance-id,Values={iid}", live)
        return list({r["SpotInstanceRequestId"]: r for r in found}.values())

    def cancel_spot_requests(self, stack_id: str, iid: str | None, rec: dict[str, Any]) -> None:
        """Before removing anything: no request of this attempt may launch an instance later. Cancelling does not
        terminate a running instance (the removal does)."""
        ids = [r["SpotInstanceRequestId"] for r in self.spot_requests_of(stack_id, iid)]
        if ids:
            self.aws.raw("ec2", "cancel-spot-instance-requests", "--spot-instance-request-ids", *ids)
        rec["spot_requests_cancelled"] = ids

    def remove(
        self,
        owner: dict[str, Any],
        stack: dict[str, Any] | None,
        iid: str | None,
        rec: dict[str, Any],
        errors: list[str],
    ) -> bool:
        """Remove the owned stack and verify it: deleted by StackId (a deletion CloudFormation already started is
        awaited, with a bound, never repeated on top), no instance or volume of it left, and only then the API key and
        the ownership record of the name are released. The claim (audit record) always stays. False with the reason
        in `errors` when the bound expires or the deletion fails: `cleanup` can be repeated."""
        stack_id = str(owner["stack_id"] or "")
        deleting = stack is not None and str(stack.get("StackStatus")) == "DELETE_IN_PROGRESS"
        if self.spot and stack_id:
            self.cancel_spot_requests(stack_id, iid, rec)
        # an instance of a stack being deleted is already being terminated by CloudFormation: nothing to stop
        if iid and deleting:
            self.owned_state(iid, stack_id, rec)
        stopped = self.stop_owned(iid, stack_id, rec, errors) if iid and not deleting else True
        deleted = self.delete_stack(stack_id, rec, errors) if (stack is not None and stack_id) else True
        if not deleted and deleting and iid:  # the awaited deletion did not finish: at least nothing keeps running
            stopped = self.stop_owned(iid, stack_id, rec, errors)
        rec["instances_stopped"], rec["stack_deleted"] = stopped, deleted
        rec.setdefault("stack_status", "absent")
        vols = self.volumes_left(stack_id) if stack_id else []
        left = self.instances_left(stack_id) if stack_id else []
        ours = bool(iid) and "preserved" not in rec.get("instance", {})
        final = self.aws.instance_state(str(iid)) if ours else "absent"
        rec["volumes_left"], rec["instances_left"], rec["instance_final"] = vols, left, final
        if vols or left or final not in ("terminated", "absent"):
            errors.append(f"resources_left: instance {iid} {final}, instances {left}, volumes {vols}")
        ok = stopped and deleted and not vols and not left and final in ("terminated", "absent")
        if self.spot and stack_id:
            rec["spot_requests_left"] = [r["SpotInstanceRequestId"] for r in self.spot_requests_of(stack_id, iid)]
            if rec["spot_requests_left"]:
                errors.append(f"spot_requests_left: {rec['spot_requests_left']}")
                ok = False
        if ok:
            self.release(owner, rec)
        return ok

    def release(self, owner: dict[str, Any], rec: dict[str, Any]) -> None:
        """The parameters are per stack NAME: released only if the name is free and the ownership record is still
        this claim's (read again now: the removal may have taken long)."""
        current = owner_record(self.aws, self.stack_name)
        mine = bool(current) and all((current or {}).get(k) == owner.get(k) for k in ("owner_id", "token"))
        if self.aws.stack(self.stack_name) is not None or not mine:
            rec["api_key_parameter_deleted"] = False
            rec["owner_record"] = "kept: the stack name belongs to another attempt"
            return
        rec["api_key_parameter_deleted"] = self.aws.delete_param(self.key_param)
        self.aws.delete_param(OWNER_PREFIX + self.stack_name)  # nothing left to own
        rec["owner_record"] = "deleted"

    def main(self, name: str = "cleanup.json") -> int:
        self.ev.mkdir(parents=True, exist_ok=True)
        rec: dict[str, Any] = {
            "id": self.id,
            "region": self.aws.region,
            "stack": self.stack_name,
            "after_run": self.after,
        }
        errors: list[str] = []
        ok = True
        try:
            owner, stack = self.ownership(rec)
            if owner is None:
                rec["watchdog"] = "untouched"
                rec["outcome"] = "verified"
                rec["errors"] = []
                save(self.ev, name, rec)
                log(f"cleanup: nothing of {self.id} to clean ({rec['ownership']}); resources preserved")
                return 0
            stack_id = str(owner["stack_id"] or "")
            rec["stack_id"] = stack_id
            before = str(stack.get("StackStatus")) if stack else "absent"
            rec["stack_status_before"] = before
            iid = self.instance_of(owner, stack)
            # keep-stopped keeps a whole stack (its creation finished). A failed creation (CloudFormation is deleting
            # it: --on-failure DELETE), one interrupted half-way or a stack already gone leaves nothing to keep: it
            # is removed and its removal verified, as with `delete`
            keep = self.after == "keep-stopped" and before in KEEPABLE
            rec["action"] = "keep" if keep else "remove"
            if keep:
                assert stack is not None
                ok = rec["instances_stopped"] = self.stop_owned(iid, stack_id, rec, errors) if iid else True
                after = self.aws.stack(stack_id)
                rec["stack_status"] = after.get("StackStatus") if after else "absent"
                if rec["stack_status"] not in KEEPABLE:  # it changed while we stopped the instance
                    errors.append(f"stack_not_kept: {before} became {rec['stack_status']}")
                    ok = False
                rec["kept"] = ok
                if after:
                    rec["residual"] = "EBS of the stopped stack (root + weights) until it is deleted"
            else:
                ok = self.remove(owner, stack, iid, rec, errors)
            # runner watchdog (reused stacks) removed only once the instance is verified stopped; the in-stack one
            # goes with the stack (delete) or ends at its EndDate (keep-stopped)
            rec["watchdog"] = self.disarm() if ok else "kept_armed"
        except Exception as exc:  # noqa: BLE001 - a cleanup error is reported, never hidden
            errors.append(f"cleanup_error: {exc}")
            ok = False
        rec["errors"] = errors
        rec["outcome"] = "verified" if ok and not errors else "FAILED"
        try:
            save(self.ev, name, rec)
        except OSError:
            pass
        if rec["outcome"] != "verified":
            print(f"CLEANUP FAILED for {self.stack_name}: {errors}", file=sys.stderr)
            return 5
        log(f"cleanup verified ({self.after}): {json.dumps({k: rec.get(k) for k in ('instance', 'stack_status')})}")
        return 0

    def disarm(self) -> str:
        group = None
        try:
            access = self.aws.stack(self.base_stack)
            group = self.aws.outputs(access).get("WatchdogScheduleGroup") if access else None
        except AwsError:
            group = None
        if not group:
            return "unknown_group"
        try:
            self.aws.raw("scheduler", "delete-schedule", "--name", self.schedule, "--group-name", group)
            return "runner_schedule_disarmed"
        except AwsError as exc:
            return "no_runner_schedule" if exc.code == "ResourceNotFoundException" else f"disarm_failed: {exc}"

    def restore_base(self) -> str | None:
        """After a verified `cleanup`: the base stack's type, if this claim's run switched it and did not restore it
        (its own cleanup failed, or the process was lost). None: nothing to restore."""
        claim = json.loads(self.aws.get_param(self.ledger) or "null")
        if not isinstance(claim, dict) or not claim.get("base_switched"):
            return None
        return restore_base(self.aws, self.req)

    def update_ledger(self, outcome: str, **fields: Any) -> None:
        try:
            current = json.loads(self.aws.get_param(self.ledger) or "null")
            if not isinstance(current, dict):
                return  # never create a claim from the cleanup
            current.update(fields, cleanup_job=outcome, updated_at=iso(now()))
            tmp = self.ev / ".ledger.json"
            tmp.write_text(json.dumps(current, separators=(",", ":")), encoding="utf-8")
            self.aws.put_param(self.ledger, tmp, overwrite=True)
            tmp.unlink()
        except Exception as exc:  # noqa: BLE001
            log(f"ledger update failed: {exc}")


# --- evidence: GPU offload, withheld outputs, redaction, summary ------------------------------------------------------


def gpu_validation_module() -> Any:
    """gpu-validation.py as a module: one definition of the GPU evidence (gpu_offload, gpu_diagnostic)."""
    spec = importlib.util.spec_from_file_location("cce_gpu_validation", GPU_VALIDATION)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def withhold(ev: Path, dest: Path) -> list[dict[str, str]]:
    """Move outputs that reproduce the private corpus (parity predictions, proxy log) out of the evidence; their
    SHA-256 stays in the evidence."""
    moved = []
    for f in sorted(p for p in ev.rglob("*") if p.is_file()):
        rel = f.relative_to(ev).as_posix()
        if WITHHELD.search(rel):
            target = dest / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            moved.append({"file": rel, "sha256": sha256_file(f)})
            shutil.move(str(f), target)
    if moved:
        save(
            ev,
            "withheld.json",
            {"reason": "parity outputs reproduce the private corpus; kept out of the evidence", "files": moved},
        )
    return moved


SECRET_ENV = ("AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN", "AWS_ACCESS_KEY_ID")
SECRET_NAMES = re.compile(r"(^|/)(api-key[^/]*|[^/]*\.pem|credentials[^/]*)$")


def redact(ev: Path, secret_files: list[Path]) -> int:
    """Replace every known secret value in the evidence (same length in binary files), drop files whose name says
    secret, then verify nothing is left. Returns the number of replacements; raises if a secret remains."""
    values = [os.environ[k] for k in SECRET_ENV if len(os.environ.get(k, "")) >= 8]
    for f in secret_files:
        try:
            values += [ln.strip() for ln in f.read_text(encoding="utf-8").splitlines() if len(ln.strip()) >= 8]
        except OSError:
            pass
    needles = sorted({v.encode() for v in values}, key=len, reverse=True)
    count = 0
    for f in sorted(p for p in ev.rglob("*") if p.is_file()):
        if SECRET_NAMES.search(f.relative_to(ev).as_posix()):
            f.unlink()
            count += 1
            continue
        data = f.read_bytes()
        new = data
        for n in needles:
            new = new.replace(n, b"*" * len(n))
        if new != data:
            count += sum(data.count(n) for n in needles)
            f.write_bytes(new)
    for f in (p for p in ev.rglob("*") if p.is_file()):
        data = f.read_bytes()
        if any(n in data for n in needles):
            f.unlink()
            raise RuntimeError(f"secret still present in {f}; file removed from the evidence")
    return count


# --- setup and plan --------------------------------------------------------------------------------------------


def deploy_base(aws: Aws, req: dict[str, Any], instance_type: str | None = None) -> str:
    """`cloudformation deploy` of validation-base.yaml with the request's network and `instance_type` (default: the
    request's first type): `setup --apply`, and the run when it switches the type the execution role may launch."""
    overrides = [f"{k}={v}" for k, v in base_parameters(req, instance_type).items()]
    out_text = aws.raw(
        "cloudformation",
        "deploy",
        "--stack-name",
        req["aws"]["base_stack"],
        "--template-file",
        str(BASE_TEMPLATE),
        "--capabilities",
        "CAPABILITY_NAMED_IAM",
        "--no-fail-on-empty-changeset",
        "--parameter-overrides",
        *overrides,
        timeout=1800,
        own_session=True,  # out of reach of the terminal's Ctrl-C: an update is never left half-watched
    )
    return "no_changes" if "No changes to deploy" in out_text else "created_or_updated"


def restore_base(aws: Aws, req: dict[str, Any]) -> str:
    """The base stack back at the request's first type, verified (no deployment when it already is)."""
    first = request_types(req)[0]
    try:
        state = base_stack_state(aws, req, instance_type=first)
        if not (state["ready"] and state.get("instance_type") == first):
            deploy_base(aws, req, first)
            state = base_stack_state(aws, req, instance_type=first)
    except (AwsError, subprocess.TimeoutExpired) as exc:
        return f"FAILED: {exc}; `setup --apply` restores {first}"
    if state["ready"] and state.get("instance_type") == first:
        return f"verified ({first})"
    return f"FAILED: {base_not_ready(state)}"


def setup(aws: Aws, req: dict[str, Any], python: str, out: Path, apply: bool) -> int:
    """The base stack, idempotent: plan (read-only) or, with apply, `cloudformation deploy` of validation-base.yaml and
    its verification (ready: exactly the template's resources, no role trusted by a federated principal, outputs,
    network). Identity and account are verified before anything is read or written."""
    rec: dict[str, Any] = {
        "mode": "apply" if apply else "plan",
        "region": aws.region,
        "base_stack": req["aws"]["base_stack"],
    }
    try:
        rec["identity"] = verify_identity(aws, python, req["aws"]["account_id"])
        net = req["network"]
        rec["network"] = check_network(
            aws, net["vpc_id"], net["subnet_id"], net["availability_zone"], request_types(req)[0]
        )
        rec["before"] = base_stack_state(aws, req)
    except (Refused, AwsError) as exc:
        rec["refused"] = str(exc)
        save(out, "setup.json", rec)
        print(f"REFUSED (nothing changed): {exc}", file=sys.stderr)
        return 2
    before = rec["before"]
    print(json.dumps({k: before.get(k) for k in SETUP_PLAN_KEYS if k in before}, indent=2))
    if before.get("iam_conflicts") or [m for m in before.get("region_mismatch", []) if m.startswith("StackId")]:
        rec["refused"] = base_not_ready(before)
        save(out, "setup.json", rec)
        print(f"REFUSED (nothing changed): {rec['refused']}", file=sys.stderr)
        return 2
    if not apply:
        save(out, "setup.json", rec)
        print(
            "base stack ready: nothing to do"
            if before["ready"] and before["action"] == "none"
            else "plan only: apply it with `setup --apply`"
        )
        return 0
    try:
        rec["deploy"] = deploy_base(aws, req)
        after = rec["after"] = base_stack_state(aws, req)
    except AwsError as exc:
        rec["failed"] = str(exc)
        save(out, "setup.json", rec)
        print(f"SETUP NOT VERIFIED: {exc}", file=sys.stderr)
        return 1
    save(out, "setup.json", rec)
    if not after["ready"]:
        print(f"SETUP NOT VERIFIED: {base_not_ready(after)}", file=sys.stderr)
        return 1
    print(f"base stack {after['name']} ready ({rec['deploy']}): no federated trust, outputs and network verified")
    return 0


SETUP_PLAN_KEYS = (
    "name",
    "region",
    "iam_names",
    "status",
    "ready",
    "action",
    "to_add",
    "to_remove",
    "federated_trust",
    "parameters_changed",
    "parameters_dropped",
    "template_matches",
    "region_mismatch",
    "iam_conflicts",
    "network",
)


def plan(run: Run) -> int:
    """Read-only: the identity, the base stack and the whole preflight of the run (nothing claimed or created)."""
    run.ev.mkdir(parents=True, exist_ok=True)
    try:
        pre = run.preflight()
        pre["plan"] = f"ready: `run` would claim the id and create the stack ({run.types[0]})"
        for att in pre["attempts"][1:]:
            pre["plan"] += (
                f"; alternative {att['instance_type']} {att['status']}"
                + (f" ({'; '.join(att['blocked'])})" if att["blocked"] else "")
                + ": launched only after a confirmed capacity rejection, quota/time/budget rechecked first"
            )
        code = 0
    except Duplicate:
        pre = {"plan": f"duplicate: {run.ledger} is already claimed (no new spend; use a new id)"}
        code = 3
    except (Refused, AwsError) as exc:
        pre = {"plan": f"refused: {exc}", "identity": run.identity or None}
        code = 2
    save(run.ev, "plan.json", pre)
    print(
        json.dumps(
            {
                k: pre.get(k)
                for k in (
                    "plan",
                    "region",
                    "identity",
                    "quota",
                    "network",
                    "ami",
                    "purchase_option",
                    "price",
                    "spot",
                    "parity",
                    "worst_case_instance_usd",
                    "attempts",
                    "base_stack",
                )
                if k in pre
            },
            indent=2,
            default=str,
        )
    )
    return code


# --- CLI -----------------------------------------------------------------------------------------------------------


def state_root() -> Path:
    return Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state") / "cce-inference"


def state_dir(rid: str) -> Path:
    return state_root() / "a09-validation" / rid


class LockBusy(Exception):
    pass


def base_lock_path(account: str, region: str, base_stack: str) -> Path:
    return state_root() / "locks" / f"{account}-{region}-{base_stack}.lock"


def acquire_lock(path: Path, what: str) -> int:
    """An exclusive lock of this machine, held until the process ends (the kernel releases it, also after a SIGKILL).
    A process started by the capacity search inherits its descriptor (CCE_LOCK_FDS): it uses the same lock, which
    stays held while either of them lives. Raises LockBusy, naming the holder."""
    inherited = json.loads(os.environ.get(LOCK_FDS_ENV, "{}")).get(str(path))
    if inherited is not None:
        try:
            here, there = os.fstat(int(inherited)), path.stat()
            if (here.st_dev, here.st_ino) == (there.st_dev, there.st_ino):
                fcntl.flock(int(inherited), fcntl.LOCK_EX | fcntl.LOCK_NB)
                return int(inherited)
        except OSError:
            pass  # not this lock after all: taken like anybody else
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        holder = os.read(fd, 400).decode("utf-8", "replace").strip()
        os.close(fd)
        raise LockBusy(f"{path.name} is held by another process ({holder or 'unknown'})") from None
    os.ftruncate(fd, 0)
    os.pwrite(fd, f"pid {os.getpid()}, {what}, since {iso(now())}\n".encode(), 0)
    return fd


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("check", help="offline validation of request files (default: the fictitious example)")
    c.add_argument("files", nargs="*")
    for name in ("plan", "setup", "run", "cleanup"):
        p = sub.add_parser(name)
        p.add_argument("--request", required=True, help="local request file, outside the checkout")
        p.add_argument("--profile", help="named AWS profile (default: the standard credential chain)")
        p.add_argument("--evidence", help="evidence directory (default: the local state directory)")
        p.add_argument("--python", default=sys.executable, help="controller interpreter (with boto3)")
        if name in ("plan", "run"):
            p.add_argument("--workdir", help="work directory (default: next to the evidence)")
            p.add_argument("--parity-zip", help="local results ZIP for the parity run (optional)")
            p.add_argument("--tunnel-port", type=int, default=18080)
        if name == "setup":
            p.add_argument("--apply", action="store_true", help="create or update the base stack (default: plan)")
    sub.add_parser("_boto3-identity")
    a = ap.parse_args(argv)

    if a.cmd == "_boto3-identity":
        print(json.dumps(boto3_identity()))
        return 0
    if a.cmd == "check":
        files = [Path(f) for f in a.files] or [EXAMPLE_REQUEST]
        errors = []
        for f in files:
            try:
                load_request(f, local=f.resolve() != EXAMPLE_REQUEST)
            except RequestError as exc:
                errors.append(str(exc))
        for err in errors:
            print(f"INVALID: {err}", file=sys.stderr)
        print(f"{len(files)} request(s) checked, {len(errors)} error(s)")
        return 2 if errors else 0
    try:
        req = load_request(Path(a.request))
        if getattr(a, "parity_zip", None):
            zp = str(Path(a.parity_zip).expanduser().resolve())
            pinned = (req.get("parity") or {}).get("sha256")
            req["parity"] = {"zip_path": zp, **({"sha256": pinned} if pinned else {})}
            errors = validate_request(req)
            if errors:
                raise RequestError("; ".join(errors))
        aws = Aws(a.profile, region=req["aws"]["region"])  # the request's region, for every call and child
    except (RequestError, Refused) as exc:
        print(f"INVALID REQUEST (nothing read or written in AWS): {exc}", file=sys.stderr)
        return 2
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    ev = Path(a.evidence).expanduser() if a.evidence else state_dir(req["id"]) / f"{a.cmd}-{stamp}"
    if inside_checkout(ev):
        print("REFUSED: the evidence directory must be outside the checkout", file=sys.stderr)
        return 2
    if a.cmd in ("run", "cleanup") or (a.cmd == "setup" and a.apply):  # one writer per base stack at a time
        try:
            acquire_lock(
                base_lock_path(req["aws"]["account_id"], req["aws"]["region"], req["aws"]["base_stack"]),
                f"{a.cmd} {req['id']}",
            )
        except LockBusy as exc:
            print(f"REFUSED (nothing read or written in AWS): the base stack is in use: {exc}", file=sys.stderr)
            return 2
    if a.cmd == "setup":
        return setup(aws, req, a.python, ev, a.apply)
    if a.cmd == "cleanup":
        for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            signal.signal(sig, signal.SIG_IGN)
        try:
            ident = verify_identity(aws, a.python, req["aws"]["account_id"])
        except (Refused, AwsError) as exc:
            print(f"REFUSED (nothing changed): {exc}", file=sys.stderr)
            return 2
        save(ev, "identity.json", ident)
        cl = Cleanup(req, ev, aws=aws)
        rc = cl.main()
        restored = cl.restore_base() if rc == 0 else None
        done = {"base_switched": False} if restored and restored.startswith("verified") else {}
        cl.update_ledger("verified" if rc == 0 else "FAILED", **done)
        redact(ev, [])
        if restored:
            save(ev, "base-stack-restore.json", {"result": restored})
            print(f"   BASE STACK TYPE: restore {restored}")
        print(
            f"   CLEANUP: {'verified' if rc == 0 else 'FAILED'} ({req['aws']['region']}, {req['stack']['after_run']}); "
            f"evidence: {ev}"
        )
        return 1 if restored and not restored.startswith("verified") else rc
    workdir = Path(a.workdir).expanduser() if a.workdir else ev.parent / f"{ev.name}-work"
    run = Run(req, ev, workdir, a.python, a.profile)
    run.aws = aws  # the same session (identity and region) the request was validated with
    run.tunnel_port = a.tunnel_port
    if a.cmd == "plan":
        return plan(run)
    return run.main()


if __name__ == "__main__":
    sys.exit(main())
