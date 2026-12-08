"""The capacity search (deploy/inference/validation/capacity_search.py) end to end with SIMULATED AWS: the same fake
account and simulated host as test_aws_validation.py, with the real validator, gpu-validation.py and controller as children.
No AWS resource is ever touched.

Cases: configuration and `check` offline; `plan` reads only; the whole sequence over zones, regions and purchase options
with the interval after each cleanup, wrapping around, until the validation ends the search; ineligible quotas;
unexpected failures stop it; the accumulated budget, also across runs; one process at a time; Ctrl-C while waiting and
during an attempt; recovery after the loss of the search, alone or with its child; a Spot interruption; a cleanup that
fails and is resolved first by the next run."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from conftest import DEPLOY, HERE
from test_aws_validation import ACCOUNT, AZ, BASE, NET, SUBNET, VPC, CiSim, ci, created_params, request
from test_gpu_validation import SIM_HOST, wait_until

sys.path.insert(0, str(DEPLOY / "validation"))
import capacity_search as search  # noqa: E402

SCRIPT = DEPLOY / "validation" / "capacity_search.py"
AZ_B, SUBNET_B = "us-east-1b", "subnet-09999999999999999"
SPOT_ROLE = "AWSServiceRoleForEC2Spot"


def place(region: str = "us-east-1", *types: str, zone_b: bool = False) -> dict[str, Any]:
    vpc, subnet, az, _ = NET[region]
    return {
        "region": region,
        "availability_zone": AZ_B if zone_b else az,
        "vpc_id": vpc,
        "subnet_id": SUBNET_B if zone_b else subnet,
        "assign_public_ip": True,
        "instance_types": list(types or ["g6e.xlarge"]),
    }


def config(modes: list[str] | None = None, **over: Any) -> dict[str, Any]:
    doc = json.loads(search.EXAMPLE_CONFIG.read_text())
    doc["session_id"] = "sim-search"
    doc["aws"] = {"account_id": ACCOUNT, "base_stack": BASE}
    doc["search"] = {"modes": modes or ["on-demand"], "interval_minutes": 1}
    doc["on_demand"] = [place(), place(zone_b=True)]
    doc["spot"] = [place("us-west-2")]
    doc["run"] = {
        "after_run": "delete",
        "limits": {"max_runtime_minutes": 60, "bootstrap_timeout_minutes": 15},
        "validation": {"profiles": ["reference-8k-1slot"], "requests": 2, "prompt_tokens": 200},
    }
    doc.update(over)
    return doc


def reserve(doc: dict[str, Any], n: int = 0) -> float:
    return search.estimate(doc, search.combos(doc)[n])["reserve_usd"]


class SearchSim:
    """CiSim plus a second zone, Spot (quota and role) and the search's own process and state."""

    def __init__(self, cs: CiSim) -> None:
        self.cs = cs
        self.state_home = cs.tmp / "state"
        self.procs: list[subprocess.Popen[str]] = []
        cs.env |= {"XDG_STATE_HOME": str(self.state_home), "FAKE_AWS_HOST_KEY": "1", "CCE_SEARCH_INTERVAL_S": "1"}
        cs.add_region("us-west-2", with_base=True)

        def second_zone(s: dict[str, Any]) -> None:
            s["offered_azs"].append(AZ_B)
            s["subnets"].append({**s["subnets"][0], "SubnetId": SUBNET_B, "AvailabilityZone": AZ_B})
            s["subnets"][-1]["SubnetArn"] = f"arn:aws:ec2:us-east-1:{ACCOUNT}:subnet/{SUBNET_B}"
            s["route_tables"].append({**s["route_tables"][0], "subnet": SUBNET_B})
            s["regions"]["us-west-2"]["spot_quota"] = 4.0
            s["roles"][SPOT_ROLE] = {"Arn": f"arn:aws:iam::{ACCOUNT}:role/{SPOT_ROLE}"}

        cs.patch_state(second_zone)

    def script(self, *kinds: str) -> None:
        self.cs.patch_state(lambda s: s.update(launch_script=list(kinds)))

    def argv(self, doc: dict[str, Any], cmd: str = "run") -> list[str]:
        path = self.cs.tmp / "search.json"
        path.write_text(json.dumps(doc))
        extra = ["--profile", "sim-operator", "--tunnel-port", str(self.cs.port)] if cmd != "check" else []
        return [sys.executable, str(SCRIPT), cmd, "--config", str(path), *extra]

    def start(self, doc: dict[str, Any], **env: str) -> subprocess.Popen[str]:
        p = subprocess.Popen(
            self.argv(doc), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, env={**self.cs.env, **env}
        )
        self.procs.append(p)
        return p

    def run(self, doc: dict[str, Any], cmd: str = "run", **env: str) -> tuple[int, str]:
        r = subprocess.run(
            self.argv(doc, cmd), capture_output=True, text=True, env={**self.cs.env, **env}, timeout=600, check=False
        )
        return r.returncode, r.stdout + r.stderr

    @property
    def dir(self) -> Path:
        return self.state_home / "cce-inference" / "a09-capacity" / "sim-search"

    def saved(self) -> dict[str, Any]:
        path = self.dir / "state.json"
        return json.loads(path.read_text()) if path.exists() else {"status": None, "attempts": []}

    def log(self) -> str:
        path = self.dir / "session.log"
        return path.read_text() if path.exists() else ""

    def results(self) -> list[str]:
        return [a.get("result", a["status"]) for a in self.saved()["attempts"]]

    def base_params(self, region: str = "us-east-1") -> dict[str, str]:
        st = self.cs.state()
        rg = st if region == "us-east-1" else st["regions"][region]
        return rg["stacks"][BASE]["params"]

    def live(self) -> list[str]:
        """Whatever the attempts left in any region: stacks, instances, volumes, requests, keys, owner records."""
        st = self.cs.state()
        out = []
        for rg in (st, *st.get("regions", {}).values()):
            out += [n for n, s in rg["stacks"].items() if n != BASE and s["status"] != "DELETE_COMPLETE"]
            out += [i for i, v in rg["instances"].items() if not v.get("terminated")]
            out += list(rg["volumes"])
            out += [i for i, v in rg.get("spot_requests", {}).items() if v["state"] in ("open", "active")]
            out += [p for p in rg["params"] if p.startswith(("/cce/inference/validation/", ci.OWNER_PREFIX))]
        return out

    def wait(self, what: Callable[[], Any], p: subprocess.Popen[str]) -> None:
        wait_until(lambda: what() or p.poll() is not None, timeout=120)
        assert p.poll() is None, p.communicate()[0]


