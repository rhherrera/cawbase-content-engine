#!/usr/bin/env python3
"""A09-2 evaluation of the llama-server adapter (docs/a09-2-evaluation-plan.md).

Runs the CAWbase benchmark v1.1 (private, OUTSIDE the repository) through the engine's real entry points
(``analyze_text`` and, with ``--protect``, A06 ``protect_text``/``restore_text``) with ``LlamaServerAdapter`` composed
by ``InferenceSetup``, against an already running llama-server (A09-1). It never launches, starts or stops any cloud
resource. Run it from the repository root with the development environment (``uv run python …``).

    evaluate.py inventory --bench DIR                    # verify pinned hashes, print the inventory (no network)
    evaluate.py run --bench DIR --split calibracion|evaluacion --base-url URL --key-file F --model ALIAS --out DIR
    evaluate.py score --bench DIR --run-dir DIR [--thresholds F]   # recompute metrics and verdict offline

Outputs (predictions WITHOUT texts, metrics, summary) go to ``--out``, which must be outside the repository.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import math
import os
import random
import shlex
import statistics
import subprocess
import sys
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[3]
BENCH_DIRNAME = "CAWbase_benchmark_v1.1"
# SHA-256 of the private benchmark files (verified 2026-12-02 on the operator's copy; the files never enter Git)
PINNED = {
    "privado/respuestas_esperadas.json": "a6cfd14001e40eae3f083bf91eca6668ec5cfbce6d8414eb3d131c5eaa35128a",
    "categorias.json": "2eee66f0dd5c8f7a06fe9ebc8166c78d968e7bb859a080263443671fd35d8fc7",
    "tipos_sensibles.json": "ef719e07a07f1a129d949de93c2d8150d1a74c8353f2c39ed2527907310e85f9",
    "manifest.json": "58171070adfaa08f190d6303632ab68a6ee2eb4e0d883cb1fd2c14f9e8f4e82d",
}
SCOPE = "eval"
PROFILE = {"es": "cawbase-v1-1", "en": "cawbase-v1-1-en"}
MAX_DOC_CHARS = 8192  # engine default max_analysis_text_chars
LONG_SEP = "\n\n"


class EvalError(Exception):
    """A refused or failed evaluation step (message has no private content)."""


# --- benchmark ----------------------------------------------------------------------------------------------------


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


@dataclass
class Benchmark:
    root: Path
    cases: list[dict[str, Any]]
    categories: list[dict[str, Any]]
    types: dict[str, dict[str, Any]]
    hashes: dict[str, str]
    pinned: bool

    def split(self, name: str) -> list[dict[str, Any]]:
        return [c for c in self.cases if c["split"] == name]

    def level(self, tipo: str) -> str:
        return str(self.types.get(tipo, {}).get("nivel", "unknown"))


def load_benchmark(path: str | Path, *, allow_unpinned: bool = False, default_language: str = "es") -> Benchmark:
    p = Path(path).resolve()
    root = p / BENCH_DIRNAME if (p / BENCH_DIRNAME).is_dir() else p
    hashes = {}
    for rel in PINNED:
        f = root / rel
        if not f.is_file():
            raise EvalError(f"benchmark file missing: {rel}")
        hashes[rel] = sha256(f)
    mismatched = [rel for rel, h in PINNED.items() if hashes[rel] != h]
    if mismatched and not allow_unpinned:
        raise EvalError(f"benchmark files do not match the pinned SHA-256: {', '.join(mismatched)}")
    cases = json.loads((root / "privado/respuestas_esperadas.json").read_text(encoding="utf-8"))
    for c in cases:
        c.setdefault("idioma", default_language)
        for e in c["entidades"]:
            if c["texto_canonico"][e["inicio"] : e["fin"]] != e["valor"]:
                raise EvalError(f"gold offsets do not reproduce the value in case {c['id']}")
    return Benchmark(
        root=root,
        cases=cases,
        categories=json.loads((root / "categorias.json").read_text(encoding="utf-8")),
        types=json.loads((root / "tipos_sensibles.json").read_text(encoding="utf-8")),
        hashes=hashes,
        pinned=not mismatched,
    )


def inventory(bench: Benchmark) -> dict[str, Any]:
    by_split: dict[str, Any] = {}
    for split in sorted({c["split"] for c in bench.cases}):
        cs = bench.split(split)
        by_split[split] = {
            "cases": len(cs),
            "negatives": sum(1 for c in cs if not c["entidades"]),
            "entities": sum(len(c["entidades"]) for c in cs),
            "languages": dict(Counter(c["idioma"] for c in cs)),
            "formats": dict(Counter(c["archivo"].split(".", 1)[-1] for c in cs)),
            "chars": {
                "min": min(len(c["texto_canonico"]) for c in cs),
                "max": max(len(c["texto_canonico"]) for c in cs),
            },
        }
    return {
        "pinned": bench.pinned,
        "hashes": bench.hashes,
        "categories": len(bench.categories),
        "types": len(bench.types),
        "type_levels": dict(Counter(v.get("nivel") for v in bench.types.values())),
        "splits": by_split,
    }


# --- derived long documents (section 2.3) --------------------------------------------------------------------------


def compose_long(cases: list[dict[str, Any]], seed: int, max_chars: int = MAX_DOC_CHARS) -> dict[str, Any]:
    """Concatenate cases of ONE split in a seeded order up to ``max_chars``; gold offsets are shifted."""
    order = random.Random(seed).sample(cases, len(cases))
    text = ""
    gold: list[dict[str, Any]] = []
    ids: list[str] = []
    for c in order:
        piece = c["texto_canonico"]
        add = (LONG_SEP if text else "") + piece
        if len(text) + len(add) > max_chars:
            continue
        base = len(text) + (len(LONG_SEP) if text else 0)
        text += add
        ids.append(c["id"])
        gold += [{**e, "inicio": e["inicio"] + base, "fin": e["fin"] + base} for e in c["entidades"]]
    return {"id": f"long-{seed}", "texto_canonico": text, "entidades": gold, "cases": ids, "idioma": order[0]["idioma"]}


def expected_scope(bench: Benchmark, split: str, limit: int | None, long: int, protect: bool) -> dict[str, Any]:
    """What one run must produce: recorded in ``run.json`` before any inference and recomputed by ``score``."""
    cases = bench.split(split)
    if limit:
        cases = cases[:limit]
    return {
        "split": split,
        "limit": limit,
        "case_ids": [c["id"] for c in cases],
        "languages": sorted({c["idioma"] for c in cases}),
        "long_ids": [f"long-{seed}" for seed in range(1, long + 1)],
        "protect": protect,
    }


# --- metrics (pure) -------------------------------------------------------------------------------------------------


def prf(tp: int, fp: int, fn: int) -> dict[str, Any]:
    p = tp / (tp + fp) if tp + fp else 0.0
    r = tp / (tp + fn) if tp + fn else 0.0
    return {"precision": p, "recall": r, "f1": 2 * p * r / (p + r) if p + r else 0.0, "tp": tp, "fp": fp, "fn": fn}


def percentile(values: list[float], q: float) -> float | None:
    if not values:
        return None
    s = sorted(values)
    return s[max(0, math.ceil(q * len(s)) - 1)]


def _pred_spans(pred: dict[str, Any]) -> list[tuple[str, int, int]]:
    return [(str(t).upper(), int(s), int(e)) for t, s, e in pred.get("findings") or []]


def _overlap(a: tuple[int, int], b: tuple[int, int]) -> bool:
    return a[0] < b[1] and b[0] < a[1]


def case_metrics(cases: list[dict[str, Any]], preds: dict[str, dict[str, Any]], bench: Benchmark) -> dict[str, Any]:
    """Metrics of one language group of single cases (section 3)."""
    n = len(cases)
    tp = fp = fn = 0
    tp_alta = fn_alta = 0
    ftp = ffp = ffn = 0
    per_type: dict[str, list[int]] = defaultdict(lambda: [0, 0, 0])
    per_cat: dict[str, dict[str, int]] = defaultdict(lambda: {"cases": 0, "correct": 0, "gold_pairs": 0, "found": 0})
    covered = total_chars = 0
    exact_pos = matched = 0
    valid_pos = n_findings = 0
    span_tp = span_total = 0
    negatives = neg_fp = neg_clean = 0
    valid = 0
    errors: Counter[str] = Counter()
    latencies: list[float] = []
    cat_gold: list[str] = []
    cat_pred: list[str | None] = []
    for c in cases:
        p = preds.get(c["id"], {"status": "missing", "error": "missing"})
        text = c["texto_canonico"]
        ok = p.get("status") == "completed"
        valid += ok
        if p.get("error"):
            errors[p["error"]] += 1
        if p.get("latency_s") is not None:
            latencies.append(float(p["latency_s"]))
        spans = _pred_spans(p) if ok else []
        gold_pairs = {(e["tipo"], e["valor"]) for e in c["entidades"]}
        pred_pairs = {(t, text[s:e]) for t, s, e in spans}
        for pair in gold_pairs | pred_pairs:
            g, q = pair in gold_pairs, pair in pred_pairs
            tp += g and q
            fp += q and not g
            fn += g and not q
            per_type[pair[0]][0 if g and q else 1 if q else 2] += 1
            if g and bench.level(pair[0]) == "alta":
                tp_alta += q
                fn_alta += not q
        # flexible: one-to-one, same type, overlapping occurrence
        pred_occ: dict[tuple[str, str], list[tuple[int, int]]] = defaultdict(list)
        for t, s, e in spans:
            pred_occ[(t, text[s:e])].append((s, e))
        used: set[tuple[str, str]] = set()
        for e in c["entidades"]:
            hit = next(
                (
                    k
                    for k, occ in pred_occ.items()
                    if k not in used and k[0] == e["tipo"] and any(_overlap(o, (e["inicio"], e["fin"])) for o in occ)
                ),
                None,
            )
            if hit is not None:
                used.add(hit)
        ftp += len(used)
        ffn += len(c["entidades"]) - len(used)
        ffp += len(set(pred_occ) - used)
        # protection coverage, positions
        union = sorted((s, e) for _, s, e in spans)
        for e in c["entidades"]:
            total_chars += e["fin"] - e["inicio"]
            covered += sum(max(0, min(e["fin"], b) - max(e["inicio"], a)) for a, b in _merge(union))
            span_total += 1
            span_tp += (e["tipo"], e["inicio"], e["fin"]) in spans
            if (e["tipo"], e["valor"]) in pred_pairs:
                matched += 1
                exact_pos += (e["tipo"], e["inicio"], e["fin"]) in spans
        n_findings += len(spans)
        valid_pos += sum(1 for _, s, e in spans if 0 <= s < e <= len(text))
        if not c["entidades"]:
            negatives += 1
            neg_fp += ok and bool(spans)
            neg_clean += ok and not spans
        cat = c["categoria"]
        pc = per_cat[cat]
        pc["cases"] += 1
        pred_cat = p.get("category") if ok else None
        pc["correct"] += pred_cat == cat
        pc["gold_pairs"] += len(gold_pairs)
        pc["found"] += len(gold_pairs & pred_pairs)
        cat_gold.append(cat)
        cat_pred.append(pred_cat)
    labels = sorted(set(cat_gold))
    f1s = []
    for lab in labels:
        ctp = sum(1 for g, q in zip(cat_gold, cat_pred, strict=True) if g == lab and q == lab)
        cfp = sum(1 for g, q in zip(cat_gold, cat_pred, strict=True) if g != lab and q == lab)
        cfn = sum(1 for g, q in zip(cat_gold, cat_pred, strict=True) if g == lab and q != lab)
        f1s.append(prf(ctp, cfp, cfn)["f1"])
    return {
        "cases": n,
        "validez": valid / n if n else 0.0,
        "errores": dict(errors),
        "accuracy_categoria": sum(1 for g, q in zip(cat_gold, cat_pred, strict=True) if g == q) / n if n else 0.0,
        "macro_f1_categoria": sum(f1s) / len(f1s) if f1s else 0.0,
        "entidades_micro": prf(tp, fp, fn),
        "entidades_flexible": prf(ftp, ffp, ffn),
        "recall_alta": tp_alta / (tp_alta + fn_alta) if tp_alta + fn_alta else None,
        "cobertura_proteccion": covered / total_chars if total_chars else None,
        "recall_spans": span_tp / span_total if span_total else None,
        "posiciones_validas": valid_pos / n_findings if n_findings else 1.0,
        "posiciones_exactas": exact_pos / matched if matched else None,
        "negativos": negatives,
        "negativos_con_fp": neg_fp,
        "negativos_con_fp_ratio": neg_fp / negatives if negatives else None,
        "negativos_limpios": neg_clean,
        "por_tipo": {t: prf(*v) for t, v in sorted(per_type.items())},
        "por_categoria": {
            k: {
                "cases": v["cases"],
                "accuracy": v["correct"] / v["cases"],
                "recall_entidades": v["found"] / v["gold_pairs"] if v["gold_pairs"] else None,
            }
            for k, v in sorted(per_cat.items())
        },
        "latencia": {
            "mediana_s": statistics.median(latencies) if latencies else None,
            "p95_s": percentile(latencies, 0.95),
            "max_s": max(latencies) if latencies else None,
        },
    }


def _merge(spans: list[tuple[int, int]]) -> list[tuple[int, int]]:
    out: list[tuple[int, int]] = []
    for s, e in sorted(spans):
        if out and s <= out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], e))
        else:
            out.append((s, e))
    return out


def long_metrics(
    docs: list[dict[str, Any]], preds: dict[str, dict[str, Any]], cuts: dict[str, list[int]], overlap: int
) -> dict[str, Any]:
    tp = total = near_tp = near_total = valid = 0
    errors: Counter[str] = Counter()
    for d in docs:
        p = preds.get(d["id"], {"status": "missing", "error": "missing"})
        ok = p.get("status") == "completed"
        valid += ok
        if p.get("error"):
            errors[p["error"]] += 1
        spans = set(_pred_spans(p)) if ok else set()
        for e in d["entidades"]:
            hit = (e["tipo"], e["inicio"], e["fin"]) in spans
            tp += hit
            total += 1
            if any(e["inicio"] - overlap <= c <= e["fin"] + overlap for c in cuts.get(d["id"], [])):
                near_tp += hit
                near_total += 1
    return {
        "documents": len(docs),
        "validez": valid / len(docs) if docs else None,
        "errores": dict(errors),
        "recall_spans": tp / total if total else None,
        "entidades_cerca_de_cortes": near_total,
        "recall_cerca_de_cortes": near_tp / near_total if near_total else None,
    }


def protection_metrics(cases: list[dict[str, Any]], prot: dict[str, dict[str, Any]]) -> dict[str, Any]:
    attempted = [c for c in cases if c["id"] in prot]
    exact = sum(1 for c in attempted if prot[c["id"]].get("round_trip_exact"))
    gold = sum(len(c["entidades"]) for c in attempted)
    clear = sum(prot[c["id"]].get("gold_values_in_clear", 0) for c in attempted)
    errors = Counter(prot[c["id"]]["error"] for c in attempted if prot[c["id"]].get("error"))
    return {
        "attempted": len(attempted),
        "ida_y_vuelta_exacta": exact / len(attempted) if attempted else None,
        "valores_gold_en_claro": clear,
        "valores_gold_en_claro_ratio": clear / gold if gold else None,
        "errores": dict(errors),
    }


def worst(statuses: list[str]) -> str:
    """The worst verdict over repetitions (every repetition must pass)."""
    order = ["fail", "incomplete", "no_thresholds", "pass"]
    prefix = "preliminary:" if any(s.startswith("preliminary:") for s in statuses) else ""
    bare = [s.removeprefix("preliminary:") for s in statuses] or ["incomplete"]
    w = min(bare, key=order.index)
    return w if w == "no_thresholds" else prefix + w


def get_path(metrics: dict[str, Any], path: str) -> Any:
    if path.startswith("errores."):
        return (metrics.get("errores") or {}).get(path.split(".", 1)[1], 0)
    if path == "largos.caida_recall":
        lr, cr = (metrics.get("largos") or {}).get("recall_spans"), metrics.get("recall_spans")
        return None if lr is None or cr is None else cr - lr
    cur: Any = metrics
    for part in path.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return None
        cur = cur[part]
    return cur


def verdict(
    per_lang: dict[str, dict[str, Any]],
    thresholds: dict[str, Any] | None,
    *,
    formal: bool = True,
    coverage: list[str] | tuple[str, ...] = (),
) -> dict[str, Any]:
    """Verdict of one repetition.

    ``formal`` is False when something outside the metrics forbids a formal verdict (thresholds other than the ones
    recorded when the run started, unpinned benchmark): the status is then ``preliminary:``. ``coverage`` lists the
    expected files, cases or languages that are missing: the status is then ``incomplete`` whatever the metrics say.
    """
    if thresholds is None:
        if coverage:
            return {"status": "incomplete", "checks": [], "coverage": list(coverage)}
        return {"status": "no_thresholds", "checks": []}
    checks = []
    for lang, m in sorted(per_lang.items()):
        for path, rule in thresholds["metrics"].items():
            value = get_path(m, path)
            if value is None:
                status = "missing"
            elif "min" in rule:
                status = "pass" if value >= rule["min"] else "fail"
            else:
                status = "pass" if value <= rule["max"] else "fail"
            checks.append({"language": lang, "metric": path, "value": value, "rule": rule, "status": status})
    if coverage:
        overall = "incomplete"  # metrics over a partial run say nothing about the expected scope
    elif any(c["status"] == "fail" for c in checks):
        overall = "fail"
    else:
        overall = "incomplete" if any(c["status"] == "missing" for c in checks) else "pass"
    approved = thresholds.get("approved_by_user") is True
    return {
        "status": overall if approved and formal else f"preliminary:{overall}",
        "approved_thresholds": approved,
        "formal": approved and formal,
        "coverage": list(coverage),
        "checks": checks,
    }


# --- engine composition ---------------------------------------------------------------------------------------------


class _EphemeralKeys:
    """In-memory key ring for the A06 round trip of the evaluation (never persisted outside the temp database)."""

    def __init__(self) -> None:
        self._key = os.urandom(32)

    def active_version(self) -> str:
        return "eval-1"

    def key(self, version: str) -> bytes | None:
        return self._key if version == "eval-1" else None


async def build_engine(db_url: str, adapter: Any, timeout_s: float, protect: bool) -> Any:
    from cawbase_content_engine import ContentEngine, EngineConfig
    from cawbase_content_engine.config import Limits
    from cawbase_content_engine.inference import InferenceSetup
    from cawbase_content_engine.migrations import upgrade

    # 25 categories + 39 types exceed the default max_elements_per_profile (50): raised ONLY for this local profile
    config = EngineConfig(
        database_url=db_url, limits=Limits(max_elements_per_profile=128, max_element_rows_per_profile=512)
    )
    await upgrade(config)
    kwargs: dict[str, Any] = {"inference": InferenceSetup(adapter, timeout_s=timeout_s)}
    if protect:
        from cawbase_content_engine.protection.types import ProtectionSetup

        kwargs["protection"] = ProtectionSetup(keys=_EphemeralKeys())
    engine = ContentEngine(config, **kwargs)
    await engine.start()
    return engine


def scoped_ops(engine: Any) -> Any:
    from cawbase_content_engine import ScopePermission as SP

    perms = [SP.PROFILES_READ, SP.PROFILES_WRITE, SP.ANALYSIS_EXECUTE]
    perms += [SP.TEXT_PROTECT, SP.TEXT_RESTORE, SP.CONTEXTS_READ, SP.CONTEXTS_DELETE, SP.RESULTS_READ]
    return engine.scoped(engine.trusted_scope_context(SCOPE, perms, actor="a09-2-eval"))


async def build_profiles(engine: Any, bench: Benchmark, languages: set[str]) -> None:
    from cawbase_content_engine import AdminPermission

    admin = engine.admin(engine.trusted_admin_context(list(AdminPermission), actor="a09-2-eval"))
    await admin.create_scope(SCOPE, "A09-2 evaluation")
    ops = scoped_ops(engine)
    for lang in sorted(languages):
        pid = PROFILE.get(lang, f"cawbase-v1-1-{lang}")
        await ops.create_profile(SCOPE, pid, f"CAWbase v1.1 ({lang})", language=lang, initial_catalog="empty")
        for prio, c in enumerate(bench.categories, start=1):  # file order: GENERAL (residual) last loses ties
            await ops.create_category(SCOPE, pid, c["id"].lower(), c["nombre"][:100], c["definicion"], priority=prio)
        for tid, t in bench.types.items():
            await ops.create_sensitive_type(
                SCOPE, pid, tid.lower(), tid.replace("_", " ").title()[:100], t["definicion"]
            )
        rk = await ops.get_ranking_config(SCOPE, pid)
        await ops.update_ranking_config(
            SCOPE, pid, expected_revision=rk.revision, mode="resolution", eligibility_threshold=0.0, tie_tolerance=0.0
        )
        prof = await ops.get_profile(SCOPE, pid)
        await ops.publish_profile(SCOPE, pid, expected_draft_revision=prof.draft_revision)


# --- one run --------------------------------------------------------------------------------------------------------


def _error_code(exc: BaseException) -> str:
    return str(getattr(exc, "code", None) or type(exc).__name__)


async def analyze_case(ops: Any, case: dict[str, Any], capabilities: tuple[str, ...]) -> dict[str, Any]:
    pid = PROFILE.get(case["idioma"], f"cawbase-v1-1-{case['idioma']}")
    started = time.monotonic()
    rec: dict[str, Any] = {"id": case["id"], "language": case["idioma"]}
    try:
        res = await ops.analyze_text(SCOPE, text=case["texto_canonico"], profile_id=pid, capabilities=capabilities)
    except Exception as exc:  # noqa: BLE001 - every failure is recorded by code, never by message
        rec.update(status="error", error=_error_code(exc))
    else:
        cls, det = res.classification, res.detection
        statuses = [getattr(x, "status", None) for x in (cls, det) if getattr(x, "status", None) != "not_requested"]
        rec["status"] = "completed" if all(s == "completed" for s in statuses) else "inconclusive"
        rec["error"] = None if rec["status"] == "completed" else "inconclusive"
        if getattr(cls, "resolution", None) is not None and cls.resolution.selected_category_id:
            rec["category"] = cls.resolution.selected_category_id.upper()
        if hasattr(det, "findings"):
            rec["findings"] = [[f.type_id.upper(), f.start, f.end] for f in det.findings]
        rec["configuration_id"] = res.provenance.configuration_id
    rec["latency_s"] = round(time.monotonic() - started, 4)
    return rec


async def protect_case(engine: Any, case: dict[str, Any]) -> dict[str, Any]:
    from cawbase_content_engine.protection.markers import find_markers
    from cawbase_content_engine.protection.types import InlineAnalysis, ProtectionPolicy

    ops = scoped_ops(engine)
    pid = PROFILE.get(case["idioma"], f"cawbase-v1-1-{case['idioma']}")
    text = case["texto_canonico"]
    rec: dict[str, Any] = {"id": case["id"]}
    try:
        ctx = (await ops.create_context(SCOPE, kind="conversation")).context_id
        prot = await ops.protect_text(
            SCOPE,
            context_id=ctx,
            kind="conversation",
            text=text,
            policy=ProtectionPolicy("pseudonymize"),
            analysis=InlineAnalysis(profile_id=pid),
        )
        rec["outcome"] = prot.outcome
        rec["gold_values_in_clear"] = sum(1 for e in case["entidades"] if e["valor"] in prot.text)
        back = await ops.restore_text(
            SCOPE,
            context_id=ctx,
            kind="conversation",
            text=prot.text,
            analysis=InlineAnalysis(profile_id=pid),
            delivered_markers=find_markers(prot.text),
        )
        rec["round_trip_exact"] = back.text == text
    except Exception as exc:  # noqa: BLE001
        rec["error"] = _error_code(exc)
        rec["round_trip_exact"] = False
    return rec


def prom_counters(text: str | None) -> dict[str, float]:
    out: dict[str, float] = {}
    for line in (text or "").splitlines():
        if line.startswith("llamacpp:") and " " in line:
            name, value = line.rsplit(" ", 1)
            try:
                out[name.split("{", 1)[0]] = float(value)
            except ValueError:
                pass
    return out


async def read_metrics(adapter: Any) -> dict[str, float] | None:
    try:
        resp = await adapter._http("GET", "/metrics")
    except Exception:  # noqa: BLE001 - optional evidence
        return None
    return prom_counters(resp.body.decode("utf-8", "replace")) if resp.status == 200 else None


async def served_aliases(adapter: Any) -> list[str]:
    resp = await adapter._http("GET", "/v1/models")
    if resp.status != 200:
        raise EvalError(f"cannot list the served models (HTTP {resp.status})")
    return [str(m.get("id")) for m in json.loads(resp.body).get("data", []) if isinstance(m, dict)]


def _inside_repo(path: Path) -> bool:
    try:
        path.resolve().relative_to(REPO)
    except ValueError:
        return False
    return True


def _run_cmd(cmd: str | None, out: Path, name: str) -> dict[str, Any]:
    if not cmd:
        return {"status": "not_requested"}
    try:
        proc = subprocess.run(shlex.split(cmd), capture_output=True, text=True, timeout=300, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"status": "failed", "error": type(exc).__name__}
    (out / f"{name}.stdout.txt").write_text(proc.stdout, encoding="utf-8")
    (out / f"{name}.stderr.txt").write_text(proc.stderr, encoding="utf-8")
    try:
        parsed = json.loads(proc.stdout.strip().splitlines()[-1]) if proc.stdout.strip() else None
    except ValueError:
        parsed = None
    return {"status": "ok" if proc.returncode == 0 else "failed", "exit": proc.returncode, "summary": parsed}


@dataclass
class RunArgs:
    bench: Benchmark
    split: str
    base_url: str
    api_key: str | None
    model: str
    model_version: str | None
    out: Path
    reps: int = 1
    timeout_s: float = 180.0
    long: int = 0
    protect: bool = False
    limit: int | None = None
    artifact: dict[str, Any] | None = None
    thresholds: dict[str, Any] | None = None
    thresholds_sha256: str | None = None
    memory_start_cmd: str | None = None
    memory_stop_cmd: str | None = None
    adapter_overrides: dict[str, Any] = field(default_factory=dict)


async def run(args: RunArgs) -> dict[str, Any]:
    from cawbase_content_engine.inference import (
        OUTPUT_SCHEMA_VERSION,
        PROMPT_VERSION,
        LlamaServerAdapter,
        LlamaServerConfig,
    )
    from cawbase_content_engine.inference.segmentation import plan_segments

    if args.split == "evaluacion" and args.thresholds is None:
        raise EvalError("--split evaluacion requires --thresholds (fixed before the formal run)")
    if _inside_repo(args.out):
        raise EvalError("--out must be outside the repository")
    if args.out.exists():
        raise EvalError("--out must not exist (one directory per run)")
    scope = expected_scope(args.bench, args.split, args.limit, args.long, args.protect)
    by_id = {c["id"]: c for c in args.bench.cases}
    cases = [by_id[i] for i in scope["case_ids"]]
    if not cases:
        raise EvalError(f"no cases in split {args.split!r}")
    if args.reps < 1:
        raise EvalError("--reps must be at least 1")
    conf = LlamaServerConfig(
        base_url=args.base_url,
        model_alias=args.model,
        api_key=args.api_key,
        model_version=args.model_version,
        **args.adapter_overrides,
    )
    adapter = LlamaServerAdapter(conf)
    if args.model not in await served_aliases(adapter):
        raise EvalError("the served alias does not match --model")
    args.out.mkdir(parents=True)
    # Recorded BEFORE any inference: what the run must produce and the thresholds it was started with. ``score``
    # verifies every repetition against this scope and gives a formal verdict only with these same thresholds.
    summary: dict[str, Any] = {
        "kind": "a09-2-evaluation",
        "state": "started",
        "split": args.split,
        "model": args.model,
        "model_version": args.model_version,
        "artifact": args.artifact,
        "adapter": {
            "configuration_id": adapter.descriptor.configuration_id,
            "prompt_version": PROMPT_VERSION,
            "output_schema_version": OUTPUT_SCHEMA_VERSION,
            "settings": {k: v for k, v in vars(conf).items() if k not in ("base_url", "api_key", "ssl_context")},
            "timeout_s": args.timeout_s,
        },
        "benchmark": {
            "pinned": args.bench.pinned,
            "hashes": args.bench.hashes,
            "cases": len(cases),
            "limit": args.limit,
        },
        "scope": scope,
        "thresholds_sha256": args.thresholds_sha256,
        "thresholds_approved": bool(args.thresholds and args.thresholds.get("approved_by_user") is True),
        "options": {"reps": args.reps, "long": args.long, "protect": args.protect},
        "operation": [],
        "memory": {},
        "evidence": "real endpoint" if args.bench.pinned else "NOT EVIDENCE: unpinned benchmark (tests/synthetic)",
    }
    _write_run(args.out, summary)
    longs = [compose_long(cases, seed) for seed in range(1, args.long + 1)]
    cuts = {
        d["id"]: [s.own_start for s in plan_segments(d["texto_canonico"], conf.max_segment_chars, conf.overlap_chars)][
            1:
        ]
        for d in longs
    }
    engine = await build_engine(f"sqlite+aiosqlite:///{args.out / 'eval.db'}", adapter, args.timeout_s, args.protect)
    reps: list[dict[str, Any]] = []
    memory: dict[str, Any] = {"start": _run_cmd(args.memory_start_cmd, args.out, "memory-start")}
    try:
        await build_profiles(engine, args.bench, {c["idioma"] for c in cases})
        ops = scoped_ops(engine)
        for r in range(1, args.reps + 1):
            before = await read_metrics(adapter)
            started = time.monotonic()
            preds = [await analyze_case(ops, c, ("classification", "detection")) for c in cases]
            wall = time.monotonic() - started
            after = await read_metrics(adapter)
            long_preds = [await analyze_case(ops, {**d, "categoria": None}, ("detection",)) for d in longs]
            prot = [await protect_case(engine, c) for c in cases] if args.protect else []
            write_jsonl(args.out / f"predictions-r{r}.jsonl", preds)
            write_jsonl(args.out / f"predictions-long-r{r}.jsonl", long_preds)
            write_jsonl(args.out / f"protection-r{r}.jsonl", prot)
            tokens = None
            if before and after:
                tokens = {k: after.get(k, 0) - before.get(k, 0) for k in after if k.endswith("_total")}
            reps.append(
                {
                    "rep": r,
                    "wall_s": wall,
                    "cases_per_min": len(cases) / wall * 60 if wall else None,
                    "server_counters_delta": tokens,
                    "tokens_per_s": (tokens or {}).get("llamacpp:tokens_predicted_total", 0) / wall
                    if tokens and wall
                    else None,
                }
            )
    finally:
        memory["stop"] = _run_cmd(args.memory_stop_cmd, args.out, "memory-stop")
        await engine.aclose()
    (args.out / "long-documents.json").write_text(
        json.dumps([{"id": d["id"], "cases": d["cases"], "cuts": cuts[d["id"]]} for d in longs], indent=1),
        encoding="utf-8",
    )
    _write_run(args.out, {**summary, "state": "finished", "operation": reps, "memory": memory})
    return score(args.bench, args.out, args.thresholds, args.thresholds_sha256, overlap=conf.overlap_chars)


def _write_run(out: Path, data: dict[str, Any]) -> None:
    (out / "run.json").write_text(json.dumps(data, indent=1, ensure_ascii=False), encoding="utf-8")


def write_jsonl(path: Path, rows: list[dict[str, Any]]) -> None:
    path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _rows(path: Path, expected: list[str], problems: list[str]) -> dict[str, dict[str, Any]]:
    """Rows of one repetition file keyed by id, checked against the expected ids of the recorded scope.

    A missing file or missing ids are appended to ``problems`` (the repetition is incomplete); an id outside the
    scope or a duplicated id is refused. Messages carry file names and counts, never texts.
    """
    if not path.is_file():
        if expected:
            problems.append(f"{path.name}: missing file")
        return {}
    allowed = set(expected)
    rows: dict[str, dict[str, Any]] = {}
    for row in read_jsonl(path):
        rid = row.get("id")
        if rid not in allowed:
            raise EvalError(f"{path.name}: an id outside the recorded scope")
        if rid in rows:
            raise EvalError(f"{path.name}: duplicated id")
        rows[rid] = row
    missing = len(allowed - rows.keys())
    if missing:
        problems.append(f"{path.name}: {missing} of {len(allowed)} expected ids missing")
    return rows


def score(
    bench: Benchmark,
    run_dir: Path,
    thresholds: dict[str, Any] | None,
    thresholds_sha: str | None,
    overlap: int | None = None,
) -> dict[str, Any]:
    """Metrics and verdict of a run directory.

    The expected case ids, languages, long documents and protection rows come from the benchmark and the scope
    recorded in ``run.json`` when the run started, never from the prediction files. Every repetition is checked:
    a missing file, case, language or long document makes it ``incomplete``; an id outside the recorded scope or a
    duplicated id is refused (``EvalError``). A formal verdict needs the thresholds recorded when the run started
    (same SHA-256), approved by the user, and the pinned benchmark; re-scoring with other thresholds is allowed but
    always ``preliminary:``, and the summary keeps the original SHA-256.
    """
    run_file = run_dir / "run.json"
    if not run_file.is_file():
        raise EvalError("run.json is missing: not a run directory")
    meta = json.loads(run_file.read_text(encoding="utf-8"))
    recorded = meta.get("scope")
    if not isinstance(recorded, dict):
        raise EvalError("run.json has no recorded scope (run started by an older version of this tool)")
    if meta["benchmark"].get("hashes") != bench.hashes:
        raise EvalError("the benchmark differs from the one recorded when the run started")
    exp = expected_scope(bench, recorded["split"], recorded["limit"], len(recorded["long_ids"]), recorded["protect"])
    if exp != recorded:
        raise EvalError("the benchmark does not reproduce the scope recorded when the run started")
    reps_expected = meta["options"]["reps"]
    extra = sorted(
        p.name
        for p in run_dir.glob("*-r*.jsonl")
        if p.stem.rsplit("-r", 1)[-1].isdigit() and not 1 <= int(p.stem.rsplit("-r", 1)[-1]) <= reps_expected
    )
    if extra:
        raise EvalError(f"repetition files outside the recorded repetitions: {', '.join(extra)}")

    overlap = overlap if overlap is not None else meta["adapter"]["settings"]["overlap_chars"]
    by_id = {c["id"]: c for c in bench.cases}
    cases = [by_id[i] for i in exp["case_ids"]]
    run_problems: list[str] = []
    if meta.get("state") != "finished":
        run_problems.append("run did not finish")
    long_file = run_dir / "long-documents.json"
    long_meta = json.loads(long_file.read_text(encoding="utf-8")) if long_file.is_file() else None
    if long_meta is None:
        if exp["long_ids"]:
            run_problems.append("long-documents.json: missing file")
        long_meta = []
    elif [m["id"] for m in long_meta] != exp["long_ids"]:
        raise EvalError("long-documents.json does not match the recorded long documents")
    longs_all = [compose_long(cases, int(i.split("-", 1)[1])) for i in exp["long_ids"]]
    cuts = {m["id"]: m["cuts"] for m in long_meta}

    recorded_sha = meta.get("thresholds_sha256")
    blockers = []
    if thresholds is not None and thresholds.get("approved_by_user") is not True:
        blockers.append("thresholds not approved by the user")
    if thresholds is not None and (recorded_sha is None or thresholds_sha != recorded_sha):
        blockers.append("thresholds differ from the ones recorded when the run started")
    if not (bench.pinned and meta["benchmark"].get("pinned")):
        blockers.append("benchmark not pinned")
    formal = not blockers

    per_rep = []
    for r in range(1, reps_expected + 1):
        problems = list(run_problems)
        preds = _rows(run_dir / f"predictions-r{r}.jsonl", exp["case_ids"], problems)
        long_preds = _rows(run_dir / f"predictions-long-r{r}.jsonl", exp["long_ids"], problems)
        prot = _rows(run_dir / f"protection-r{r}.jsonl", exp["case_ids"] if exp["protect"] else [], problems)
        seen_langs = {by_id[i]["idioma"] for i in preds}
        problems += [f"language {lang}: no predictions" for lang in exp["languages"] if lang not in seen_langs]
        op = next((o for o in meta.get("operation", []) if o["rep"] == r), None)
        if op is None:
            problems.append("operation record missing")
            op = {}
        per_lang = {}
        for lang in exp["languages"]:
            group = [c for c in cases if c["idioma"] == lang]
            m = case_metrics(group, preds, bench)
            lg = [d for d in longs_all if d["idioma"] == lang]
            m["largos"] = long_metrics(lg, long_preds, cuts, overlap) if lg else None
            m["proteccion_texto"] = protection_metrics(group, prot) if exp["protect"] else None
            m["operacion"] = {"cases_per_min": op.get("cases_per_min"), "tokens_per_s": op.get("tokens_per_s")}
            per_lang[lang] = m
        v = verdict(per_lang, thresholds, formal=formal, coverage=problems)
        per_rep.append({"rep": r, "per_language": per_lang, "verdict": v, "coverage": problems})
        (run_dir / f"metrics-r{r}.json").write_text(
            json.dumps(per_lang, indent=1, ensure_ascii=False), encoding="utf-8"
        )
    stripped = [
        [
            {k: v for k, v in p.items() if k != "latency_s"}
            for p in read_jsonl(run_dir / f"predictions-r{x['rep']}.jsonl")
        ]
        for x in per_rep
    ]
    summary = {
        **meta,
        # the SHA-256 recorded when the run started is evidence and is never replaced by a re-scoring
        "thresholds_sha256": recorded_sha,
        "scoring": {
            "thresholds_sha256": thresholds_sha,
            "matches_run_thresholds": thresholds is not None and thresholds_sha == recorded_sha,
            "formal": formal and thresholds is not None and thresholds.get("approved_by_user") is True,
            "formal_blockers": blockers,
        },
        "repetitions": [
            {"rep": p["rep"], "verdict": p["verdict"]["status"], "coverage": p["coverage"]} for p in per_rep
        ],
        "identical_repetitions": all(x == stripped[0] for x in stripped),
        "verdict": worst([p["verdict"]["status"] for p in per_rep]),
        "metrics": {p["rep"]: p["per_language"] for p in per_rep},
    }
    (run_dir / "summary.json").write_text(
        json.dumps(summary, indent=1, ensure_ascii=False, default=str), encoding="utf-8"
    )
    return summary


# --- CLI ------------------------------------------------------------------------------------------------------------


def _read_key(path: str | None) -> str | None:
    if not path:
        return None
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        if line.strip() and not line.strip().startswith("#"):
            return line.strip()
    raise EvalError("the key file has no key")


def _thresholds(path: str | None) -> tuple[dict[str, Any] | None, str | None]:
    if not path:
        return None, None
    p = Path(path)
    data = json.loads(p.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("metrics"), dict):
        raise EvalError("invalid thresholds file")
    return data, sha256(p)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="evaluate.py", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    sub = ap.add_subparsers(dest="cmd", required=True)
    inv = sub.add_parser("inventory", help="verify pinned hashes and print the inventory (no network)")
    inv.add_argument("--bench", required=True)
    inv.add_argument("--allow-unpinned", action="store_true", help="tests/synthetic only: the result is not evidence")
    rn = sub.add_parser("run", help="evaluate against a running llama-server endpoint")
    rn.add_argument("--bench", required=True)
    rn.add_argument("--allow-unpinned", action="store_true", help="tests/synthetic only: the result is not evidence")
    rn.add_argument("--split", required=True, choices=["calibracion", "evaluacion"])
    rn.add_argument("--base-url", required=True)
    rn.add_argument("--key-file")
    rn.add_argument("--model", required=True)
    rn.add_argument("--model-version")
    rn.add_argument("--artifact", help="model-record.json of the served file (A09-1)")
    rn.add_argument("--thresholds")
    rn.add_argument("--out", required=True)
    rn.add_argument("--reps", type=int, default=1)
    rn.add_argument("--timeout", type=float, default=180.0)
    rn.add_argument("--long", type=int, default=0)
    rn.add_argument("--protect", action="store_true")
    rn.add_argument("--limit", type=int)
    rn.add_argument("--memory-start-cmd")
    rn.add_argument("--memory-stop-cmd")
    rn.add_argument(
        "--adapter-setting", action="append", default=[], metavar="NAME=INT", help="LlamaServerConfig override"
    )
    sc = sub.add_parser("score", help="recompute metrics and verdict of an existing run directory (no network)")
    sc.add_argument("--bench", required=True)
    sc.add_argument("--allow-unpinned", action="store_true")
    sc.add_argument("--run-dir", required=True)
    sc.add_argument("--thresholds")
    a = ap.parse_args(argv)
    try:
        bench = load_benchmark(a.bench, allow_unpinned=a.allow_unpinned)
        if a.cmd == "inventory":
            print(json.dumps(inventory(bench), indent=1, ensure_ascii=False))
            return 0
        thresholds, tsha = _thresholds(a.thresholds)
        if a.cmd == "score":
            s = score(bench, Path(a.run_dir), thresholds, tsha)
            print(
                json.dumps(
                    {"verdict": s["verdict"], "repetitions": s["repetitions"], "scoring": s["scoring"]}, indent=1
                )
            )
            return 0 if s["verdict"] in ("pass", "preliminary:pass") else 1
        overrides = {}
        for item in a.adapter_setting:
            name, _, value = item.partition("=")
            overrides[name] = value.lower() == "true" if value.lower() in ("true", "false") else int(value)
        args = RunArgs(
            bench=bench,
            split=a.split,
            base_url=a.base_url,
            api_key=_read_key(a.key_file),
            model=a.model,
            model_version=a.model_version,
            out=Path(a.out).resolve(),
            reps=a.reps,
            timeout_s=a.timeout,
            long=a.long,
            protect=a.protect,
            limit=a.limit,
            artifact=json.loads(Path(a.artifact).read_text(encoding="utf-8")) if a.artifact else None,
            thresholds=thresholds,
            thresholds_sha256=tsha,
            memory_start_cmd=a.memory_start_cmd,
            memory_stop_cmd=a.memory_stop_cmd,
            adapter_overrides=overrides,
        )
        s = asyncio.run(run(args))
    except EvalError as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2
    print(json.dumps({"verdict": s["verdict"], "repetitions": s["repetitions"], "out": str(args.out)}, indent=1))
    return 0 if s["verdict"] in ("pass", "preliminary:pass") else 1


if __name__ == "__main__":
    sys.exit(main())
