"""A10 example: a generic worker host that runs the engine's durable jobs (A05–A08). Python only, no HTTP.

    export CAWBASE_CONTENT_ENGINE_DATABASE_URL='postgresql+asyncpg://…'      # or sqlite+aiosqlite:////abs/path.db
    python examples/worker_host.py --storage-dir /var/lib/cce/objects --keys-file /run/secrets/cce-keys.json \
        --isolation linux_container --documents-image cce-documents:0.8.0rc1 --inference llama-server
    python examples/worker_host.py … --job-id job_…      # run ONE job your own queue notified (B01 pattern)
    python examples/worker_host.py … --once              # run what is claimable now, then exit

Install: ``cawbase-content-engine[postgres,documents,protection]`` (worker profile; ``sqlite`` instead of
``postgres`` for a single-node install). The worker never migrates: the schema must already be at the level of this
package (``cawbase-content-engine migrate`` from the deployment task).

Composition (all explicit, all from the host):
- storage: ``FilesystemStorage`` on a private directory (A05 §3);
- documents: ``LinuxContainerRunner`` (production on Linux) or ``UnconfinedDevelopmentRunner`` (development with
  trusted input only);
- protection: a ``KeyRing`` read from a JSON file ``{"active": "v1", "keys": {"v1": "<64 hex chars>"}}`` that the
  host keeps in its secret store (never in the repository);
- inference: ``llama-server`` (A09-2; URL, alias and key from the environment variables the standalone service also
  uses), the A03 mock over a fixtures file (``--inference mock``; development and tests only) or none.

Stops on SIGINT/SIGTERM after the jobs in flight finish (drain); a job interrupted harder is recovered later by its
lease. Note: DOCX/PDF protection jobs (A07/A08) accept only analyses made with the A03 mock in this release
(rule S10b); with ``llama-server`` they fail with ``analysis_provenance_unsupported``.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import signal
import sys
from pathlib import Path
from typing import Any

from cawbase_content_engine import ContentEngine, EngineConfig, InferenceSetup, KeyRing, ProtectionSetup
from cawbase_content_engine.jobs.setup import DocumentSetup, JobsSetup, StorageSetup
from cawbase_content_engine.jobs.storage import FilesystemStorage

P = "CAWBASE_CONTENT_ENGINE_"


def inference_from(args: argparse.Namespace) -> InferenceSetup | None:
    if args.inference == "none":
        return None
    if args.inference == "mock":
        from cawbase_content_engine.inference import MockInferenceAdapter

        mock = MockInferenceAdapter.from_file(args.mock_fixtures, acknowledge_simulated=True)
        return InferenceSetup(mock, timeout_s=args.timeout)
    from cawbase_content_engine.inference import LlamaServerAdapter, LlamaServerConfig

    key_file = os.environ.get(P + "INFERENCE_LLAMA_API_KEY_FILE")
    key = Path(key_file).read_text(encoding="utf-8").strip() if key_file else os.environ[P + "INFERENCE_LLAMA_API_KEY"]
    config = LlamaServerConfig(
        base_url=os.environ[P + "INFERENCE_LLAMA_URL"],  # private endpoint (A09-1)
        model_alias=os.environ[P + "INFERENCE_LLAMA_MODEL_ALIAS"],  # qwen3.6-27b-q8_0 (AWS) / qwen3.6-27b-q4km
        api_key=key,
        model_version=os.environ.get(P + "INFERENCE_LLAMA_MODEL_VERSION"),
        max_concurrency=args.concurrency,
    )
    return InferenceSetup(LlamaServerAdapter(config), timeout_s=args.timeout)


def documents_from(args: argparse.Namespace) -> DocumentSetup:
    if args.isolation == "linux_container":
        from cawbase_content_engine.documents.runner import LinuxContainerRunner

        return DocumentSetup(runner=LinuxContainerRunner(args.documents_image), untrusted_input=True)
    from cawbase_content_engine.documents.runner import UnconfinedDevelopmentRunner

    return DocumentSetup(runner=UnconfinedDevelopmentRunner(), untrusted_input=False)


def keys_from(path: str) -> KeyRing:
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    return KeyRing(active=raw["active"], keys={v: bytes.fromhex(k) for v, k in raw["keys"].items()})


async def run(args: argparse.Namespace) -> int:
    engine = ContentEngine(
        EngineConfig.from_env(),  # CAWBASE_CONTENT_ENGINE_DATABASE_URL or …_FILE; runtime credentials, no DDL
        inference=inference_from(args),
        storage=StorageSetup(managed=FilesystemStorage(args.storage_dir)),
        documents=documents_from(args),
        jobs=JobsSetup(),
        protection=ProtectionSetup(keys=keys_from(args.keys_file)),
    )
    done = 0
    async with engine:
        worker = engine.job_worker(args.worker_id)
        if args.job_id:  # your queue delivered a notice for this job: run it to its outcome
            out = await worker.run_job(args.job_id)
            print(json.dumps({"job_id": args.job_id, "state": out.state}))
            return 0 if out.state == "succeeded" else 1
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            with contextlib.suppress(NotImplementedError):
                loop.add_signal_handler(sig, stop.set)
        while not stop.is_set():
            claimed = await worker.claim(limit=args.concurrency)
            if not claimed:
                if args.once:
                    break
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(stop.wait(), timeout=args.poll_interval)
                continue
            outcomes: list[Any] = await asyncio.gather(*(worker.run_claimed(c) for c in claimed))  # drain: finish
            for c, out in zip(claimed, outcomes, strict=True):
                print(json.dumps({"job_id": c.job_id, "state": out.state}), flush=True)
            done += len(outcomes)
    print(json.dumps({"processed": done}), file=sys.stderr)
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--storage-dir", required=True, help="private directory (0700) of the managed storage")
    ap.add_argument("--keys-file", required=True, help="JSON with the protection key ring (from your vault)")
    ap.add_argument("--isolation", choices=["linux_container", "unconfined_development"], default="linux_container")
    ap.add_argument("--documents-image", help="image of the document child (linux_container)")
    ap.add_argument("--inference", choices=["llama-server", "mock", "none"], default="llama-server")
    ap.add_argument("--mock-fixtures", help="fixtures file of the A03 mock (--inference mock)")
    ap.add_argument("--timeout", type=float, default=180.0, help="inference timeout in seconds (P-A09-13)")
    ap.add_argument("--concurrency", type=int, default=1, help="jobs at a time (= slots of the inference server)")
    ap.add_argument("--poll-interval", type=float, default=5.0)
    ap.add_argument("--worker-id", default=f"worker-{os.getpid()}")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--once", action="store_true", help="run the claimable jobs, then exit")
    mode.add_argument("--job-id", help="run one notified job and exit")
    args = ap.parse_args()
    if args.isolation == "linux_container" and not args.documents_image:
        ap.error("--documents-image is required with --isolation linux_container")
    if args.inference == "mock" and not args.mock_fixtures:
        ap.error("--mock-fixtures is required with --inference mock")
    return asyncio.run(run(args))


if __name__ == "__main__":
    raise SystemExit(main())