@pytest.fixture
def ss(tmp_path: Path, fake_model: dict[str, str]) -> Iterator[SearchSim]:
    cs = CiSim(tmp_path, fake_model)
    s = SearchSim(cs)
    yield s
    for p in s.procs:
        if p.poll() is None:
            p.kill()
    subprocess.run(["pkill", "-9", "-f", str(tmp_path)], check=False)  # orphans of a killed search
    cs.sts.server.shutdown()
    subprocess.run([str(SIM_HOST), str(tmp_path), "stop"], check=False)


# --- configuration, check and plan ------------------------------------------------------------------------------------


def test_the_example_is_valid_and_fictitious_and_check_shows_order_and_limits_offline(ss: SearchSim):
    cfg = search.load_config(search.EXAMPLE_CONFIG)
    assert cfg["aws"]["account_id"] == "123456789012" and search.combos(cfg)[0].vpc_id == "vpc-0123456789abcdef0"
    code, out = ss.run(config(["spot", "on-demand"]), "check")
    assert code == 0, out
    order = [out.index(x) for x in ("1. spot g6e.xlarge in us-west-2a", f"2. on-demand g6e.xlarge in {AZ}", f"3. on-demand g6e.xlarge in {AZ_B}")]  # fmt: skip
    assert order == sorted(order) and "What is estimated" in out and "reserve" in out
    assert ss.cs.calls() == [] and not ss.dir.exists()


