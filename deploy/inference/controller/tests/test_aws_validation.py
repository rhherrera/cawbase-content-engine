"""The LOCAL AWS validation (deploy/inference/validation/aws_validation.py) end to end with SIMULATED AWS: the fake
`aws` CLI keeps an account state (base stack, quota, network, AMIs, SSM parameters, CloudFormation stacks, EventBridge
schedules, identities by access key), a fake STS endpoint answers boto3 (the identity probe runs the REAL boto3
credential chain against it), the "instance" is the simulated host of sim_host.sh (fake llama-server through the real
run-server.sh), Run Command runs locally, and the real bench/gpu-validation.py, controller and measure.py run step B.
No AWS resource is ever touched, and neither GitHub nor OIDC is available: a `gh` trap fails the test if called.

Cases: the local flow end to end (delete and keep-stopped) with a named profile and with environment credentials;
identity checks before any write (wrong account, CLI and boto3 disagreeing, no credentials, profile + environment
keys); plan and invalid requests write nothing; the base stack setup (create, idempotent, revoking a former CI/OIDC
role, refusing to run while it is there); a retry with the same id spends nothing; reuse of a kept stack; every
preflight refusal creates nothing; validation failure and cleanup failure reported apart; SIGTERM and SIGINT; the
process killed with SIGKILL while the AWS-side watchdog still stops the instance; secrets never reach the evidence.
Regions: the whole flow in us-west-2 with every call (children included) in that region, the base stacks of both
regions coexisting (global IAM names), cross-region ids refused before any write, the regional price checked against
the Price List API, and a failed creation diagnosed from the deleted stack's events read by StackId."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
import zipfile
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import pytest

from conftest import DEPLOY, Q8
from test_gpu_validation import SIM_HOST, Sim, wait_until

CI_SCRIPT = DEPLOY / "validation" / "aws_validation.py"
WRAPPER = DEPLOY / "bin" / "a09-aws-validation"
REPO = DEPLOY.parent.parent
ACCOUNT = "000000000000"
VPC, SUBNET, AZ, AMI = "vpc-0aaaaaaaaaaaaaaaa", "subnet-0bbbbbbbbbbbbbbbb", "us-east-1a", "ami-0ccccccccccccccc0"
# Oregon: other (fictitious) ids; VPC, subnet and AMI ids are regional
VPC2, SUBNET2, AZ2, AMI2 = "vpc-0dddddddddddddddd", "subnet-0eeeeeeeeeeeeeeee", "us-west-2a", "ami-0ffffffffffffffff0"
NET = {"us-east-1": (VPC, SUBNET, AZ, AMI), "us-west-2": (VPC2, SUBNET2, AZ2, AMI2)}
AMI_PARAM = "/aws/service/deeplearning/ami/x86_64/base-oss-nvidia-driver-gpu-ubuntu-24.04/latest/ami-id"
BASE = "cce-a09-validation-base"
PROFILE_KEY, ENV_KEY, OTHER_KEY = "sim-profile-access-key", "sim-env-access-key", "sim-other-access-key"
OPERATOR = f"arn:aws:iam::{ACCOUNT}:user/sim-operator"
BASE_OUT = {
    "CfnExecutionRoleArn": f"arn:aws:iam::{ACCOUNT}:role/cce-a09-cfn-execution",
    "HostPermissionsBoundaryArn": f"arn:aws:iam::{ACCOUNT}:policy/cce-a09-host-boundary",
    "WatchdogRoleArn": f"arn:aws:iam::{ACCOUNT}:role/cce-a09-watchdog",
    "WatchdogScheduleGroup": "cce-inference-watchdog",
}
ACCESS = BASE_OUT  # the outputs the validation stacks use


def base_out(region: str) -> dict[str, str]:
    """The outputs of a region's base stack: us-east-1 keeps its names, us-west-2 suffixes them (global IAM)."""
    sfx = "" if region == "us-east-1" else f"-{region}"
    return {
        "CfnExecutionRoleArn": f"arn:aws:iam::{ACCOUNT}:role/cce-a09-cfn-execution{sfx}",
        "HostPermissionsBoundaryArn": f"arn:aws:iam::{ACCOUNT}:policy/cce-a09-host-boundary{sfx}",
        "WatchdogRoleArn": f"arn:aws:iam::{ACCOUNT}:role/cce-a09-watchdog{sfx}",
        "WatchdogScheduleGroup": "cce-inference-watchdog",
    }


READ_ONLY = re.compile(r"^(describe-|get-|list-|validate-)")


def load_ci() -> Any:
    spec = importlib.util.spec_from_file_location("aws_validation", CI_SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["aws_validation"] = mod
    spec.loader.exec_module(mod)
    return mod


ci = load_ci()


def request(rid: str = "a09-1-sim-001", region: str = "us-east-1", **over: Any) -> dict[str, Any]:
    doc = json.loads((DEPLOY / "validation" / "request.example.json").read_text())
    doc["id"] = rid
    vpc, subnet, az, _ = NET[region]
    doc["aws"] = {"account_id": ACCOUNT, "region": region, "instance_type": "g6e.xlarge", "base_stack": BASE}
    doc["network"] = {"vpc_id": vpc, "subnet_id": subnet, "availability_zone": az, "assign_public_ip": True}
    doc["ami"] = "resolve-latest"
    doc["stack"] = {"name": f"cce-inference-{rid}", "mode": "create", "after_run": "delete"}
    doc["limits"] = {"max_runtime_minutes": 60, "bootstrap_timeout_minutes": 15}
    doc["validation"] = {"profiles": ["reference-8k-1slot"], "requests": 2, "prompt_tokens": 200}
    for key, value in over.items():
        doc[key] = value
    return doc


def regional_state(region: str) -> dict[str, Any]:
    vpc, subnet, az, ami = NET[region]
    return {
        "quota": 4.0,
        "offered_azs": [az],
        "subnets": [
            {
                "SubnetId": subnet,
                "SubnetArn": f"arn:aws:ec2:{region}:{ACCOUNT}:subnet/{subnet}",
                "VpcId": vpc,
                "AvailabilityZone": az,
                "State": "available",
            }
        ],
        "route_tables": [
            {
                "subnet": subnet,
                "Routes": [{"DestinationCidrBlock": "0.0.0.0/0", "GatewayId": "igw-0sim", "State": "active"}],
            }
        ],
        "images": [
            {
                "ImageId": ami,
                "Name": "Deep Learning Base OSS Nvidia Driver GPU AMI (Ubuntu 24.04) 20261119",
                "ImageOwnerAlias": "amazon",  # the DescribeImages field name (real response shape)
                "OwnerId": "898082745236",
                "Public": True,
                "State": "available",
                "Architecture": "x86_64",
            }
        ],
        "params": {AMI_PARAM: {"Value": ami, "Type": "String"}},
        "stacks": {},
        "instances": {},
        "volumes": {},
        "schedules": {},
    }


def base_stack(st: dict[str, Any], rg: dict[str, Any], region: str) -> None:
    """A ready base stack in `rg` (a region's state) deployed from validation-base.yaml, with its global IAM."""
    vpc, subnet, _, _ = NET[region]
    out = base_out(region)
    sid = f"arn:aws:cloudformation:{region}:{ACCOUNT}:stack/{BASE}/seeded"
    role_exec, role_wd = out["CfnExecutionRoleArn"].split("/")[-1], out["WatchdogRoleArn"].split("/")[-1]
    rg["stacks"][BASE] = {
        "id": sid,
        "status": "CREATE_COMPLETE",
        "params": {"VpcId": vpc, "SubnetId": subnet, "InstanceType": "g6e.xlarge"},
        "outputs": {**out, "AllowedVpcId": vpc, "AllowedSubnetId": subnet},
        "resources": {
            "CfnExecutionRole": {"type": "AWS::IAM::Role", "physical": role_exec},
            "HostPermissionsBoundary": {
                "type": "AWS::IAM::ManagedPolicy",
                "physical": out["HostPermissionsBoundaryArn"],
            },
            "WatchdogRole": {"type": "AWS::IAM::Role", "physical": role_wd},
            "WatchdogScheduleGroup": {"type": "AWS::Scheduler::ScheduleGroup", "physical": "cce-inference-watchdog"},
        },
        "template": ci.BASE_TEMPLATE.read_text(),
    }

    def svc_role(name: str, service: str) -> dict[str, Any]:
        stmt = {"Effect": "Allow", "Principal": {"Service": service}, "Action": "sts:AssumeRole"}
        doc = {"Statement": [stmt]}
        return {"Arn": f"arn:aws:iam::{ACCOUNT}:role/{name}", "AssumeRolePolicyDocument": doc, "stack_id": sid}

    st["roles"][role_exec] = svc_role(role_exec, "cloudformation.amazonaws.com")
    st["roles"][role_wd] = svc_role(role_wd, "scheduler.amazonaws.com")
    st["policies"][out["HostPermissionsBoundaryArn"]] = {"stack_id": sid}


class FakeSts:
    """STS GetCallerIdentity for boto3 (AWS_ENDPOINT_URL_STS): the identity of the access key in the SigV4 header,
    from the same account state as the fake CLI. `override` makes boto3 see someone else."""

    def __init__(self, state_file: Path) -> None:
        self.state_file = state_file
        self.override: dict[str, str] | None = None
        self.calls: list[dict[str, str]] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                self.rfile.read(int(self.headers.get("Content-Length", 0)))
                m = re.search(r"Credential=([^/]+)/\d+/([^/]+)/sts/", self.headers.get("Authorization", ""))
                key, region = (m.group(1), m.group(2)) if m else ("", "")
                outer.calls.append({"key": key, "region": region})
                ids = json.loads(outer.state_file.read_text()).get("identities", {})
                ident = outer.override or ids.get(key)
                if ident is None:
                    body = b"<ErrorResponse><Error><Code>InvalidClientTokenId</Code><Message>x</Message></Error></ErrorResponse>"
                    self.send_response(403)
                else:
                    body = (
                        '<GetCallerIdentityResponse xmlns="https://sts.amazonaws.com/doc/2011-06-15/">'
                        f"<GetCallerIdentityResult><Arn>{ident['Arn']}</Arn><UserId>AIDASIM</UserId>"
                        f"<Account>{ident['Account']}</Account></GetCallerIdentityResult>"
                        "<ResponseMetadata><RequestId>sim</RequestId></ResponseMetadata></GetCallerIdentityResponse>"
                    ).encode()
                    self.send_response(200)
                self.send_header("Content-Type", "text/xml")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args: Any) -> None:
                pass

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


