#!/usr/bin/env python3
"""A09-1 validation on the real AWS target (g6e.xlarge, NVIDIA L40S, Qwen3.6-27B Q8_0, all weights on the GPU), run
from the operator machine (standard library only). Reproducible sequence:

  0. preflight, with no side effects: the instance is `stopped`, the controller state is fresh (auto, no work), the
     evidence directory is outside the repository, every profile is defined in this checkout, the controller's
     `model_alias` is the alias of the manifest's AWS target model, and the interpreter is the controller
     environment's (it also runs every child: `cce-inference` through CCE_PYTHON and measure.py);
  1. job-driven cycle: tunnel keeper + controller `serve` + one worker in the background, then ONE durable job is
     submitted; the evidence must show the start requested by demand (no manual start), the EC2 start, the verified
     readiness and the job succeeded with a complete structured result (the server ended it, not a limit, and it has
     every field of the schema); job-cycle.json records why the generation ended, its limits and its token counts;
  2. host evidence through SSM (host facts, boot timeline of this cold start); the served artifact must be the
     manifest's AWS target (model id, file, alias, size and SHA-256 of its verification record), or the run fails;
     the server log of this boot is saved and every model load in it must prove that the weights are on the GPU
     (D-A09-08; gpu_offload: `offloaded N/N layers` and the CUDA buffers), or the run saves gpu-diagnostic.txt
     (nvidia-smi, server log, parser result) and fails;
  3. profile campaign while the instance is up (controller stopped so it cannot idle-stop under the measurements):
     per profile, `load` (switch + restart, memory sampled ON the host), `limits`, every expected run (`c1`; `cN`
     for N slots; `overload` for the first, reference profile; memory on the host) and the verdict over ALL of them:
     a measurement that ran and failed leaves a `status: failed` record, never a gap; the campaign stops at the first
     profile that does not pass (D-A09-05: escalate to the user);
     after the campaign the log is saved again and every load of the campaign must prove the same;
     with `--parity-pkg`, parity.sh runs on the reference profile; with `--eval-thresholds` too, once that profile has
     passed, the A09-2 evaluation runs on it (eval/evaluate.py): the calibration split first and, only if at least
     EVAL_GATE of its cases are valid, the reserved split. Both are quality results, recorded apart (`steps.parity`,
     `steps.evaluation`): they never change the verdict of this validation;
  4. while the instance is still `running`: restore the original profile in server.env through Run Command and
     verify it (`switch-profile.sh --current`); it takes effect at the next start;
  5. final stop through the controller (`stop --wait`: pause, drain, stop);
  always (finally, also on failure, Ctrl-C, SIGTERM or SIGHUP): stop the background processes; if the profile is
  not restored yet and the instance is `running`, restore and verify it (a failure is recorded, never blocks the
  stop); stop the instance if it is not stopped, verify `stopped` and write `final-state.json`, which records apart
  whether the profile was restored and whether EC2 is stopped.

With `--purchase-option spot` the instance is a one-time Spot Instance, which cannot be stopped: the preflight needs it
`running`, the controller adopts it instead of starting it by demand, there is no controller stop, and the cleanup
TERMINATES it and verifies `terminated` (where this text says stopped). What that leaves out is listed in `not_covered`
(summary.json): the demand start, the cold start from `stopped` and the controlled stop need an on-demand run.

Exit status: 0 validated (every profile passed, profile restored, instance verified stopped); 1 validation failed or
incomplete, or the profile was not restored (instance verified stopped); 2 refused by the preflight (nothing
touched); 130 interrupted (instance verified stopped); 4 CLEANUP FAILED: the instance is NOT verified stopped
(printed on stderr; stop it by hand).

    export AWS_PROFILE=... AWS_REGION=us-east-1
    "$CCE_PYTHON" deploy/inference/bench/gpu-validation.py --config "$EV/controller.toml" --instance-id "$IID" \\
        --key-file "$EV/api-key" --evidence "$EV/run-1"

Every measurement sends and requires the served alias (`--model`); parity.sh gets it and the artifact record.

Tool overrides (tests only): CCE_AWS_BIN, CCE_HOST_SRC, CCE_HOST_SUDO, CCE_POLL_S, CCE_MEASURE_SCRIPT, CCE_MANIFEST,
CCE_SERVER_LOG_CMD (read on the host by gpu-evidence.sh: prints the server log of this boot; default journalctl).
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import time
import tomllib
from collections.abc import Callable
from pathlib import Path
from typing import Any

BENCH = Path(__file__).resolve().parent
DEPLOY = BENCH.parent
CLI = DEPLOY / "bin" / "cce-inference"
MEASURE = BENCH / "measure.py"
SSM_RUN = BENCH / "ssm-run.sh"
EVALUATE = DEPLOY / "eval" / "evaluate.py"
PROFILES_DIR = DEPLOY / "server" / "profiles"
MANIFEST = DEPLOY / "manifest.json"
DEFAULT_PROFILES = "reference-8k-1slot candidate-16k-1slot candidate-16k-2slot"
SPOT_NOT_COVERED = [
    "EC2 start requested by demand (the Spot Instance was already running)",
    "cold start from a stopped instance (boot and model load from the persistent volume)",
    "controlled stop by the controller (a one-time Spot Instance can only be terminated)",
]
# The job of the cycle. Its schema is finite on purpose: llama-server turns it into a grammar, and a string or an array
# without a maximum lets a model that does not close its answer spend max_tokens (first On-Demand run: 3072 of 3072
# tokens, `output_truncated`). The longest answer it admits plus the reasoning budget fits in max_tokens.
JOB: dict[str, Any] = {
    "messages": [
        {"role": "system", "content": "Clasificá el texto y listá entidades sensibles. Respondé solo JSON."},
        {"role": "user", "content": "Texto sintético de validación: reunión de equipo sin datos reales."},
    ],
    "schema": {
        "type": "object",
        "properties": {
            "categoria": {"type": "string", "enum": ["COMERCIAL", "LEGAL", "FINANZAS", "GENERAL"]},
            "entidades": {"type": "array", "maxItems": 4, "items": {"type": "string", "maxLength": 40}},
        },
        "required": ["categoria", "entidades"],
        "additionalProperties": False,
    },
    "max_tokens": 3072,
}
# what llama-server logs per model load (b12329; the same patterns as bench/gpu-evidence.sh `loads`)
LOAD_START = re.compile(r"load_model: loading model ")
OFFLOAD = re.compile(r"load_tensors: offloaded (\d+)/(\d+) layers to GPU")
BUFFER = re.compile(r"load_tensors:\s+(\S+) model buffer size =\s*([\d.]+) MiB")
CUDA_BUFFER = re.compile(r"CUDA\d+")  # not CUDA_Host: pinned host memory
LOADED = re.compile(r": model loaded\s*$", re.M)
VERBOSITY = re.compile(r"verbosity = (\d+)")
LOAD_LOG_LEVEL = 4  # llama.cpp logs load_tensors at 4 (trace) and its default is 3 (run-server.sh: -lv 4)
OFFLOAD_STATUS = ("cpu_fallback", "partial", "no_evidence", "verified")  # worst first
# llama.cpp always keeps the input layer in host memory: token_embd, 1288 of 27261 MiB (4.7%) in the pinned Q8_0
HOST_WEIGHTS_MAX = 0.10
EVIDENCE_MAX = 20000  # gpu-evidence.sh cuts its output here
# A09-2: the reserved split is spent only if the calibration shows that the path works (valid answers, not quality)
EVAL_GATE = 0.8


class Interrupted(BaseException):
    pass


class Refused(Exception):
    pass


class ValidationFailed(Exception):
    pass


def repo_root() -> Path:
    """The Git work tree that contains this checkout (evidence must stay outside it); the deploy directory when the
    files are not in a Git work tree."""
    r = subprocess.run(
        ["git", "-C", str(DEPLOY), "rev-parse", "--show-toplevel"], capture_output=True, text=True, check=False
    )
    return Path(r.stdout.strip()).resolve() if r.returncode == 0 and r.stdout.strip() else DEPLOY


def _load_measure() -> Any:
    """measure.py as a module: one source of truth for the expected runs of each profile."""
    spec = importlib.util.spec_from_file_location("cce_measure", MEASURE)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def job_answer(output: Any) -> dict[str, bool]:
    """Whether the job's output is a whole answer of its schema, and whether a maximum of the schema may have cut it
    (recorded, not judged: the cycle proves the path of a job, and the quality of the answers is measured apart)."""
    props = JOB["schema"]["properties"]
    most, longest = props["entidades"]["maxItems"], props["entidades"]["items"]["maxLength"]
    if not isinstance(output, dict) or set(output) != set(props) or not isinstance(output["entidades"], list):
        return {"complete": False, "at_schema_limit": False}
    items = output["entidades"]
    fits = len(items) <= most and all(isinstance(x, str) and len(x) <= longest for x in items)
    return {
        "complete": fits and output["categoria"] in props["categoria"]["enum"],
        "at_schema_limit": fits and (len(items) == most or any(len(x) == longest for x in items)),
    }


def profile_slots(name: str) -> int:
    """Slots of a profile from its definition in this checkout (the same file the host runs)."""
    path = PROFILES_DIR / f"{name}.env"
    if not path.is_file():
        raise Refused(f"unknown profile {name!r}: no {path.name} in {PROFILES_DIR}")
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith("CCE_PARALLEL="):
            return int(line.split("=", 1)[1].strip().strip('"'))
    raise Refused(f"profile {name!r}: CCE_PARALLEL is not defined")


def aws_target_model() -> tuple[str, dict[str, Any]]:
    """The manifest's AWS target: (model id, model entry)."""
    m = json.loads(Path(os.environ.get("CCE_MANIFEST", str(MANIFEST))).read_text(encoding="utf-8"))
    model_id = m["targets"]["aws"]
    return model_id, m["models"][model_id]