def test_each_purchase_option_can_be_searched_alone_or_in_either_order():
    def order(*modes: str) -> list[tuple[str, str]]:
        doc = config(list(modes), on_demand=[place("us-east-1", "g6e.2xlarge", "g6e.xlarge")])
        assert search.validate_config(doc) == []
        return [(c.purchase_option, c.instance_type) for c in search.combos(doc)]

    on_demand, spot = [("on-demand", "g6e.2xlarge"), ("on-demand", "g6e.xlarge")], [("spot", "g6e.xlarge")]
    assert order("on-demand") == on_demand and order("spot") == spot
    assert order("on-demand", "spot") == on_demand + spot and order("spot", "on-demand") == spot + on_demand
    only = config(["spot"])
    del only["on_demand"]
    assert search.validate_config(only) == []


@pytest.mark.parametrize(
    ("mutate", "error"),
    [
        (lambda d: d["search"].update(modes=[]), "search.modes"),
        (lambda d: d["search"].update(modes=["spot", "spot"]), "search.modes"),
        (lambda d: d["search"].update(interval_minutes=0), "search.interval_minutes"),
        (lambda d: d.update(on_demand=[]), "on_demand: non-empty"),
        (lambda d: d["on_demand"][0].update(instance_types=["p5.48xlarge"]), "on_demand[0].instance_types"),
        (lambda d: d["on_demand"][0].update(availability_zone="us-west-2a"), "network.availability_zone"),
        (lambda d: d["on_demand"].append(d["on_demand"][0]), "listed twice"),
        (lambda d: d["authorization"].update(base_stack_update_approved=False), "base_stack_update_approved"),
        (lambda d: d["aws"].update(base_stack={"eu-west-1": "base"}), "aws.base_stack"),
        (lambda d: d["aws"].update(base_stack={"us-east-1": 7}), "aws.base_stack"),
        (lambda d: d["authorization"].update(spend_approved=False), "spend_approved"),
        (lambda d: d["authorization"].update(max_spend_usd_per_run=1), "below the worst case"),
        (lambda d: d["authorization"].pop("max_spend_usd_session"), "missing ['max_spend_usd_session']"),
        (lambda d: d.update(session_id="x" * 21), "session_id"),
        (lambda d: d["run"].update(after_run="keep"), "stack.after_run"),
        (lambda d: d.update(extra=1), "unknown keys ['extra']"),
    ],
)
def test_invalid_configurations_are_refused_offline(mutate: Any, error: str):
    doc = config()
    mutate(doc)
    assert any(error in e for e in search.validate_config(doc)), search.validate_config(doc)


def test_a_configuration_inside_the_checkout_is_refused():
    with pytest.raises(search.ConfigError, match="OUTSIDE the checkout"):
        search.load_config(DEPLOY / "manifest.json")


def test_the_estimate_covers_the_instance_the_watchdog_margin_and_the_associated_resources():
    doc = config(["on-demand", "spot"], on_demand=[place("us-east-1", "g6e.2xlarge")])
    public = search.estimate(doc, search.combos(doc)[0])
    assert public["instance_usd"] >= 2.24208 * 85 / 60 and public["associated_usd"] > 0
    private = dict(place("us-east-1", "g6e.2xlarge"), assign_public_ip=False)
    nat = search.estimate(doc, search.combos(config(on_demand=[private]))[0])
    assert nat["associated_usd"] - public["associated_usd"] > 1.5  # 40 GB through the NAT gateway
    # the Spot price has four decimals and can equal the on-demand price rounded up
    assert ci.hourly_ceiling(2.24208, "spot") == 2.2421 and ci.hourly_ceiling(1.861, "spot") == 1.861


def test_plan_reads_only_and_explains_each_combination(ss: SearchSim):
    def no_spot(s: dict[str, Any]) -> None:
        s["regions"]["us-west-2"]["spot_quota"] = 0.0
        s["roles"].pop(SPOT_ROLE)

    ss.cs.patch_state(no_spot)
    code, out = ss.run(config(["spot", "on-demand"]), "plan")
    assert code == 0, out
    assert "1. spot g6e.xlarge in us-west-2a" in out and "NOT ELIGIBLE (quota)" in out
    assert "create-service-linked-role" in out  # every reason is told, not only the first
    assert f"3. on-demand g6e.xlarge in {AZ_B} ({SUBNET_B}): eligible; the base stack would be updated first" in out
    assert "2 eligible, 1 not; nothing was created" in out
    assert ss.cs.writes() == [] and not (ss.dir / "state.json").exists()


# --- the sequence ---------------------------------------------------------------------------------------------------