class CiSim(Sim):
    """Sim (test_gpu_validation) plus a seeded fake account, a fake STS, local AWS profiles and the overrides."""

    def __init__(self, tmp: Path, fake_model: dict[str, str]) -> None:
        super().__init__(tmp, fake_model)
        self.fake = tmp / "fake-aws"
        self.fake.mkdir()
        self.bin = tmp / "bin"
        self.bin.mkdir()
        (self.bin / "aws").symlink_to(tmp / "aws")  # the host's run-server.sh calls `aws` from PATH
        plugin = self.bin / "session-manager-plugin"
        plugin.write_text("#!/bin/sh\necho 1.2.0-sim\n")
        plugin.chmod(0o755)
        self.gh_trap = tmp / "gh-called"
        trap = self.bin / "gh"
        trap.write_text(f'#!/bin/sh\necho "$@" >> {self.gh_trap}\nexit 1\n')
        trap.chmod(0o755)
        self.seed()
        self.sts = FakeSts(self.fake / "state.json")
        creds = tmp / "aws-credentials"
        creds.write_text(
            f"[sim-operator]\naws_access_key_id = {PROFILE_KEY}\naws_secret_access_key = simsecretprofile0001\n"
            f"[sim-other]\naws_access_key_id = {OTHER_KEY}\naws_secret_access_key = simsecretother000003\n"
        )
        (tmp / "aws-config").write_text("[profile sim-operator]\n[profile sim-other]\n")
        self.cievidence = tmp / "ev"
        self.work = tmp / "work"
        port = self.port
        # nothing of the developer's AWS or GitHub session leaks into the simulation
        self.env = {
            k: v
            for k, v in self.env.items()
            if not k.startswith(("AWS_", "GITHUB_", "ACTIONS_", "GH_")) and k != "CCE_A09_ACCESS_STACK"
        }
        self.env.update(
            {
                "PATH": f"{self.bin}:{os.environ['PATH']}",
                "AWS_SHARED_CREDENTIALS_FILE": str(creds),
                "AWS_CONFIG_FILE": str(tmp / "aws-config"),
                "AWS_ENDPOINT_URL_STS": self.sts.url,
                "AWS_EC2_METADATA_DISABLED": "true",
                "CCE_CI_CONTROLLER_TEMPLATE": str(self.cfg),
                "CCE_IAM_SETTLE_S": "0",
                "CCE_CI_HOST_BOOTSTRAP_CMD": f"cat {tmp / 'bootstrap.log'}",
                "CCE_CI_HOST_CLOUD_INIT_CMD": f"cat {tmp / 'cloud-init-status'}",
                "CCE_CI_HOST_SERVICE_CMD": f"{SIM_HOST} {tmp} describe | sed s/running/active/",
                "CCE_CI_HOST_HEALTH_CMD": f"curl -s -o /dev/null -w '%{{http_code}}' -m 5 "
                f"http://127.0.0.1:{port}/health || true",
            }
        )
        self.profile: str | None = "sim-operator"

    def seed(self, region: str = "us-east-1", **over: Any) -> None:
        """The account with `region` as the fake's home region: its network, AMI and a ready base stack (IAM is
        global: the base stack's roles and boundary). Other regions are added with add_region."""
        st: dict[str, Any] = {
            "home_region": region,
            "identities": {
                PROFILE_KEY: {"Account": ACCOUNT, "Arn": OPERATOR},
                ENV_KEY: {"Account": ACCOUNT, "Arn": f"arn:aws:sts::{ACCOUNT}:assumed-role/SimSSO/operator"},
                OTHER_KEY: {"Account": "111111111111", "Arn": "arn:aws:iam::111111111111:user/someone"},
            },
            "roles": {},
            "policies": {},
            **regional_state(region),
        }
        base_stack(st, st, region)
        st.update(over)
        (self.fake / "state.json").write_text(json.dumps(st, indent=1))
        self.region = region

    def add_region(self, region: str, *, with_base: bool = False) -> None:
        """Another region's network and AMI (and, optionally, its ready base stack) next to the home region's."""

        def pre(s: dict[str, Any]) -> None:
            rg = s.setdefault("regions", {}).setdefault(region, regional_state(region))
            if with_base:
                base_stack(s, rg, region)

        self.patch_state(pre)

    def state(self) -> dict[str, Any]:
        return json.loads((self.fake / "state.json").read_text())

    def patch_state(self, fn: Any) -> None:
        st = self.state()
        fn(st)
        (self.fake / "state.json").write_text(json.dumps(st, indent=1))

    def host_reads_key_from_ssm(self, stack: str) -> None:
        """server.env as bootstrap.sh writes it on AWS: the API key comes from SSM at every server start, in the
        stack's region (bootstrap.sh --region ${AWS::Region})."""
        with self.env_file.open("a") as fh:
            fh.write(f"CCE_API_KEY_FILE={self.tmp / 'host-api-key'}\n")
            fh.write(f"CCE_API_KEY_SSM_PARAM=/cce/inference/validation/{stack}/api-key\n")
            fh.write(f"CCE_AWS_REGION={self.region}\n")

    def write_request(self, doc: dict[str, Any]) -> Path:
        path = self.tmp / "requests" / f"{doc['id']}.json"
        path.parent.mkdir(exist_ok=True)
        path.write_text(json.dumps(doc))
        return path

    def ci(
        self, *args: str, env: dict[str, str] | None = None, timeout: float = 900
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(CI_SCRIPT), *args],
            capture_output=True,
            text=True,
            env={**self.env, **(env or {})},
            timeout=timeout,
            check=False,
        )

    def common(self, req: Path, ev: Path) -> list[str]:
        return [
            "--request",
            str(req),
            "--evidence",
            str(ev),
            "--python",
            sys.executable,
            *(["--profile", self.profile] if self.profile else []),
        ]

    def run_args(self, req: Path, ev: Path | None = None, cmd: str = "run") -> list[str]:
        ev = ev or self.cievidence
        return [cmd, *self.common(req, ev), "--workdir", str(self.work), "--tunnel-port", str(self.port)]

    def run_ci(self, req: Path, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        return self.ci(*self.run_args(req), env=env)

    def cleanup(self, req: Path, ev: Path, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        return self.ci("cleanup", *self.common(req, ev), env=env)

    def evj(self, name: str, base: Path | None = None) -> Any:
        return json.loads(((base or self.cievidence) / name).read_text())

    def calls(self) -> list[dict[str, Any]]:
        path = self.fake / "calls.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def calls_of(self, *words: str) -> int:
        return sum(1 for c in self.calls() if all(w in c["argv"] for w in words))

    def writes(self) -> list[list[str]]:
        """Every AWS call that is not a read (the fake's own `fake ...` hooks apart)."""
        return [
            c["argv"]
            for c in self.calls()
            if len(c["argv"]) > 1
            and c["argv"][0] != "fake"
            and not READ_ONLY.match(c["argv"][1])
            and c["argv"][:2] != ["sts", "get-caller-identity"]
        ]


@pytest.fixture
def cs(tmp_path: Path, fake_model: dict[str, str]):
    s = CiSim(tmp_path, fake_model)
    yield s
    s.sts.server.shutdown()
    subprocess.run([str(SIM_HOST), str(tmp_path), "stop"], check=False)


def all_evidence_bytes(*dirs: Path) -> bytes:
    return b"".join(p.read_bytes() for d in dirs if d.exists() for p in d.rglob("*") if p.is_file())


# --- request schema (offline) -----------------------------------------------------------------------------------


def test_the_example_request_is_valid_fictitious_and_within_its_spend_ceiling():
    req = ci.load_request(ci.EXAMPLE_REQUEST, local=False)
    assert req["stack"]["after_run"] in ("keep-stopped", "delete") and req["model"] == Q8
    assert ci.worst_case_usd(req) <= req["authorization"]["max_spend_usd"]
    assert req["aws"]["account_id"] == "123456789012" and req["network"]["vpc_id"] == "vpc-0123456789abcdef0"
    assert req["parity"] is None
    r = subprocess.run([sys.executable, str(CI_SCRIPT), "check"], capture_output=True, text=True, check=False)
    assert r.returncode == 0, r.stderr


@pytest.mark.parametrize(
    ("mutate", "error"),
    [
        (lambda d: d["stack"].pop("after_run"), "stack: missing ['after_run']"),
        (lambda d: d["stack"].update(after_run="keep"), "stack.after_run"),
        (lambda d: d["authorization"].update(spend_approved=False), "spend_approved and network_approved"),
        (lambda d: d["authorization"].update(max_spend_usd=1), "below the worst case"),
        (lambda d: d["aws"].update(region="eu-west-1"), "aws.region: one of ['us-east-1', 'us-west-2']"),
        (
            lambda d: d["aws"].update(region="us-west-2"),
            "network.availability_zone: an Availability Zone of aws.region",
        ),
        (lambda d: d["network"].update(availability_zone="us-west-2a"), "network.availability_zone"),
        (lambda d: d["aws"].update(instance_type="g6.xlarge"), "aws.instance_type"),
        (lambda d: d["aws"].update(instance_types=["g6e.xlarge", "g6e.2xlarge"]), "exactly one of instance_type"),
        (lambda d: d["aws"].pop("instance_type"), "exactly one of instance_type"),
        (lambda d: d["aws"].pop("account_id"), "aws: missing ['account_id']"),
        (lambda d: d["aws"].update(account_id=123456789012), "aws.account_id"),
        (lambda d: d["aws"].update(base_stack="bad name"), "aws.base_stack"),
        (lambda d: d.update(schema_version=1), "schema_version: must be 2"),
        (lambda d: d.update(model="qwen3.6-27b-q4km"), "model: must be qwen3.6-27b-q8_0"),
        (lambda d: d.update(extra=1), "unknown keys ['extra']"),
        (lambda d: d["limits"].update(max_runtime_minutes=600), "limits.max_runtime_minutes"),
        (lambda d: d["limits"].pop("max_runtime_minutes"), "limits: missing"),
        (lambda d: d["network"].update(client_cidr="8.8.8.0/24"), "network.client_cidr"),
        (lambda d: d["validation"].update(profiles=["nope"]), "unknown profiles"),
        (lambda d: d["stack"].update(name="other-stack"), "stack.name"),
        (lambda d: d.update(id="Bad_Id"), "id:"),
        (lambda d: d.update(parity={"s3_uri": "s3://b/k.zip", "sha256": "0" * 64}), "parity: missing ['zip_path']"),
        (lambda d: d.update(parity={"zip_path": "relative/results.zip"}), "parity.zip_path"),
        (
            lambda d: d.update(evaluation={"thresholds_path": "/x/t.json", "thresholds_sha256": "0" * 64}),
            "evaluation: needs parity.zip_path",
        ),
        (lambda d: d.update(evaluation={"thresholds_path": "t.json"}), "evaluation: missing ['thresholds_sha256']"),
    ],
)
def test_invalid_requests_are_refused_offline(mutate: Any, error: str):
    doc = request()
    mutate(doc)
    errors = ci.validate_request(doc)
    assert any(error in e for e in errors), errors


def test_a_request_inside_the_checkout_is_refused_before_any_aws_call(cs: CiSim):
    inside = REPO / "deploy" / "inference" / "validation" / "request.example.json"
    for cmd in ("plan", "setup", "run", "cleanup"):
        r = cs.ci(cmd, "--request", str(inside), "--evidence", str(cs.tmp / f"ev-{cmd}"))
        assert r.returncode == 2 and "OUTSIDE the checkout" in r.stderr, r.stderr
    assert cs.calls() == []


def test_an_invalid_request_reads_and_writes_nothing_in_aws(cs: CiSim):
    doc = request()
    doc["authorization"]["network_approved"] = False
    req = cs.write_request(doc)
    for cmd in ("plan", "setup", "run", "cleanup"):
        r = cs.ci(cmd, *cs.common(req, cs.tmp / f"ev-{cmd}"))
        assert r.returncode == 2 and "INVALID REQUEST" in r.stderr, r.stderr
    assert cs.calls() == [] and cs.sts.calls == []


# --- end to end with simulated AWS --------------------------------------------------------------------------------


def test_new_request_runs_end_to_end_and_deletes_with_verification(cs: CiSim):
    doc = request()
    cs.host_reads_key_from_ssm(doc["stack"]["name"])
    req = cs.write_request(doc)
    r = cs.run_ci(req)
    assert r.returncode == 0, r.stdout + r.stderr + (cs.cievidence / "gpu-validation.log").read_text()
    out = cs.evj("outcome.json")
    assert out["validation"] == "validated" and out["exit"] == 0 and out["cleanup_in_run"] == "verified"
    # a single-type request: one attempt, its type validated, no alternative, the base stack never touched
    assert out["instance_types"] == ["g6e.xlarge"] and out["validated_instance_type"] == "g6e.xlarge"
    assert "alternative" not in out and "base_stack_restore" not in out and cs.calls_of("cloudformation", "deploy") == 0
    assert [a["result"] for a in out["attempts"]] == ["provisioned"] and "INSTANCE TYPE:      g6e.xlarge" in r.stdout
    assert (cs.cievidence / "attempts" / "1-g6e.xlarge" / "cleanup.json").exists()
    # preflight checked quota, network, AMI, template and recorded them; the id was claimed before anything else
    pre = cs.evj("preflight.json")
    assert pre["quota"]["g_vt_vcpu_quota"] == 4.0 and pre["network"]["outbound"] == "igw"
    assert pre["ami"]["ImageId"] == AMI and pre["checks"]["template_up_to_date"] is True
    assert pre["parity"]["status"] == "pending"
    # identity: the same operator for the CLI and for boto3, in us-east-1 and the request's account, checked first
    assert pre["identity"]["arn"] == OPERATOR == pre["identity"]["boto3_arn"]
    assert pre["identity"]["account"] == ACCOUNT and pre["identity"]["boto3_region"] == "us-east-1"
    calls = cs.calls()
    first_write = next(i for i, c in enumerate(calls) if c["argv"] in cs.writes())
    assert calls[0]["argv"][:2] == ["sts", "get-caller-identity"] and first_write > 0
    # every AWS call, the children's included (gpu-validation.py, ssm-run.sh, the controller), used the same
    # credentials and region; boto3 resolved the same key through its own chain
    assert {c["key"] for c in calls} == {PROFILE_KEY} and {c["region"] for c in calls} == {"us-east-1"}
    assert cs.sts.calls and {c["key"] for c in cs.sts.calls} == {PROFILE_KEY}
    assert {c["region"] for c in cs.sts.calls} == {"us-east-1"}
    # no GitHub, no OIDC: the gh trap was never called and no web-identity call was made
    assert not cs.gh_trap.exists() and not any("web-identity" in " ".join(c["argv"]) for c in calls)
    claim0 = cs.evj("claim.json")
    assert claim0["operator"] == OPERATOR and claim0["run_id"].startswith("local-") and claim0["checkout"]["commit"]
    st = cs.state()
    claim = json.loads(st["params"][f"/cce/inference/validation-runs/{doc['id']}"]["Value"])
    assert claim["id"] == doc["id"] and claim["status"] == "validated" and claim["cleanup"] == "verified"
    # step A: the stack with the request's parameters, through the execution role, the watchdog armed in AWS
    stack = st["stacks"][doc["stack"]["name"]]
    assert stack["role"] == ACCESS["CfnExecutionRoleArn"]
    p = stack["params"]
    assert (p["InstanceType"], p["ImageId"], p["SubnetId"], p["AvailabilityZone"]) == ("g6e.xlarge", AMI, SUBNET, AZ)
    assert p["HostPermissionsBoundaryArn"] == ACCESS["HostPermissionsBoundaryArn"] and p["ClientCidr"] == ""
    assert stack["tags"]["cce:validation-id"] == doc["id"] and stack["tags"]["cce:after-run"] == "delete"
    # the AWS-side stop is a resource of the stack (created by CloudFormation with the instance), bound to the limit
    wd = cs.evj("watchdog.json")
    assert wd["kind"] == "in_stack" and wd["targets"] == ["i-0sim"] and wd["every_minutes"] == 10
    claimed = ci.dt.datetime.fromisoformat(claim["claimed_at"].replace("Z", "+00:00")).timestamp()
    start = ci.dt.datetime.fromisoformat(p["WatchdogStart"].replace("Z", "+00:00")).timestamp()
    assert abs(start - (claimed + (60 + ci.WATCHDOG_GRACE_MIN) * 60)) <= 5  # spend limit: max_runtime + grace
    assert p["WatchdogRoleArn"] == ACCESS["WatchdogRoleArn"] and stack["tags"]["cce:claim-token"] == claim["token"]
    prov = cs.evj("provision.json")
    tl = prov["timeline"]
    assert tl["create_stack"] <= tl["instance_created"] <= tl["bootstrap_done"] <= tl["stopped_for_validation"]
    assert prov["first_load_gpu_offload"]["status"] == "verified"
    assert "units installed; server started" in (cs.cievidence / "bootstrap.log").read_text()
    # step B: gpu-validation.py from stopped, job-driven start, GPU offload log, verdicts, verified stop
    gv = out["gpu_validation"]
    assert gv["outcome"] == "validated" and gv["verdicts"]["reference-8k-1slot"]["verdict"] == "pass"
    assert out["gpu_offload"]["job-cycle"]["status"] == "verified"
    assert (
        "offloaded 65/65 layers to GPU"
        in (cs.cievidence / "gpu-validation" / "server-journal-job-cycle.log").read_text()
    )
    assert cs.evj("gpu-validation/final-state.json")["instance_stopped"] is True
    assert out["parity"]["status"] == "pending" and "not configured" in out["parity"]["reason"]
    # cleanup (delete): stack gone, instance terminated, no volume, API key parameter deleted, watchdog disarmed
    clean = cs.evj("cleanup-run.json")
    assert clean["outcome"] == "verified" and clean["stack_deleted"] is True and clean["volumes_left"] == []
    assert clean["api_key_parameter_deleted"] is True and clean["watchdog"] == "no_runner_schedule"
    assert clean["ownership"] == "owned" and clean["owner_record"] == "deleted"
    st = cs.state()
    assert not any(k.startswith(ci.OWNER_PREFIX) for k in st["params"])
    assert doc["stack"]["name"] not in [n for n, s in st["stacks"].items() if s["status"] != "DELETE_COMPLETE"]
    assert st["instances"]["i-0sim"].get("terminated") and st["schedules"] == {} and st["volumes"] == {}
    # a separate `cleanup` (idempotent) verifies the same
    r2 = cs.cleanup(req, cs.tmp / "ev-cleanup")
    assert r2.returncode == 0, r2.stderr
    assert cs.evj("cleanup.json", cs.tmp / "ev-cleanup")["outcome"] == "verified"
    # never a secret in the evidence: the endpoint key (from the fake SSM) and no file named like a key
    key = st["params"].get(f"/cce/inference/validation/{doc['stack']['name']}/api-key")
    assert key is None  # deleted with the stack
    assert not list(cs.cievidence.rglob("api-key*"))
    assert cs.calls_of("ec2", "start-instances") == 0  # the controller started it (command backend), by demand
    # like the real host, every server start read the key from SSM (run-server.sh), never from the user data
    assert cs.calls_of("ssm", "get-parameter", "--with-decryption", "Parameter.Value") >= 2


def test_keep_stopped_then_retry_spends_nothing_then_a_new_request_reuses_the_stack(cs: CiSim):
    doc = request(
        "a09-1-sim-keep", stack={"name": "cce-inference-a09-keep", "mode": "create", "after_run": "keep-stopped"}
    )
    cs.host_reads_key_from_ssm(doc["stack"]["name"])
    req = cs.write_request(doc)
    r = cs.run_ci(req)
    assert r.returncode == 0, r.stdout + r.stderr
    clean = cs.evj("cleanup-run.json")
    assert clean["outcome"] == "verified" and clean["kept"] is True
    assert clean["instance"] == {"id": "i-0sim", "state": "stopped"} and clean["ownership"] == "owned"
    assert "EBS" in clean["residual"] and clean["watchdog"] == "no_runner_schedule"
    st = cs.state()
    (sched,) = st["schedules"].values()  # the in-stack watchdog stays with the kept stack, inert after its end date
    assert sched["created_by"] == "cloudformation" and sched["end-date"] > sched["start-date"]
    owner = json.loads(st["params"][ci.OWNER_PREFIX + doc["stack"]["name"]]["Value"])
    assert owner["owner_id"] == doc["id"] and owner["instance_id"] == "i-0sim" and owner["stack_id"]
    assert st["stacks"][doc["stack"]["name"]]["status"] == "CREATE_COMPLETE" and st["volumes"]
    key_param = f"/cce/inference/validation/{doc['stack']['name']}/api-key"
    key = st["params"][key_param]["Value"]
    assert st["params"][key_param]["Type"] == "SecureString" and len(key) == 64
    assert key.encode() not in all_evidence_bytes(cs.cievidence)  # used by the host and this process, never saved
    creates = cs.calls_of("cloudformation", "create-stack")

    # retry of the same request (the same id run again): no new spend, cleanup re-verified
    retry_ev = cs.tmp / "ev-retry"
    r = cs.ci(*cs.run_args(req, retry_ev))
    assert r.returncode == 3, r.stdout + r.stderr
    assert "DUPLICATE" in r.stderr and "no new spend" in r.stderr
    dup = cs.evj("duplicate.json", retry_ev)
    assert dup["claim"]["id"] == doc["id"] and dup["claim"]["status"] == "validated"
    assert cs.calls_of("cloudformation", "create-stack") == creates and cs.host_state() == "stopped"
    assert not (retry_ev / "claim.json").exists()
    r = cs.cleanup(req, cs.tmp / "ev-retry-cleanup")
    assert r.returncode == 0 and cs.evj("cleanup.json", cs.tmp / "ev-retry-cleanup")["kept"] is True

    # a NEW request reuses the kept stack (no bootstrap), then deletes it
    doc2 = request("a09-1-sim-reuse", stack={"name": doc["stack"]["name"], "mode": "reuse", "after_run": "delete"})
    req2 = cs.write_request(doc2)
    ev2 = cs.tmp / "ev-reuse"
    r = cs.ci(*cs.run_args(req2, ev2))
    assert r.returncode == 0, r.stdout + r.stderr
    assert cs.calls_of("cloudformation", "create-stack") == creates  # reused, not created
    assert cs.evj("outcome.json", ev2)["validation"] == "validated"
    assert cs.evj("provision.json", ev2)["owner"]["adopted_from"] == doc["id"]  # explicit adoption
    assert cs.evj("watchdog.json", ev2)["kind"] == "runner"  # armed by this process before any start
    (armed,) = [c["argv"] for c in cs.calls() if c["argv"][:2] == ["scheduler", "create-schedule"]]
    dates = tuple(armed[armed.index(flag) + 1] for flag in ("--start-date", "--end-date"))
    assert dates == watchdog_dates(cs.evj("claim.json", ev2)["claimed_at"])
    clean2 = cs.evj("cleanup-run.json", ev2)
    assert clean2["stack_deleted"] is True and cs.state()["volumes"] == {}
    assert clean2["ownership"] == f"owned (adopted from {doc['id']})"
    assert clean2["watchdog"] == "runner_schedule_disarmed"


@pytest.mark.parametrize(
    ("case", "expect"),
    [
        ("quota_zero", "quota: 0 vCPU"),
        ("other_gpu_running", "with 4 in use"),
        ("az_mismatch", "the request says"),
        ("no_route", "no active 0.0.0.0/0 route"),
        ("igw_without_public_ip", "assign_public_ip must be true"),
        ("not_offered", "is not offered"),
        ("stack_exists", "exists"),
        ("base_subnet_differs", f"base stack {BASE} is not ready (network differs"),
        ("no_base_stack", f"base stack {BASE} is not ready (it does not exist"),
        ("base_keeps_a_ci_role", "roles trusted by a federated principal"),
        ("bad_ami", "is not an available Amazon"),
        ("ami_without_owner_alias", "is not an available Amazon"),
        ("no_plugin", "session-manager-plugin is not installed"),
        ("parity_sha_mismatch", "parity ZIP sha256"),
    ],
)
def test_preflight_refusals_create_nothing_and_claim_nothing(cs: CiSim, case: str, expect: str):
    doc = request()
    env: dict[str, str] = {}
    if case == "quota_zero":
        cs.patch_state(lambda s: s.update(quota=0.0))
    elif case == "other_gpu_running":
        env["FAKE_AWS_OTHER_GPU"] = "i-0other:g6e.xlarge:running"
    elif case == "az_mismatch":
        cs.patch_state(lambda s: s["subnets"][0].update(AvailabilityZone="us-east-1b"))
    elif case == "no_route":
        cs.patch_state(lambda s: s.update(route_tables=[]))
    elif case == "igw_without_public_ip":
        doc["network"]["assign_public_ip"] = False
    elif case == "not_offered":
        cs.patch_state(lambda s: s.update(offered_azs=["us-east-1c"]))
    elif case == "stack_exists":
        cs.patch_state(lambda s: s["stacks"].update({doc["stack"]["name"]: {"status": "CREATE_COMPLETE"}}))
    elif case == "base_subnet_differs":
        cs.patch_state(lambda s: s["stacks"][BASE]["outputs"].update(AllowedSubnetId="subnet-0ff"))
    elif case == "no_base_stack":
        cs.patch_state(lambda s: s["stacks"].pop(BASE))
    elif case == "base_keeps_a_ci_role":
        seed_legacy_ci_role(cs)
    elif case == "bad_ami":
        cs.patch_state(lambda s: s["images"][0].update(ImageOwnerAlias="someone"))
    elif case == "ami_without_owner_alias":  # e.g. a copy in another account: no `ImageOwnerAlias`
        cs.patch_state(lambda s: s["images"][0].pop("ImageOwnerAlias"))
    elif case == "no_plugin":
        (cs.bin / "session-manager-plugin").unlink()
        env["PATH"] = f"{cs.bin}:/usr/bin:/bin"
    elif case == "parity_sha_mismatch":
        zpath = parity_zip(cs.tmp / "local" / "results.zip")
        doc["parity"] = {"zip_path": str(zpath), "sha256": "0" * 64}
    req = cs.write_request(doc)
    r = cs.run_ci(req, env=env)
    assert r.returncode == 2, r.stdout + r.stderr
    assert "REFUSED (nothing claimed or created)" in r.stderr and expect in r.stderr, r.stderr
    st = cs.state()
    assert not any(k.startswith("/cce/inference/validation-runs/") for k in st["params"])  # id not burned
    assert cs.writes() == [] and cs.calls_of("cloudformation", "create-stack") == 0
    assert cs.evj("outcome.json")["validation"] == "refused"
    assert "VALIDATION (tests): refused" in r.stdout and "CLEANUP:            not_needed" in r.stdout


def parity_zip(path: Path, *, prefix: str = "cawbase_resultados/") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as z:
        z.writestr(f"{prefix}CAWbase_benchmark_v1.1/benchmark.py", "print(1)\n")
        z.writestr(f"{prefix}corrida_nocturna/entradas/evaluacion.jsonl", "{}\n")
    return path


def test_parity_zip_is_read_from_a_local_path_verified_and_its_corpus_outputs_kept_out(cs: CiSim, tmp_path: Path):
    """A local ZIP is verified (SHA-256, safe paths, layout) before anything is created and unpacked in the work
    directory; parity outputs that reproduce the corpus are moved out of the evidence (their hashes are recorded).
    parity.sh itself is exercised against real data only on AWS. Without a ZIP, parity is recorded as pending."""
    zpath = parity_zip(tmp_path / "local" / "results.zip")
    sha = hashlib.sha256(zpath.read_bytes()).hexdigest()
    info = ci.check_parity_zip({"zip_path": str(zpath), "sha256": sha})
    assert info == {"file": "results.zip", "sha256": sha, "package_dir": "cawbase_resultados"}
    assert ci.check_parity_zip({"zip_path": str(zpath)})["sha256"] == sha  # sha256 optional: recorded
    run = ci.Run(request(parity={"zip_path": str(zpath), "sha256": sha}), cs.cievidence, cs.work)
    pkg = run.unpack_parity()
    assert (pkg / "CAWbase_benchmark_v1.1").is_dir() and cs.cievidence not in pkg.parents
    with zipfile.ZipFile(tmp_path / "evil.zip", "w") as z:
        z.writestr("../escape.txt", "x")
    with pytest.raises(ci.Refused, match="unsafe path"):
        ci.check_parity_zip({"zip_path": str(tmp_path / "evil.zip")})
    with pytest.raises(ci.Refused, match="not found"):
        ci.check_parity_zip({"zip_path": str(tmp_path / "missing.zip")})
    # --parity-zip on the command line: verified by the plan (read-only)
    req = cs.write_request(request())
    r = cs.ci(*cs.run_args(req, cs.tmp / "ev-plan", cmd="plan"), "--parity-zip", str(zpath))
    assert r.returncode == 0, r.stdout + r.stderr
    assert cs.evj("plan.json", cs.tmp / "ev-plan")["parity"]["status"] == "configured" and cs.writes() == []
    par = cs.cievidence / "gpu-validation" / "parity-reference-8k-1slot"
    par.mkdir(parents=True)
    (par / "evaluacion-r1-i1.jsonl").write_text('{"salida": "corpus content"}\n')
    (par / "summary.json").write_text('{"strict_correct_per_rep": [40]}')
    moved = ci.withhold(cs.cievidence, cs.work / "withheld")
    assert [m["file"] for m in moved] == ["gpu-validation/parity-reference-8k-1slot/evaluacion-r1-i1.jsonl"]
    assert not (par / "evaluacion-r1-i1.jsonl").exists() and (par / "summary.json").exists()
    assert json.loads((cs.cievidence / "withheld.json").read_text())["files"][0]["sha256"]


def test_the_evaluation_is_checked_before_anything_is_created(cs: CiSim, tmp_path: Path, monkeypatch):
    """A09-2 on the validation's instance: pinned thresholds outside the checkout, whoever approved them explicit, and
    an interpreter with the engine that accepts the benchmark; otherwise the run is refused before the claim."""
    thresholds = tmp_path / "thresholds.json"
    thresholds.write_text('{"approved_by_user": true, "metrics": {}}')
    pin = {"thresholds_path": str(thresholds), "thresholds_sha256": hashlib.sha256(thresholds.read_bytes()).hexdigest()}
    assert ci.check_thresholds(pin)["approved_by_user"] is True
    with pytest.raises(ci.Refused, match="does not match"):
        ci.check_thresholds(pin | {"thresholds_sha256": "0" * 64})
    with pytest.raises(ci.Refused, match="inside the checkout"):
        ci.check_thresholds(pin | {"thresholds_path": str(DEPLOY / "eval" / "thresholds.proposed.json")})
    req = request(parity={"zip_path": str(parity_zip(tmp_path / "local" / "results.zip"))}, evaluation=pin)
    for name, body, error in (("ok", "exit 0", None), ("bad", "echo not pinned >&2; exit 2", "not pinned")):
        python = tmp_path / name
        python.write_text(f"#!/bin/sh\n{body}\n")
        python.chmod(0o755)
        monkeypatch.setenv("CCE_EVAL_PYTHON", str(python))
        run = ci.Run(req, cs.cievidence, cs.tmp / f"work-{name}")
        if error:
            with pytest.raises(ci.Refused, match=error):
                run.unpack_parity()
        else:
            assert run.unpack_parity().is_dir()
    steps = {"evaluation": {"evaluacion": {"status": "finished", "verdict": "fail"}}}
    assert run.evaluation_status(steps)["status"] == "finished" and run.evaluation_status({})["status"] == "not_run"
    assert cs.calls() == []


def test_validation_failure_and_cleanup_are_reported_apart(cs: CiSim):
    """The measurement fails (validation failed, exit 1) while the cleanup is verified (and `cleanup` says so)."""
    doc = request()
    cs.host_reads_key_from_ssm(doc["stack"]["name"])
    req = cs.write_request(doc)
    r = cs.run_ci(req, env={"FAKE_MEASURE_FAIL": "run:run-reference-8k-1slot-c1"})
    assert r.returncode == 1, r.stdout + r.stderr
    out = cs.evj("outcome.json")
    assert out["validation"] == "failed" and out["gpu_validation_exit"] == 1 and out["cleanup_in_run"] == "verified"
    assert "VALIDATION (tests): failed (exit 1)" in r.stdout and "CLEANUP:            verified" in r.stdout
    assert out["gpu_validation"]["verdicts"]["reference-8k-1slot"]["verdict"] == "fail"
    r2 = cs.cleanup(req, cs.tmp / "ev-cleanup")
    assert r2.returncode == 0 and cs.evj("cleanup.json", cs.tmp / "ev-cleanup")["outcome"] == "verified"
    claim = json.loads(cs.state()["params"][f"/cce/inference/validation-runs/{doc['id']}"]["Value"])
    assert claim["status"] == "failed" and claim["cleanup"] == "verified" and claim["cleanup_job"] == "verified"


@pytest.mark.parametrize("option", ["on-demand", "spot"])
@pytest.mark.parametrize(
    ("env", "status"),
    [
        ({"FAKE_LLAMA_LOG_LEVEL": "3"}, "no_evidence"),  # attempt 28: loaded and listening, at the default log level
        ({"FAKE_LLAMA_OFFLOAD": "silent"}, "no_evidence"),
        ({"FAKE_LLAMA_OFFLOAD": "40/65"}, "partial"),
        ({"FAKE_LLAMA_OFFLOAD": "cpu"}, "cpu_fallback"),
        ({"FAKE_LLAMA_OFFLOAD": "cpu-claimed"}, "cpu_fallback"),  # `offloaded 65/65` with the weights in host memory
    ],
)
def test_a_first_load_not_proven_on_the_gpu_fails_before_step_b(
    cs: CiSim, option: str, env: dict[str, str], status: str
):
    """The server is healthy in every case. The run stops before the benchmark with the diagnostic taken while the host
    was there (nvidia-smi, devices, server command and log, parser result), without credentials, and cleans up."""
    doc = option_request(cs, option)
    cs.host_reads_key_from_ssm(doc["stack"]["name"])
    smi = cs.bin / "nvidia-smi"
    smi.write_text("#!/bin/sh\necho 'NVIDIA L40S SIM-SMI'\n")
    smi.chmod(0o755)
    r = cs.run_ci(cs.write_request(doc), env={**env, "CCE_NVIDIA_SMI": str(smi)})
    assert r.returncode == 1, r.stdout + r.stderr
    offload = cs.evj("bootstrap-gpu-offload.json")
    assert offload["status"] == status and offload["all_layers_on_gpu"] is False
    out = cs.evj("outcome.json")
    assert f"first load not proven on the GPU: {status}" in out["validation"] and "gpu_validation_exit" not in out
    if "FAKE_LLAMA_LOG_LEVEL" in env:
        assert "log level 3" in out["validation"]
    diag = (cs.cievidence / "gpu-diagnostic.txt").read_text()
    for part in ("SIM-SMI", f'"status": "{status}"', "--fit off", "devices llama-server sees", "model loaded"):
        assert part in diag, part
    assert "unavailable" not in diag and len(diag) < 60000
    key = (cs.tmp / "host-api-key").read_text().strip()
    for f in (p for p in cs.cievidence.rglob("*") if p.is_file()):
        assert key not in f.read_text() and "api_keys" not in f.read_text(), f
    assert "api_keys" not in (cs.tmp / "server.log").read_text()  # nor in the host's journal
    # the diagnostic comes first, then the same cleanup; the watchdog was armed with the instance
    sent = [" ".join(c["argv"]) for c in cs.calls()]
    taken = next(n for n, c in enumerate(sent) if "gpu-evidence.sh diagnostic" in c)
    assert taken < min(n for n, c in enumerate(sent) if "delete-stack" in c or "terminate-instances" in c)
    assert cs.evj("watchdog.json")["targets"] == ["i-0sim"]
    assert cs.evj("cleanup-run.json")["outcome"] == "verified"


def test_no_cuda_stops_the_bootstrap_with_its_reason_and_a_diagnostic(cs: CiSim):
    """bootstrap.sh stops before the weights when llama-server sees no CUDA device: the run says so, not only that
    cloud-init failed, and the host's diagnostic is kept."""
    r = cs.run_ci(cs.write_request(request()), env={"FAKE_AWS_BOOTSTRAP": "no-cuda"})
    assert r.returncode == 1, r.stdout + r.stderr
    out = cs.evj("outcome.json")
    assert "CUDA not available, weights not downloaded" in out["validation"] and out["cleanup_in_run"] == "verified"
    diag = (cs.cievidence / "gpu-diagnostic.txt").read_text()
    assert "CUDA not available" in diag and "=== nvidia-smi" in diag and "=== parser result\nnull" in diag


def test_a_diagnostic_that_cannot_be_read_never_blocks_the_cleanup(cs: CiSim):
    doc = request()
    cs.host_reads_key_from_ssm(doc["stack"]["name"])
    env = {"FAKE_LLAMA_OFFLOAD": "cpu", "FAKE_AWS_RUN_FAIL": "gpu-evidence.sh diagnostic"}
    r = cs.run_ci(cs.write_request(doc), env=env)
    assert r.returncode == 1, r.stdout + r.stderr
    out = cs.evj("outcome.json")
    assert "cpu_fallback" in out["validation"] and out["cleanup_in_run"] == "verified"  # the first failure is kept
    diag = (cs.cievidence / "gpu-diagnostic.txt").read_text()
    assert "=== diagnostic: unavailable" in diag and "=== server log" in diag and "CPU_Mapped" in diag


def test_cleanup_failure_is_its_own_failure_and_keeps_the_watchdog(cs: CiSim):
    """Bootstrap fails (validation failed) AND the stack deletion fails: the cleanup fails on its own (exit 5),
    the instance is still verified stopped and the AWS-side watchdog stays armed."""
    doc = request()
    req = cs.write_request(doc)
    env = {"FAKE_AWS_BOOTSTRAP": "fail", "FAKE_AWS_DELETE_FAIL": "1"}
    r = cs.run_ci(req, env=env)
    assert r.returncode == 5, r.stdout + r.stderr  # the cleanup decides the exit status when it failed
    out = cs.evj("outcome.json")
    assert "bootstrap failed on the host" in out["validation"] and out["cleanup_in_run"] == "FAILED"
    assert out["exit"] == 1  # the validation's own result is kept apart
    assert "VALIDATION (tests): failed: bootstrap failed" in r.stdout and "CLEANUP:            FAILED" in r.stdout
    assert "CLEANUP FAILED: repeat" in r.stdout
    r2 = cs.cleanup(req, cs.tmp / "ev-cleanup", env=env)
    assert r2.returncode == 5 and "CLEANUP FAILED" in r2.stderr
    clean = cs.evj("cleanup.json", cs.tmp / "ev-cleanup")
    assert clean["outcome"] == "FAILED" and clean["volumes_left"] == ["vol-0simweights"]
    assert clean["watchdog"] == "kept_armed" and any("stack_not_deleted" in e for e in clean["errors"])
    assert cs.state()["schedules"]  # still armed in AWS
    claim = json.loads(cs.state()["params"][f"/cce/inference/validation-runs/{doc['id']}"]["Value"])
    assert claim["cleanup_job"] == "FAILED"


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGINT])
def test_an_interruption_during_bootstrap_cleans_up_and_exits_130(cs: CiSim, sig: signal.Signals):
    """Ctrl-C (SIGINT) or a terminated terminal/session (SIGTERM): the cleanup still runs and is verified."""
    req = cs.write_request(request())
    p = subprocess.Popen(
        [sys.executable, str(CI_SCRIPT), *cs.run_args(req)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env={**cs.env, "FAKE_AWS_BOOTSTRAP": "hang"},
    )
    try:
        wait_until(lambda: (cs.cievidence / "bootstrap.log").exists(), timeout=120)
        time.sleep(1)
        p.send_signal(sig)
        out, err = p.communicate(timeout=300)
    finally:
        if p.poll() is None:
            p.kill()
    assert p.returncode == 130, out + err
    assert cs.evj("outcome.json")["validation"].startswith("interrupted")
    assert "CLEANUP:            verified" in out
    clean = cs.evj("cleanup-run.json")
    assert clean["outcome"] == "verified" and clean["stack_deleted"] is True
    assert clean["watchdog"] == "no_runner_schedule" and cs.state()["schedules"] == {}  # in-stack: gone with it
    assert cs.host_state() == "stopped"


def test_process_killed_the_aws_side_watchdog_still_stops_the_instance(cs: CiSim):
    """SIGKILL (or the laptop gone): no finally, no in-run cleanup. The schedule armed in AWS stops the instance on
    its own; `cleanup`, when it runs, finishes the deletion."""
    req = cs.write_request(request())
    p = subprocess.Popen(
        [sys.executable, str(CI_SCRIPT), *cs.run_args(req)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env={**cs.env, "FAKE_AWS_BOOTSTRAP": "hang"},
    )
    try:
        wait_until(lambda: (cs.cievidence / "bootstrap.log").exists(), timeout=120)
        p.kill()
        p.wait(timeout=30)
    finally:
        if p.poll() is None:
            p.kill()
    assert cs.host_state() == "running" and not (cs.cievidence / "cleanup-run.json").exists()
    sched = next(iter(cs.state()["schedules"].values()))
    assert json.loads(sched["target"]["Input"]) == {"InstanceIds": ["i-0sim"]}
    assert sched["created_by"] == "cloudformation" and sched["schedule-expression"] == "rate(10 minutes)"
    assert sched["target"]["RoleArn"] == ACCESS["WatchdogRoleArn"]
    subprocess.run(
        [str(cs.tmp / "aws"), "fake", "fire-schedules"], env=cs.env, check=True
    )  # EventBridge, no local process
    assert cs.host_state() == "stopped"
    r = cs.cleanup(req, cs.tmp / "ev-cleanup")
    assert r.returncode == 0, r.stderr
    assert cs.evj("cleanup.json", cs.tmp / "ev-cleanup")["stack_deleted"] is True and cs.state()["schedules"] == {}


# --- secrets never reach the evidence -------------------------------------------------------------------------


def test_redaction_removes_every_secret_and_files_named_like_keys(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    ev = tmp_path / "ev"
    (ev / "sub").mkdir(parents=True)
    key = "k" * 64
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "SECRETAWSVALUE123")
    monkeypatch.setenv("AWS_SESSION_TOKEN", "SESSIONTOKENVALUE456")
    keyfile = tmp_path / "api-key"
    keyfile.write_text(key + "\n")
    (ev / "log.txt").write_text(f"Authorization: Bearer {key} and SECRETAWSVALUE123\n")
    (ev / "sub" / "state.db").write_bytes(b"\x00\x01" + key.encode() + b"\x00SESSIONTOKENVALUE456")
    (ev / "sub" / "api-key").write_text(key)
    (ev / "ok.json").write_text('{"fine": true}')
    n = ci.redact(ev, [keyfile])
    assert n >= 4
    data = all_evidence_bytes(ev)
    assert key.encode() not in data and b"SECRETAWSVALUE123" not in data and b"SESSIONTOKENVALUE456" not in data
    assert not (ev / "sub" / "api-key").exists() and (ev / "ok.json").read_text() == '{"fine": true}'
    assert len((ev / "sub" / "state.db").read_bytes()) == 2 + 64 + 1 + 20  # binary keeps its length


# --- ownership: the cleanup touches only what the request created or explicitly adopted ------------------------


def seed_foreign_stack(cs: CiSim, name: str, *, running: bool = True) -> str:
    """A stack that this request did not create (manual, or another run's), with its instance."""
    sid = f"arn:aws:cloudformation:us-east-1:000000000000:stack/{name}/foreign"

    def pre(s: dict[str, Any]) -> None:
        s["stacks"][name] = {"id": sid, "status": "CREATE_COMPLETE", "outputs": {"InstanceId": "i-0sim"}, "tags": {}}
        tags = {"cce:role": "inference", "aws:cloudformation:stack-name": name, "aws:cloudformation:stack-id": sid}
        s["instances"]["i-0sim"] = {"type": "g6e.xlarge", "tags": tags}
        s["volumes"]["vol-0simweights"] = {"stack": name, "stack_id": sid}

    cs.patch_state(pre)
    if running:
        subprocess.run([str(SIM_HOST), str(cs.tmp), "start"], check=True, env=cs.env)
    return sid


def assert_untouched(cs: CiSim, name: str, sid: str) -> None:
    st = cs.state()
    assert st["stacks"][name]["status"] == "CREATE_COMPLETE" and st["stacks"][name]["id"] == sid
    assert cs.host_state() == "running" and "vol-0simweights" in st["volumes"]
    assert cs.calls_of("delete-stack") == 0 and cs.calls_of("stop-instances") == 0


def test_an_unclaimed_request_never_stops_or_deletes_anything(cs: CiSim):
    """A create+delete request naming an existing stack is refused by the preflight (nothing claimed); a later
    `cleanup` of that request must not touch the stack (defect of 09c9429)."""
    doc = request()
    sid = seed_foreign_stack(cs, doc["stack"]["name"])
    req = cs.write_request(doc)
    r = cs.run_ci(req)
    assert r.returncode == 2, r.stdout + r.stderr
    r2 = cs.cleanup(req, cs.tmp / "ev-cleanup")
    assert r2.returncode == 0, r2.stderr
    clean = cs.evj("cleanup.json", cs.tmp / "ev-cleanup")
    assert clean["ownership"].startswith("not_claimed") and clean["watchdog"] == "untouched"
    assert_untouched(cs, doc["stack"]["name"], sid)


def claim_and_owner(cs: CiSim, doc: dict[str, Any], *, owner_id: str, stack_id: str | None) -> None:
    def pre(s: dict[str, Any]) -> None:
        s["params"][ci.LEDGER_PREFIX + doc["id"]] = {
            "Type": "String",
            "Value": json.dumps({"id": doc["id"], "token": "t-" + doc["id"], "run_id": "1", "status": "failed"}),
        }
        s["params"][ci.OWNER_PREFIX + doc["stack"]["name"]] = {
            "Type": "String",
            "Value": json.dumps(
                {"owner_id": owner_id, "token": "t-" + owner_id, "stack_id": stack_id, "instance_id": "i-0sim"}
            ),
        }

    cs.patch_state(pre)


def test_a_claimed_request_preserves_a_stack_recreated_under_its_name(cs: CiSim):
    """The request owned a stack that is gone; another stack now has the same name: its StackId differs."""
    doc = request()
    name = doc["stack"]["name"]
    sid = seed_foreign_stack(cs, name)
    old = f"arn:aws:cloudformation:us-east-1:000000000000:stack/{name}/old"
    claim_and_owner(cs, doc, owner_id=doc["id"], stack_id=old)
    r = cs.cleanup(cs.write_request(doc), cs.tmp / "ev-cleanup")
    assert r.returncode == 0, r.stderr
    clean = cs.evj("cleanup.json", cs.tmp / "ev-cleanup")
    assert "is another stack: preserved" in clean["ownership"] and clean["instance"]["preserved"]
    assert_untouched(cs, name, sid)


def test_a_claimed_request_preserves_a_stack_adopted_by_another(cs: CiSim):
    doc = request()
    name = doc["stack"]["name"]
    sid = seed_foreign_stack(cs, name)
    claim_and_owner(cs, doc, owner_id="a09-1-later-002", stack_id=sid)
    r = cs.cleanup(cs.write_request(doc), cs.tmp / "ev-cleanup")
    assert r.returncode == 0, r.stderr
    assert "owned by 'a09-1-later-002'" in cs.evj("cleanup.json", cs.tmp / "ev-cleanup")["ownership"]
    assert_untouched(cs, name, sid)


def test_retry_of_an_old_request_preserves_resources_adopted_later(cs: CiSim):
    """id1 creates and keeps the stack; id2 adopts it with reuse and keeps it; the instance is then in use (A09-2).
    Re-running id1 (its validation and its cleanup, keep-stopped as versioned or even a delete variant) must not
    stop or delete it; the current owner still can."""
    name = "cce-inference-a09-shared"
    doc1 = request("a09-1-sim-old", stack={"name": name, "mode": "create", "after_run": "keep-stopped"})
    cs.host_reads_key_from_ssm(name)
    req1 = cs.write_request(doc1)
    r = cs.run_ci(req1)
    assert r.returncode == 0, r.stdout + r.stderr
    doc2 = request("a09-1-sim-new", stack={"name": name, "mode": "reuse", "after_run": "keep-stopped"})
    r = cs.ci(*cs.run_args(cs.write_request(doc2), cs.tmp / "ev2"))
    assert r.returncode == 0, r.stdout + r.stderr
    owner = json.loads(cs.state()["params"][ci.OWNER_PREFIX + name]["Value"])
    assert owner["owner_id"] == doc2["id"] and owner["adopted_from"] == doc1["id"]
    subprocess.run([str(SIM_HOST), str(cs.tmp), "start"], check=True, env=cs.env)  # in use after the validation
    stops, deletes = cs.calls_of("stop-instances"), cs.calls_of("delete-stack")
    assert cs.ci(*cs.run_args(req1, cs.tmp / "ev-retry")).returncode == 3  # no spend
    for variant, after in (("keep", "keep-stopped"), ("del", "delete")):
        doc1v = {**doc1, "stack": {**doc1["stack"], "after_run": after}}
        r = cs.cleanup(cs.write_request(doc1v), cs.tmp / f"ev-old-{variant}")
        assert r.returncode == 0, r.stderr
        clean = cs.evj("cleanup.json", cs.tmp / f"ev-old-{variant}")
        assert clean["ownership"].startswith("not_owned") and doc2["id"] in clean["ownership"]
    assert cs.host_state() == "running" and cs.state()["stacks"][name]["status"] == "CREATE_COMPLETE"
    assert cs.calls_of("stop-instances") == stops and cs.calls_of("delete-stack") == deletes
    doc2d = {**doc2, "stack": {**doc2["stack"], "after_run": "delete"}}
    r = cs.cleanup(cs.write_request(doc2d), cs.tmp / "ev-2")
    assert r.returncode == 0 and cs.evj("cleanup.json", cs.tmp / "ev-2")["stack_deleted"] is True


def test_reuse_refuses_a_stack_without_a_matching_ownership_record(cs: CiSim):
    name = "cce-inference-manual"
    doc = request(stack={"name": name, "mode": "reuse", "after_run": "delete"})
    sid = seed_foreign_stack(cs, name, running=False)
    sha = ci.sha256_file(ci.TEMPLATE)
    cs.patch_state(lambda s: s["stacks"][name]["tags"].update({"cce:template-sha256": sha}))
    r = cs.run_ci(cs.write_request(doc))
    assert r.returncode == 2 and "no matching ownership record" in r.stderr, r.stderr
    assert cs.state()["stacks"][name]["id"] == sid and cs.calls_of("delete-stack") == 0


# --- the AWS-side stop exists from the creation of the instance, without this process --------------------------


def test_process_lost_right_after_create_stack_the_instance_is_stopped_without_it_or_cleanup(cs: CiSim):
    """AWS accepts CreateStack and the process dies before it receives the StackId (SIGKILL from the fake, at that
    exact point). CloudFormation keeps creating: the instance appears later, together with the in-stack schedule
    bound to the spend limit, and EventBridge stops it. No local process, no cleanup."""
    doc = request()
    req = cs.write_request(doc)
    p = subprocess.Popen(
        [sys.executable, str(CI_SCRIPT), *cs.run_args(req)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env={**cs.env, "FAKE_AWS_CREATE_DELAY_S": "1.5", "FAKE_AWS_KILL_CALLER_AFTER": "create-stack"},
    )
    assert p.wait(timeout=120) == -signal.SIGKILL
    st = cs.state()
    stack = st["stacks"][doc["stack"]["name"]]
    assert stack["status"] == "CREATE_IN_PROGRESS" and "i-0sim" not in st["instances"]  # accepted, nothing yet
    owner = json.loads(st["params"][ci.OWNER_PREFIX + doc["stack"]["name"]]["Value"])
    assert owner["owner_id"] == doc["id"] and owner["stack_id"] is None  # the process never learned the id
    assert not (cs.cievidence / "provision.json").exists() and not (cs.cievidence / "cleanup-run.json").exists()
    # later, on its own, CloudFormation creates the instance and the schedule that targets it
    wait_until(lambda: cs.state()["stacks"][doc["stack"]["name"]]["status"] == "CREATE_COMPLETE", timeout=60)
    assert cs.host_state() == "running"
    (sched,) = cs.state()["schedules"].values()
    assert sched["created_by"] == "cloudformation"
    assert json.loads(sched["target"]["Input"]) == {"InstanceIds": ["i-0sim"]}
    claim = json.loads(cs.state()["params"][ci.LEDGER_PREFIX + doc["id"]]["Value"])
    claimed = ci.dt.datetime.fromisoformat(claim["claimed_at"].replace("Z", "+00:00")).timestamp()
    start = ci.dt.datetime.fromisoformat(sched["start-date"].replace("Z", "+00:00")).timestamp()
    assert start <= claimed + (60 + ci.WATCHDOG_GRACE_MIN) * 60 + 5  # within the request's spend limit
    subprocess.run([str(cs.tmp / "aws"), "fake", "fire-schedules"], env=cs.env, check=True)  # EventBridge only
    assert cs.host_state() == "stopped"
    assert cs.calls_of("stop-instances") == 0 and cs.calls_of("delete-stack") == 0  # neither this process nor a cleanup
    # a later `cleanup` still finds it as this request's (claim token tag) and deletes it by StackId
    r = cs.cleanup(req, cs.tmp / "ev-cleanup")
    assert r.returncode == 0, r.stderr
    clean = cs.evj("cleanup.json", cs.tmp / "ev-cleanup")
    assert clean["ownership"] == "owned" and clean["stack_deleted"] is True and clean["stack_id"] == stack["id"]


# --- identity: the same operator everywhere, the expected account, checked before any write ------------------------


def seed_legacy_ci_role(cs: CiSim) -> None:
    """The base stack as the former GitHub enablement left it: an extra role trusted by GitHub's OIDC provider."""

    def pre(s: dict[str, Any]) -> None:
        base = s["stacks"][BASE]
        base["resources"]["ValidationRole"] = {"type": "AWS::IAM::Role", "physical": "cce-a09-github-validation"}
        base["params"].update(GitHubSubject="repo:example-owner/example-repo:ref:refs/heads/main")
        base["template"] = "legacy template with ValidationRole"
        base["outputs"]["ValidationRoleArn"] = f"arn:aws:iam::{ACCOUNT}:role/cce-a09-github-validation"
        stmt = {
            "Effect": "Allow",
            "Principal": {"Federated": f"arn:aws:iam::{ACCOUNT}:oidc-provider/token.actions.githubusercontent.com"},
            "Action": "sts:AssumeRoleWithWebIdentity",
        }
        s["roles"]["cce-a09-github-validation"] = {
            "Arn": f"arn:aws:iam::{ACCOUNT}:role/cce-a09-github-validation",
            "AssumeRolePolicyDocument": {"Statement": [stmt]},
        }

    cs.patch_state(pre)


@pytest.mark.parametrize("cmd", ["plan", "setup", "run", "cleanup"])
def test_a_wrong_account_is_refused_before_any_write(cs: CiSim, cmd: str):
    cs.profile = "sim-other"  # a valid session, but in another account
    req = cs.write_request(request())
    args = cs.run_args(req, cs.tmp / "ev", cmd=cmd) if cmd in ("plan", "run") else [cmd, *cs.common(req, cs.tmp / "ev")]
    if cmd == "setup":
        args.append("--apply")
    r = cs.ci(*args)
    assert r.returncode == 2, r.stdout + r.stderr
    assert "in account 111111111111, the request expects 000000000000" in r.stdout + r.stderr
    assert [c["argv"][:2] for c in cs.calls()] == [["sts", "get-caller-identity"]]  # nothing else, not even reads
    assert cs.writes() == [] and not any(k.startswith("/cce/") for k in cs.state()["params"])


def test_the_cli_and_boto3_must_resolve_the_same_identity(cs: CiSim):
    cs.sts.override = {"Account": ACCOUNT, "Arn": f"arn:aws:iam::{ACCOUNT}:user/someone-else"}
    r = cs.run_ci(cs.write_request(request()))
    assert r.returncode == 2 and "different identities" in r.stderr, r.stderr
    assert cs.writes() == []


def test_no_credentials_is_refused_with_a_hint(cs: CiSim):
    cs.profile = None  # no profile, no environment credentials: nothing in the chain
    r = cs.run_ci(cs.write_request(request()))
    assert r.returncode == 2 and "no usable AWS identity" in r.stderr and "sso login" in r.stderr, r.stderr
    assert cs.writes() == []


def test_a_profile_with_credentials_in_the_environment_is_ambiguous(cs: CiSim):
    env = {"AWS_ACCESS_KEY_ID": ENV_KEY, "AWS_SECRET_ACCESS_KEY": "simsecretenv00000002"}
    r = cs.run_ci(cs.write_request(request()), env=env)
    assert r.returncode == 2 and "ambiguous identity" in r.stderr, r.stderr
    assert cs.calls() == []


def test_temporary_environment_credentials_without_a_profile(cs: CiSim):
    """The active local session (SSO export, assumed role): AWS_ACCESS_KEY_ID + AWS_SESSION_TOKEN, no profile. The
    CLI, boto3 and the children all use it."""
    cs.profile = None
    env = {
        "AWS_ACCESS_KEY_ID": ENV_KEY,
        "AWS_SECRET_ACCESS_KEY": "simsecretenv00000002",
        "AWS_SESSION_TOKEN": "simsessiontoken000000002",
        "AWS_PROFILE": "sim-other",  # ignored by the standard chain when keys are in the environment
    }
    r = cs.ci(*cs.run_args(cs.write_request(request()), cs.tmp / "ev-plan", cmd="plan"), env=env)
    assert r.returncode == 0, r.stdout + r.stderr
    ident = cs.evj("plan.json", cs.tmp / "ev-plan")["identity"]
    assert ident["arn"] == ident["boto3_arn"] == f"arn:aws:sts::{ACCOUNT}:assumed-role/SimSSO/operator"
    assert {c["key"] for c in cs.calls()} == {ENV_KEY} and {c["key"] for c in cs.sts.calls} == {ENV_KEY}


# --- plan: read-only ----------------------------------------------------------------------------------------------


def test_plan_reads_only_and_reports_the_whole_preflight(cs: CiSim):
    req = cs.write_request(request())
    r = cs.ci(*cs.run_args(req, cs.tmp / "ev-plan", cmd="plan"))
    assert r.returncode == 0, r.stdout + r.stderr
    plan = cs.evj("plan.json", cs.tmp / "ev-plan")
    assert plan["plan"].startswith("ready") and plan["base_stack"]["ready"] is True
    assert plan["quota"]["g_vt_vcpu_quota"] == 4.0 and plan["ami"]["ImageId"] == AMI
    assert plan["parity"]["status"] == "pending" and plan["worst_case_instance_usd"] > 0
    assert cs.writes() == [] and cs.state()["stacks"].keys() == {BASE}
    assert not any(k.startswith("/cce/") for k in cs.state()["params"])
    assert not cs.work.exists() or not any(cs.work.rglob("api-key*"))
    # a plan never claims: the run afterwards still can
    r = cs.run_ci(req, env={"FAKE_AWS_BOOTSTRAP": "fail"})
    assert r.returncode == 1 and "claimed" in r.stdout, r.stdout + r.stderr


def test_plan_of_a_claimed_id_reports_the_duplicate_without_writing(cs: CiSim):
    doc = request()
    cs.patch_state(
        lambda s: s["params"].update(
            {ci.LEDGER_PREFIX + doc["id"]: {"Type": "String", "Value": json.dumps({"id": doc["id"], "token": "t"})}}
        )
    )
    r = cs.ci(*cs.run_args(cs.write_request(doc), cs.tmp / "ev-plan", cmd="plan"))
    assert r.returncode == 3 and cs.writes() == []
    assert cs.evj("plan.json", cs.tmp / "ev-plan")["plan"].startswith("duplicate")


# --- base stack setup (idempotent; revokes a former CI/OIDC role) ----------------------------------------------------


def test_setup_creates_the_base_stack_idempotently_and_only_with_apply(cs: CiSim):
    cs.patch_state(lambda s: (s["stacks"].pop(BASE), s.update(roles={}, policies={})))
    req = cs.write_request(request())
    r = cs.ci("setup", *cs.common(req, cs.tmp / "ev-s1"))
    assert r.returncode == 0 and "plan only" in r.stdout, r.stdout + r.stderr
    before = cs.evj("setup.json", cs.tmp / "ev-s1")["before"]
    assert before["status"] == "absent" and before["action"] == "create" and cs.writes() == []
    r = cs.ci("setup", *cs.common(req, cs.tmp / "ev-s2"), "--apply")
    assert r.returncode == 0, r.stdout + r.stderr
    rec = cs.evj("setup.json", cs.tmp / "ev-s2")
    assert rec["deploy"] == "created_or_updated" and rec["after"]["ready"] is True
    assert rec["after"]["federated_trust"] == {} and rec["after"]["template_matches"] is True
    assert [w[:2] for w in cs.writes()] == [["cloudformation", "deploy"]]
    deploy = next(c for c in cs.calls() if c["argv"][:2] == ["cloudformation", "deploy"])
    assert f"VpcId={VPC}" in deploy["argv"] and f"SubnetId={SUBNET}" in deploy["argv"]
    r = cs.ci("setup", *cs.common(req, cs.tmp / "ev-s3"), "--apply")
    assert r.returncode == 0 and cs.evj("setup.json", cs.tmp / "ev-s3")["deploy"] == "no_changes"
    assert cs.ci(*cs.run_args(req, cs.tmp / "ev-plan", cmd="plan")).returncode == 0


def test_setup_revokes_a_former_ci_role_and_the_run_refuses_until_then(cs: CiSim):
    seed_legacy_ci_role(cs)
    req = cs.write_request(request())
    r = cs.run_ci(req)
    assert r.returncode == 2 and "roles trusted by a federated principal" in r.stderr, r.stderr
    r = cs.ci("setup", *cs.common(req, cs.tmp / "ev-plan"))
    assert r.returncode == 0 and cs.writes() == []
    before = cs.evj("setup.json", cs.tmp / "ev-plan")["before"]
    assert before["ready"] is False and before["action"] == "update"
    assert before["to_remove"] == ["ValidationRole (AWS::IAM::Role cce-a09-github-validation)"] and not before["to_add"]
    assert before["federated_trust"]["ValidationRole"]["role"] == "cce-a09-github-validation"
    assert before["parameters_dropped"] == ["GitHubSubject"] and before["template_matches"] is False
    r = cs.ci("setup", *cs.common(req, cs.tmp / "ev-apply"), "--apply")
    assert r.returncode == 0, r.stdout + r.stderr
    after = cs.evj("setup.json", cs.tmp / "ev-apply")["after"]
    assert after["ready"] is True and after["to_remove"] == [] and after["federated_trust"] == {}
    st = cs.state()
    assert "cce-a09-github-validation" not in st["roles"]  # the OIDC trust is gone with its role
    assert {"cce-a09-cfn-execution", "cce-a09-watchdog"} <= set(st["roles"])  # the roles still in use are kept
    assert "ValidationRoleArn" not in st["stacks"][BASE]["outputs"]
    assert cs.ci(*cs.run_args(req, cs.tmp / "ev-plan2", cmd="plan")).returncode == 0


def test_setup_refuses_an_unusable_network_before_writing(cs: CiSim):
    cs.patch_state(lambda s: s.update(route_tables=[]))
    r = cs.ci("setup", *cs.common(cs.write_request(request()), cs.tmp / "ev"), "--apply")
    assert r.returncode == 2 and "no active 0.0.0.0/0 route" in r.stderr and cs.writes() == []


def test_a_failed_setup_is_reported_not_verified(cs: CiSim):
    seed_legacy_ci_role(cs)
    r = cs.ci(
        "setup", *cs.common(cs.write_request(request()), cs.tmp / "ev"), "--apply", env={"FAKE_AWS_DEPLOY_FAIL": "1"}
    )
    assert r.returncode == 1 and "SETUP NOT VERIFIED" in r.stderr
    assert "cce-a09-github-validation" in cs.state()["roles"]  # nothing claimed it was revoked


def test_the_wrapper_runs_the_orchestrator_in_the_controller_environment():
    text = WRAPPER.read_text()
    assert os.access(WRAPPER, os.X_OK) and "validation/aws_validation.py" in text
    assert "--extra aws" in text and "--frozen" in text and "gh " not in text


# --- regions: us-east-1 and us-west-2 ---------------------------------------------------------------------------------


def test_the_supported_regions_are_the_manifest_price_table_and_the_base_template_rule():
    assert ci.supported_regions() == ["us-east-1", "us-west-2"]
    rule = ci.BASE_TEMPLATE.read_text().split("\nRules:\n", 1)[1].split("\nConditions:\n", 1)[0]
    assert set(re.findall(r"!Equals \[!Ref AWS::Region, ([a-z0-9-]+)\]", rule)) == set(ci.supported_regions())
    assert ci.base_iam_names("us-east-1") == {
        "CfnExecutionRole": "cce-a09-cfn-execution",
        "WatchdogRole": "cce-a09-watchdog",
        "HostPermissionsBoundary": "cce-a09-host-boundary",
    }  # the names the us-east-1 base stack was created with: never renamed (no replacement)
    assert set(ci.base_iam_names("us-west-2").values()) == {
        "cce-a09-cfn-execution-us-west-2",
        "cce-a09-watchdog-us-west-2",
        "cce-a09-host-boundary-us-west-2",
    }
    for region in ci.supported_regions():
        assert ci.aws_env(None, region, base={})["AWS_REGION"] == region
        assert ci.aws_env(None, region, base={"AWS_REGION": "eu-west-1"})["AWS_DEFAULT_REGION"] == region
    with pytest.raises(ci.Refused, match="not supported"):
        ci.aws_env(None, "eu-west-1", base={})


def test_the_spend_ceiling_uses_the_price_of_the_request_region(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    m = json.loads(ci.MANIFEST.read_text())
    m["aws"]["instance_types"]["g6e.xlarge"]["on_demand_usd_per_hour"]["regions"]["us-west-2"]["value"] = 3.0
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps(m))
    monkeypatch.setenv("CCE_MANIFEST", str(path))
    east, west = request(), request(region="us-west-2")
    minutes = 60 + ci.WATCHDOG_GRACE_MIN + ci.WATCHDOG_RATE_MIN
    assert ci.worst_case_usd(east) == round(1.861 * minutes / 60, 2)
    assert ci.worst_case_usd(west) == round(3.0 * minutes / 60, 2)
    for doc in (east, west):
        doc["limits"]["max_runtime_minutes"] = 240
        doc["authorization"]["max_spend_usd"] = 10
    assert ci.validate_request(east) == []  # 1.861 USD/h x 265 min = 8.22
    (err,) = ci.validate_request(west)  # 3 USD/h x 265 min = 13.25
    assert "below the worst case" in err and "13.25 USD of g6e.xlarge in us-west-2" in err


def test_new_request_runs_end_to_end_in_us_west_2_with_every_call_in_that_region(cs: CiSim):
    """The whole local flow in Oregon: the request's region reaches the CLI, boto3, SSM, CloudFormation, the
    Scheduler, the controller and gpu-validation.py. Only the Price List read goes to its us-east-1 endpoint, filtered
    by the request's region. The us-west-2 base stack uses its own (suffixed) IAM names."""
    cs.seed(region="us-west-2")
    doc = request("a09-1-sim-west", region="us-west-2")
    cs.host_reads_key_from_ssm(doc["stack"]["name"])
    req = cs.write_request(doc)
    r = cs.run_ci(req)
    assert r.returncode == 0, r.stdout + r.stderr + (cs.cievidence / "gpu-validation.log").read_text()
    out = cs.evj("outcome.json")
    assert out["validation"] == "validated" and out["region"] == "us-west-2" and out["cleanup_in_run"] == "verified"
    assert "(us-west-2, stack" in r.stdout
    pre = cs.evj("preflight.json")
    assert pre["region"] == "us-west-2" and pre["identity"]["boto3_region"] == "us-west-2"
    assert pre["network"]["availability_zone"] == AZ2 and pre["ami"] == pre["ami"] | {"ImageId": AMI2}
    assert pre["price"] == pre["price"] | {"region": "us-west-2", "usd_per_hour_aws": 1.861, "usd_per_hour_used": 1.861}
    assert pre["base_stack"]["iam_names"] == ci.base_iam_names("us-west-2") and pre["base_stack"]["ready"]
    calls = cs.calls()
    pricing = [c for c in calls if c["argv"][:2] == ["pricing", "get-products"]]
    assert pricing and {c["region"] for c in pricing} == {"us-east-1"}
    assert all("Type=TERM_MATCH,Field=regionCode,Value=us-west-2" in c["argv"] for c in pricing)
    assert {c["region"] for c in calls if c not in pricing} == {"us-west-2"}  # children and host included
    assert {c["region"] for c in cs.sts.calls} == {"us-west-2"}  # boto3's own chain
    st = cs.state()
    claim = json.loads(st["params"][ci.LEDGER_PREFIX + doc["id"]]["Value"])
    assert claim["region"] == "us-west-2" and claim["status"] == "validated"
    stack = st["stacks"][doc["stack"]["name"]]
    assert ci.arn_region(stack["id"]) == "us-west-2" and stack["role"] == base_out("us-west-2")["CfnExecutionRoleArn"]
    p = stack["params"]
    assert (p["SubnetId"], p["AvailabilityZone"], p["ImageId"]) == (SUBNET2, AZ2, AMI2)
    assert p["HostPermissionsBoundaryArn"].endswith("policy/cce-a09-host-boundary-us-west-2")
    assert p["WatchdogRoleArn"].endswith("role/cce-a09-watchdog-us-west-2")
    # the controller configuration (the real AWS example) gets the request's region
    run = ci.Run(doc, cs.tmp / "ev-cfg", cs.tmp / "work-cfg")
    run.iid = "i-0sim"
    run.workdir.mkdir(parents=True)
    run.ev.mkdir(parents=True)
    with pytest.MonkeyPatch.context() as mp:
        mp.delenv("CCE_CI_CONTROLLER_TEMPLATE", raising=False)
        assert '\nregion = "us-west-2"\n' in run.controller_config().read_text()
    assert cs.evj("cleanup-run.json")["region"] == "us-west-2"


def test_the_base_stacks_of_both_regions_coexist_with_their_own_iam_names(cs: CiSim):
    """us-east-1 has its base stack (original names); setup in us-west-2 creates another one whose global IAM names
    are suffixed with the region: nothing of us-east-1 changes and both regions are ready."""
    cs.add_region("us-west-2")
    east_before = cs.state()["stacks"][BASE]
    west = cs.write_request(request("a09-1-sim-west", region="us-west-2"))
    r = cs.ci("setup", *cs.common(west, cs.tmp / "ev-plan"))
    assert r.returncode == 0 and "plan only" in r.stdout, r.stdout + r.stderr
    before = cs.evj("setup.json", cs.tmp / "ev-plan")["before"]
    assert before["region"] == "us-west-2" and before["action"] == "create" and before["iam_conflicts"] == []
    assert before["iam_names"] == ci.base_iam_names("us-west-2") and cs.writes() == []
    r = cs.ci("setup", *cs.common(west, cs.tmp / "ev-apply"), "--apply")
    assert r.returncode == 0, r.stdout + r.stderr
    after = cs.evj("setup.json", cs.tmp / "ev-apply")["after"]
    assert after["ready"] is True and after["region_mismatch"] == [] and after["iam_conflicts"] == []
    deploys = [c for c in cs.calls() if c["argv"][:2] == ["cloudformation", "deploy"]]
    assert [c["region"] for c in deploys] == ["us-west-2"]
    st = cs.state()
    west_stack = st["regions"]["us-west-2"]["stacks"][BASE]
    assert (
        ci.arn_region(west_stack["id"]) == "us-west-2"
        and west_stack["outputs"] | base_out("us-west-2") == (west_stack["outputs"])
    )
    assert st["stacks"][BASE] == east_before  # us-east-1: same stack, same names, nothing replaced
    roles = set(st["roles"])
    assert {"cce-a09-cfn-execution", "cce-a09-watchdog"} <= roles
    assert {"cce-a09-cfn-execution-us-west-2", "cce-a09-watchdog-us-west-2"} <= roles
    assert {base_out(r)["HostPermissionsBoundaryArn"] for r in ("us-east-1", "us-west-2")} <= set(st["policies"])
    # both regions plan ready; setup in us-east-1 changes nothing there
    for name, region in (("east", "us-east-1"), ("west", "us-west-2")):
        req = cs.write_request(request(f"a09-1-sim-{name}", region=region))
        r = cs.ci(*cs.run_args(req, cs.tmp / f"ev-plan-{name}", cmd="plan"))
        assert r.returncode == 0, r.stdout + r.stderr
        assert cs.evj("plan.json", cs.tmp / f"ev-plan-{name}")["base_stack"]["region"] == region
    east = cs.write_request(request("a09-1-sim-east"))
    r = cs.ci("setup", *cs.common(east, cs.tmp / "ev-east"), "--apply")
    assert r.returncode == 0 and cs.evj("setup.json", cs.tmp / "ev-east")["deploy"] == "no_changes"


def test_a_base_stack_iam_name_taken_outside_it_is_refused_before_deploying(cs: CiSim):
    """IAM is global: if a name the us-west-2 base stack needs already exists outside it, setup refuses (exit 2)
    without writing, plan or --apply."""
    cs.add_region("us-west-2")
    cs.patch_state(
        lambda s: s["roles"].update(
            {"cce-a09-watchdog-us-west-2": {"Arn": f"arn:aws:iam::{ACCOUNT}:role/cce-a09-watchdog-us-west-2"}}
        )
    )
    west = cs.write_request(request("a09-1-sim-west", region="us-west-2"))
    for extra in ([], ["--apply"]):
        r = cs.ci("setup", *cs.common(west, cs.tmp / f"ev{len(extra)}"), *extra)
        assert r.returncode == 2, r.stdout + r.stderr
        assert "role cce-a09-watchdog-us-west-2 exists outside base stack" in r.stderr
    assert cs.writes() == [] and BASE not in cs.state()["regions"]["us-west-2"]["stacks"]


@pytest.mark.parametrize(
    ("case", "cmd", "expect"),
    [
        ("vpc_of_us_east_1", "setup", f"VPC {VPC} not found in us-west-2"),
        ("subnet_of_us_east_1", "setup", f"subnet {SUBNET} not found in us-west-2"),
        ("ami_of_us_east_1", "plan", f"AMI {AMI} not found in us-west-2 (AMI ids are regional)"),
        ("base_outputs_of_us_east_1", "plan", "CfnExecutionRoleArn="),
        ("base_stack_id_of_us_east_1", "plan", "StackId in 'us-east-1'"),
        ("reused_stack_of_us_east_1", "plan", "is not in us-west-2"),
        ("aws_price_higher", "plan", "more than the manifest's 1.861: update manifest.json"),
        ("no_aws_price", "plan", "expected one Linux on-demand price of g6e.xlarge in us-west-2"),
    ],
)
def test_cross_region_and_price_errors_are_refused_before_any_write(cs: CiSim, case: str, cmd: str, expect: str):
    """A us-west-2 request whose ids belong to us-east-1 (or whose base stack or reused stack is not of us-west-2),
    or whose regional price does not hold against AWS: refused by plan/setup, nothing written."""
    cs.seed(region="us-west-2")
    cs.add_region("us-east-1", with_base=True)  # Virginia's network, AMI and base stack exist too
    doc = request("a09-1-sim-west", region="us-west-2")
    if case == "vpc_of_us_east_1":
        doc["network"]["vpc_id"] = VPC
    elif case == "subnet_of_us_east_1":
        doc["network"]["subnet_id"] = SUBNET
    elif case == "ami_of_us_east_1":
        doc["ami"] = AMI
    elif case == "base_outputs_of_us_east_1":
        cs.patch_state(lambda s: s["stacks"][BASE]["outputs"].update(base_out("us-east-1")))
    elif case == "base_stack_id_of_us_east_1":
        cs.patch_state(lambda s: s["stacks"][BASE].update(id=f"arn:aws:cloudformation:us-east-1:{ACCOUNT}:stack/x/y"))
    elif case == "reused_stack_of_us_east_1":
        doc["stack"] = {"name": "cce-inference-a09-keep", "mode": "reuse", "after_run": "keep-stopped"}
        sid = f"arn:aws:cloudformation:us-east-1:{ACCOUNT}:stack/cce-inference-a09-keep/z"
        cs.patch_state(
            lambda s: s["stacks"].update({"cce-inference-a09-keep": {"id": sid, "status": "CREATE_COMPLETE"}})
        )
    elif case == "aws_price_higher":
        cs.patch_state(lambda s: s.update(prices={"us-west-2": "2.5000000000"}))
    elif case == "no_aws_price":
        cs.patch_state(lambda s: s.update(prices={"us-west-2": ""}))
    req = cs.write_request(doc)
    args = cs.run_args(req, cs.tmp / "ev", cmd="plan") if cmd == "plan" else ["setup", *cs.common(req, cs.tmp / "ev")]
    r = cs.ci(*args)
    assert r.returncode == 2, r.stdout + r.stderr
    assert expect in r.stdout + r.stderr, r.stdout + r.stderr
    assert cs.writes() == [] and not any(k.startswith("/cce/") for k in cs.state()["params"])
    if cmd == "plan":  # the same request would not run either: refused before the claim
        r = cs.run_ci(req)
        assert r.returncode == 2 and "REFUSED (nothing claimed or created)" in r.stderr, r.stderr
        assert cs.writes() == [] and cs.calls_of("cloudformation", "create-stack") == 0


@pytest.mark.parametrize("failed_host_detail", ["0", "1"])
def test_a_failed_creation_is_diagnosed_from_the_deleted_stacks_events_by_stack_id(cs: CiSim, failed_host_detail: str):
    """Regression (`DELETE_COMPLETE []`): CreateStack fails for lack of capacity and CloudFormation deletes the stack
    (--on-failure DELETE). By name the stack and its events no longer exist; by the StackId saved at creation they
    do: the failure names the resource and AWS's reason, the events are kept in the evidence, the cleanup verifies."""
    doc = request()
    r = cs.run_ci(
        cs.write_request(doc),
        env={"FAKE_AWS_CREATE_FAIL": "1", "FAKE_AWS_FAILED_HOST_DETAIL": failed_host_detail},
    )
    assert r.returncode == 1, r.stdout + r.stderr
    out = cs.evj("outcome.json")
    assert "DELETE_COMPLETE []" not in out["validation"]
    assert "Host CREATE_FAILED" in out["validation"] and "not have sufficient g6e.xlarge capacity" in out["validation"]
    assert f"({AZ})" in out["validation"] and out["cleanup_in_run"] == "verified"
    # a single-type request never tries another size, whatever the cause
    assert cs.calls_of("cloudformation", "create-stack") == 1 and "alternative" not in out
    assert out["instance_type"] is None and out["attempts"][0]["result"] == "creation_failed"
    assert (cs.cievidence / "attempts" / "1-g6e.xlarge" / "stack-events.json").exists()
    prov = cs.evj("provision.json")
    sid = prov["stack_id"]
    assert sid.startswith("arn:aws:cloudformation:us-east-1:") and prov["owner"]["stack_id"] == sid
    fail = prov["stack_failure"]
    assert fail["status"] == "DELETE_COMPLETE" and fail["stack_ref"] == sid
    assert fail["root_cause"]["LogicalResourceId"] == "Host"  # not the volume whose creation was cancelled
    assert [e["LogicalResourceId"] for e in fail["failed_events"]] == ["Host", "WeightsVolume"]  # oldest first
    events = cs.evj("stack-events.json")
    assert events["stack_ref"] == sid and events["events"][-1]["ResourceStatus"] == "DELETE_COMPLETE"
    reads = [c["argv"] for c in cs.calls() if c["argv"][:2] == ["cloudformation", "describe-stack-events"]]
    assert reads and all(a[a.index("--stack-name") + 1] == sid for a in reads)  # never by name
    # by name AWS would have answered "does not exist": the old diagnosis
    by_name = subprocess.run(
        [str(cs.tmp / "aws"), "cloudformation", "describe-stack-events", "--stack-name", doc["stack"]["name"]],
        env={**cs.env, "AWS_REGION": "us-east-1"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert by_name.returncode != 0 and "does not exist" in by_name.stderr


# --- capacity sequence: g6e.xlarge, then g6e.2xlarge only after a confirmed capacity rejection ------------------------

SEQ = ["g6e.xlarge", "g6e.2xlarge"]


def seq_request(rid: str = "a09-1-sim-seq", region: str = "us-west-2", **over: Any) -> dict[str, Any]:
    """A request that declares the capacity sequence explicitly (aws.instance_types)."""
    doc = request(rid, region=region, **over)
    doc["aws"].pop("instance_type")
    doc["aws"]["instance_types"] = list(SEQ)
    return doc


def seq_sim(cs: CiSim, quota: float = 8.0) -> None:
    cs.seed(region="us-west-2")
    cs.patch_state(lambda s: s.update(quota=quota))


def created_params(cs: CiSim) -> list[dict[str, str]]:
    """The parameters of every CreateStack call, in order."""
    out = []
    for c in cs.calls():
        if c["argv"][:2] == ["cloudformation", "create-stack"]:
            argv = c["argv"]
            out.append(
                {p["ParameterKey"]: p["ParameterValue"] for p in json.loads(argv[argv.index("--parameters") + 1])}
            )
    return out


def base_type(cs: CiSim) -> str:
    return str(cs.state()["stacks"][BASE]["params"]["InstanceType"])


def test_both_sizes_are_parametrized_in_the_manifest_the_templates_and_the_generator():
    m = json.loads(ci.MANIFEST.read_text())
    assert m["aws"]["instance_type"] == "g6e.xlarge" and m["aws"]["capacity_fallback"] == SEQ
    assert list(m["aws"]["instance_types"]) == SEQ and ci.capacity_sequence() == SEQ
    assert {t: ci.instance_types()[t]["vcpu"] for t in SEQ} == {"g6e.xlarge": 4, "g6e.2xlarge": 8}
    for t in SEQ:  # every size is priced in every supported region
        assert sorted(ci.regional_prices(t)) == ci.supported_regions()
    assert ci.aws_target("us-west-2", "g6e.2xlarge")["usd_per_hour"] == 2.24208
    # the model, its hash and the reference profile do not depend on the size
    assert m["targets"]["aws"] == Q8 and m["models"][Q8]["sha256"].startswith("7cdc25ae")
    assert m["reference_profile"]["server_args"][:6] == ["-c", "8192", "-ngl", "all", "--parallel", "1"]
    base = ci.BASE_TEMPLATE.read_text()
    assert "    AllowedValues: [g6e.xlarge, g6e.2xlarge]\n" in base and "ec2:InstanceType: !Ref InstanceType" in base
    tpl = ci.TEMPLATE.read_text()
    block = tpl.split("\n  InstanceType:\n", 1)[1].split("\n  ServerProfile:", 1)[0]
    assert "Default: g6e.xlarge" in block and "AllowedValues: [g6e.xlarge, g6e.2xlarge]" in block
    r = subprocess.run([sys.executable, str(ci.BUILD_TEMPLATE), "--check"], capture_output=True, text=True, check=False)
    assert r.returncode == 0, r.stderr


@pytest.mark.parametrize(
    ("mutate", "error"),
    [
        (lambda d: d["aws"].update(instance_types=["g6e.2xlarge", "g6e.xlarge"]), "aws.instance_types: exactly"),
        (lambda d: d["aws"].update(instance_types=["g6e.xlarge"]), "aws.instance_types: exactly"),
        (lambda d: d["aws"].update(instance_types=["g6e.xlarge", "g6e.4xlarge"]), "aws.instance_types: exactly"),
        (lambda d: d["aws"].update(instance_type="g6e.xlarge"), "exactly one of instance_type"),
        (lambda d: d["stack"].update(mode="reuse"), "only with stack.mode create"),
    ],
)
def test_invalid_capacity_sequences_are_refused_offline(mutate: Any, error: str):
    assert ci.validate_request(seq_request()) == []
    doc = seq_request()
    mutate(doc)
    errors = ci.validate_request(doc)
    assert any(error in e for e in errors), errors


def test_single_type_requests_accept_either_size_offline():
    """The existing flow of one instance: aws.instance_type, any manifest size (e.g. to reuse a kept alternative)."""
    for itype in SEQ:
        doc = request(region="us-west-2")
        doc["aws"]["instance_type"] = itype
        assert ci.validate_request(doc) == [] and ci.request_types(doc) == [itype]


def test_setup_of_a_sequence_request_sets_and_restores_the_first_type(cs: CiSim):
    """`setup` of a request with aws.instance_types reads the network for the first type (regression: it read
    aws.instance_type and crashed) and leaves the base stack at that type, also when a run left it at the
    alternative (a restore that could not run, e.g. after a failed cleanup)."""
    seq_sim(cs, quota=4.0)
    req = cs.write_request(seq_request())
    r = cs.ci("setup", *cs.common(req, cs.tmp / "ev-s1"))
    assert r.returncode == 0 and "base stack ready: nothing to do" in r.stdout, r.stdout + r.stderr
    rec = cs.evj("setup.json", cs.tmp / "ev-s1")
    assert rec["network"]["outbound"] == "igw" and rec["before"]["instance_type"] == "g6e.xlarge"
    assert cs.calls_of("describe-instance-type-offerings", "Name=instance-type,Values=g6e.xlarge") == 1
    assert cs.writes() == []
    cs.patch_state(lambda s: s["stacks"][BASE]["params"].update(InstanceType="g6e.2xlarge"))
    r = cs.ci("setup", *cs.common(req, cs.tmp / "ev-s2"))
    assert r.returncode == 0 and "plan only" in r.stdout, r.stdout + r.stderr
    before = cs.evj("setup.json", cs.tmp / "ev-s2")["before"]
    assert before["parameters_changed"] == ["InstanceType"] and before["ready"] is False and cs.writes() == []
    r = cs.ci("setup", *cs.common(req, cs.tmp / "ev-s3"), "--apply")
    assert r.returncode == 0, r.stdout + r.stderr
    after = cs.evj("setup.json", cs.tmp / "ev-s3")["after"]
    assert after["ready"] is True and after["instance_type"] == "g6e.xlarge" and base_type(cs) == "g6e.xlarge"
    deploy = next(c for c in cs.calls() if c["argv"][:2] == ["cloudformation", "deploy"])
    assert "InstanceType=g6e.xlarge" in deploy["argv"]


def test_plan_shows_each_attempt_and_blocks_the_alternative_without_quota(cs: CiSim):
    """4 vCPU free: the primary is ready, the alternative (8 vCPU) is shown blocked; 8 free: both ready; a budget
    below the alternative's worst case blocks it too. Read-only throughout."""
    seq_sim(cs, quota=4.0)
    req = cs.write_request(seq_request())
    r = cs.ci(*cs.run_args(req, cs.tmp / "ev-q4", cmd="plan"))
    assert r.returncode == 0, r.stdout + r.stderr
    plan = cs.evj("plan.json", cs.tmp / "ev-q4")
    first, alt = plan["attempts"]
    assert (first["order"], first["instance_type"], first["status"]) == (1, "g6e.xlarge", "ready")
    assert (alt["order"], alt["instance_type"], alt["status"]) == (2, "g6e.2xlarge", "blocked")
    assert alt["blocked"] == ["quota: 4 vCPU of G/VT free (4 quota, 0 in use); g6e.2xlarge needs 8"]
    assert alt["quota"] == {"vcpu_free": 4.0, "vcpu_needed": 8, "enough_now": False}
    assert first["price"]["usd_per_hour_used"] == 1.861 and alt["price"]["usd_per_hour_used"] == 2.24208
    minutes = 60 + ci.WATCHDOG_GRACE_MIN + ci.WATCHDOG_RATE_MIN
    assert first["worst_case_usd"] == round(1.861 * minutes / 60, 2)
    assert alt["worst_case_usd"] == round(2.24208 * minutes / 60, 2)
    assert "alternative g6e.2xlarge blocked (quota" in plan["plan"] and '"attempts"' in r.stdout
    pricing = [c["argv"] for c in cs.calls() if c["argv"][:2] == ["pricing", "get-products"]]
    assert {a[a.index("--filters") + 1] for a in pricing} == {
        f"Type=TERM_MATCH,Field=instanceType,Value={x}" for x in SEQ
    }
    cs.patch_state(lambda s: s.update(quota=8.0))
    r = cs.ci(*cs.run_args(req, cs.tmp / "ev-q8", cmd="plan"))
    assert r.returncode == 0 and [a["status"] for a in cs.evj("plan.json", cs.tmp / "ev-q8")["attempts"]] == [
        "ready",
        "ready",
    ]
    doc = seq_request("a09-1-sim-seq-budget")
    doc["authorization"]["max_spend_usd"] = 3.0  # g6e.xlarge 2.64 fits, g6e.2xlarge 3.18 does not
    r = cs.ci(*cs.run_args(cs.write_request(doc), cs.tmp / "ev-b", cmd="plan"))
    assert r.returncode == 0, r.stdout + r.stderr
    (blocked,) = cs.evj("plan.json", cs.tmp / "ev-b")["attempts"][1]["blocked"]
    assert blocked == "budget: worst case 3.18 USD > max_spend_usd 3.0"
    assert cs.writes() == [] and not any(k.startswith("/cce/") for k in cs.state()["params"])


def test_primary_success_never_launches_the_alternative(cs: CiSim):
    seq_sim(cs)
    doc = seq_request()
    cs.host_reads_key_from_ssm(doc["stack"]["name"])
    r = cs.run_ci(cs.write_request(doc))
    assert r.returncode == 0, r.stdout + r.stderr
    out = cs.evj("outcome.json")
    assert out["validation"] == "validated" and out["validated_instance_type"] == "g6e.xlarge"
    assert out["alternative"]["status"] == "not_needed" and "base_stack_restore" not in out
    assert [p["InstanceType"] for p in created_params(cs)] == ["g6e.xlarge"]  # one launch only
    assert cs.calls_of("cloudformation", "deploy") == 0 and base_type(cs) == "g6e.xlarge"
    assert cs.evj("attempts/1-g6e.xlarge/base-stack.json")["change"] == "none"
    assert not (cs.cievidence / "attempts" / "2-g6e.2xlarge").exists()
    assert "ALTERNATIVE:        g6e.2xlarge not_needed" in r.stdout


@pytest.mark.parametrize("after_run", ["delete", "keep-stopped"])
def test_a_capacity_rejection_then_the_alternative_validates(cs: CiSim, after_run: str):
    """g6e.xlarge is rejected for capacity in the request's AZ: its stack is verified gone (by StackId, no instance,
    no volume), the quota, time and remaining budget are checked again, the base stack is switched to g6e.2xlarge and
    the switch verified, and g6e.2xlarge is launched ONCE in the same region, AZ and subnet, with the same time limit
    and watchdog. Events and cleanup of each attempt are kept apart; the base stack is restored at the end."""
    seq_sim(cs)
    doc = seq_request(stack={"name": "cce-inference-a09-1-sim-seq", "mode": "create", "after_run": after_run})
    cs.host_reads_key_from_ssm(doc["stack"]["name"])
    req = cs.write_request(doc)
    r = cs.run_ci(req, env={"FAKE_AWS_CREATE_FAIL": "g6e.xlarge"})
    assert r.returncode == 0, r.stdout + r.stderr + (cs.cievidence / "gpu-validation.log").read_text()
    out = cs.evj("outcome.json")
    assert out["validation"] == "validated" and out["cleanup_in_run"] == "verified"
    assert out["instance_type"] == out["validated_instance_type"] == "g6e.2xlarge"
    assert [(a["instance_type"], a["result"]) for a in out["attempts"]] == [
        ("g6e.xlarge", "creation_failed"),
        ("g6e.2xlarge", "provisioned"),
    ]
    assert out["attempts"][0]["capacity_rejection"]["confirmed"] is True and out["attempts"][0]["cleanup"] == "verified"
    assert (
        out["alternative"]["status"] == "launched"
        and "no g6e.xlarge capacity in us-west-2a" in out["alternative"]["after"]
    )
    assert "INSTANCE TYPE:      g6e.2xlarge" in r.stdout and "ALTERNATIVE:        g6e.2xlarge launched" in r.stdout
    # two launches, same region, AZ, subnet, AMI and limits; the watchdog of the second is NOT pushed back
    first, second = created_params(cs)
    assert (first["InstanceType"], second["InstanceType"]) == ("g6e.xlarge", "g6e.2xlarge")
    same = ("SubnetId", "VpcId", "AvailabilityZone", "ImageId", "ServerProfile", "WatchdogStart", "WatchdogEnd")
    assert {k: first[k] for k in same} == {k: second[k] for k in same}
    assert second["ServerProfile"] == "reference-8k-1slot" and second["AvailabilityZone"] == AZ2
    assert {c["region"] for c in cs.calls() if c["argv"][0] != "pricing"} == {"us-west-2"}
    # order: create #1 -> attempt 1 verified clean -> quota read again -> base stack switched -> create #2 -> restore
    writes = [w[1] for w in cs.writes() if w[:2] in (["cloudformation", "create-stack"], ["cloudformation", "deploy"])]
    assert writes == ["create-stack", "deploy", "create-stack", "deploy"]
    assert out["base_stack_restore"] == "verified (g6e.xlarge)"
    assert base_type(cs) == "g6e.xlarge"  # restored: the execution role may launch only the primary again
    a1, a2 = cs.cievidence / "attempts" / "1-g6e.xlarge", cs.cievidence / "attempts" / "2-g6e.2xlarge"
    ev1 = json.loads((a1 / "stack-events.json").read_text())
    assert (
        ev1["stack_ref"] == out["attempts"][0]["stack_id"] and ev1["events"][-1]["ResourceStatus"] == "DELETE_COMPLETE"
    )
    c1 = json.loads((a1 / "cleanup.json").read_text())
    assert c1["outcome"] == "verified" and c1["stack_status"] == "DELETE_COMPLETE"
    assert c1["instances"] == [] and c1["volumes_left"] == []
    pre2 = json.loads((a2 / "precheck.json").read_text())
    assert pre2["decision"] == "launch" and pre2["quota"]["vcpu_free"] == 8.0 and pre2["blocked"] == []
    # the alternative's budget runs to the SAME watchdog's first stop (deadline + grace + one period): never reset
    watchdog_start = ci.dt.datetime.fromisoformat(second["WatchdogStart"].replace("Z", "+00:00")).timestamp()
    assert pre2["budget"]["worst_case_until"] == ci.iso(watchdog_start + ci.WATCHDOG_RATE_MIN * 60)
    assert pre2["budget"]["max_spend_usd"] == 10
    assert pre2["budget"]["remaining_usd"] <= 10 and pre2["time"]["seconds_left"] >= pre2["time"]["seconds_needed"]
    sw = json.loads((a2 / "base-stack.json").read_text())
    assert (sw["before"], sw["change"], sw["after"]["instance_type"]) == ("g6e.xlarge", "verified", "g6e.2xlarge")
    c2 = json.loads((a2 / "cleanup.json").read_text())
    assert c2 == cs.evj("cleanup-run.json") and c2["outcome"] == "verified"
    st = cs.state()
    assert (
        st["instances"]["i-0sim"]["type"] == "g6e.2xlarge"
        and cs.evj("provision.json")["instance_type"] == "g6e.2xlarge"
    )
    if after_run == "keep-stopped":  # the kept stack is the alternative's, owned by this request; cleanup re-verifies
        owner = json.loads(st["params"][ci.OWNER_PREFIX + doc["stack"]["name"]]["Value"])
        assert owner["stack_id"] == out["attempts"][1]["stack_id"] and owner["instance_type"] == "g6e.2xlarge"
        assert c2["kept"] is True and cs.host_state() == "stopped"
        r2 = cs.cleanup(req, cs.tmp / "ev-cleanup")
        assert r2.returncode == 0 and cs.evj("cleanup.json", cs.tmp / "ev-cleanup")["kept"] is True
    else:
        assert c2["stack_deleted"] is True and st["volumes"] == {}


@pytest.mark.parametrize("why", ["quota", "budget", "time"])
def test_a_capacity_rejection_without_quota_budget_or_time_omits_the_alternative(cs: CiSim, why: str):
    """The first launch is rejected for capacity, but the alternative cannot start: the run stops with the reason,
    nothing else is launched and the base stack is not touched."""
    seq_sim(cs, quota=4.0 if why == "quota" else 8.0)
    doc = seq_request()
    if why == "budget":
        doc["authorization"]["max_spend_usd"] = 3.0
    if why == "time":
        doc["limits"] = {"max_runtime_minutes": 60, "bootstrap_timeout_minutes": 45}
    r = cs.run_ci(cs.write_request(doc), env={"FAKE_AWS_CREATE_FAIL": "g6e.xlarge"})
    assert r.returncode == 1, r.stdout + r.stderr
    out = cs.evj("outcome.json")
    assert out["alternative"]["status"] == "omitted" and out["alternative"]["reason"].startswith(f"{why}:")
    assert "alternative g6e.2xlarge omitted" in out["validation"] and out["cleanup_in_run"] == "verified"
    assert out["instance_type"] is None and out["validated_instance_type"] is None
    assert [p["InstanceType"] for p in created_params(cs)] == ["g6e.xlarge"]
    assert cs.calls_of("cloudformation", "deploy") == 0 and base_type(cs) == "g6e.xlarge"
    pre2 = cs.evj("attempts/2-g6e.2xlarge/precheck.json")
    assert pre2["decision"] == "omit" and pre2["blocked"][0].startswith(f"{why}:")
    assert cs.evj("attempts/1-g6e.xlarge/cleanup.json")["outcome"] == "verified"
    assert f"ALTERNATIVE:        g6e.2xlarge omitted: {why}:" in r.stdout


@pytest.mark.parametrize("final_cleanup", ["fails", "recovers"])
def test_a_failed_cleanup_of_the_first_attempt_stops_the_run(cs: CiSim, final_cleanup: str):
    """Capacity rejection, but the failed stack ends DELETE_FAILED with its volume: the alternative is never
    launched. The run's own cleanup retries the deletion: if it fails too, exit 5 (resources may be left)."""
    seq_sim(cs)
    env = {"FAKE_AWS_CREATE_FAIL": "g6e.xlarge", "FAKE_AWS_FAILED_DELETE": "1"}
    if final_cleanup == "fails":
        env["FAKE_AWS_DELETE_FAIL"] = "1"
    r = cs.run_ci(cs.write_request(seq_request()), env=env)
    assert r.returncode == (5 if final_cleanup == "fails" else 1), r.stdout + r.stderr
    out = cs.evj("outcome.json")
    assert "cleanup of attempt 1 (g6e.xlarge) not verified" in out["validation"]
    assert out["alternative"] == out["alternative"] | {"status": "omitted", "instance_type": "g6e.2xlarge"}
    c1 = cs.evj("attempts/1-g6e.xlarge/cleanup.json")
    assert c1["outcome"] == "FAILED" and c1["stack_status"] == "DELETE_FAILED" and c1["volumes_left"]
    assert any("WeightsVolume" in e for e in c1["errors"]) and out["attempts"][0]["cleanup"] == "FAILED"
    # the run's own cleanup retried the deletion; kept beside the attempt's
    assert cs.evj("attempts/1-g6e.xlarge/cleanup-run.json") == cs.evj("cleanup-run.json")
    assert out["attempts"][0]["cleanup_run"] == out["cleanup_in_run"]
    assert [p["InstanceType"] for p in created_params(cs)] == ["g6e.xlarge"] and cs.calls_of(
        "cloudformation", "deploy"
    ) == 0
    assert out["cleanup_in_run"] == ("FAILED" if final_cleanup == "fails" else "verified")


@pytest.mark.parametrize(
    ("case", "env", "expect"),
    [
        ("iam", {"FAKE_AWS_CREATE_FAIL": "g6e.xlarge", "FAKE_AWS_CREATE_FAIL_KIND": "iam"}, "not authorized"),
        ("other", {"FAKE_AWS_CREATE_FAIL": "g6e.xlarge", "FAKE_AWS_CREATE_FAIL_KIND": "other"}, "another reason"),
        ("other_az", {"FAKE_AWS_CREATE_FAIL": "g6e.xlarge", "FAKE_AWS_CREATE_FAIL_KIND": "other-az"}, "us-west-2b"),
        ("no_events", {"FAKE_AWS_CREATE_FAIL": "g6e.xlarge", "FAKE_AWS_EVENTS_FAIL": "1"}, "could not be read"),
        ("bootstrap", {"FAKE_AWS_BOOTSTRAP": "fail"}, "did not fail for capacity"),
        ("gpu_offload", {"FAKE_LLAMA_OFFLOAD": "40/65"}, "did not fail for capacity"),
    ],
)
def test_failures_other_than_capacity_never_launch_the_alternative(
    cs: CiSim, case: str, env: dict[str, str], expect: str
):
    seq_sim(cs)
    doc = seq_request()
    cs.host_reads_key_from_ssm(doc["stack"]["name"])
    r = cs.run_ci(cs.write_request(doc), env=env)
    assert r.returncode == 1, r.stdout + r.stderr
    out = cs.evj("outcome.json")
    assert out["alternative"]["status"] == "omitted" and expect in out["alternative"]["reason"], out["alternative"]
    assert [p["InstanceType"] for p in created_params(cs)] == ["g6e.xlarge"]  # never the second size
    assert cs.calls_of("cloudformation", "deploy") == 0 and base_type(cs) == "g6e.xlarge"
    assert out["cleanup_in_run"] == "verified" and not (cs.cievidence / "attempts" / "2-g6e.2xlarge").exists()
    if case not in ("bootstrap", "gpu_offload"):
        assert out["attempts"][0]["result"] == "creation_failed"


def test_the_alternative_is_tried_at_most_once(cs: CiSim):
    """Both sizes rejected for capacity: two launches, then the run stops (no third, no retry of either)."""
    seq_sim(cs)
    r = cs.run_ci(cs.write_request(seq_request()), env={"FAKE_AWS_CREATE_FAIL": "1"})
    assert r.returncode == 1, r.stdout + r.stderr
    out = cs.evj("outcome.json")
    assert [p["InstanceType"] for p in created_params(cs)] == SEQ
    assert [a["result"] for a in out["attempts"]] == ["creation_failed", "creation_failed"]
    assert "not have sufficient g6e.2xlarge capacity" in out["validation"] and out["instance_type"] is None
    assert out["alternative"]["status"] == "launched" and out["base_stack_restore"] == "verified (g6e.xlarge)"
    assert cs.evj("attempts/2-g6e.2xlarge/stack-events.json")["events"] and base_type(cs) == "g6e.xlarge"


def test_the_execution_role_only_launches_the_type_the_base_stack_allows(cs: CiSim):
    """Simulated IAM: a base stack left at g6e.2xlarge makes a single-type g6e.xlarge request refused by the plan
    (not ready); a sequence accepts it and switches it back to g6e.xlarge, verified, before the first launch."""
    seq_sim(cs)
    cs.patch_state(lambda s: s["stacks"][BASE]["params"].update(InstanceType="g6e.2xlarge"))
    single = request("a09-1-sim-one", region="us-west-2")
    r = cs.ci(*cs.run_args(cs.write_request(single), cs.tmp / "ev-one", cmd="plan"))
    assert r.returncode == 2 and "parameters_changed=['InstanceType']" in r.stdout + r.stderr
    doc = seq_request()
    cs.host_reads_key_from_ssm(doc["stack"]["name"])
    r = cs.run_ci(cs.write_request(doc))
    assert r.returncode == 0, r.stdout + r.stderr
    sw = cs.evj("attempts/1-g6e.xlarge/base-stack.json")
    assert (sw["before"], sw["change"]) == ("g6e.2xlarge", "verified") and base_type(cs) == "g6e.xlarge"
    assert [p["InstanceType"] for p in created_params(cs)] == ["g6e.xlarge"]


def test_review_failed_switch_does_not_report_a_launched_alternative(cs: CiSim):
    seq_sim(cs)
    r = cs.run_ci(
        cs.write_request(seq_request()),
        env={"FAKE_AWS_CREATE_FAIL": "g6e.xlarge", "FAKE_AWS_DEPLOY_FAIL": "1"},
    )
    assert r.returncode == 1 and [p["InstanceType"] for p in created_params(cs)] == ["g6e.xlarge"]
    out = cs.evj("outcome.json")
    assert "base stack switch to g6e.2xlarge failed" in out["validation"]
    assert out["alternative"]["status"] != "launched"


def test_review_checks_quota_after_the_switch_before_the_alternative_launch(cs: CiSim):
    seq_sim(cs)
    doc = seq_request()
    cs.host_reads_key_from_ssm(doc["stack"]["name"])
    cs.run_ci(cs.write_request(doc), env={"FAKE_AWS_CREATE_FAIL": "g6e.xlarge"})
    calls = [c["argv"][:2] for c in cs.calls()]
    first = calls.index(["cloudformation", "create-stack"])
    switch = calls.index(["cloudformation", "deploy"], first + 1)
    alternative = calls.index(["cloudformation", "create-stack"], first + 1)
    assert ["service-quotas", "get-service-quota"] in calls[switch + 1 : alternative]


# --- a deletion CloudFormation started on its own (--on-failure DELETE) is awaited, verified and then released -----------


def name_params(doc: dict[str, Any]) -> tuple[str, str]:
    """The per-name parameters of a request's stack: the API key and the ownership record."""
    name = doc["stack"]["name"]
    return f"{ci.API_KEY_PREFIX}{name}/api-key", ci.OWNER_PREFIX + name


def keep(name: str) -> dict[str, str]:
    return {"name": name, "mode": "create", "after_run": "keep-stopped"}


@pytest.mark.parametrize("after_run", ["keep-stopped", "delete"])
def test_both_sizes_rejected_while_cloudformation_is_still_deleting(cs: CiSim, after_run: str):
    """Regression of the real runs 003 and 004: both sizes rejected for capacity and the second stack still
    DELETE_IN_PROGRESS for several polls when the cleanup starts. It is awaited by StackId, verified (no instance, no
    volume), its key and ownership record are released, the claim stays, and only then the base stack is restored."""
    seq_sim(cs)
    doc = seq_request(stack={**keep("cce-inference-a09-1-sim-seq"), "after_run": after_run})
    r = cs.run_ci(cs.write_request(doc), env={"FAKE_AWS_CREATE_FAIL": "1", "FAKE_AWS_DELETE_POLLS": "6"})
    assert r.returncode == 1, r.stdout + r.stderr
    assert "CLEANUP FAILED" not in r.stdout + r.stderr
    out, clean = cs.evj("outcome.json"), cs.evj("cleanup-run.json")
    assert [p["InstanceType"] for p in created_params(cs)] == SEQ
    assert out["cleanup_in_run"] == "verified" and "not have sufficient g6e.2xlarge" in out["validation"]
    assert clean["stack_status_before"] == "DELETE_IN_PROGRESS" and clean["stack_status"] == "DELETE_COMPLETE"
    assert clean["action"] == "remove" and "kept" not in clean
    assert clean["volumes_left"] == [] and clean["instances_left"] == [] and cs.state()["volumes"] == {}
    sid = out["attempts"][1]["stack_id"]
    assert clean["stack_id"] == sid and cs.calls_of("delete-stack") == 0  # awaited, never deleted on top
    key, owner = name_params(doc)
    params = cs.state()["params"]
    assert key not in params and owner not in params and clean["owner_record"] == "deleted"
    claim = json.loads(params[ci.LEDGER_PREFIX + doc["id"]]["Value"])
    assert claim["cleanup"] == "verified" and claim["base_switched"] is False  # the audit record stays
    assert out["base_stack_restore"] == "verified (g6e.xlarge)" and base_type(cs) == "g6e.xlarge"
    calls = [c["argv"] for c in cs.calls()]
    restore = max(i for i, a in enumerate(calls) if a[:2] == ["cloudformation", "deploy"])
    volumes = max(i for i, a in enumerate(calls) if a[:2] == ["ec2", "describe-volumes"])
    assert volumes < restore  # restored only after the verification


def test_an_automatic_deletion_that_fails_is_an_error_and_cleanup_recovers_it(cs: CiSim):
    """The second size's automatic deletion ends DELETE_FAILED (and the retry too): exit 5, everything needed to
    recover stays (claim, ownership, key), the base stack is not touched. `cleanup` then finishes: stack deleted,
    parameters released and the base stack's type restored."""
    seq_sim(cs)
    doc = seq_request(stack=keep("cce-inference-a09-1-sim-seq"))
    req = cs.write_request(doc)
    env = {
        "FAKE_AWS_CREATE_FAIL": "1",
        "FAKE_AWS_DELETE_POLLS": "3",
        "FAKE_AWS_FAILED_DELETE": "g6e.2xlarge",
        "FAKE_AWS_DELETE_FAIL": "1",
    }
    r = cs.run_ci(req, env=env)
    assert r.returncode == 5, r.stdout + r.stderr
    out, clean = cs.evj("outcome.json"), cs.evj("cleanup-run.json")
    assert out["cleanup_in_run"] == "FAILED" and clean["stack_status"] == "DELETE_FAILED"
    assert clean["volumes_left"] == ["vol-0simweights"] and "stack_not_deleted: DELETE_FAILED" in clean["errors"]
    assert out["base_stack_restore"].startswith("skipped") and base_type(cs) == "g6e.2xlarge"
    key, owner = name_params(doc)
    assert key in cs.state()["params"] and owner in cs.state()["params"]
    r = cs.cleanup(req, cs.tmp / "ev-cleanup")
    assert r.returncode == 0, r.stdout + r.stderr
    clean = cs.evj("cleanup.json", cs.tmp / "ev-cleanup")
    assert clean["stack_status_before"] == "DELETE_FAILED" and clean["stack_status"] == "DELETE_COMPLETE"
    assert "BASE STACK TYPE: restore verified (g6e.xlarge)" in r.stdout and base_type(cs) == "g6e.xlarge"
    assert key not in cs.state()["params"] and owner not in cs.state()["params"]
    deploys = cs.calls_of("cloudformation", "deploy")
    assert cs.cleanup(req, cs.tmp / "ev-again").returncode == 0  # idempotent: nothing left, nothing restored again
    assert cs.calls_of("cloudformation", "deploy") == deploys


def test_an_automatic_deletion_that_does_not_finish_in_time_is_recoverable(cs: CiSim):
    doc = request(stack=keep("cce-inference-a09-slow"))
    req = cs.write_request(doc)
    env = {"FAKE_AWS_CREATE_FAIL": "1", "FAKE_AWS_DELETE_POLLS": "-1", "CCE_DELETE_WAIT_S": "1"}
    r = cs.run_ci(req, env=env)
    assert r.returncode == 5 and "CLEANUP FAILED: repeat" in r.stdout, r.stdout + r.stderr
    clean = cs.evj("cleanup-run.json")
    assert clean["stack_status"] == "DELETE_IN_PROGRESS" and any("timed out" in e for e in clean["errors"])
    key, owner = name_params(doc)
    assert key in cs.state()["params"] and owner in cs.state()["params"]
    cs.patch_state(lambda s: s["stacks"][doc["stack"]["name"]].update(polls_left=3))  # AWS finishes later
    r = cs.cleanup(req, cs.tmp / "ev-cleanup")
    assert r.returncode == 0, r.stdout + r.stderr
    assert cs.evj("cleanup.json", cs.tmp / "ev-cleanup")["stack_status"] == "DELETE_COMPLETE"
    assert key not in cs.state()["params"] and owner not in cs.state()["params"]


@pytest.mark.parametrize("owner", ["mine", "other"])
def test_a_stack_name_taken_by_another_attempt_is_preserved(cs: CiSim, owner: str):
    """The owned stack is still being deleted and its NAME already belongs to another attempt's stack: the owned one is
    awaited by StackId; the other stack, its instance, the key and the ownership record of the name are kept."""
    doc = request(stack=keep("cce-inference-a09-shared"))
    name = doc["stack"]["name"]
    other = seed_foreign_stack(cs, name)
    old = f"arn:aws:cloudformation:us-east-1:000000000000:stack/{name}/old"
    claim_and_owner(cs, doc, owner_id=doc["id"] if owner == "mine" else "a09-1-later-002", stack_id=old)
    key, owner_param = name_params(doc)

    def pre(s: dict[str, Any]) -> None:
        s["deleted_stacks"] = {old: {"id": old, "status": "DELETE_IN_PROGRESS", "polls_left": 4}}
        s["params"][key] = {"Value": "the-other-attempts-key", "Type": "SecureString"}

    cs.patch_state(pre)
    r = cs.cleanup(cs.write_request(doc), cs.tmp / "ev-cleanup")
    assert r.returncode == 0, r.stdout + r.stderr
    clean = cs.evj("cleanup.json", cs.tmp / "ev-cleanup")
    if owner == "mine":
        assert clean["stack_id"] == old and clean["stack_status"] == "DELETE_COMPLETE"
        assert clean["owner_record"].startswith("kept") and clean["api_key_parameter_deleted"] is False
    else:
        assert clean["ownership"].startswith("not_owned")
    assert_untouched(cs, name, other)
    assert key in cs.state()["params"] and owner_param in cs.state()["params"]


def test_an_interruption_while_the_stack_is_being_created_cancels_it(cs: CiSim):
    """Ctrl-C with keep-stopped before the creation finished: there is no whole instance to keep, so the pending
    creation is cancelled (deleted by StackId) and verified; nothing can launch later."""
    doc = request(stack=keep("cce-inference-a09-pending"))
    p = subprocess.Popen(
        [sys.executable, str(CI_SCRIPT), *cs.run_args(cs.write_request(doc))],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        env={**cs.env, "FAKE_AWS_CREATE_DELAY_S": "6"},
    )
    wait_until(lambda: doc["stack"]["name"] in cs.state()["stacks"], timeout=120)
    p.send_signal(signal.SIGINT)
    out, _ = p.communicate(timeout=300)
    assert p.returncode == 130, out
    clean = cs.evj("cleanup-run.json")
    assert clean["stack_status_before"] == "CREATE_IN_PROGRESS" and clean["stack_status"] == "DELETE_COMPLETE"
    time.sleep(7)  # the simulated CloudFormation would have finished the creation by now
    assert cs.state()["instances"] == {} and cs.host_state() == "stopped"


# --- Spot (aws.purchase_option) and the launch rejections ---------------------------------------------------------------


def spot_request(rid: str = "a09-1-sim-spot", **aws: Any) -> dict[str, Any]:
    doc = request(rid)
    doc["aws"] |= {"purchase_option": "spot", **aws}
    return doc


def spot_ready(cs: CiSim) -> None:
    role = {"Arn": f"arn:aws:iam::{ACCOUNT}:role/{ci.SPOT_ROLE}"}
    cs.patch_state(lambda s: (s.update(spot_quota=4.0), s["roles"].update({ci.SPOT_ROLE: role})))


@pytest.mark.parametrize(
    ("mutate", "error"),
    [
        (lambda d: d["aws"].update(purchase_option="persistent"), "aws.purchase_option: one of"),
        (lambda d: d["stack"].update(after_run="keep-stopped"), "only with stack.mode create and after_run delete"),
        (lambda d: d["stack"].update(mode="reuse"), "only with stack.mode create and after_run delete"),
        (
            lambda d: (d["aws"].pop("instance_type"), d["aws"].update(instance_types=["g6e.xlarge", "g6e.2xlarge"])),
            "one aws.instance_type",
        ),
    ],
)
def test_a_spot_request_cannot_be_kept_reused_or_sequenced(mutate: Any, error: str):
    doc = spot_request()
    assert ci.validate_request(doc) == []
    mutate(doc)
    assert any(error in e for e in ci.validate_request(doc)), ci.validate_request(doc)


@pytest.mark.parametrize(
    ("case", "code", "expect"),
    [
        ("quota", "quota", "0 vCPU of G/VT spot"),
        ("open-request", "quota", "open request"),
        ("role", "spot_role", "create-service-linked-role"),
        ("old-base", "error", "another validation-base.yaml"),
    ],
)
def test_spot_prerequisites_are_refused_before_any_write(cs: CiSim, case: str, code: str, expect: str):
    spot_ready(cs)

    def patch(s: dict[str, Any]) -> None:
        if case == "quota":
            s["spot_quota"] = 0.0
        elif case == "open-request":
            s["spot_requests"] = {"sir-0other": {"state": "open", "code": "pending-evaluation", "type": "g6e.xlarge"}}
        elif case == "role":
            s["roles"].pop(ci.SPOT_ROLE)
        else:
            s["stacks"][BASE]["template"] = "an earlier version"

    cs.patch_state(patch)
    r = cs.run_ci(cs.write_request(spot_request()))
    assert r.returncode == 2 and expect in r.stderr, r.stderr
    assert cs.evj("outcome.json")["refusal"] == code and cs.writes() == []


def test_the_two_quotas_count_apart(cs: CiSim):
    """A running Spot Instance does not use the on-demand quota, nor the other way round."""
    spot_ready(cs)
    spot = {"type": "g6e.xlarge", "tags": {}, "spot": True}
    cs.patch_state(lambda s: s["instances"].update({"i-0spot": spot}))
    subprocess.run([str(SIM_HOST), str(cs.tmp), "start"], check=True, env=cs.env)
    r = cs.ci(*cs.run_args(cs.write_request(request("a09-1-sim-od")), cs.tmp / "ev-od", "plan"))
    assert r.returncode == 0, r.stdout + r.stderr
    r = cs.ci(*cs.run_args(cs.write_request(spot_request()), cs.tmp / "ev-spot", "plan"))
    assert r.returncode == 2 and "4 in use" in r.stdout


def test_a_spot_run_validates_terminates_and_says_what_it_does_not_cover(cs: CiSim):
    spot_ready(cs)
    doc = spot_request()
    cs.host_reads_key_from_ssm(doc["stack"]["name"])
    r = cs.run_ci(cs.write_request(doc))
    assert r.returncode == 0, r.stdout + r.stderr
    params = created_params(cs)[0]
    assert params["PurchaseOption"] == "spot" and params["SpotMaxPrice"] == "1.8610"
    out = cs.evj("outcome.json")
    assert out["validation"] == "validated" and out["cleanup_in_run"] == "verified" and "interruption" not in out
    assert out["launch"] | {"accepted_at": ""} == {
        "instance_id": "i-0sim",
        "instance_type": "g6e.xlarge",
        "availability_zone": AZ,
        "purchase_option": "spot",
        "lifecycle": "spot",
        "spot_request_id": "sir-0sim",
        "accepted_at": "",
    }
    assert len(out["gpu_validation"]["not_covered"]) == 3 and "NOT COVERED" in r.stdout
    assert cs.evj("watchdog.json")["action"] == "terminate"
    checks = cs.evj("gpu-validation/job-cycle.json")["checks"]
    assert checks["running_instance_adopted"] and "start_requested_by_demand" not in checks
    st = cs.state()
    assert st["instances"]["i-0sim"]["terminated"] and st["spot_requests"]["sir-0sim"]["state"] != "active"
    assert cs.evj("cleanup-run.json")["spot_requests_left"] == [] and st["volumes"] == {}
    assert cs.calls_of("ec2", "stop-instances") == 0


def test_the_watchdog_terminates_a_spot_instance_whose_process_was_lost(cs: CiSim):
    spot_ready(cs)
    doc = spot_request()
    req = cs.write_request(doc)
    p = subprocess.Popen(
        [sys.executable, str(CI_SCRIPT), *cs.run_args(req)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env={**cs.env, "FAKE_AWS_BOOTSTRAP": "hang"},
    )
    wait_until(lambda: (cs.cievidence / "bootstrap.log").exists(), timeout=120)
    p.kill()
    p.wait()
    env = {**cs.env, "AWS_REGION": "us-east-1"}
    subprocess.run([cs.env["CCE_AWS_BIN"], "fake", "fire-schedules"], env=env, check=True)
    assert cs.state()["instances"]["i-0sim"]["terminated"] and cs.host_state() == "stopped"
    r = cs.cleanup(req, cs.tmp / "ev-cleanup")
    assert r.returncode == 0 and cs.evj("cleanup.json", cs.tmp / "ev-cleanup")["stack_deleted"], r.stderr


def test_a_rejected_spot_launch_leaves_no_request_that_could_launch_later(cs: CiSim):
    spot_ready(cs)
    cs.patch_state(lambda s: s.update(launch_script=["spot-capacity"]))
    r = cs.run_ci(cs.write_request(spot_request()), env={"FAKE_AWS_SPOT_OPEN": "1"})
    assert r.returncode == 1, r.stdout + r.stderr
    out, clean = cs.evj("outcome.json"), cs.evj("cleanup-run.json")
    assert out["launch_rejection"]["kind"] == "capacity" and out["launch_rejection"]["confirmed"]
    assert clean["spot_requests_cancelled"] == ["sir-0sim"] and clean["spot_requests_left"] == []
    assert cs.state()["spot_requests"]["sir-0sim"]["state"] == "cancelled" and clean["outcome"] == "verified"


# --- the dates of the AWS-side stop, in the format the Scheduler resource requires ------------------------------------

DATE_REFUSED = "Invalid request provided: EndDate needs to follow the format yyyy-MM-ddTHH:mm:ss.SSSZ"


def watchdog_dates(claimed_at: str, max_runtime_min: int = 60) -> tuple[str, str]:
    """First and last action, from the claim: time limit + 15 min, for 3 h. UTC, three digits of milliseconds and Z."""
    claimed = ci.dt.datetime.strptime(claimed_at, "%Y-%m-%dT%H:%M:%SZ")
    start = claimed + ci.dt.timedelta(minutes=max_runtime_min + 15)
    end = start + ci.dt.timedelta(hours=3)
    return f"{start:%Y-%m-%dT%H:%M:%S}.000Z", f"{end:%Y-%m-%dT%H:%M:%S}.000Z"


def option_request(cs: CiSim, option: str) -> dict[str, Any]:
    if option == "on-demand":
        return request()
    spot_ready(cs)
    return spot_request()


@pytest.mark.parametrize("option", ["on-demand", "spot"])
def test_cloudformation_receives_the_watchdog_dates_with_milliseconds(cs: CiSim, option: str):
    r = cs.run_ci(cs.write_request(option_request(cs, option)), env={"FAKE_AWS_BOOTSTRAP": "fail"})
    assert DATE_REFUSED not in r.stdout + r.stderr
    (params,) = created_params(cs)
    expected = watchdog_dates(cs.evj("claim.json")["claimed_at"])
    assert (params["WatchdogStart"], params["WatchdogEnd"]) == expected and params["PurchaseOption"] == option
    # the schedule was created with them (the stack completed) and the evidence records the same values
    wd = cs.evj("watchdog.json")
    assert (wd["first_stop_at"], wd["until"]) == expected and wd["targets"] == ["i-0sim"]
    assert wd["action"] == ("terminate" if option == "spot" else "stop")


@pytest.mark.parametrize("option", ["on-demand", "spot"])
def test_dates_without_milliseconds_reproduce_the_observed_rejection(cs: CiSim, option: str):
    """The previous code and template: EC2 launches the instance and only then the Scheduler resource refuses its
    EndDate. With the current template, CreateStack itself refuses such a date: nothing is launched."""
    current = ci.TEMPLATE.read_text()
    millis = r"[.][0-9]{3}Z)?$"
    assert current.count(millis) == 2  # WatchdogStart and WatchdogEnd
    previous = cs.tmp / "previous.yaml"
    previous.write_text(current.replace(millis, "Z)?$"))
    launcher = cs.tmp / "previous.py"
    launcher.write_text(
        "import os, sys\nfrom pathlib import Path\n"
        f"sys.path.insert(0, {str(CI_SCRIPT.parent)!r})\nimport aws_validation as av\n"
        "av.schedule_date = av.iso\nav.TEMPLATE = Path(os.environ['SIM_TEMPLATE'])\nsys.exit(av.main())\n"
    )

    def run(doc: dict[str, Any], template: Path, ev: Path) -> subprocess.CompletedProcess[str]:
        argv = [sys.executable, str(launcher), *cs.run_args(cs.write_request(doc), ev)]
        env = {**cs.env, "SIM_TEMPLATE": str(template)}
        return subprocess.run(argv, capture_output=True, text=True, env=env, timeout=300, check=False)

    doc = option_request(cs, option)
    r = run(doc, previous, cs.cievidence)
    out = cs.evj("outcome.json")
    observed = f'Watchdog CREATE_FAILED: Resource handler returned message: "{DATE_REFUSED}"'
    assert r.returncode == 1 and observed in out["validation"], r.stdout + r.stderr
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", created_params(cs)[0]["WatchdogEnd"])
    assert out["launch_rejection"]["confirmed"] is False  # not a capacity answer: the capacity search stops
    assert out["cleanup_in_run"] == "verified" and cs.state()["instances"]["i-0sim"]["terminated"]

    cs.patch_state(lambda s: s["instances"].clear())
    doc2 = option_request(cs, option) | {"id": "a09-1-sim-pattern"}
    doc2["stack"] = {**doc["stack"], "name": "cce-inference-a09-1-sim-pattern"}
    r = run(doc2, ci.TEMPLATE, cs.tmp / "ev-pattern")
    assert r.returncode == 1 and "AllowedPattern" in cs.evj("outcome.json", cs.tmp / "ev-pattern")["validation"]
    assert cs.state()["instances"] == {}


def host_failure(*reasons: str, logical: str = "Host", rtype: str = "AWS::EC2::Instance") -> dict[str, Any]:
    keys = {"LogicalResourceId": logical, "ResourceType": rtype, "ResourceStatus": "CREATE_FAILED"}
    return {"failed_events": [keys | {"ResourceStatusReason": r} for r in reasons]}


@pytest.mark.parametrize(
    ("failure", "kind"),
    [
        (host_failure("There is no Spot capacity available that matches your request."), "capacity"),
        (host_failure("We currently do not have sufficient g6e.xlarge capacity in the Availability Zone you requested (us-east-1a)."), "capacity"),
        (host_failure("SpotMaxPriceTooLow: Your Spot request price of 1 is lower than the minimum"), "spot_price"),
        (host_failure("Max spot instance count exceeded"), "quota"),
        (host_failure("You have requested more vCPU capacity than your current vCPU limit of 0 allows"), "quota"),
        (host_failure("Request limit exceeded."), "throttling"),
        (host_failure("You are not authorized to perform this operation."), None),
        (host_failure("Max spot instance count exceeded", "You are not authorized"), None),
        (host_failure("Request limit exceeded.", logical="HostRole", rtype="AWS::IAM::Role"), None),
        ({"failed_events": []}, None),
        (host_failure("Request limit exceeded.") | {"events_error": "x"}, None),
    ],
)  # fmt: skip
def test_only_explicit_answers_of_ec2_about_the_host_are_launch_rejections(failure: dict[str, Any], kind: str | None):
    got = ci.launch_rejection(failure, "g6e.xlarge", AZ)
    assert got["kind"] == kind and got["confirmed"] == (kind is not None)