def _load_verdict(lines: list[str]) -> tuple[str, str, dict[str, Any]]:
    """One model load of the server log: (status, reason, what its lines say)."""
    text = "\n".join(lines)
    layers = [(int(a), int(b)) for a, b in OFFLOAD.findall(text)]
    buffers = [(name, float(mib)) for name, mib in BUFFER.findall(text)]
    gpu = sum(mib for name, mib in buffers if CUDA_BUFFER.fullmatch(name))
    host = sum(mib for _, mib in buffers) - gpu
    seen = {
        "offloaded": [f"{a}/{b}" for a, b in layers],
        "gpu_mib": round(gpu, 2),
        "host_mib": round(host, 2),
        "loaded": bool(LOADED.search(text)),
    }
    if buffers and not gpu:
        return "cpu_fallback", "every weight is in host memory, none in a CUDA buffer", seen
    if any(a != b or not b for a, b in layers):
        return "partial", f"layers on the GPU: {', '.join(seen['offloaded'])}", seen
    if host > HOST_WEIGHTS_MAX * (gpu + host):
        return "partial", f"{host:.0f} MiB of weights in host memory, {gpu:.0f} MiB on the GPU", seen
    wanted = (("`offloaded N/N`", layers), ("`CUDA model buffer size`", buffers), ("`model loaded`", seen["loaded"]))
    missing = [name for name, found in wanted if not found]
    if missing:
        return "no_evidence", f"the load has no {' and no '.join(missing)} line", seen
    return "verified", "", seen