def test_the_search_changes_zone_region_and_option_wraps_around_and_ends_with_the_validation(ss: SearchSim):
    ss.script("capacity", "capacity", "spot-capacity", "ok")
    interval = 3.0
    code, out = ss.run(config(["on-demand", "spot"]), CCE_SEARCH_INTERVAL_S=str(interval), FAKE_AWS_DELETE_POLLS="3")
    assert code == 0, out
    launched = [(p["PurchaseOption"], p["AvailabilityZone"], p["SubnetId"]) for p in created_params(ss.cs)]
    west = ("spot", NET["us-west-2"][2], NET["us-west-2"][1])
    assert launched == [("on-demand", AZ, SUBNET), ("on-demand", AZ_B, SUBNET_B), west, ("on-demand", AZ, SUBNET)]
    spot = created_params(ss.cs)[2]
    assert spot["SpotMaxPrice"] == "1.8610" and created_params(ss.cs)[0]["SpotMaxPrice"] == ""
    st = ss.saved()
    assert ss.results() == ["rejected: capacity"] * 3 + ["validated"] and st["status"] == "validated"
    assert len({a["id"] for a in st["attempts"]}) == 4 and st["attempts"][3]["instance_id"] == "i-0sim"
    # one attempt at a time, and the interval counts from the end of the previous attempt's verified cleanup
    creates = [c["ts"] for c in ss.cs.calls() if c["argv"][:2] == ["cloudformation", "create-stack"]]
    for n in range(3):
        cleaned = Path(st["attempts"][n]["directory"]) / "run" / "cleanup-run.json"
        assert json.loads(cleaned.read_text())["outcome"] == "verified"
        assert creates[n + 1] - cleaned.stat().st_mtime >= interval
    assert ss.live() == []
    # the base stacks end as they were, and the audit record of every attempt stays
    assert ss.base_params()["SubnetId"] == SUBNET and st["base_initial"] == {}
    claims = [k for s in (ss.cs.state(), ss.cs.state()["regions"]["us-west-2"]) for k in s["params"] if k.startswith(ci.LEDGER_PREFIX)]  # fmt: skip
    assert len(claims) == 4
    # the console: what is launched, the result, the next attempt, the acceptance
    for text in (
        f"ATTEMPT 2 ({st['attempts'][1]['id']}): ON-DEMAND g6e.xlarge, {AZ_B}",
        "ATTEMPT 3",
        "SPOT g6e.xlarge, us-west-2a",
        "RESULT of attempt 1: rejected: capacity",
        "NEXT ATTEMPT at",
        "CAPACITY FOUND, search suspended: i-0sim, on-demand g6e.xlarge",
        "SEARCH ENDED: validated (exit 0)",
    ):
        assert text in out, text
    # the session has its result: the same id never searches again
    writes = len(ss.cs.writes())
    code, out = ss.run(config(["on-demand", "spot"]))
    assert code == 2 and "use a new session_id" in out and len(ss.cs.writes()) == writes


def test_each_region_can_have_its_own_base_stack_name(ss: SearchSim):
    other = "cce-a09-older-base"

    def rename(s: dict[str, Any]) -> None:
        stacks = s["regions"]["us-west-2"]["stacks"]
        stacks[other] = stacks.pop(BASE)
        stacks[other]["id"] = stacks[other]["id"].replace(BASE, other)
        stacks[other]["params"]["InstanceType"] = "g6e.2xlarge"  # so the search must update it, and restore it

    ss.cs.patch_state(rename)
    ss.script("capacity", "ok")
    names = {"us-east-1": BASE, "us-west-2": other}
    doc = config(on_demand=[place(), place("us-west-2")], aws={"account_id": ACCOUNT, "base_stack": names})
    code, out = ss.run(doc)
    assert code == 0, out
    assert ss.results() == ["rejected: capacity", "validated"]
    west = ss.cs.state()["regions"]["us-west-2"]["stacks"]
    assert BASE not in west and west[other]["params"]["InstanceType"] == "g6e.2xlarge"
    assert "base stack in us-west-2: back at its initial parameters (verified)" in out
    doc["aws"]["base_stack"] = BASE  # what the session used cannot change under it
    code, out = ss.run(doc)
    assert code == 2 and "another account or base stack" in out


