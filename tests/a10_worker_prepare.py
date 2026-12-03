"""Prepare a database for ``examples/worker_host.py`` (A10, AC-A10-12). Runnable as a script with only the INSTALLED
package (the dist test copies it out of the tree):

    python a10_worker_prepare.py DATABASE_URL STORAGE_DIR OUT_DIR

Migrates, creates a scope and a published profile, writes the mock fixtures file and the key ring the worker needs,
and submits two ``text_analysis`` jobs; prints their ids as JSON. Synthetic data only (the inference is the A03 mock).
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path

from cawbase_content_engine import (
    AdminPermission,
    ContentEngine,
    EngineConfig,
    InferenceSetup,
    MockFixture,
    MockInferenceAdapter,
    ScopePermission,
)
from cawbase_content_engine.inference import full_coverage, request_for
from cawbase_content_engine.jobs.setup import JobsSetup, StorageSetup
from cawbase_content_engine.jobs.storage import FilesystemStorage
from cawbase_content_engine.migrations import upgrade

SP = ScopePermission
TEXTS = ("Llamar a Ana Ejemplo mañana.", "Escribir a ana.ejemplo@example.test hoy.")
VALUES = ("Ana Ejemplo", "ana.ejemplo@example.test")


async def main(url: str, storage: Path, out: Path) -> list[str]:
    config = EngineConfig(database_url=url)
    await upgrade(config)
    perms = [SP.PROFILES_READ, SP.PROFILES_WRITE, SP.ANALYSIS_EXECUTE, SP.JOBS_READ]
    async with ContentEngine(
        config, storage=StorageSetup(managed=FilesystemStorage(storage)), jobs=JobsSetup()
    ) as engine:
        await engine.admin(engine.trusted_admin_context(list(AdminPermission))).create_scope("w", "Worker demo")
        o = engine.scoped(engine.trusted_scope_context("w", perms, actor="prepare"))
        await o.create_profile("w", "general", "General", initial_catalog="empty")
        await o.create_sensitive_type("w", "general", "personal_data", "Personal data", "Detects personal data.")
        p = await o.get_profile("w", "general")
        await o.publish_profile("w", "general", expected_draft_revision=p.draft_revision)
        d = await o.get_default_profile("w")
        await o.set_default_profile("w", "general", expected_revision=d.revision)
        resolved = await o.resolve_profile("w")
        fixtures = []
        for i, (text, value) in enumerate(zip(TEXTS, VALUES, strict=True)):
            start = text.index(value)
            output = {
                "contract_version": 1,
                "detection": {
                    "status": "completed",
                    "reason": None,
                    "coverage": full_coverage(["personal_data"], text),
                    "findings": [
                        {"type_id": "personal_data", "start": start, "end": start + len(value), "text": value}
                    ],
                },
            }
            req = request_for(resolved, text=text, capabilities=("detection",))
            fixtures.append(MockFixture.for_request(f"w{i}", req, {"kind": "output", "output": output}).to_dict())
        (out / "fixtures.json").write_text(json.dumps({"fixtures": fixtures}), encoding="utf-8")
        keys = out / "keys.json"
        keys.write_text(json.dumps({"active": "v1", "keys": {"v1": os.urandom(32).hex()}}), encoding="utf-8")
        keys.chmod(0o600)
    # jobs pin the adapter that will run them: submit with the same simulator the worker composes
    ids = []
    async with ContentEngine(
        config,
        inference=InferenceSetup(MockInferenceAdapter.from_file(out / "fixtures.json", acknowledge_simulated=True)),
        storage=StorageSetup(managed=FilesystemStorage(storage)),
        jobs=JobsSetup(),
    ) as engine:
        o = engine.scoped(engine.trusted_scope_context("w", perms, actor="prepare"))
        for i, text in enumerate(TEXTS):
            acc = await o.submit_text_analysis("w", text=text, idempotency_key=f"t{i}", capabilities=("detection",))
            ids.append(acc.job.job_id)
    return ids


if __name__ == "__main__":
    print(json.dumps(asyncio.run(main(sys.argv[1], Path(sys.argv[2]), Path(sys.argv[3])))))