def gpu_offload(text: str) -> dict[str, Any]:
    """Where the weights of every model load of a server log are (the lines of `gpu-evidence.sh loads`). A load is
    `verified` only with both lines of llama.cpp's load_tensors: `offloaded N/N layers to GPU`, which repeats what was
    asked for (it says N/N also with every weight on the CPU), and the sizes of the buffers the weights are in: CUDA,
    and no more host memory than the input layer needs. The result is the worst of the loads: cpu_fallback, partial,
    no_evidence, verified. A load that was cut before `model loaded` counts only if it was not going to the GPU."""
    loads: list[list[str]] = [[]]
    for line in text.splitlines():
        if LOAD_START.search(line):
            loads.append([])
        loads[-1].append(line)
    if not any(OFFLOAD.search(x) or BUFFER.search(x) or LOADED.search(x) for x in loads[0]):
        loads.pop(0)  # what the server logs before its first load
    verdicts = [_load_verdict(x) for x in loads]
    judged = [
        v for n, v in enumerate(verdicts, 1) if v[2]["loaded"] or n == len(verdicts) or v[0] in OFFLOAD_STATUS[:2]
    ]
    status, reason, _ = min(judged, key=lambda v: OFFLOAD_STATUS.index(v[0]), default=("no_evidence", "", {}))
    levels = [int(x) for x in VERBOSITY.findall(text)]
    if not judged:
        reason = "the log has no model load"
    if status == "no_evidence" and levels and min(levels) < LOAD_LOG_LEVEL:
        reason += f"; the server ran with log level {min(levels)} and load_tensors is logged at {LOAD_LOG_LEVEL}"
    if len(text) >= EVIDENCE_MAX and status == "verified":
        status, reason = "no_evidence", "the load lines were cut: later loads are unknown"
    return {
        "loads": len(judged),
        "unfinished_loads": len(verdicts) - len(judged),
        "offloaded": [x for v in judged for x in v[2]["offloaded"]],
        "gpu_mib": [v[2]["gpu_mib"] for v in judged],
        "host_mib": [v[2]["host_mib"] for v in judged],
        "log_levels": sorted(set(levels)),
        "all_layers_on_gpu": status == "verified",
        "status": status,
        "reason": reason,
        "lines": [x.strip()[-200:] for x in text.splitlines() if OFFLOAD.search(x) or BUFFER.search(x)][:40],
    }


def gpu_diagnostic(why: str, offload: dict[str, Any] | None, read: Callable[[str], str]) -> str:
    """The bounded diagnostic of a host whose weights are not proven to be on the GPU: the parser's result, then
    nvidia-smi and the server log, both read with `read(mode)` (gpu-evidence.sh). A part that cannot be read says so:
    it never hides the failure that asked for it, nor delays the cleanup beyond the two reads."""
    parts = [f"=== failure\n{why}", "=== parser result\n" + json.dumps(offload, indent=2)]
    for mode, title in (("diagnostic", ""), ("log", "=== server log\n")):
        try:
            parts.append(title + read(mode))
        except Exception as exc:  # noqa: BLE001 - recorded in the diagnostic
            parts.append(f"=== {mode}: unavailable\n{exc}")
    return "\n\n".join(parts) + "\n"


def _raise_interrupted(signum: int, _frame: Any) -> None:
    raise Interrupted(signal.Signals(signum).name)