def test_a_validation_that_fails_ends_the_search_with_its_result(ss: SearchSim):
    code, out = ss.run(config(), FAKE_MEASURE_FAIL="run:run-reference-8k-1slot-c1")
    st = ss.saved()
    assert code == 1 and st["status"] == "validation_failed" and ss.results() == ["validation failed"], out
    assert len(created_params(ss.cs)) == 1 and ss.live() == []


def test_without_quota_it_skips_the_option_and_with_nothing_eligible_it_waits_and_checks_again(ss: SearchSim):
    ss.cs.patch_state(lambda s: (s.update(quota=0.0), s["regions"]["us-west-2"].update(spot_quota=0.0)))
    ss.script("other")
    p = ss.start(config(["spot", "on-demand"]))
    ss.wait(lambda: ss.log().count("no combination is eligible now") >= 2, p)
    assert created_params(ss.cs) == [] and ss.log().count("NEXT ATTEMPT at") >= 1
    ss.cs.patch_state(lambda s: s.update(quota=4.0))
    out, _ = p.communicate(timeout=300)
    # Spot still has no quota: on-demand is tried, and its unexpected failure stops the search with the evidence
    assert "not eligible now (quota): spot g6e.xlarge in us-west-2a" in out
    assert [x["PurchaseOption"] for x in created_params(ss.cs)] == ["on-demand"]
    assert p.returncode == 1 and "unexpected failure" in out and "Internal Failure" in out
    assert ss.saved()["status"] == "error" and ss.live() == []


@pytest.mark.parametrize("kind", ["iam", "other-az"])
def test_an_unexpected_launch_failure_stops_the_search(ss: SearchSim, kind: str):
    ss.script(kind, "ok")
    code, out = ss.run(config())
    assert code == 1 and len(created_params(ss.cs)) == 1 and ss.saved()["status"] == "error", out
    assert ss.live() == [] and (Path(ss.saved()["attempts"][0]["directory"]) / "run" / "stack-events.json").exists()


def test_a_session_stopped_by_an_unexpected_failure_goes_on_with_its_balance(ss: SearchSim):
    """After the cause is fixed: the same session, its next combination and what it had already counted."""
    ss.script("other", "ok")
    code, out = ss.run(config())
    first = ss.saved()["attempts"][0]
    assert code == 1 and ss.saved()["status"] == "error" and first["charged_usd"] > 0, out
    code, out = ss.run(config())
    st = ss.saved()
    assert code == 0 and f"({first['charged_usd']:.2f} already counted)" in out, out
    assert st["attempts"][0] == first and [a["seq"] for a in st["attempts"]] == [1, 2]
    assert [p["AvailabilityZone"] for p in created_params(ss.cs)] == [AZ, AZ_B] and ss.live() == []


def test_quota_price_and_throttling_rejections_of_the_launch_continue(ss: SearchSim):
    ss.script("quota", "spot-price", "throttling", "other")
    code, out = ss.run(config(["spot"], spot=[place("us-west-2"), place("us-west-2", "g6e.2xlarge")]))
    assert code == 1, out
    # only g6e.xlarge fits in the Spot quota (4 vCPU): the larger one is skipped every round
    assert {p["InstanceType"] for p in created_params(ss.cs)} == {"g6e.xlarge"}
    assert ss.results()[:3] == ["rejected: quota", "rejected: spot_price", "rejected: throttling"]


def test_a_wrong_account_stops_before_any_write(ss: SearchSim):
    code, out = ss.run(config(aws={"account_id": "111111111111", "base_stack": BASE}))
    assert code == 2 and "nothing was written" in out and ss.cs.writes() == []


# --- budget -----------------------------------------------------------------------------------------------------------


def test_the_session_budget_accumulates_also_across_runs(ss: SearchSim):
    doc = config()
    ss.script(*["capacity"] * 9)
    doc["authorization"]["max_spend_usd_session"] = round(
        reserve(doc) + 0.015, 3
    )  # room for the cents of one rejection
    code, out = ss.run(doc)
    st = ss.saved()
    assert code == 4 and st["status"] == "budget" and "session budget" in out, out
    charged = [a["charged_usd"] for a in st["attempts"]]
    assert len(charged) == 2 and all(0.01 <= c < 0.1 for c in charged)  # no instance: only the associated cents
    code, out = ss.run(doc)  # the same session: what it spent still counts
    assert code == 4 and len(created_params(ss.cs)) == 2 and ss.live() == []


