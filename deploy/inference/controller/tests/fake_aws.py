#!/usr/bin/env python3
"""A fake `aws` CLI for the GPU-validation and CI-orchestration tests: no AWS call is ever made. The "instance" is
the simulated host of `sim_host.sh` (a fake llama-server started through the real run-server.sh); SSM Run Command
executes the command locally; a port-forwarding session just sleeps. Every call is appended to
$FAKE_AWS_DIR/calls.jsonl.

Like the real service, Run Command is rejected unless the instance is `running` (a stopped instance has no SSM
agent online). Environment: FAKE_AWS_DIR, FAKE_AWS_SIM_DIR, FAKE_AWS_SIM_HOST; FAKE_AWS_STOP_FAIL=1 makes
stop-instances fail; FAKE_AWS_RUN_FAIL=SUBSTRING makes Run Command fail for the commands that contain SUBSTRING.

Account state for the local orchestration (deploy/inference/validation/aws_validation.py) lives in
$FAKE_AWS_DIR/state.json, seeded by the test: identities by access key (the standard chain: environment keys, then
AWS_PROFILE in AWS_SHARED_CREDENTIALS_FILE), base stack, quota, subnets, route tables, AMIs, SSM parameters.
Without it the fake behaves as for the GPU-validation tests (one simulated instance, text queries). Faults:
FAKE_AWS_DEPLOY_FAIL=1 (`cloudformation deploy` of the base stack fails), FAKE_AWS_CREATE_FAIL=1 (stack
creation fails and is deleted), FAKE_AWS_BOOTSTRAP=fail|hang|no-cuda, FAKE_AWS_DELETE_FAIL=1 (DELETE_FAILED, the volume
stays), FAKE_AWS_OTHER_GPU=ID:TYPE:STATE (another G instance in the account), FAKE_AWS_CREATE_DELAY_S=N (CloudFormation
finishes the creation N seconds later in a detached process, like AWS, whether or not the caller is alive),
FAKE_AWS_KILL_CALLER_AFTER=create-stack (the caller, i.e. the runner, is SIGKILLed right after AWS accepted
CreateStack and before it receives the StackId). `fake fire-schedules` does what EventBridge Scheduler would do with
every armed schedule (the AWS-side watchdog), including the one CloudFormation creates with the instance.

Regions, as in AWS: the region of a call is its --region, else AWS_REGION (recorded in calls.jsonl). Regional state
(stacks, SSM parameters, subnets, route tables, AMIs, quota, instances, volumes, schedules) of the state's
`home_region` (default us-east-1) lives at the top level of state.json, that of any other region under
`regions.<region>`: an id of one region is not found in another. IAM (roles, managed policies) and identities are
global: a base stack whose IAM names are taken by another stack fails to deploy. A deleted stack is found by its
StackId (DELETE_COMPLETE, with its events), not by its name. `pricing get-products` answers from `prices` (by
regionCode, or `<type>@<region>`; defaults: the manifest's prices of each type) and only at the Price List endpoint
(us-east-1).

Instance types (the capacity sequence g6e.xlarge -> g6e.2xlarge): FAKE_AWS_CREATE_FAIL=1 fails every creation,
FAKE_AWS_CREATE_FAIL=TYPE[,TYPE] only those of these types; FAKE_AWS_CREATE_FAIL_KIND=capacity (default: EC2 has no
capacity of the type in the AZ) | iam | other (Internal Failure) | other-az (a capacity message naming another AZ);
FAKE_AWS_FAILED_DELETE=1|TYPE (the failed stack ends DELETE_FAILED with its volume); FAKE_AWS_DELETE_POLLS=N (the
deletion of a stack, the automatic one included, stays DELETE_IN_PROGRESS for N describes and its volume is there
until it ends; a negative N never ends); FAKE_AWS_EVENTS_FAIL=1
(describe-stack-events fails). As the base stack's execution role allows RunInstances only of its InstanceType
parameter, a creation through that role of another type fails with an IAM error event. `offered_types` (default both)
and `offered_azs` drive describe-instance-type-offerings; vCPU per type as in EC2 (xlarge 4, 2xlarge 8).

Purchase options: `quota` is the On-Demand one, `spot_quota` (default 0) the Spot one. A stack with PurchaseOption=spot
gets a Spot Instance and its one-time request (`spot_requests`): it cannot be stopped, only terminated; cancelling the
request does not terminate it. `fake interrupt` does what EC2 does when it takes the Spot Instance back.
`launch_script` (top level of state.json, shared by every region) is consumed by each creation: a failure kind, or "ok".
FAKE_AWS_SPOT_OPEN=1: a failed creation leaves its Spot request open. FAKE_AWS_HOST_KEY=1: the host reads the API key of the stack's parameter, as bootstrap.sh configures it. The
execution role of the base stack launches only in its SubnetId.

The dates of the in-stack schedule are checked as AWS does: CreateStack refuses a parameter that does not match its
AllowedPattern in the template, and the AWS::Scheduler::Schedule handler refuses a date without milliseconds once the
instance is already launched (the stack is then deleted and the instance terminated).
"""

from __future__ import annotations

import configparser
import fcntl
import fnmatch
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

IID = "i-0sim"
SIR, SG = "sir-0sim", "sg-0sim"
VOL = "vol-0simweights"
REGION = os.environ.get("AWS_REGION", "")  # of this call: --region overrides it (main)
DEFAULT_PRICES = {
    f"{t}@{r}": p
    for t, p in (("g6e.xlarge", "1.8610000000"), ("g6e.2xlarge", "2.2420800000"))
    for r in ("us-east-1", "us-west-2")
}
CPU = {"g6e.xlarge": (2, 2), "g6e.2xlarge": (4, 2)}  # CoreCount, ThreadsPerCore
TYPES = list(CPU)


def regional(st: dict[str, Any]) -> dict[str, Any]:
    """The state of the call's region: the top level for the home region, `regions.<region>` for any other."""
    if REGION in ("", st.get("home_region", "us-east-1")):
        return st
    rg: dict[str, Any] = st.setdefault("regions", {}).setdefault(REGION, {})
    return rg


def stack_arn(name: str, suffix: str) -> str:
    return f"arn:aws:cloudformation:{REGION}:000000000000:stack/{name}/{suffix}"


def opts(argv: list[str]) -> dict[str, str]:
    out: dict[str, str] = {}
    i = 0
    while i < len(argv):
        if argv[i].startswith("--"):
            nxt = argv[i + 1] if i + 1 < len(argv) and not argv[i + 1].startswith("--") else ""
            out[argv[i][2:]] = nxt
            i += 2 if nxt else 1
        else:
            i += 1
    return out


def multi(argv: list[str], flag: str) -> list[str]:
    """All values after FLAG up to the next --option (e.g. several --filters)."""
    if flag not in argv:
        return []
    out = []
    for a in argv[argv.index(flag) + 1 :]:
        if a.startswith("--"):
            break
        out.append(a)
    return out


def sim(cmd: str) -> str:
    r = subprocess.run(
        [os.environ["FAKE_AWS_SIM_HOST"], os.environ["FAKE_AWS_SIM_DIR"], cmd],
        capture_output=True,
        text=True,
        check=True,
    )
    return r.stdout.strip()