class Validation:
    def __init__(self, a: argparse.Namespace) -> None:
        self.a = a
        self.ev = Path(a.evidence).resolve()
        self.aws_bin = os.environ.get("CCE_AWS_BIN", "aws")
        self.host_src = os.environ.get("CCE_HOST_SRC", "/opt/cce-inference/src")
        self.sudo = os.environ.get("CCE_HOST_SUDO", "sudo")
        self.poll = float(os.environ.get("CCE_POLL_S", "5"))
        # every child runs on this interpreter (the controller environment's): cce-inference and measure.py
        self.env = {**os.environ, "CCE_INFERENCE_CONFIG": str(Path(a.config).resolve()), "CCE_PYTHON": sys.executable}
        self.measure_script = os.environ.get("CCE_MEASURE_SCRIPT", str(MEASURE))
        self.started = time.monotonic()
        self.bg: dict[str, subprocess.Popen[bytes]] = {}
        self.summary: dict[str, Any] = {"instance_id": a.instance_id, "steps": {}, "verdicts": {}}
        self.spot: bool = a.purchase_option == "spot"
        self.initial, self.final = ("running", "terminated") if self.spot else ("stopped", "stopped")
        self.summary |= {"purchase_option": a.purchase_option, "not_covered": SPOT_NOT_COVERED if self.spot else []}
        self.profiles = a.profiles.split()
        self.model_id, self.model = aws_target_model()
        self.alias: str = self.model["alias"]
        self.slots: dict[str, int] = {}
        self.original_profile: str | None = None
        self.profile_changed = False
        # recorded apart from the instance state: not_changed | restored | not_restored
        self.profile: dict[str, Any] = {"status": "not_changed", "original": None, "current": None, "attempts": []}

    # --- tools -----------------------------------------------------------------------------------------------

    def log(self, msg: str) -> None:
        print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)

    def run(self, argv: list[str], *, timeout: float = 900, check: bool = True) -> subprocess.CompletedProcess[str]:
        r = subprocess.run(argv, capture_output=True, text=True, env=self.env, timeout=timeout, check=False)
        if check and r.returncode != 0:
            raise ValidationFailed(
                f"{Path(argv[0]).name} {' '.join(argv[1:3])}: exit {r.returncode}: {r.stderr[-400:]}"
            )
        return r

    def aws(self, *args: str, check: bool = True) -> str:
        return self.run([self.aws_bin, *args], timeout=120, check=check).stdout.strip()

    def ec2_state(self) -> str:
        r = self.run(
            [
                self.aws_bin,
                "ec2",
                "describe-instances",
                "--instance-ids",
                self.a.instance_id,
                "--query",
                "Reservations[0].Instances[0].State.Name",
                "--output",
                "text",
            ],
            timeout=60,
            check=False,
        )
        return r.stdout.strip() if r.returncode == 0 and r.stdout.strip() else "unknown"

    def host_cmd(self, script: str, *args: str) -> str:
        parts = [self.sudo] if self.sudo else []
        return " ".join(shlex.quote(p) for p in [*parts, f"{self.host_src}/{script}", *args])

    def on_host(self, script: str, *args: str, timeout: float = 600) -> str:
        cmd = self.host_cmd(script, *args)
        return self.run([str(SSM_RUN), self.a.instance_id, cmd, str(int(timeout))], timeout=timeout + 120).stdout

    def ssm_cmd(self, script: str, *args: str) -> str:
        """The operator-side command line that runs `script` on the host (for measure.py hooks)."""
        return shlex.join([str(SSM_RUN), self.a.instance_id, self.host_cmd(script, *args)])

    def cli(self, *args: str, check: bool = True, timeout: float = 120) -> subprocess.CompletedProcess[str]:
        return self.run([str(CLI), *args], check=check, timeout=timeout)

    def start_bg(self, name: str, argv: list[str]) -> None:
        log = open(self.ev / f"{name}.log", "ab")  # noqa: SIM115 - closed with the process
        self.bg[name] = subprocess.Popen(
            argv, stdout=log, stderr=subprocess.STDOUT, env=self.env, start_new_session=True
        )

    def stop_bg(self, *names: str) -> None:
        for name in names or tuple(self.bg):
            p = self.bg.pop(name, None)
            if p is None:
                continue
            try:
                os.killpg(p.pid, signal.SIGTERM)
                p.wait(timeout=15)
            except (ProcessLookupError, PermissionError):
                pass
            except subprocess.TimeoutExpired:
                os.killpg(p.pid, signal.SIGKILL)

    def save(self, name: str, data: Any) -> None:
        (self.ev / name).write_text(json.dumps(data, indent=2, ensure_ascii=False, default=str), encoding="utf-8")

    def measure(self, *args: str, timeout: float = 3600) -> subprocess.CompletedProcess[str]:
        return self.run([sys.executable, self.measure_script, *args], timeout=timeout, check=False)

    def measured(self, kind: str, out: Path, args: list[str], *, label: str, tag: str | None = None) -> dict[str, Any]:
        """One measurement whose evidence file always exists afterwards: the measurement itself, or, when it ran and
        failed (non-zero exit, timeout, no readable output), a `status: failed` record. Never omitted."""
        out.unlink(missing_ok=True)  # a file from an earlier run is never taken for this one
        timeout = self.a.load_timeout + 600 if kind == "load" else 3600
        try:
            r = self.measure(kind, *args, "--label", label, "--out", str(out), timeout=timeout)
            code: int | str = r.returncode
            err = r.stderr.strip()[-400:]
        except subprocess.TimeoutExpired:
            code, err = "timeout", f"no result after {timeout:.0f}s"
        try:
            doc = json.loads(out.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            doc = None
        if code != 0 or not isinstance(doc, dict):
            doc = {"kind": kind, "tag": tag, "label": label, "status": "failed", "exit": code, "error": err}
            self.save(out.name, doc)
            self.log(f"{label}: measurement FAILED (exit {code}); recorded in {out.name}")
        return doc

    # --- 0. preflight (no side effects) --------------------------------------------------------------------------

    def preflight(self) -> None:
        repo = repo_root()
        if self.ev == repo or repo in self.ev.parents:
            raise Refused(f"the evidence directory must be outside the repository: {self.ev}")
        given = os.environ.get("CCE_PYTHON")
        if given and os.path.abspath(given) != os.path.abspath(sys.executable):
            raise Refused(f"run this script with the controller interpreter CCE_PYTHON={given} (not {sys.executable})")
        if sys.version_info < (3, 13):  # noqa: UP036 - the operator may launch it with an older python3
            raise Refused(f"the controller needs Python >= 3.13 (this is {sys.version.split()[0]})")
        if not self.profiles:
            raise Refused("no profile to validate")
        configured = tomllib.loads(Path(self.a.config).read_text(encoding="utf-8"))["endpoint"]["model_alias"]
        if configured != self.alias:
            raise Refused(
                f"artifact mismatch: the controller model_alias is {configured!r}, the AWS target "
                f"{self.model_id} serves {self.alias!r} (manifest.json)"
            )
        self.slots = {p: profile_slots(p) for p in self.profiles}
        if not Path(self.a.key_file).is_file():
            raise Refused("missing --key-file")
        state = self.ec2_state()
        if state != self.initial:
            raise Refused(
                f"the instance must be {self.initial} before the validation (found {state}); nothing was changed"
            )
        st = json.loads(self.cli("status", "--json").stdout)
        fresh = (
            st["phase"] == "stopped"
            and not st["autostart_paused"]
            and not st["blocked"]
            and st["pending"] == 0
            and st["active"] == 0
        )
        if not fresh:
            raise Refused("the controller state must be fresh (auto, stopped, no work): use a new db_path")
        self.ev.mkdir(parents=True, exist_ok=True)
        python = {"executable": sys.executable, "version": sys.version.split()[0]}
        target = {"model_id": self.model_id, **{k: self.model[k] for k in ("alias", "file", "bytes", "sha256")}}
        self.save(
            "preflight.json",
            {"instance_state": state, "controller": st, "python": python, "slots": self.slots, "target": target},
        )

    # --- 1. job-driven cycle ---------------------------------------------------------------------------------------

    def tunnel_keeper(self) -> list[str]:
        params = json.dumps({"portNumber": ["8080"], "localPortNumber": [str(self.a.tunnel_port)]})
        session = shlex.join(
            [
                self.aws_bin,
                "ssm",
                "start-session",
                "--target",
                self.a.instance_id,
                "--document-name",
                "AWS-StartPortForwardingSession",
                "--parameters",
                params,
            ]
        )
        state = shlex.join(
            [
                self.aws_bin,
                "ec2",
                "describe-instances",
                "--instance-ids",
                self.a.instance_id,
                "--query",
                "Reservations[0].Instances[0].State.Name",
                "--output",
                "text",
            ]
        )
        loop = f'while :; do if [ "$({state})" = running ]; then {session}; fi; sleep {self.poll}; done'
        return ["bash", "-c", loop]

    def job_cycle(self) -> None:
        if not self.a.no_tunnel:
            self.start_bg("tunnel", self.tunnel_keeper())
        self.start_bg("controller", [str(CLI), "serve"])
        self.start_bg("worker", [str(CLI), "work"])
        job = self.ev / "job.json"
        job.write_text(json.dumps(JOB, ensure_ascii=False), encoding="utf-8")
        t_submit = time.time()
        jid = self.cli("submit", str(job)).stdout.strip()
        self.log(f"job {jid} submitted; waiting for the job-driven start (no manual start)")
        marks: dict[str, float] = {"submitted": t_submit}
        deadline = time.monotonic() + self.a.job_timeout
        record: dict[str, Any] = {}
        while time.monotonic() < deadline:
            state = self.ec2_state()
            if state in ("pending", "running"):
                marks.setdefault(f"ec2_{state}_observed", time.time())
            record = json.loads(self.cli("job", jid).stdout)
            if record["status"] in ("succeeded", "failed", "cancelled"):
                break
            time.sleep(self.poll)
        events = [json.loads(line) for line in self.cli("events", "--limit", "1000").stdout.splitlines()][::-1]
        self.save("events.json", events)
        self.save("job-result.json", record)
        demand = [e for e in events if e["kind"] == "start_requested" and e["ts"] >= t_submit - 1]
        ready = [e for e in events if e["kind"] == "ready"]
        result = json.loads(record.get("result") or "{}")
        answer = job_answer(result.get("output"))
        # counts only (controller llama.py generation_stats): of the answer, or of the one that was rejected
        generation = result.get("generation") or json.loads(record.get("error_detail") or "{}")
        start = (
            {"running_instance_adopted": any(e["kind"] == "adopted_running_instance" for e in events)}
            if self.spot
            else {"start_requested_by_demand": bool(demand) and demand[0].get("reason") == "demand"}
        )
        checks = {
            **start,
            "no_manual_start": not any(e["kind"] == "manual_start" for e in events),
            "ec2_started": "ec2_running_observed" in marks,
            "verified_ready": bool(ready) and ready[0].get("code") in ("canary_ok", "models_ok"),
            "job_succeeded": record.get("status") == "succeeded",
            "structured_result": answer["complete"] and generation.get("finish_reason") == "stop",
        }
        timeline = {
            **marks,
            "start_requested": demand[0]["ts"] if demand else None,
            "ready": ready[0]["ts"] if ready else None,
            "ready_waited_s": ready[0].get("waited_s") if ready else None,
            "job_started": record.get("started_at"),
            "job_finished": record.get("finished_at"),
        }
        self.summary["steps"]["job_cycle"] = {
            "job_id": jid,
            "checks": checks,
            "timeline": timeline,
            "error_code": record.get("error_code"),
            "generation": generation,
            "at_schema_limit": answer["at_schema_limit"],
        }
        self.save("job-cycle.json", self.summary["steps"]["job_cycle"])
        if not all(checks.values()):
            raise ValidationFailed(f"job-driven cycle: {checks}; job: {record.get('error_code')} {generation}")
        self.log(f"job-driven cycle verified: {checks}; generation: {generation}")
        if answer["at_schema_limit"]:
            self.log(
                "WARNING: the job's answer reached a maximum of its schema: the model may not have ended it itself"
            )

    # --- 2. host evidence -------------------------------------------------------------------------------------------

    def host_evidence(self) -> None:
        facts_raw = self.on_host("bench/host-facts.sh", timeout=120)
        (self.ev / "host-facts.json").write_text(facts_raw, encoding="utf-8")
        (self.ev / "boot-timings.json").write_text(self.on_host("bench/boot-timings.sh", timeout=120), encoding="utf-8")
        try:
            facts = json.loads(facts_raw)
        except ValueError as exc:
            raise ValidationFailed(f"host facts are not JSON: {exc}") from exc
        record = facts.get("model") if isinstance(facts.get("model"), dict) else {}
        served = {
            "model_id": facts.get("model_id"),
            "file": Path(str(facts.get("model_path") or "")).name,
            "alias": facts.get("model_alias"),
            "record_file": record.get("file"),
            "record_bytes": record.get("bytes"),
            "record_sha256": record.get("sha256"),
        }
        expected = {
            "model_id": self.model_id,
            "file": self.model["file"],
            "alias": self.alias,
            "record_file": self.model["file"],
            "record_bytes": self.model["bytes"],
            "record_sha256": self.model["sha256"],
        }
        self.save("model-record.json", record or None)
        artifact = {"expected": expected, "served": served, "match": served == expected}
        self.summary["steps"]["host_evidence"] = {"artifact": artifact}
        if served != expected:
            raise ValidationFailed(f"artifact mismatch on the host: served {served}, expected {expected}")
        self.log(f"served artifact verified: {self.model_id} ({self.model['file']}, sha256 {self.model['sha256']})")
        self.server_log("job-cycle", strict=True)

    def server_log(self, name: str, *, strict: bool) -> dict[str, Any]:
        """Save the server log of this boot (server-journal-NAME.log) and where the weights of its loads are
        (gpu-offload-NAME.json); strict: anything but `verified` saves gpu-diagnostic.txt, while the instance is still
        there, and fails the validation."""
        offload: dict[str, Any]
        try:
            offload = gpu_offload(self.on_host("bench/gpu-evidence.sh", "loads", timeout=60))
            log = self.on_host("bench/gpu-evidence.sh", "log", timeout=60)
            (self.ev / f"server-journal-{name}.log").write_text(log, encoding="utf-8")
        except (ValidationFailed, subprocess.TimeoutExpired) as exc:
            offload = {"status": "unavailable", "all_layers_on_gpu": False, "reason": str(exc)[-300:]}
        self.save(f"gpu-offload-{name}.json", offload)
        self.summary["steps"].setdefault("gpu_offload", {})[name] = offload
        if strict and not offload["all_layers_on_gpu"]:
            why = f"GPU offload ({name}): {offload['status']}: {offload['reason']}"
            text = gpu_diagnostic(why, offload, lambda m: self.on_host("bench/gpu-evidence.sh", m, timeout=120))
            (self.ev / "gpu-diagnostic.txt").write_text(text, encoding="utf-8")
            raise ValidationFailed(f"{why} (gpu-diagnostic.txt)")
        self.log(f"GPU offload ({name}): {offload['status']} {offload.get('offloaded')}")
        return offload

    # --- 3. profile campaign ----------------------------------------------------------------------------------------

    def memory_hooks(self, label: str) -> list[str]:
        return [
            "--memory-start-cmd",
            self.ssm_cmd("bench/mem-sample.sh", "start", label),
            "--memory-stop-cmd",
            self.ssm_cmd("bench/mem-sample.sh", "stop", label),
            "--expect-instance-id",
            self.a.instance_id,
        ]

    def campaign(self) -> None:
        self.stop_bg("controller", "worker")  # the controller must not idle-stop under the measurements
        self.original_profile = self.on_host("server/switch-profile.sh", "--current", timeout=60).strip()
        self.profile["original"] = self.summary["original_profile"] = self.original_profile
        expected_runs = _load_measure().expected_runs
        common = ["--base-url", self.a.base_url, "--key-file", self.a.key_file, "--model", self.alias]
        for i, prof in enumerate(self.profiles):
            reference, slots = i == 0, self.slots[prof]
            self.log(f"profile {prof} ({slots} slot(s)): load, limits, runs")
            self.profile_changed = True
            files = [self.ev / f"load-{prof}.json"]
            load = self.measured(
                "load",
                files[0],
                [
                    *common,
                    "--timeout",
                    str(self.a.load_timeout),
                    "--restart-cmd",
                    self.ssm_cmd("server/switch-profile.sh", prof),
                    *self.memory_hooks(f"load-{prof}"),
                ],
                label=prof,
            )
            if load.get("status") != "failed":  # without the profile loaded, any further number would be another's
                files.append(self.ev / f"limits-{prof}.json")
                self.measured("limits", files[-1], common, label=prof)
                for tag, conc in expected_runs(slots, reference).items():
                    n = max(3, self.a.requests // 3) if tag == "overload" else self.a.requests
                    args = [
                        "--tag",
                        tag,
                        "--requests",
                        str(n),
                        "--concurrency",
                        str(conc),
                        "--prompt-tokens",
                        str(self.a.prompt_tokens),
                    ]
                    label = f"run-{prof}-{tag}"
                    files.append(self.ev / f"{label}.json")
                    self.measured("run", files[-1], [*common, *args, *self.memory_hooks(label)], label=label, tag=tag)
                if reference and self.a.parity_pkg:
                    r = self.run(
                        [
                            str(BENCH / "parity.sh"),
                            "--pkg",
                            self.a.parity_pkg,
                            "--base-url",
                            self.a.base_url,
                            "--key-file",
                            self.a.key_file,
                            "--model",
                            self.alias,
                            "--artifact",
                            str(self.ev / "model-record.json"),
                            "--out",
                            str(self.ev / f"parity-{prof}"),
                        ],
                        timeout=4 * 3600,
                        check=False,
                    )
                    self.summary["steps"]["parity"] = {"exit": r.returncode, "error": r.stderr.strip()[-400:]}
                    self.log(f"parity on {prof}: exit {r.returncode}")
            vout = self.ev / f"verdict-{prof}.json"
            vout.unlink(missing_ok=True)
            flags = ["--reference"] if reference else []
            vargs = ["--profile", prof, "--slots", str(slots), "--model", self.alias, *flags, "--out", str(vout)]
            self.measure("verdict", *vargs, *map(str, files))
            try:
                verdict = json.loads(vout.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise ValidationFailed(f"verdict {prof}: no verdict written ({exc})") from exc
            self.summary["verdicts"][prof] = verdict
            self.log(f"profile {prof}: {verdict['verdict']} {verdict['criteria']} runs={verdict['runs']}")
            if verdict["verdict"] != "pass":
                self.summary["escalation"] = (
                    f"{prof} did not pass ({verdict['criteria']}, runs {verdict['runs']}, failures "
                    f"{verdict['failures']}): D-A09-05, ask the user"
                )
                break
            if reference and self.a.eval_thresholds:
                self.evaluation()
        if not self.summary["verdicts"] or any(v["verdict"] != "pass" for v in self.summary["verdicts"].values()):
            raise ValidationFailed(self.summary.get("escalation", "no profile verdict"))

    def evaluate(self, split: str, *args: str) -> dict[str, Any]:
        """One evaluate.py run, bounded by --eval-deadline. What it wrote before being cut stays in its directory."""
        out = self.ev / f"evaluation-{split}"
        left = self.a.eval_deadline - (time.monotonic() - self.started)
        if left <= 0:
            return {"status": "not_run", "reason": "no time left before --eval-deadline"}
        argv = [self.a.eval_python, str(EVALUATE), "run", "--bench", self.a.parity_pkg, "--split", split]
        argv += ["--base-url", self.a.base_url, "--key-file", self.a.key_file, "--model", self.alias]
        argv += ["--model-version", f"sha256-{self.model['sha256'][:16]}"]
        argv += ["--artifact", str(self.ev / "model-record.json"), "--thresholds", self.a.eval_thresholds]
        label = f"evaluation-{split}"
        argv += ["--memory-start-cmd", self.ssm_cmd("bench/mem-sample.sh", "start", label)]
        argv += ["--memory-stop-cmd", self.ssm_cmd("bench/mem-sample.sh", "stop", label)]
        self.log(f"A09-2 evaluation, {split}: at most {left / 60:.0f} min")
        try:
            r = self.run([*argv, "--out", str(out), *args], timeout=left, check=False)
        except subprocess.TimeoutExpired:
            return {"status": "cut", "reason": f"--eval-deadline reached after {left / 60:.0f} min"}
        except OSError as exc:
            return {"status": "failed", "reason": str(exc)[-400:]}
        try:
            s = json.loads((out / "summary.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {"status": "failed", "exit": r.returncode, "reason": r.stderr.strip()[-400:]}
        validity = [m["validez"] for rep in s["metrics"].values() for m in rep.values()]
        done = {"status": "finished", "exit": r.returncode, "verdict": s["verdict"], "repetitions": s["repetitions"]}
        return done | {"min_validity": min(validity, default=0.0), "formal": s["scoring"]["formal"]}

    def evaluation(self) -> None:
        """A09-2 on the reference profile: its result is the model's quality, not this validation's verdict."""
        steps = self.summary["steps"]["evaluation"] = {"gate_min_validity": EVAL_GATE}
        cal = steps["calibracion"] = self.evaluate("calibracion", "--reps", "1", "--long", "1")
        self.log(f"A09-2 calibration: {cal}")
        if cal["status"] != "finished" or cal["min_validity"] < EVAL_GATE:
            why = "the calibration did not finish or is below the validity gate: the reserved split was not used"
            steps["evaluacion"] = {"status": "not_run", "reason": why}
        else:
            sizes = ["--reps", str(self.a.eval_reps), "--long", str(self.a.eval_long), "--protect"]
            steps["evaluacion"] = self.evaluate("evaluacion", *sizes)
        self.log(f"A09-2 evaluation: {steps['evaluacion']}")

    # --- 4. restore the original profile while the instance is running ---------------------------------------------

    def restore_profile(self) -> None:
        """Persist the original profile in server.env through Run Command and verify it, while the instance is still
        running (Run Command needs the SSM agent online). No restart: it takes effect at the next start."""
        if not (self.profile_changed and self.original_profile) or self.profile["status"] == "restored":
            return
        attempt: dict[str, Any] = {"ts": time.time()}
        self.profile["attempts"].append(attempt)
        self.profile["status"] = "not_restored"
        try:
            self.on_host("server/switch-profile.sh", self.original_profile, "--no-restart", timeout=60)
            current = self.on_host("server/switch-profile.sh", "--current", timeout=60).strip()
        except Exception as exc:
            attempt["error"] = str(exc)[-400:]
            raise ValidationFailed(f"profile restore: {exc}") from exc
        self.profile["current"] = attempt["current"] = current
        if current != self.original_profile:
            attempt["error"] = f"server.env has {current!r}, expected {self.original_profile!r}"
            raise ValidationFailed(f"profile restore: {attempt['error']}")
        self.profile["status"] = "restored"
        self.summary["steps"]["profile_restore"] = "restored"
        self.log(f"profile {self.original_profile} restored and verified in server.env")

    # --- 5. final stop and cleanup ----------------------------------------------------------------------------------

    def final_stop(self) -> None:
        r = self.cli("stop", "--wait", str(self.a.stop_timeout), check=False, timeout=self.a.stop_timeout + 60)
        self.summary["steps"]["controller_stop"] = {"exit": r.returncode, "stdout": r.stdout.strip()}
        if r.returncode != 0 or "phase=stopped" not in r.stdout:
            raise ValidationFailed(f"controller stop --wait: {r.stdout.strip()} {r.stderr.strip()}")

    def cleanup(self) -> bool:
        """Always runs. Returns True only when the instance is verified `stopped` (Spot: `terminated`)."""
        errors: list[str] = []
        self.stop_bg()
        if "campaign" not in self.summary["steps"].get("gpu_offload", {}) and self.ec2_state() == "running":
            try:  # best effort: the journal of a failed or interrupted run is evidence too
                self.server_log("final", strict=False)
            except Exception as exc:  # noqa: BLE001 - recorded, never hides the stop below
                errors.append(f"server_log_failed: {exc}")
        if self.profile_changed and self.original_profile and self.profile["status"] != "restored":
            # before the stop: Run Command only reaches a running instance; a failure never skips the stop below
            state = self.ec2_state()
            if state == "running":
                try:
                    self.restore_profile()
                except Exception as exc:  # noqa: BLE001 - recorded, never hides the stop below
                    errors.append(f"profile_restore_failed: {exc}")
            else:
                self.profile["status"] = "not_restored"
                errors.append(f"profile_restore_skipped: instance {state}, Run Command needs it running")
        state = self.ec2_state()
        fallback = False
        verb = "terminate" if self.spot else "stop"
        if state in ("pending", "running", "stopping", "shutting-down"):
            if state in ("pending", "running"):
                fallback = True
                r = self.run(
                    [self.aws_bin, "ec2", f"{verb}-instances", "--instance-ids", self.a.instance_id],
                    timeout=120,
                    check=False,
                )
                if r.returncode != 0:
                    errors.append(f"{verb}_instances_failed: {r.stderr.strip()[-300:]}")
            deadline = time.monotonic() + self.a.stop_timeout
            while time.monotonic() < deadline and (state := self.ec2_state()) != self.final:
                time.sleep(self.poll)
        final = self.ec2_state()
        record = {
            "instance_id": self.a.instance_id,
            "state": final,
            "expected_state": self.final,
            "instance_stopped": final == self.final,
            "fallback_stop": fallback,
            "profile": self.profile,
            "errors": errors,
        }
        self.summary["final"] = record
        try:
            self.save("final-state.json", record)
        except OSError as exc:
            errors.append(f"evidence_write_failed: {exc}")
        for e in errors:
            print(f"WARNING cleanup: {e}", file=sys.stderr)
        return final == self.final

    def main(self) -> int:
        try:
            self.preflight()
        except (Refused, ValidationFailed) as exc:
            print(f"REFUSED: {exc}", file=sys.stderr)
            return 2
        for sig in (signal.SIGTERM, signal.SIGHUP):
            signal.signal(sig, _raise_interrupted)
        code = 0
        try:
            self.job_cycle()
            self.host_evidence()
            self.campaign()
            self.server_log("campaign", strict=True)
            self.restore_profile()
            if not self.spot:  # the cleanup terminates a Spot Instance
                self.final_stop()
        except (KeyboardInterrupt, Interrupted) as exc:
            self.summary["outcome"] = f"interrupted: {exc or 'SIGINT'}"
            code = 130
        except Exception as exc:  # noqa: BLE001 - recorded; the stop below still runs
            self.summary["outcome"] = f"failed: {exc}"
            print(f"FAILED: {exc}", file=sys.stderr)
            code = 1
        else:
            self.summary["outcome"] = "validated"
        finally:
            for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
                signal.signal(sig, signal.SIG_IGN)  # never abort the cleanup half-way
            self.log("cleanup: stopping background processes and verifying the instance is " + self.final)
            stopped = self.cleanup()
            if code == 0 and self.profile["status"] not in ("restored", "not_changed"):
                self.summary["outcome"] = "failed: original profile not restored"  # never declared validated
                code = 1
            self.summary["profile"] = self.profile
            self.summary["exit"] = code if stopped else 4
            try:
                self.save("summary.json", self.summary)
            except OSError:
                pass
            if not stopped:
                verb = "terminate" if self.spot else "stop"
                print(
                    f"CLEANUP FAILED: instance {self.a.instance_id} is {self.summary['final']['state']}, "
                    f"NOT {self.final}. By hand: aws ec2 {verb}-instances --instance-ids {self.a.instance_id}",
                    file=sys.stderr,
                )
        self.log(
            f"outcome: {self.summary['outcome']}; profile: {self.profile['status']}; "
            f"final state: {self.summary['final']['state']}"
        )
        return int(self.summary["exit"])


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", required=True, help="controller TOML (fresh db_path, base_url through the tunnel)")
    ap.add_argument("--instance-id", required=True)
    ap.add_argument("--key-file", required=True)
    ap.add_argument("--evidence", required=True, help="output directory, outside the repository")
    ap.add_argument("--purchase-option", choices=("on-demand", "spot"), default="on-demand")
    ap.add_argument("--base-url", default="http://127.0.0.1:18080")
    ap.add_argument("--tunnel-port", type=int, default=18080)
    ap.add_argument("--no-tunnel", action="store_true", help="the operator reaches the endpoint directly (VPC)")
    ap.add_argument("--profiles", default=DEFAULT_PROFILES, help="in order; the first is the reference")
    ap.add_argument("--requests", type=int, default=20)
    ap.add_argument("--prompt-tokens", type=int, default=1800)
    ap.add_argument("--parity-pkg", help="unpacked external results package (outside Git) for parity.sh")
    ap.add_argument("--eval-thresholds", help="A09-2 thresholds (outside Git): also run eval/evaluate.py")
    ap.add_argument("--eval-python", default=sys.executable, help="interpreter with the engine installed")
    ap.add_argument("--eval-reps", type=int, default=3)
    ap.add_argument("--eval-long", type=int, default=3)
    ap.add_argument("--eval-deadline", type=float, default=6 * 3600, help="seconds from the start of this script")
    ap.add_argument("--job-timeout", type=float, default=2400)
    ap.add_argument("--load-timeout", type=float, default=1800)
    ap.add_argument("--stop-timeout", type=float, default=900)
    a = ap.parse_args()
    if a.eval_thresholds and not a.parity_pkg:
        ap.error("--eval-thresholds needs --parity-pkg (the benchmark is in the same package)")
    return Validation(a).main()


if __name__ == "__main__":
    sys.exit(main())