# --- one process, Ctrl-C, recovery ------------------------------------------------------------------------------------


def test_one_process_at_a_time_and_ctrl_c_while_waiting(ss: SearchSim):
    ss.script("capacity", "ok")
    p = ss.start(config(), CCE_SEARCH_INTERVAL_S="600")
    ss.wait(lambda: "NEXT ATTEMPT at" in ss.log(), p)
    writes = ss.cs.writes()
    code, out = ss.run(config())
    assert code == 3 and "held by another process" in out and "capacity search sim-search" in out
    code, out = ss.run(config(session_id="other-search"))  # another session, the same base stacks
    assert code == 3, out
    r = ss.cs.run_ci(ss.cs.write_request(request("a09-1-sim-lock")))  # the validator by hand
    assert r.returncode == 2 and "the base stack is in use" in r.stderr
    assert ss.cs.writes() == writes
    t0 = time.monotonic()
    p.send_signal(signal.SIGINT)
    out, _ = p.communicate(timeout=60)
    assert p.returncode == 130 and time.monotonic() - t0 < 30 and "no new launch" in out
    assert len(created_params(ss.cs)) == 1 and ss.live() == [] and ss.saved()["status"] == "interrupted"
    # the same session goes on with the next combination
    code, out = ss.run(config())
    assert code == 0 and [x["AvailabilityZone"] for x in created_params(ss.cs)] == [AZ, AZ_B], out


def test_ctrl_c_during_an_attempt_cancels_it_and_waits_for_its_cleanup(ss: SearchSim):
    p = ss.start(config(on_demand=[place(zone_b=True)]), FAKE_AWS_BOOTSTRAP="hang", FAKE_AWS_DELETE_POLLS="4")
    ss.wait(lambda: "CAPACITY FOUND" in ss.log(), p)
    assert ss.base_params()["SubnetId"] == SUBNET_B
    p.send_signal(signal.SIGINT)
    time.sleep(0.5)
    if p.poll() is None:
        p.send_signal(signal.SIGINT)  # an impatient second one changes nothing
    out, _ = p.communicate(timeout=300)
    assert p.returncode == 130 and "waiting for its bounded cleanup" in out, out
    att = ss.saved()["attempts"][0]
    assert att["status"] == "resolved" and att["cleanup"] == "verified" and att["charged_usd"] >= 0.01
    assert ss.live() == [] and ss.cs.host_state() == "stopped" and len(created_params(ss.cs)) == 1
    assert ss.base_params()["SubnetId"] == SUBNET and "back at its initial parameters" in out


def test_a_lost_search_and_child_are_resolved_before_any_new_launch(ss: SearchSim):
    doc = config()
    p = ss.start(doc, FAKE_AWS_BOOTSTRAP="hang")
    ss.wait(lambda: "CAPACITY FOUND" in ss.log(), p)
    p.kill()
    p.wait()
    subprocess.run(["pkill", "-9", "-f", "aws_validation.py run --request " + str(ss.dir)], check=True)
    first = ss.saved()["attempts"][0]
    assert first["status"] == "running" and ss.live() != []
    code, out = ss.run(doc)
    assert code == 0, out
    assert ss.results() == ["recovered: cleanup verified", "validated"] and ss.live() == []
    assert ss.saved()["attempts"][0]["charged_usd"] <= first["reserve_usd"]
    ops = [c["argv"][1] for c in ss.cs.calls() if c["argv"][0] == "cloudformation"]
    second = len(ops) - 1 - ops[::-1].index("create-stack")
    assert "delete-stack" in ops[:second]
    assert [x["AvailabilityZone"] for x in created_params(ss.cs)] == [AZ, AZ_B]