def fail(code: str, msg: str, op: str = "operation") -> int:
    print(f"An error occurred ({code}) when calling the {op} operation: {msg} (simulated)", file=sys.stderr)
    return 254


@contextmanager
def state() -> Iterator[dict[str, Any] | None]:
    d = Path(os.environ["FAKE_AWS_DIR"])
    path = d / "state.json"
    if not path.exists():
        yield None
        return
    with open(d / "state.lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        st = json.loads(path.read_text())
        before = json.dumps(st, sort_keys=True)
        yield st
        if json.dumps(st, sort_keys=True) != before:
            path.write_text(json.dumps(st, indent=1))


def inst_state(st: dict[str, Any] | None, iid: str) -> str:
    if st is not None:
        inst = regional(st).get("instances", {}).get(iid)
        if inst and inst.get("terminated"):
            return "terminated"
    return sim("describe")


def close_spot(st: dict[str, Any], iid: str, code: str) -> None:
    """The Spot request of a terminated instance is closed with EC2's reason (a cancelled one keeps its state)."""
    for req in regional(st).get("spot_requests", {}).values():
        if req.get("instance") == iid and req["state"] == "active":
            req |= {"state": "closed", "code": code}


def terminate(st: dict[str, Any], iid: str, reason: str, spot_code: str) -> None:
    sim("stop")
    regional(st)["instances"][iid] |= {"terminated": True, "reason": reason}
    close_spot(st, iid, spot_code)


def spot_json(rid: str, req: dict[str, Any]) -> dict[str, Any]:
    return {
        "SpotInstanceRequestId": rid,
        "State": req["state"],
        "Status": {"Code": req["code"], "Message": "simulated"},
        "Type": "one-time",
        "InstanceId": req.get("instance"),
        "LaunchSpecification": {"InstanceType": req["type"]},
    }


def spot_matches(rid: str, req: dict[str, Any], filters: list[str]) -> bool:
    fields = {
        "state": req["state"],
        "instance-id": req.get("instance"),
        "network-interface.group-id": req.get("group"),
        "spot-instance-request-id": rid,
    }
    for f in filters:
        name, values = f.split(",", 1)[0].split("=", 1)[1], f.split("Values=", 1)[1].split(",")
        if fields[name] not in values:
            return False
    return True


def inst_json(st: dict[str, Any], iid: str) -> dict[str, Any]:
    inst = regional(st)["instances"][iid]
    spot = {"InstanceLifecycle": "spot", "SpotInstanceRequestId": SIR} if inst.get("spot") else {}
    return {
        **spot,
        **({"StateReason": {"Code": inst["reason"]}} if inst.get("reason") else {}),
        "InstanceId": iid,
        "InstanceType": inst["type"],
        "State": {"Name": inst_state(st, iid)},
        "CpuOptions": dict(zip(("CoreCount", "ThreadsPerCore"), CPU.get(inst["type"], (2, 2)), strict=True)),
        "Tags": [{"Key": k, "Value": v} for k, v in inst.get("tags", {}).items()],
    }


def matches(inst: dict[str, Any], filters: list[str]) -> bool:
    tags = {t["Key"]: t["Value"] for t in inst.get("Tags", [])}
    for f in filters:
        name, values = f.split(",", 1)[0].split("=", 1)[1], f.split("Values=", 1)[1].split(",")
        if name == "instance-state-name":
            ok = inst["State"]["Name"] in values
        elif name == "instance-type":
            ok = any(fnmatch.fnmatch(inst["InstanceType"], v) for v in values)
        elif name.startswith("tag:"):
            ok = tags.get(name[4:]) in values
        else:
            ok = True
        if not ok:
            return False
    return True


def describe_instances(argv: list[str], o: dict[str, str]) -> int:
    with state() as st:
        if "query" in o or st is None:  # text form used by gpu-validation.py and the tunnel keeper
            print(inst_state(st, o.get("instance-ids", IID)))
            return 0
        found = [inst_json(st, i) for i in regional(st).get("instances", {})]
        for other in filter(None, os.environ.get("FAKE_AWS_OTHER_GPU", "").split(";")):
            oid, otype, ostate = other.split(":")
            found.append({"InstanceId": oid, "InstanceType": otype, "State": {"Name": ostate}, "Tags": []})
        if "instance-ids" in o:
            found = [i for i in found if i["InstanceId"] == o["instance-ids"]]
            if not found:
                return fail("InvalidInstanceID.NotFound", f"{o['instance-ids']} does not exist", "DescribeInstances")
        found = [i for i in found if matches(i, multi(argv, "--filters"))]
        print(json.dumps({"Reservations": [{"Instances": found}] if found else []}))
    return 0


def outputs(stack: dict[str, Any]) -> list[dict[str, str]]:
    return [{"OutputKey": k, "OutputValue": v} for k, v in stack.get("outputs", {}).items()]


def failure_reason(kind: str, itype: str, az: str) -> str:
    """The Host's CREATE_FAILED reason of a simulated failure, worded as CloudFormation reports EC2's answer."""
    other_az = az[:-1] + ("b" if az[-1] != "b" else "c")
    return {
        "capacity": f'Resource handler returned message: "We currently do not have sufficient {itype} capacity in the '
        f"Availability Zone you requested ({az}). Our system will be working on provisioning additional capacity. "
        f'(Service: Ec2, Status Code: 500, Request ID: sim)" (HandlerErrorCode: GeneralServiceException)',
        "other-az": f'Resource handler returned message: "We currently do not have sufficient {itype} capacity in '
        f'the Availability Zone you requested ({other_az}). (simulated)" (HandlerErrorCode: GeneralServiceException)',
        "iam": 'Resource handler returned message: "You are not authorized to perform this operation. User: '
        "arn:aws:sts::000000000000:assumed-role/cce-a09-cfn-execution/sim is not authorized to perform: "
        'ec2:RunInstances (Service: Ec2, Status Code: 403, Request ID: sim)" (HandlerErrorCode: AccessDenied)',
        "spot-capacity": 'Resource handler returned message: "There is no Spot capacity available that matches your '
        'request. (Service: Ec2, Status Code: 500, Request ID: sim)" (HandlerErrorCode: GeneralServiceException)',
        "spot-price": 'Resource handler returned message: "Your Spot request price of 1.861 is lower than the minimum '
        'required Spot request fulfillment price of 1.9. (Service: Ec2, Status Code: 400, Request ID: sim)" '
        "(HandlerErrorCode: InvalidRequest)",
        "quota": 'Resource handler returned message: "You have requested more vCPU capacity than your current vCPU '
        "limit of 0 allows for the instance bucket that the specified instance type belongs to. (Service: Ec2, Status "
        'Code: 400, Request ID: sim)" (HandlerErrorCode: ServiceLimitExceeded)',
        "throttling": 'Resource handler returned message: "Request limit exceeded. (Service: Ec2, Status Code: 503, '
        'Request ID: sim)" (HandlerErrorCode: Throttling)',
        "other": 'Resource handler returned message: "Internal Failure (simulated)" (HandlerErrorCode: InternalFailure)',
    }[kind]


def failure_events(
    name: str, az: str, itype: str = "g6e.xlarge", kind: str = "capacity", *, deleted: bool = True
) -> list[dict[str, Any]]:
    """The events of a creation that failed (default: for lack of capacity) and was deleted (--on-failure DELETE),
    as AWS lists them: newest first. `deleted=False`: the deletion failed (DELETE_FAILED, the volume stays)."""
    stack = "AWS::CloudFormation::Stack"
    events = [
        ("2026-11-25T14:11:25.000Z", name, stack, "CREATE_IN_PROGRESS", "User Initiated"),
        ("2026-11-25T14:11:31.000Z", "WeightsVolume", "AWS::EC2::Volume", "CREATE_IN_PROGRESS", None),
        ("2026-11-25T14:11:40.000Z", "Host", "AWS::EC2::Instance", "CREATE_FAILED", failure_reason(kind, itype, az)),
        ("2026-11-25T14:11:41.000Z", "WeightsVolume", "AWS::EC2::Volume", "CREATE_FAILED", "Resource creation cancelled"),
        ("2026-11-25T14:11:42.000Z", name, stack, "DELETE_IN_PROGRESS",
         "The following resource(s) failed to create: [WeightsVolume, Host]. Delete requested by user."),
    ]  # fmt: skip
    if deleted:
        events.append(("2026-11-25T14:12:10.000Z", name, stack, "DELETE_COMPLETE", None))
    else:
        events += [
            ("2026-11-25T14:12:09.000Z", "WeightsVolume", "AWS::EC2::Volume", "DELETE_FAILED", "simulated: volume in use"),
            ("2026-11-25T14:12:10.000Z", name, stack, "DELETE_FAILED", "The following resource(s) failed to delete: [WeightsVolume]."),
        ]  # fmt: skip
    keys = ("Timestamp", "LogicalResourceId", "ResourceType", "ResourceStatus", "ResourceStatusReason")
    out = [{k: v for k, v in zip(keys, e, strict=True) if v is not None} for e in reversed(events)]
    return [*out, SG_EVENT]


SG_EVENT = {
    "Timestamp": "2026-11-25T14:11:30.000Z",
    "LogicalResourceId": "EndpointSecurityGroup",
    "ResourceType": "AWS::EC2::SecurityGroup",
    "PhysicalResourceId": SG,
    "ResourceStatus": "CREATE_COMPLETE",
}


def base_params_for_role(st: dict[str, Any], role: str) -> dict[str, str]:
    """The parameters of the base stack (this region) whose execution role is `role`: the only type and subnet it may
    launch."""
    for stack in regional(st).get("stacks", {}).values():
        if stack.get("outputs", {}).get("CfnExecutionRoleArn") == role:
            return dict(stack.get("params", {}))
    return {}


def creation_fault(st: dict[str, Any], stack: dict[str, Any]) -> str | None:
    """Why this creation fails (a failure kind), or None."""
    itype = stack["params"].get("InstanceType")
    allowed = base_params_for_role(st, stack.get("role", ""))
    if any(allowed.get(k) not in (None, stack["params"].get(k)) for k in ("InstanceType", "SubnetId")):
        return "iam"  # RunInstances is allowed only for the base stack's InstanceType and SubnetId
    if st.get("launch_script"):
        kind = str(st["launch_script"].pop(0))
        return None if kind == "ok" else kind
    spec = os.environ.get("FAKE_AWS_CREATE_FAIL", "")
    if spec == "1" or itype in [s for s in spec.split(",") if s]:
        return os.environ.get("FAKE_AWS_CREATE_FAIL_KIND", "capacity")
    return None


def delete_polls() -> int:
    return int(os.environ.get("FAKE_AWS_DELETE_POLLS", "0"))


def advance_deletion(st: dict[str, Any], stack: dict[str, Any]) -> None:
    """One describe of a stack in DELETE_IN_PROGRESS: it ends after `polls_left` describes (at once without them)."""
    if stack.get("polls_left"):
        stack["polls_left"] -= 1
        if stack["polls_left"] != 0:
            return
    stack["status"] = stack.pop("ends", "DELETE_COMPLETE")
    stack["events"] = stack.pop("final_events", stack.get("events", []))
    vols = regional(st).get("volumes", {})
    if stack["status"] == "DELETE_COMPLETE" and vols.get(VOL, {}).get("stack_id") == stack.get("id"):
        vols.pop(VOL)


def pattern_mismatch(body: str, params: dict[str, str]) -> str | None:
    """The first parameter whose value does not match its AllowedPattern in the template (CreateStack refuses it)."""
    section = body.split("\nParameters:\n", 1)[1].split("\nConditions:\n", 1)[0]
    for logical, block in re.findall(r"^  ([A-Za-z0-9]+):\n((?:    .*\n|\n)*)", section, flags=re.M):
        m = re.search(r"^    AllowedPattern: (.+)$", block, flags=re.M)
        if m and logical in params and not re.fullmatch(m.group(1).strip().strip("\"'"), params[logical]):
            return logical
    return None


def schedule_date_error(params: dict[str, str]) -> str | None:
    """What the AWS::Scheduler::Schedule handler of CloudFormation answers to a date in another format."""
    for prop, param in (("EndDate", "WatchdogEnd"), ("StartDate", "WatchdogStart")):
        if not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z", params[param]):
            return (
                f'Resource handler returned message: "Invalid request provided: {prop} needs to follow the format '
                'yyyy-MM-ddTHH:mm:ss.SSSZ" (RequestToken: sim, HandlerErrorCode: InvalidRequest)'
            )
    return None


def watchdog_refused(st: dict[str, Any], stack: dict[str, Any], name: str, reason: str) -> None:
    """EC2 launched the instance, its schedule failed: CloudFormation deletes everything (--on-failure DELETE)."""
    terminate(st, IID, "Client.UserInitiatedShutdown", "instance-terminated-by-user")
    stack["status"] = "DELETE_COMPLETE"
    cfn, host, sched = "AWS::CloudFormation::Stack", "AWS::EC2::Instance", "AWS::Scheduler::Schedule"
    events = [
        ("2026-11-25T14:12:40.000Z", name, cfn, "DELETE_COMPLETE", {}),
        ("2026-11-25T14:12:30.000Z", "Host", host, "DELETE_COMPLETE", {"PhysicalResourceId": IID}),
        ("2026-11-25T14:11:42.000Z", name, cfn, "DELETE_IN_PROGRESS", {}),
        ("2026-11-25T14:11:41.000Z", "Watchdog", sched, "CREATE_FAILED", {"ResourceStatusReason": reason}),
        ("2026-11-25T14:11:40.000Z", "Host", host, "CREATE_COMPLETE", {"PhysicalResourceId": IID}),
    ]
    keys = ("Timestamp", "LogicalResourceId", "ResourceType", "ResourceStatus")
    stack["events"] = [dict(zip(keys, e[:4], strict=True)) | e[4] for e in events] + [SG_EVENT]


def complete_creation(st: dict[str, Any], name: str) -> None:
    """What CloudFormation does after accepting CreateStack: the instance, the volume, the in-stack watchdog."""
    sim_dir = Path(os.environ["FAKE_AWS_SIM_DIR"])
    rg = regional(st)
    stack = rg["stacks"][name]
    if stack["status"] != "CREATE_IN_PROGRESS":
        return
    fault = creation_fault(st, stack)
    if fault:
        az, itype = stack["params"].get("AvailabilityZone", ""), stack["params"].get("InstanceType", "")
        stack["status"] = "DELETE_IN_PROGRESS"
        failed = os.environ.get("FAKE_AWS_FAILED_DELETE", "") in ("1", itype)  # the deletion fails: the volume stays
        polls = delete_polls()
        if failed or polls:
            rg.setdefault("volumes", {})[VOL] = {"stack": name, "stack_id": stack["id"]}
        stack["events"] = failure_events(name, az, itype, fault, deleted=not failed)
        if os.environ.get("FAKE_AWS_SPOT_OPEN") == "1":  # a request that could still launch an instance later
            rg.setdefault("spot_requests", {})[SIR] = {
                "state": "open", "code": "capacity-not-available", "group": SG, "type": itype
            }  # fmt: skip
        if polls:  # CloudFormation is still deleting: the final event and the final status come later
            stack |= {"polls_left": polls, "ends": "DELETE_FAILED" if failed else "DELETE_COMPLETE"}
            stack["final_events"], stack["events"] = stack["events"], stack["events"][2 if failed else 1 :]
        elif failed:
            stack["status"] = "DELETE_FAILED"
        return
    params, tags, sid = stack["params"], stack["tags"], stack["id"]
    cfn = {"aws:cloudformation:stack-name": name, "aws:cloudformation:stack-id": sid}
    rg.setdefault("instances", {})[IID] = {
        "type": params["InstanceType"],
        "tags": {**tags, "cce:role": "inference", **cfn},
        "spot": params.get("PurchaseOption") == "spot",
    }
    if params.get("PurchaseOption") == "spot":
        rg.setdefault("spot_requests", {})[SIR] = {
            "state": "active", "code": "fulfilled", "instance": IID, "group": SG, "type": params["InstanceType"]
        }  # fmt: skip
    stack["events"] = [SG_EVENT]
    refused = schedule_date_error(params) if params.get("WatchdogStart") else None
    if refused:
        return watchdog_refused(st, stack, name, refused)
    if os.environ.get("FAKE_AWS_HOST_KEY") == "1":
        with (sim_dir / "server.env").open("a") as fh:
            fh.write(f"CCE_API_KEY_FILE={sim_dir / 'host-api-key'}\nCCE_AWS_REGION={REGION}\n")
            fh.write(f"CCE_API_KEY_SSM_PARAM={params['ApiKeyParameterName']}\n")
    rg.setdefault("volumes", {})[VOL] = {"stack": name, "stack_id": sid}
    stack["outputs"] = {
        "InstanceId": IID,
        "EndpointUrl": "http://10.0.0.10:8080",
        "WeightsVolumeId": VOL,
        "EndpointSecurityGroupId": "sg-0sim",
        "ControllerPolicyArn": "arn:aws:iam::000000000000:policy/x",
    }
    if params.get("WatchdogStart"):  # AWS::Scheduler::Schedule of the template, created with the instance
        stack["outputs"]["WatchdogScheduleName"] = f"{name}-watchdog"
        rg.setdefault("schedules", {})[f"{params['WatchdogScheduleGroup']}/{name}-watchdog"] = {
            "schedule-expression": "rate(10 minutes)",
            "start-date": params["WatchdogStart"],
            "end-date": params["WatchdogEnd"],
            "created_by": "cloudformation",
            "stack_id": sid,
            "target": {
                "Arn": "arn:aws:scheduler:::aws-sdk:ec2:"
                + ("terminateInstances" if params.get("PurchaseOption") == "spot" else "stopInstances"),
                "RoleArn": params["WatchdogRoleArn"],
                "Input": json.dumps({"InstanceIds": [IID]}),
            },
        }
    sim("start")  # a new instance boots and runs its bootstrap (cloud-init)
    mode = os.environ.get("FAKE_AWS_BOOTSTRAP", "ok")
    marks = ["bootstrap start", "model selected: qwen3.6-27b-q8_0", "weights volume mounted"]
    if mode == "ok":
        marks += ["runtime installed", "model installed and verified", "units installed; server started"]
    if mode == "no-cuda":  # bootstrap.sh stops before the weights: check-gpu.sh found no device
        marks += ["runtime installed", "CUDA not available, weights not downloaded: llama-server sees no CUDA device"]
    (sim_dir / "bootstrap.log").write_text("".join(f"2026-11-24T00:00:00.000Z {m}\n" for m in marks))
    error = "status: error\nerrors: bootstrap.sh exit 1"
    status = {"ok": "status: done", "fail": error, "no-cuda": error}.get(mode, "status: running")
    (sim_dir / "cloud-init-status").write_text(status + "\n")
    stack["status"] = "CREATE_COMPLETE"


def find_stack(st: dict[str, Any], name_or_id: str) -> tuple[str, dict[str, Any] | None]:
    """By StackId (also a deleted stack, as AWS keeps it) or by name (a deleted stack is not found by name)."""
    stacks = regional(st).get("stacks", {})
    if name_or_id.startswith("arn:"):
        for name, stack in stacks.items():
            if stack.get("id") == name_or_id:
                return name, stack
        for name, stack in regional(st).get("deleted_stacks", {}).items():
            if stack.get("id") == name_or_id:
                return name, stack
        return "", None
    return name_or_id, stacks.get(name_or_id)


ROLE_NAMES = {
    "CfnExecutionRole": ("cce-a09-cfn-execution", "cloudformation.amazonaws.com"),
    "WatchdogRole": ("cce-a09-watchdog", "scheduler.amazonaws.com"),
    "ValidationRole": ("cce-a09-github-validation", None),  # the former CI role: trusted by GitHub's OIDC provider
}
ACCT = "arn:aws:iam::000000000000"
NAME_KEYS = ("RoleName", "ManagedPolicyName", "Name")


def template_conditions(body: str) -> dict[str, bool]:
    """`Name: !Equals [!Ref AWS::Region, value]` conditions of the template, evaluated in the call's region."""
    if "\nConditions:\n" not in body:
        return {}
    part = body.split("\nConditions:\n", 1)[1].split("\nResources:\n", 1)[0]
    found = re.findall(r"^  ([A-Za-z0-9]+): !Equals \[!Ref AWS::Region, ([a-z0-9-]+)\]", part, flags=re.M)
    return {k: REGION == v for k, v in found}


def template_name(body: str, logical: str) -> str | None:
    """The physical name the template gives `logical` in the call's region (plain, or !If [Cond, plain, !Sub "…"])."""
    part = body.split("\nResources:\n", 1)[1].split("\nOutputs:\n", 1)[0]
    block = re.search(rf"^  {logical}:\n((?:    .*\n|\n)*)", part, flags=re.M)
    assert block, logical
    m = re.search(rf"^      (?:{'|'.join(NAME_KEYS)}): (.+)$", block.group(1), flags=re.M)
    if not m:
        return None
    value = m.group(1).strip()
    cond = re.fullmatch(r'!If \[([A-Za-z0-9]+), ([A-Za-z0-9-]+), !Sub "([^"]+)"\]', value)
    if cond:
        value = cond.group(2) if template_conditions(body)[cond.group(1)] else cond.group(3)
    return value.replace("${AWS::Region}", REGION)


def template_regions(body: str) -> set[str]:
    """Regions the template's Rules allow (Assert of `!Equals [!Ref AWS::Region, …]` terms); empty: any."""
    if "\nRules:\n" not in body:
        return set()
    part = body.split("\nRules:\n", 1)[1].split("\nResources:\n", 1)[0]
    return set(re.findall(r"!Equals \[!Ref AWS::Region, ([a-z0-9-]+)\]", part.split("\nConditions:\n", 1)[0]))


def base_resources(body: str) -> dict[str, str]:
    part = body.split("\nResources:\n", 1)[1].split("\nOutputs:\n", 1)[0]
    return dict(re.findall(r"^  ([A-Za-z0-9]+):\n    Type: (\S+)", part, flags=re.M))


def role_doc(logical: str, name: str | None = None) -> dict[str, Any]:
    default, service = ROLE_NAMES[logical]
    name = name or default
    principal: dict[str, str] = (
        {"Service": service} if service else {"Federated": f"{ACCT}:oidc-provider/token.actions.githubusercontent.com"}
    )
    stmt: dict[str, Any] = {"Effect": "Allow", "Principal": principal}
    stmt["Action"] = "sts:AssumeRole" if service else "sts:AssumeRoleWithWebIdentity"
    return {"Arn": f"{ACCT}:role/{name}", "AssumeRolePolicyDocument": {"Version": "2012-10-17", "Statement": [stmt]}}


class DeployError(Exception):
    pass


def deployed_base(
    st: dict[str, Any], name: str, body: str, params: dict[str, str], old: dict[str, Any] | None
) -> dict[str, Any]:
    """The base stack after a create/update in the call's region: exactly the template's resources, named as the
    template names them in that region; roles that left the template are deleted (as CloudFormation does on update),
    the others keep their names. IAM is global: a name owned by anything else fails the deployment (AlreadyExists)."""
    allowed = template_regions(body)
    if allowed and REGION not in allowed:
        raise DeployError(f"Template error: rule SupportedRegions failed in {REGION} (allowed {sorted(allowed)})")
    kept = {**(old or {}).get("params", {}), **params} if old else dict(params)
    types = re.search(r"^  InstanceType:\n(?:    .*\n)*?    AllowedValues: \[([^\]]*)\]", body, flags=re.M)
    if types and kept.get("InstanceType") not in [x.strip() for x in types.group(1).split(",")]:
        raise DeployError(f"Parameter 'InstanceType' must be one of AllowedValues ({kept.get('InstanceType')})")
    sid = (old or {}).get("id") or stack_arn(name, str(uuid.uuid4()))
    owned = {r["physical"] for r in (old or {}).get("resources", {}).values()}
    resources: dict[str, dict[str, str]] = {}
    roles = st.setdefault("roles", {})
    policies = st.setdefault("policies", {})
    for logical, rtype in base_resources(body).items():
        given = template_name(body, logical)
        physical = given or f"{name}-{logical}"
        if rtype == "AWS::IAM::ManagedPolicy":
            physical = f"{ACCT}:policy/{physical}"
            if policies.get(physical) is not None and physical not in owned:
                raise DeployError(f"{physical} already exists (AlreadyExists)")
        if rtype == "AWS::IAM::Role" and roles.get(physical) is not None and physical not in owned:
            raise DeployError(f"Role {physical} already exists (EntityAlreadyExists)")
        resources[logical] = {"type": rtype, "physical": physical}
    for logical, res in resources.items():
        if res["type"] == "AWS::IAM::Role":
            roles[res["physical"]] = role_doc(logical, res["physical"]) | {"stack_id": sid}
        if res["type"] == "AWS::IAM::ManagedPolicy":
            policies[res["physical"]] = {"stack_id": sid}
    for logical, res in (old or {}).get("resources", {}).items():
        if logical not in resources and res["type"] == "AWS::IAM::Role":
            roles.pop(res["physical"], None)
    outputs = {
        "CfnExecutionRoleArn": f"{ACCT}:role/{resources['CfnExecutionRole']['physical']}",
        "HostPermissionsBoundaryArn": resources["HostPermissionsBoundary"]["physical"],
        "WatchdogRoleArn": f"{ACCT}:role/{resources['WatchdogRole']['physical']}",
        "WatchdogScheduleGroup": resources["WatchdogScheduleGroup"]["physical"],
        "AllowedVpcId": kept["VpcId"],
        "AllowedSubnetId": kept["SubnetId"],
    }
    if "ValidationRole" in resources:
        outputs["ValidationRoleArn"] = f"{ACCT}:role/cce-a09-github-validation"
    return {
        "id": sid,
        "status": "UPDATE_COMPLETE" if old else "CREATE_COMPLETE",
        "params": {k: v for k, v in kept.items() if k in ("VpcId", "SubnetId", "InstanceType")}
        | ({k: v for k, v in kept.items() if k.startswith("GitHub")} if "ValidationRole" in resources else {}),
        "outputs": outputs,
        "resources": resources,
        "template": body,
    }


def caller_key() -> str | None:
    """The access key the standard chain would use: environment credentials first, then AWS_PROFILE's."""
    if os.environ.get("AWS_ACCESS_KEY_ID"):
        return os.environ["AWS_ACCESS_KEY_ID"]
    profile = os.environ.get("AWS_PROFILE")
    creds = os.environ.get("AWS_SHARED_CREDENTIALS_FILE")
    if profile and creds and Path(creds).is_file():
        cp = configparser.ConfigParser()
        cp.read(creds)
        if cp.has_section(profile):
            return cp.get(profile, "aws_access_key_id", fallback=None)
    return None


def cloudformation(op: str, o: dict[str, str]) -> int:
    kill_caller = False
    with state() as st:
        assert st is not None, "cloudformation needs a seeded state.json"
        stacks = regional(st).setdefault("stacks", {})
        ref = o.get("stack-name", "")
        name, stack = find_stack(st, ref)
        by_id = ref.startswith("arn:")
        if op == "describe-stacks":
            if stack and stack["status"] == "DELETE_IN_PROGRESS":
                advance_deletion(st, stack)
            if not stack or (stack["status"] == "DELETE_COMPLETE" and not by_id):
                return fail("ValidationError", f"Stack with id {o.get('stack-name')} does not exist", "DescribeStacks")
            out = {
                "StackName": name,
                "StackId": stack.get("id", stack_arn(name, "seeded")),
                "StackStatus": stack["status"],
                "Outputs": outputs(stack),
                "Tags": [{"Key": k, "Value": v} for k, v in stack.get("tags", {}).items()],
                "Parameters": [{"ParameterKey": k, "ParameterValue": v} for k, v in stack.get("params", {}).items()],
            }
            print(json.dumps({"Stacks": [out]}))
            return 0
        if op == "create-stack":
            if stack and stack["status"] != "DELETE_COMPLETE":
                return fail("AlreadyExistsException", f"Stack [{name}] already exists", "CreateStack")
            if stack:  # the deleted stack stays reachable by its StackId
                regional(st).setdefault("deleted_stacks", {})[stack.get("id", name)] = stack
            tpl = o["template-body"].removeprefix("file://")
            assert Path(tpl).is_file() and o.get("role-arn") and o.get("on-failure") == "DELETE", o
            params = {p["ParameterKey"]: p["ParameterValue"] for p in json.loads(o["parameters"])}
            tags = {t["Key"]: t["Value"] for t in json.loads(o["tags"])}
            bad = pattern_mismatch(Path(tpl).read_text(), params)
            if bad:
                return fail("ValidationError", f"Parameter {bad} failed to satisfy its AllowedPattern", "CreateStack")
            sid = stack_arn(name, str(uuid.uuid4()))
            stacks[name] = {
                "id": sid,
                "status": "CREATE_IN_PROGRESS",
                "params": params,
                "tags": tags,
                "role": o["role-arn"],
            }
            delay = float(os.environ.get("FAKE_AWS_CREATE_DELAY_S", "0"))
            if delay > 0:  # CloudFormation keeps going on its own, whatever happens to the caller
                subprocess.Popen(  # noqa: S603
                    [sys.executable, __file__, "fake", "complete-stack", name, str(delay)],
                    start_new_session=True,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            else:
                complete_creation(st, name)
            kill_caller = os.environ.get("FAKE_AWS_KILL_CALLER_AFTER") == "create-stack"
            if not kill_caller:
                print(json.dumps({"StackId": sid}))
        elif op == "describe-stack-resource":
            if (
                stack
                and by_id
                and stack["status"].startswith("DELETE")
                and os.environ.get("FAKE_AWS_FAILED_HOST_DETAIL") == "1"
            ):
                print(json.dumps({"StackResourceDetail": {"ResourceStatus": "CREATE_FAILED"}}))
                return 0
            if not stack or "outputs" not in stack or stack["status"].startswith("DELETE"):
                return fail(
                    "ValidationError", f"Resource Host does not exist for stack {name}", "DescribeStackResource"
                )
            print(json.dumps({"StackResourceDetail": {"PhysicalResourceId": IID, "ResourceStatus": "CREATE_COMPLETE"}}))
            return 0
        elif op == "deploy":  # the base stack (validation-base.yaml), as `cloudformation deploy` does it
            assert Path(o["template-file"]).is_file() and "--no-fail-on-empty-changeset" in sys.argv
            assert "CAPABILITY_NAMED_IAM" in sys.argv
            body = Path(o["template-file"]).read_text()
            params = dict(x.split("=", 1) for x in multi(sys.argv[1:], "--parameter-overrides"))
            same = stack and stack.get("params") == params and stack.get("template") == body
            if same and stack["status"].endswith("_COMPLETE"):
                print(f"\nNo changes to deploy. Stack {name} is up to date")
                return 0
            refused = params.get("SubnetId") == st.get("deploy_fail_subnet")  # only updates to that subnet fail
            if os.environ.get("FAKE_AWS_DEPLOY_FAIL") == "1" or refused:
                return fail("ValidationError", "simulated deploy failure", "CreateChangeSet")
            try:
                stacks[name] = deployed_base(st, name, body, params, stack)
            except DeployError as exc:  # CloudFormation rolls back: nothing of it stays
                print(f"\nFailed to create/update the stack: {exc}", file=sys.stderr)
                return 255
            print(f"\nSuccessfully created/updated stack - {name}")
            return 0
        elif op == "get-template":
            if not stack or stack["status"] == "DELETE_COMPLETE":
                return fail("ValidationError", f"Stack with id {name} does not exist", "GetTemplate")
            print(json.dumps({"TemplateBody": stack.get("template", "")}))
            return 0
        elif op == "list-stack-resources":
            if not stack or stack["status"] == "DELETE_COMPLETE":
                return fail("ValidationError", f"Stack with id {name} does not exist", "ListStackResources")
            res = [
                {
                    "LogicalResourceId": k,
                    "ResourceType": v["type"],
                    "PhysicalResourceId": v["physical"],
                    "ResourceStatus": "CREATE_COMPLETE",
                }
                for k, v in stack.get("resources", {}).items()
            ]
            print(json.dumps({"StackResourceSummaries": res}))
            return 0
        elif op == "describe-stack-events":
            if os.environ.get("FAKE_AWS_EVENTS_FAIL") == "1":
                return fail("Throttling", "Rate exceeded", "DescribeStackEvents")
            if not stack or (stack["status"] == "DELETE_COMPLETE" and not by_id):  # as AWS: by name it is gone
                return fail("ValidationError", f"Stack [{ref}] does not exist", "DescribeStackEvents")
            print(json.dumps({"StackEvents": stack.get("events", [])}))
            return 0
        elif op == "delete-stack":
            if not stack:
                return 0
            if os.environ.get("FAKE_AWS_DELETE_FAIL") == "1":
                stack["status"] = "DELETE_FAILED"
                if IID in regional(st).get("instances", {}):  # the instance went; the volume did not
                    terminate(st, IID, "Client.UserInitiatedShutdown", "instance-terminated-by-user")
                return 0
            stack["status"] = "DELETE_IN_PROGRESS"
            stack |= {"polls_left": delete_polls(), "ends": "DELETE_COMPLETE"}
            rg = regional(st)
            inst = rg.get("instances", {}).get(IID)
            if inst and inst["tags"].get("aws:cloudformation:stack-id") == stack.get("id"):
                if not inst.get("terminated"):
                    terminate(st, IID, "Client.UserInitiatedShutdown", "instance-terminated-by-user")
            if rg.get("volumes", {}).get(VOL, {}).get("stack_id") == stack.get("id"):
                rg["volumes"].pop(VOL)
            for key in [k for k, v in rg.get("schedules", {}).items() if v.get("stack_id") == stack.get("id")]:
                rg["schedules"].pop(key)  # the in-stack watchdog goes with its stack
            return 0
        else:
            return fail("InvalidAction", op)
    if kill_caller:
        os.kill(os.getppid(), signal.SIGKILL)  # the runner is lost before it learns the StackId
        return 0
    return 0


def ssm(op: str, o: dict[str, str]) -> int:
    state_dir = Path(os.environ["FAKE_AWS_DIR"])
    if op == "send-command":
        command = json.loads(o["parameters"])["commands"][0]
        with state() as st:
            current = inst_state(st, o["instance-ids"])
        if current != "running":
            return fail("InvalidInstanceId", "Instances not in a valid state for account", "SendCommand")
        bad = os.environ.get("FAKE_AWS_RUN_FAIL")
        if bad and bad in command:
            return fail("InternalServerError", "Run Command failed", "SendCommand")
        r = subprocess.run(["bash", "-c", command], capture_output=True, text=True, check=False)
        cid = uuid.uuid4().hex
        (state_dir / f"cmd-{cid}.json").write_text(
            json.dumps({"rc": r.returncode, "out": r.stdout, "err": r.stderr, "command": command})
        )
        print(cid)
        return 0
    if op == "get-command-invocation":
        rec = json.loads((state_dir / f"cmd-{o['command-id']}.json").read_text())
        field = o["query"]
        if field == "Status":
            print("Success" if rec["rc"] == 0 else "Failed")
        elif field == "StandardOutputContent":
            sys.stdout.write(rec["out"][:24000])  # the limit of GetCommandInvocation
        else:
            sys.stdout.write(rec["err"])
        return 0
    if op == "start-session":
        os.execvp("sleep", ["sleep", "3600"])  # noqa: S606 - the port-forwarding session, killed with its group
    with state() as st:
        assert st is not None, f"ssm {op} needs a seeded state.json"
        params = regional(st).setdefault("params", {})
        name = o.get("name", "")
        if op == "describe-instance-information":
            online = IID in regional(st).get("instances", {}) and inst_state(st, IID) == "running"
            print(
                json.dumps({"InstanceInformationList": [{"InstanceId": IID, "PingStatus": "Online"}] if online else []})
            )
            return 0
        if op == "get-parameter":
            if name not in params:
                return fail("ParameterNotFound", name, "GetParameter")
            if o.get("query") == "Parameter.Value":  # run-server.sh on the host: --query ... --output text
                print(params[name]["Value"])
            else:
                print(json.dumps({"Parameter": {"Name": name, **params[name]}}))
            return 0
        if op == "put-parameter":
            if name in params and "overwrite" not in o:
                return fail("ParameterAlreadyExists", f"The parameter {name} already exists.", "PutParameter")
            value = o["value"]
            if value.startswith("file://"):
                value = Path(value.removeprefix("file://")).read_text().rstrip("\n")
            params[name] = {"Value": value, "Type": o.get("type", "String")}
            print(json.dumps({"Version": 1}))
            return 0
        if op == "delete-parameter":
            if params.pop(name, None) is None:
                return fail("ParameterNotFound", name, "DeleteParameter")
            return 0
    return fail("InvalidAction", op)


def scheduler(op: str, o: dict[str, str]) -> int:
    with state() as st:
        assert st is not None
        schedules = regional(st).setdefault("schedules", {})
        key = f"{o.get('group-name', 'default')}/{o.get('name')}"
        if op == "create-schedule":
            if key in schedules:
                return fail("ConflictException", key, "CreateSchedule")
            schedules[key] = {k: o.get(k) for k in ("schedule-expression", "start-date", "end-date")}
            schedules[key]["target"] = json.loads(o["target"])
            print(json.dumps({"ScheduleArn": f"arn:aws:scheduler:{REGION}:000000000000:schedule/{key}"}))
            return 0
        if op == "get-schedule":
            if key not in schedules:
                return fail("ResourceNotFoundException", key, "GetSchedule")
            sc = schedules[key]
            print(json.dumps({"Name": o.get("name"), "GroupName": o.get("group-name"), "Target": sc["target"],
                              "StartDate": sc["start-date"], "EndDate": sc["end-date"],
                              "ScheduleExpression": sc["schedule-expression"], "State": "ENABLED"}))  # fmt: skip
            return 0
        if op == "delete-schedule":
            if schedules.pop(key, None) is None:
                return fail("ResourceNotFoundException", key, "DeleteSchedule")
            return 0
    return fail("InvalidAction", op)


def fire_schedules() -> int:
    """What EventBridge Scheduler does at the schedule's time: call the target API with its input."""
    with state() as st:
        assert st is not None
        for sched in regional(st).get("schedules", {}).values():
            target = sched["target"]
            verb = target["Arn"].removeprefix("arn:aws:scheduler:::aws-sdk:ec2:")
            assert verb in ("stopInstances", "terminateInstances"), target
            for iid in json.loads(target["Input"])["InstanceIds"]:
                if iid == IID and inst_state(st, iid) in ("pending", "running"):
                    if verb == "terminateInstances":
                        terminate(st, iid, "Client.UserInitiatedShutdown", "instance-terminated-by-user")
                    elif not regional(st)["instances"][iid].get("spot"):
                        sim("stop")
            sched["fired"] = sched.get("fired", 0) + 1
    return 0


def seeded(key: str, o: dict[str, str], flag: str, field: str) -> int:
    with state() as st:
        assert st is not None
        items = [x for x in regional(st).get(key, []) if x.get(field) == o.get(flag)]
        out_key = {"subnets": "Subnets", "images": "Images"}[key]
        print(json.dumps({out_key: items}))
    return 0


def main(argv: list[str]) -> int:
    global REGION
    state_dir = Path(os.environ["FAKE_AWS_DIR"])
    state_dir.mkdir(parents=True, exist_ok=True)
    service, op = argv[0], argv[1]
    o = opts(argv[2:])
    REGION = o.get("region") or os.environ.get("AWS_REGION", "")
    with open(state_dir / "calls.jsonl", "a", encoding="utf-8") as fh:
        rec = {"ts": time.time(), "argv": argv, "profile": os.environ.get("AWS_PROFILE")}
        rec["region"] = REGION
        rec["key"] = caller_key()
        rec["env_static_key"] = bool(os.environ.get("AWS_ACCESS_KEY_ID"))
        fh.write(json.dumps(rec) + "\n")
    if (service, op) == ("fake", "fire-schedules"):
        return fire_schedules()
    if (service, op) == ("fake", "complete-stack"):  # detached: CloudFormation finishing a creation on its own
        time.sleep(float(argv[3]))
        with state() as st:
            assert st is not None
            complete_creation(st, argv[2])
        return 0
    if (service, op) == ("fake", "interrupt"):  # EC2 takes the Spot Instance back
        with state() as st:
            assert st is not None
            terminate(st, IID, "Server.SpotInstanceTermination", "instance-terminated-no-capacity")
        return 0
    if (service, op) == ("ec2", "terminate-instances"):
        with state() as st:
            if st is not None:
                terminate(st, o["instance-ids"], "Client.UserInitiatedShutdown", "instance-terminated-by-user")
            else:
                sim("stop")
        print(json.dumps({"TerminatingInstances": [{"InstanceId": o["instance-ids"]}]}))
        return 0
    if (service, op) == ("ec2", "describe-spot-instance-requests"):
        with state() as st:
            assert st is not None
            found = regional(st).get("spot_requests", {}).items()
            filters = multi(argv, "--filters")
            out = [spot_json(rid, r) for rid, r in found if spot_matches(rid, r, filters)]
            print(json.dumps({"SpotInstanceRequests": out}))
        return 0
    if (service, op) == ("ec2", "cancel-spot-instance-requests"):
        with state() as st:
            assert st is not None
            for rid in multi(argv, "--spot-instance-request-ids"):
                req = regional(st)["spot_requests"][rid]
                active = req["state"] == "active"
                req |= {"state": "cancelled", "code": "request-canceled-and-instance-running" if active else "canceled"}
        print("{}")
        return 0
    if (service, op) == ("ec2", "describe-spot-price-history"):
        with state() as st:
            price = (st or {}).get("spot_price", "1.700000")
        print(json.dumps({"SpotPriceHistory": [{"SpotPrice": price, "AvailabilityZone": o["availability-zone"]}]}))
        return 0
    if (service, op) == ("ec2", "describe-instances"):
        return describe_instances(argv, o)
    if (service, op) == ("ec2", "start-instances"):
        sim("start")
        print(json.dumps({"StartingInstances": [{"InstanceId": o["instance-ids"]}]}))
        return 0
    if (service, op) == ("ec2", "stop-instances"):
        if os.environ.get("FAKE_AWS_STOP_FAIL") == "1":
            print("An error occurred (UnauthorizedOperation) when calling StopInstances (simulated)", file=sys.stderr)
            return 254
        with state() as st:
            if st is not None and regional(st).get("instances", {}).get(o["instance-ids"], {}).get("spot"):
                return fail("UnsupportedOperation", "You can't stop a one-time Spot Instance", "StopInstances")
        sim("stop")
        print(json.dumps({"StoppingInstances": [{"InstanceId": o["instance-ids"]}]}))
        return 0
    if service == "ssm":
        return ssm(op, o)
    if service == "cloudformation":
        return cloudformation(op, o)
    if service == "scheduler":
        return scheduler(op, o)
    if service == "iam":
        with state() as st:
            assert st is not None
            if op == "list-open-id-connect-providers":
                print(json.dumps({"OpenIDConnectProviderList": [{"Arn": a} for a in st.get("oidc_providers", {})]}))
                return 0
            if op == "get-open-id-connect-provider":
                prov = st.get("oidc_providers", {}).get(o["open-id-connect-provider-arn"])
                if prov is None:
                    return fail("NoSuchEntity", "provider", "GetOpenIDConnectProvider")
                print(json.dumps(prov))
                return 0
            if op == "get-role":
                role = st.get("roles", {}).get(o["role-name"])
                if role is None:
                    return fail("NoSuchEntity", o["role-name"], "GetRole")
                print(json.dumps({"Role": {"RoleName": o["role-name"], **role}}))
                return 0
            if op == "get-policy":
                if st.get("policies", {}).get(o["policy-arn"]) is None:
                    return fail("NoSuchEntity", o["policy-arn"], "GetPolicy")
                print(json.dumps({"Policy": {"Arn": o["policy-arn"]}}))
                return 0
    if (service, op) == ("sts", "get-caller-identity"):
        with state() as st:
            identities = (st or {}).get("identities")
        if not identities:  # GPU-validation tests: any identity
            print(json.dumps({"Account": "000000000000", "Arn": f"{ACCT}:user/sim"}))
            return 0
        ident = identities.get(caller_key() or "")
        if ident is None:
            return fail(
                "InvalidClientTokenId", "The security token included in the request is invalid", "GetCallerIdentity"
            )
        print(json.dumps({"Account": ident["Account"], "Arn": ident["Arn"], "UserId": "AIDASIM"}))
        return 0
    if (service, op) == ("service-quotas", "get-service-quota"):
        with state() as st:
            assert st is not None
            key = {"L-DB2E81BA": "quota", "L-3819A6DF": "spot_quota"}[o["quota-code"]]
            value = regional(st).get(key, 0.0)
            print(json.dumps({"Quota": {"QuotaCode": o["quota-code"], "Value": value}}))
        return 0
    if (service, op) == ("ec2", "describe-instance-type-offerings"):
        flt = {f.split(",", 1)[0].split("=", 1)[1]: f.split("Values=", 1)[1] for f in multi(argv, "--filters")}
        loc, itype = flt["location"], flt["instance-type"]
        with state() as st:
            assert st is not None
            rg = regional(st)
            offered = loc in rg["offered_azs"] and itype in rg.get("offered_types", TYPES)
            offers = [{"InstanceType": itype, "Location": loc}] if offered else []
            print(json.dumps({"InstanceTypeOfferings": offers}))
        return 0
    if (service, op) == ("ec2", "describe-vpcs"):
        with state() as st:
            assert st is not None
            vpcs = {s["VpcId"] for s in regional(st).get("subnets", [])} | set(regional(st).get("vpcs", []))
            if o["vpc-ids"] not in vpcs:  # as AWS: an id of another region does not exist here
                return fail("InvalidVpcID.NotFound", f"The vpc ID '{o['vpc-ids']}' does not exist", "DescribeVpcs")
            print(json.dumps({"Vpcs": [{"VpcId": o["vpc-ids"]}]}))
        return 0
    if (service, op) == ("ec2", "describe-subnets"):
        with state() as st:
            assert st is not None
            if not any(s.get("SubnetId") == o.get("subnet-ids") for s in regional(st).get("subnets", [])):
                return fail("InvalidSubnetID.NotFound", f"The subnet ID '{o.get('subnet-ids')}' does not exist")
        return seeded("subnets", o, "subnet-ids", "SubnetId")
    if (service, op) == ("ec2", "describe-images"):
        with state() as st:
            assert st is not None
            if not any(i.get("ImageId") == o.get("image-ids") for i in regional(st).get("images", [])):
                return fail("InvalidAMIID.NotFound", f"The image id '[{o.get('image-ids')}]' does not exist")
        return seeded("images", o, "image-ids", "ImageId")
    if (service, op) == ("pricing", "get-products"):
        if REGION != "us-east-1":  # the Price List Query API has no endpoint in most regions
            return fail("EndpointConnectionError", f"no pricing endpoint in {REGION}", "GetProducts")
        flt = {f.split("Field=", 1)[1].split(",", 1)[0]: f.split("Value=", 1)[1] for f in multi(argv, "--filters")}
        with state() as st:
            seeded_prices = (st or {}).get("prices", {})
        region, itype = flt.get("regionCode", ""), flt.get("instanceType", "")
        if itype == "g6e.xlarge" and region in seeded_prices:  # a plain region key overrides the primary's price
            price = seeded_prices[region]
        else:
            price = {**DEFAULT_PRICES, **seeded_prices}.get(f"{itype}@{region}")
        product = {
            "product": {"attributes": {"regionCode": flt.get("regionCode"), "instanceType": flt.get("instanceType")}},
            "terms": {"OnDemand": {"T1": {"effectiveDate": "2026-11-01T00:00:00Z", "priceDimensions": {
                "T1.D1": {"unit": "Hrs", "pricePerUnit": {"USD": price}}}}}},
        }  # fmt: skip
        print(json.dumps({"PriceList": [json.dumps(product)] if price else []}))
        return 0
    if (service, op) == ("ec2", "describe-route-tables"):
        filters = multi(argv, "--filters")
        with state() as st:
            assert st is not None
            subnet = next((f.split("Values=")[1] for f in filters if "association.subnet-id" in f), None)
            vpc = next((f.split("Values=")[1] for f in filters if "Name=vpc-id" in f), None)
            tables = [
                t
                for t in regional(st).get("route_tables", [])
                if (subnet and t.get("subnet") == subnet) or (vpc and t.get("main") and t.get("vpc") == vpc)
            ]
            print(json.dumps({"RouteTables": tables}))
        return 0
    if (service, op) == ("ec2", "describe-volumes"):
        flt = multi(argv, "--filters")[0]
        value = flt.split("Values=", 1)[1]
        field = "stack_id" if "stack-id" in flt else "stack"
        with state() as st:
            assert st is not None
            vols = [
                {"VolumeId": v, "State": "available"}
                for v, d in regional(st).get("volumes", {}).items()
                if d.get(field) == value
            ]
            print(json.dumps({"Volumes": vols}))
        return 0
    if (service, op) == ("s3", "cp"):
        src = argv[2].removeprefix("s3://")
        shutil.copy(Path(os.environ["FAKE_AWS_S3_DIR"]) / src, argv[3])
        return 0
    print(f"fake aws: unsupported {service} {op}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
