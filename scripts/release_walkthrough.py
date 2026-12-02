"""Deterministic release walkthrough through the PUBLIC Python API (A10, AC-A10-11).

    python scripts/release_walkthrough.py DATABASE FIXTURES_DIR WORK_DIR

``DATABASE``: a SQLite file path or a ``postgresql+asyncpg://`` URL (a disposable database). ``FIXTURES_DIR``: the
synthetic inputs written by ``scripts/make_walkthrough_fixtures.py``. Needs the extras
``migrations,documents,protection`` and the matching driver (``sqlite`` or ``postgres``). Run it from an INSTALLED
wheel, outside the source tree, to verify the candidate.

What it does, for one scope: migrate; configure categories and sensitive types and publish the profile; analyze a
text; protect and restore a text; upload a DOCX and a PDF, analyze them as durable jobs, protect them, download the
protected files, restore them and download the restored files. Jobs run through the host's own worker entry point
(``engine.job_worker(...).run_job``).

SIMULATED evidence only: detection comes from the A03 mock adapter (``MockInferenceAdapter``), bound to the exact
unit texts. To know those texts before the analysis, this script reads them with the engine's own extractors
(``documents.docx`` / ``documents.pdf_extract``, internal modules) — the only non-public call, used solely to
author the simulator's fixtures and to check the results. It proves the engineering of the flow, never the
quality of detection (A09). Prints one JSON summary; exit code 0 only if every check passed.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

from cawbase_content_engine import (
    AdminPermission,
    ContentEngine,
    EngineConfig,
    InferenceSetup,
    InlineAnalysis,
    KeyRing,
    MockFixture,
    MockInferenceAdapter,
    ProtectionPolicy,
    ProtectionSetup,
    ScopePermission,
    __version__,
)
from cawbase_content_engine.docx_protection.types import NewContext
from cawbase_content_engine.inference import full_coverage, request_for
from cawbase_content_engine.jobs.setup import DocumentSetup, JobsLimits, JobsSetup, StorageSetup
from cawbase_content_engine.jobs.storage import FilesystemStorage
from cawbase_content_engine.migrations import upgrade

SP = ScopePermission
SCOPE = "acme"
TYPES = ("password", "personal_data")
CATEGORIES = {"contracts": 1, "finance": 2}
TEXT = "Contactar a Ana Ejemplo (ana.ejemplo@example.test). Mi clave es EjemploNoReal-123."
TEXT_FINDINGS = [("personal_data", "Ana Ejemplo"), ("personal_data", "ana.ejemplo@example.test")]
TEXT_FINDINGS += [("password", "EjemploNoReal-123")]
MARKER = re.compile(r"\[\[CCE1:[A-Za-z0-9_-]+\]\]")
POLICY = ProtectionPolicy("pseudonymize", {"password": "redact"})
ALL = [
    SP.PROFILES_READ,
    SP.PROFILES_WRITE,
    SP.ANALYSIS_EXECUTE,
    SP.FILES_WRITE,
    SP.FILES_READ,
    SP.JOBS_READ,
    SP.JOBS_CANCEL,
    SP.RESULTS_READ,
    SP.DATA_DELETE,
    SP.TEXT_PROTECT,
    SP.TEXT_RESTORE,
    SP.CONTEXTS_READ,
    SP.CONTEXTS_DELETE,
    SP.DOCX_PROTECT,
    SP.DOCX_RESTORE,
    SP.DOCX_PROTECTED_READ,
    SP.DOCX_RESTORED_READ,
    SP.PDF_PROTECT,
    SP.PDF_RESTORE,
    SP.PDF_PROTECTED_READ,
    SP.PDF_RESTORED_READ,
]


class Checks:
    def __init__(self) -> None:
        self.items: dict[str, bool] = {}

    def __call__(self, name: str, ok: bool) -> None:
        self.items[name] = bool(ok)


def unit_texts(kind: str, data: bytes) -> list[str]:
    """Extracted unit texts (internal extractors; fixture authoring and verification only)."""
    from cawbase_content_engine.documents.common import Limits

    lim = Limits.from_params({k: getattr(JobsLimits(), k) for k in Limits.__dataclass_fields__})
    if kind == "docx":
        from cawbase_content_engine.documents import docx

        units = docx.extract(data, lim)["units"]
    else:
        from cawbase_content_engine.documents import pdf_extract

        units = pdf_extract.extract(data, lim)["units"]
    return [u["text"] for u in units if not u["empty"]] if kind == "docx" else [u["text"] for u in units]


def locate(text: str, left: str, value: str, right: str) -> tuple[int, int] | None:
    """Offsets of ``value`` between its authored contexts (whitespace-tolerant); None unless exactly one match."""
    norm, idx, prev = [], [], False
    for i, ch in enumerate(text):
        if ch.isspace():
            if not prev:
                norm.append(" ")
                idx.append(i)
            prev = True
        else:
            norm.append(ch)
            idx.append(i)
            prev = False
    s = "".join(norm)

    def ws(x: str) -> str:
        return re.sub(r"\s+", " ", x).strip()

    pat = (re.escape(ws(left)) + r" ?" if left else "") + "(" + re.escape(ws(value)) + ")"
    pat += r" ?" + re.escape(ws(right)) if right else ""
    hits = [(idx[m.start(1)], idx[m.end(1) - 1] + 1) for m in re.finditer(pat, s)]
    return hits[0] if len(hits) == 1 else None


def detection_output(text: str, found: list[tuple[str, int, int]]) -> dict[str, Any]:
    return {
        "contract_version": 1,
        "detection": {
            "status": "completed",
            "reason": None,
            "coverage": full_coverage(list(TYPES), text),
            "findings": [{"type_id": t, "start": a, "end": b, "text": text[a:b]} for t, a, b in found],
        },
    }


def literal_findings(text: str, pairs: list[tuple[str, str]]) -> list[tuple[str, int, int]]:
    return [(t, text.index(v), text.index(v) + len(v)) for t, v in pairs if v in text]


async def read_all(stream: Any) -> bytes:
    return b"".join([c async for c in stream])


async def one_chunk(data: bytes) -> Any:
    yield data


async def main(database: str, fixtures: Path, work: Path) -> dict[str, Any]:
    url = database if "://" in database else f"sqlite+aiosqlite:///{database}"
    config = EngineConfig(database_url=url)
    report = await upgrade(config)
    check = Checks()
    check("migrated_to_0006", report.to_level == 6)
    spec = json.loads((fixtures / "findings.json").read_text(encoding="utf-8"))
    docs = {"docx": (fixtures / "walkthrough.docx").read_bytes(), "pdf": (fixtures / "walkthrough.pdf").read_bytes()}
    keys = KeyRing(active="2026-12", keys={"2026-12": os.urandom(32)})  # a real host reads keys from its vault
    a05 = dict(
        storage=StorageSetup(managed=FilesystemStorage(work / "objects")),
        documents=DocumentSetup(runner=_runner(), untrusted_input=False),
        jobs=JobsSetup(),
        protection=ProtectionSetup(keys=keys),
    )

    # 1) configuration (A02): scope, categories, sensitive types, ranking, publication and default profile
    async with ContentEngine(config, **a05) as base:
        await base.admin(base.trusted_admin_context(list(AdminPermission))).create_scope(SCOPE, "Acme")
        o = base.scoped(base.trusted_scope_context(SCOPE, ALL, actor="walkthrough"))
        await o.create_profile(SCOPE, "general", "General", initial_catalog="empty")
        for cid, prio in CATEGORIES.items():
            await o.create_category(SCOPE, "general", cid, cid.title(), f"Documents about {cid}.", priority=prio)
        for tid in TYPES:
            await o.create_sensitive_type(SCOPE, "general", tid, tid.title(), f"Detects {tid}.")
        rk = await o.get_ranking_config(SCOPE, "general")
        await o.update_ranking_config(
            SCOPE,
            "general",
            expected_revision=rk.revision,
            mode="resolution",
            eligibility_threshold=0.5,
            tie_tolerance=0.05,
        )
        p = await o.get_profile(SCOPE, "general")
        await o.publish_profile(SCOPE, "general", expected_draft_revision=p.draft_revision)
        d = await o.get_default_profile(SCOPE)
        await o.set_default_profile(SCOPE, "general", expected_revision=d.revision)
        resolved = await o.resolve_profile(SCOPE)
    check("profile_published", resolved.version.version_number == 1)

    # 2) the simulator (A03 mock) bound to the exact inputs: text, then every document unit
    fixtures_list: list[MockFixture] = []

    def bind(text: str, output: dict[str, Any], caps: tuple[str, ...]) -> None:
        req = request_for(resolved, text=text, capabilities=caps)
        fixtures_list.append(
            MockFixture.for_request(f"fx{len(fixtures_list)}", req, {"kind": "output", "output": output})
        )

    both = detection_output(TEXT, literal_findings(TEXT, TEXT_FINDINGS))
    both["classification"] = {
        "status": "completed",
        "reason": None,
        "coverage": full_coverage(list(CATEGORIES), TEXT),
        "scores": [{"category_id": "contracts", "score": 0.2}, {"category_id": "finance", "score": 0.7}],
    }
    bind(TEXT, both, ("classification", "detection"))
    bind(TEXT, detection_output(TEXT, literal_findings(TEXT, TEXT_FINDINGS)), ("detection",))
    expected_values: dict[str, list[str]] = {}
    for kind, data in docs.items():
        units = unit_texts(kind, data)
        per_unit: dict[int, list[tuple[str, int, int]]] = {i: [] for i in range(len(units))}
        for n, item in enumerate(spec[kind]):
            candidates = [item["unit"]] if "unit" in item else list(range(len(units)))
            hits = [(i, locate(units[i], item["left"], item["value"], item["right"])) for i in candidates]
            hits = [(i, h) for i, h in hits if h is not None]
            check(f"{kind}_fixture_{n}_located", len(hits) == 1)
            if len(hits) == 1:
                i, (a, b) = hits[0]
                per_unit[i].append((item["type_id"], a, b))
        for i, text in enumerate(units):
            bind(text, detection_output(text, per_unit[i]), ("detection",))
        expected_values[kind] = [it["value"] for it in spec[kind]]
    summary: dict[str, Any] = {"version": __version__, "backend": url.split(":", 1)[0]}

    async with ContentEngine(
        config, inference=InferenceSetup(MockInferenceAdapter(fixtures_list, acknowledge_simulated=True)), **a05
    ) as engine:
        o = engine.scoped(engine.trusted_scope_context(SCOPE, ALL, actor="walkthrough"))
        worker = engine.job_worker("walkthrough-worker")

        # 3) analysis (A03)
        res = await o.analyze_text(SCOPE, text=TEXT)
        check("analysis_completed", res.status == "completed" and len(res.detection.findings) == 3)
        check("analysis_simulated", res.provenance.simulated is True)
        summary["analysis"] = {
            "selected_category": res.classification.resolution.selected_category_id if res.classification else None,
            "findings": len(res.detection.findings),
        }

        # 4) text protection (A06): pseudonymize, redact the password
        ctx = await o.create_context(SCOPE, kind="conversation")
        protected = await o.protect_text(
            SCOPE, context_id=ctx.context_id, kind="conversation", text=TEXT, policy=POLICY, analysis=InlineAnalysis()
        )
        check("text_protected", all(v not in protected.text for _, v in TEXT_FINDINGS))
        reply = f"Escribiré a {protected.markers[0]} hoy."
        protected_text = protected.text

    # the reply also goes through the simulator (no new sensitive data): one more fixture, a new engine
    bind(reply, detection_output(reply, []), ("detection",))
    async with ContentEngine(
        config, inference=InferenceSetup(MockInferenceAdapter(fixtures_list, acknowledge_simulated=True)), **a05
    ) as engine:
        o = engine.scoped(engine.trusted_scope_context(SCOPE, ALL, actor="walkthrough"))
        worker = engine.job_worker("walkthrough-worker")
        restored = await o.restore_text(
            SCOPE,
            context_id=ctx.context_id,
            kind="conversation",
            text=reply,
            analysis=InlineAnalysis(),
            delivered_material=[protected_text],
        )
        check("text_restored", restored.text == "Escribiré a Ana Ejemplo hoy.")
        await o.delete_context(SCOPE, ctx.context_id)

        # 5) DOCX (A07) and PDF (A08): upload, durable analysis, protection, download, restoration, download
        for kind, data in docs.items():
            up = await o.upload_file(SCOPE, one_chunk(data), idempotency_key=f"up-{kind}")
            fid = up.value.file_id if hasattr(up, "value") else up.item.file_id
            acc = await o.submit_document_analysis(
                SCOPE, file_id=fid, idempotency_key=f"an-{kind}", capabilities=("detection",)
            )
            out = await worker.run_job(acc.job.job_id)
            check(f"{kind}_analysis_succeeded", out.state == "succeeded")
            submit = o.submit_docx_protection if kind == "docx" else o.submit_pdf_protection
            pacc = await submit(
                SCOPE, analysis_job_id=acc.job.job_id, policy=POLICY, context=NewContext(), idempotency_key=f"p-{kind}"
            )
            pout = await worker.run_job(pacc.job.job_id)
            check(f"{kind}_protection_succeeded", pout.state == "succeeded")
            if pout.state != "succeeded":
                summary[kind] = {"protection": pout.state, "code": getattr(pout, "error_code", None)}
                continue
            get_result = o.get_docx_protection_result if kind == "docx" else o.get_pdf_protection_result
            opened = o.open_docx_protected if kind == "docx" else o.open_pdf_protected
            pres = await get_result(SCOPE, pacc.job.job_id)
            derivative = await read_all(await opened(SCOPE, pacc.job.job_id))
            dtexts = unit_texts(kind, derivative)
            selected = expected_values[kind]
            otexts = unit_texts(kind, data)
            check(f"{kind}_protected_file_has_markers", sum(len(MARKER.findall(t)) for t in dtexts) > 0)
            check(  # every selected value lost at least the selected occurrence (others may be permitted)
                f"{kind}_selected_occurrences_removed",
                all(sum(t.count(v) for t in dtexts) < sum(t.count(v) for t in otexts) for v in set(selected)),
            )
            copy = await o.upload_file(SCOPE, one_chunk(derivative), idempotency_key=f"copy-{kind}")
            cid = copy.value.file_id if hasattr(copy, "value") else copy.item.file_id
            restore = o.submit_docx_restoration if kind == "docx" else o.submit_pdf_restoration
            racc = await restore(
                SCOPE,
                derivative_id=pres.derivative_id,
                file_id=cid,
                context_id=pacc.context_id,
                kind="job",
                idempotency_key=f"r-{kind}",
            )
            rout = await worker.run_job(racc.job.job_id)
            check(f"{kind}_restoration_succeeded", rout.state == "succeeded")
            opened_r = o.open_docx_restored if kind == "docx" else o.open_pdf_restored
            restored_file = await read_all(await opened_r(SCOPE, racc.job.job_id))
            rtexts = unit_texts(kind, restored_file)
            pseudonymized = [it["value"] for it in spec[kind] if it["type_id"] != "password"]
            redacted = [it["value"] for it in spec[kind] if it["type_id"] == "password"]
            check(f"{kind}_restored_values_back", all(any(v in t for t in rtexts) for v in pseudonymized))
            check(f"{kind}_redacted_values_gone", all(all(v not in t for t in rtexts) for v in redacted))
            check(f"{kind}_no_marker_left", not any(MARKER.search(t) for t in rtexts))
            check(f"{kind}_redacted_absent_from_protected", all(all(v not in t for t in dtexts) for v in redacted))
            summary[kind] = {
                "occurrences": pres.counts["occurrences"],
                "derivative_bytes": len(derivative),
                "restored_bytes": len(restored_file),
                "selected_values": len(selected),
            }
    summary["checks"] = check.items
    summary["passed"] = all(check.items.values())
    return summary


def _runner() -> Any:
    from cawbase_content_engine.documents.runner import UnconfinedDevelopmentRunner

    # Development profile with trusted synthetic input. Production Linux uses LinuxContainerRunner (A05 §11).
    return UnconfinedDevelopmentRunner()


if __name__ == "__main__":
    if len(sys.argv) != 4:
        print(__doc__.split("\n\n")[1], file=sys.stderr)
        raise SystemExit(2)
    work_dir = Path(sys.argv[3])
    work_dir.mkdir(parents=True, exist_ok=True)
    result = asyncio.run(main(sys.argv[1], Path(sys.argv[2]), work_dir))
    print(json.dumps(result, ensure_ascii=False, indent=1))
    raise SystemExit(0 if result["passed"] else 1)