def test_a_child_that_outlives_the_search_keeps_the_lock_and_its_result_is_used(ss: SearchSim):
    doc = config()
    p = ss.start(doc)
    ss.wait(lambda: "CAPACITY FOUND" in ss.log(), p)
    p.kill()
    p.wait()
    code, out = ss.run(doc)
    assert code == 3, out  # the validation is still running: nobody else touches the base stack
    outcome = Path(ss.saved()["attempts"][0]["directory"]) / "run" / "outcome.json"
    wait_until(outcome.exists, timeout=300)
    wait_until(lambda: ss.run(doc, "run")[0] != 3, timeout=60)
    st = ss.saved()
    assert st["status"] == "validated" and st["exit"] == 0 and len(created_params(ss.cs)) == 1
    assert ss.live() == []


def test_an_unverified_cleanup_stops_the_search_and_the_next_run_resolves_it_first(ss: SearchSim):
    ss.script("capacity", "ok")
    doc = config(on_demand=[place(zone_b=True)])
    code, out = ss.run(doc, FAKE_AWS_FAILED_DELETE="1", FAKE_AWS_DELETE_FAIL="1")
    st = ss.saved()
    assert code == 5 and st["status"] == "cleanup_failed" and "NOT verified" in out, out
    assert "charged_usd" not in st["attempts"][0] and ss.live() != []  # its whole reserve stays
    assert ss.base_params()["SubnetId"] == SUBNET_B  # still needed to delete that stack
    code, out = ss.run(doc)
    assert code == 0 and ss.results() == ["recovered: cleanup verified", "validated"], out
    assert ss.live() == [] and ss.base_params()["SubnetId"] == SUBNET


# --- the end: the result and the base stacks ----------------------------------------------------------------------------


def test_a_validation_with_delete_leaves_nothing_restores_the_base_stack_and_exits_0(ss: SearchSim):
    code, out = ss.run(config(on_demand=[place(zone_b=True)]))
    st = ss.saved()
    assert code == 0 and st["status"] == "validated" and st["exit"] == 0, out
    assert st["validation_result"]["exit"] == 0 and "restore_pending" not in st
    assert st["attempts"][0]["cleanup"] == "verified" and not st["attempts"][0]["kept"] and ss.live() == []
    assert ss.base_params()["SubnetId"] == SUBNET and st["base_initial"] == {}
    assert "base stack in us-east-1: back at its initial parameters (verified)" in out


@pytest.mark.parametrize("passed", [True, False])
def test_a_failed_restoration_is_not_success_and_the_same_session_only_restores(ss: SearchSim, passed: bool):
    ss.cs.patch_state(lambda s: s.update(deploy_fail_subnet=SUBNET))  # pointing away works, coming back does not
    doc = config(on_demand=[place(zone_b=True)])
    status, original = ("validated", 0) if passed else ("validation_failed", 1)
    env = {} if passed else {"FAKE_MEASURE_FAIL": "run:run-reference-8k-1slot-c1"}
    code, out = ss.run(doc, **env)
    st = ss.saved()
    assert code == 6 and st["status"] == "restore_pending" and st["exit"] == 6, out
    assert st["validation_result"]["status"] == status and st["validation_result"]["exit"] == original
    pending = st["restore_pending"]["us-east-1"]
    assert pending["parameters"]["SubnetId"] == SUBNET and "simulated deploy failure" in pending["error"]
    assert "simulated deploy failure" in out and "no new attempt" in out
    assert ss.live() == [] and ss.base_params()["SubnetId"] == SUBNET_B

    runs = ss.cs.calls_of("cloudformation", "create-stack")
    code, out = ss.run(doc)  # still failing: nothing else is done
    assert code == 6 and ss.saved()["status"] == "restore_pending", out
    code, out = ss.run(doc, "plan")
    assert code == 2 and "only restores the base stack" in out

    ss.cs.patch_state(lambda s: s.pop("deploy_fail_subnet"))
    before = len(ss.cs.writes())
    code, out = ss.run(doc)
    st = ss.saved()
    assert code == original and st["status"] == status and st["exit"] == original, out
    assert "restore_pending" not in st and st["base_initial"] == {} and ss.base_params()["SubnetId"] == SUBNET
    assert [w[:2] for w in ss.cs.writes()[before:]] == [["cloudformation", "deploy"]]
    assert ss.cs.calls_of("cloudformation", "create-stack") == runs == 1 and len(st["attempts"]) == 1
    code, out = ss.run(doc)
    assert code == 2 and "use a new session_id" in out


def test_a_validator_lost_during_its_cleanup_keeps_its_result_and_nothing_is_launched_again(ss: SearchSim):
    doc = config(on_demand=[place(zone_b=True)])
    p = ss.start(doc, FAKE_AWS_DELETE_POLLS="40")
    ss.wait(lambda: ss.cs.calls_of("cloudformation", "delete-stack") > 0, p)
    p.kill()
    p.wait()
    subprocess.run(["pkill", "-9", "-f", "aws_validation.py run --request " + str(ss.dir)], check=True)
    run_dir = Path(ss.saved()["attempts"][0]["directory"]) / "run"
    assert (run_dir / "validation.json").exists() and not (run_dir / "outcome.json").exists()
    code, out = ss.run(doc)
    st = ss.saved()
    assert code == 0 and st["status"] == "validated" and ss.results() == ["validated"], out
    assert len(created_params(ss.cs)) == 1 and ss.live() == [] and ss.base_params()["SubnetId"] == SUBNET


def test_keep_stopped_is_still_a_choice_and_the_base_stack_follows_the_kept_instance(ss: SearchSim):
    doc = config(on_demand=[place(zone_b=True)])
    doc["run"]["after_run"] = "keep-stopped"
    code, out = ss.run(doc)
    st = ss.saved()
    assert code == 0 and st["status"] == "validated" and st["attempts"][0]["kept"], out
    assert ss.cs.host_state() == "stopped" and ss.base_params()["SubnetId"] == SUBNET_B
    assert "left at the kept instance's subnet and type" in out and "restore_pending" not in st

    request_file = Path(st["attempts"][0]["request"])
    req = json.loads(request_file.read_text())
    req["stack"]["after_run"] = "delete"
    request_file.write_text(json.dumps(req))
    r = ss.cs.cleanup(request_file, ss.cs.tmp / "manual-cleanup")
    assert r.returncode == 0, r.stdout + r.stderr
    code, out = ss.run(doc)
    assert code == 0 and ss.base_params()["SubnetId"] == SUBNET and ss.saved()["base_initial"] == {}, out
    assert len(created_params(ss.cs)) == 1 and ss.live() == []


# --- Spot -------------------------------------------------------------------------------------------------------------


def test_a_spot_interruption_leaves_it_incomplete_cleans_and_tries_again(ss: SearchSim):
    p = ss.start(config(["spot"]))

    def validating() -> bool:
        atts = ss.saved()["attempts"]
        return bool(atts) and (Path(atts[0]["directory"]) / "run" / "gpu-validation" / "job.json").exists()

    ss.wait(validating, p)
    env = {**ss.cs.env, "AWS_REGION": "us-west-2"}
    subprocess.run([sys.executable, str(HERE / "fake_aws.py"), "fake", "interrupt"], env=env, check=True)
    out, _ = p.communicate(timeout=400)
    assert p.returncode == 0, out
    assert ss.results() == ["incomplete: Spot interruption", "validated"] and ss.live() == []
    first, second = (Path(a["directory"]) / "run" for a in ss.saved()["attempts"])
    rec = json.loads((first / "outcome.json").read_text())
    assert rec["validation"] == "incomplete: Spot interruption (instance-terminated-no-capacity)"
    assert rec["interruption"]["verified"] and rec["cleanup_in_run"] == "verified" and rec["exit"] == 1
    done = json.loads((second / "outcome.json").read_text())
    assert done["purchase_option"] == "spot" and done["launch"]["lifecycle"] == "spot"
    assert len(done["gpu_validation"]["not_covered"]) == 3 and "NOT COVERED" in out
    assert ss.cs.calls_of("ec2", "stop-instances") == 0 and ss.cs.calls_of("ec2", "start-instances") == 0


def test_nothing_of_the_session_is_written_inside_the_checkout(ss: SearchSim):
    code, out = ss.run(config(), XDG_STATE_HOME=str(DEPLOY / "state-inside"))
    assert code == 2 and "outside the checkout" in out and not (DEPLOY / "state-inside").exists()
    assert os.access(DEPLOY / "bin" / "a09-capacity-search", os.X_OK) and VPC not in search.EXAMPLE_CONFIG.read_text()
