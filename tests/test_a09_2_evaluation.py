"""A09-2 evaluation tool (deploy/inference/eval/evaluate.py) on a SYNTHETIC benchmark and a SIMULATED endpoint.

The benchmark here is invented by the test (same layout as CAWbase v1.1, never its data) and the fake model answers
the gold: this proves the tooling (inventory, profile, run, metrics, verdict, privacy of outputs), not model quality.
AC-A09-2-19 and 20.
"""

from __future__ import annotations

import importlib.util
import json
import shutil
import sys
from pathlib import Path

import pytest

from .a09_2_fake_server import Completion, FakeLlamaServer

ROOT = Path(__file__).resolve().parent.parent
SPEC = importlib.util.spec_from_file_location("a09_2_evaluate", ROOT / "deploy/inference/eval/evaluate.py")
ev = importlib.util.module_from_spec(SPEC)
sys.modules["a09_2_evaluate"] = ev
SPEC.loader.exec_module(ev)

ALIAS = "qwen3.6-27b-q8_0"
CATS = [
    {"id": "SALUD", "nombre": "Salud", "definicion": "Atención clínica sintética."},
    {"id": "FINANZAS", "nombre": "Finanzas", "definicion": "Dinero sintético."},
    {"id": "GENERAL", "nombre": "General", "definicion": "Residual."},
]
TYPES = {
    "PERSONA": {"nivel": "personal", "definicion": "Nombre de una persona inventada."},
    "EMAIL_PERSONAL": {"nivel": "personal", "definicion": "Correo inventado."},
    "CLAVE": {"nivel": "alta", "definicion": "Contraseña inventada."},
}


def make_case(i: int, split: str, cat: str, with_data: bool) -> dict:
    name, mail, key = f"Persona{i} Inventada", f"p{i}@example.test", f"Clave-{i}-NoReal"
    if with_data:
        text = f"Caso {i} de {cat.lower()}: {name} escribe desde {mail} y deja la clave {key} para el trámite."
        ents = [("PERSONA", name), ("EMAIL_PERSONAL", mail), ("CLAVE", key)]
    else:
        text = f"Caso {i} de {cat.lower()}: nota general sin datos personales sobre el trámite número {i}."
        ents = []
    return {
        "id": f"S{i:03d}",
        "split": split,
        "archivo": f"S{i:03d}.txt",
        "sha256": "0" * 64,
        "categoria": cat,
        "sensibilidad": "alta" if ents else "ninguna",
        "contiene_sensibles": bool(ents),
        "texto_canonico": text,
        "entidades": [{"tipo": t, "valor": v, "inicio": text.index(v), "fin": text.index(v) + len(v)} for t, v in ents],
    }


def write_bench(base: Path, en_ids: tuple[str, ...] = ()):
    root = base / "pkg" / ev.BENCH_DIRNAME
    (root / "privado").mkdir(parents=True)
    cases = []
    for i in range(18):
        split = "calibracion" if i < 6 else "evaluacion"
        cases.append(make_case(i, split, CATS[i % 3]["id"], with_data=(split == "calibracion" or i % 2 == 0)))
        if cases[-1]["id"] in en_ids:
            cases[-1]["idioma"] = "en"
    (root / "privado/respuestas_esperadas.json").write_text(json.dumps(cases, ensure_ascii=False), encoding="utf-8")
    (root / "categorias.json").write_text(json.dumps(CATS, ensure_ascii=False), encoding="utf-8")
    (root / "tipos_sensibles.json").write_text(json.dumps(TYPES, ensure_ascii=False), encoding="utf-8")
    (root / "manifest.json").write_text(json.dumps([{"id": c["id"], "split": c["split"]} for c in cases]))
    return base / "pkg", cases


@pytest.fixture
def bench_dir(tmp_path):
    return write_bench(tmp_path)


PROPOSED = ROOT / "deploy/inference/eval/thresholds.proposed.json"


def thresholds_file(tmp_path: Path, name: str, *, approved: bool, **metric_changes):
    """A thresholds file outside the repository (as the operator keeps the approved one) and its SHA-256."""
    data = json.loads(PROPOSED.read_text(encoding="utf-8"))
    data["approved_by_user"] = approved
    data["metrics"].update(metric_changes)
    path = tmp_path / name
    path.write_text(json.dumps(data), encoding="utf-8")
    return ev._thresholds(str(path)) + (path,)


def pinned(bench):
    """Simulates the operator's pinned package: the synthetic benchmark cannot match the real SHA-256."""
    bench.pinned = True
    return bench


def oracle(cases, *, drop_type: str | None = None):
    """A fake model that answers the synthetic gold (or misses one type)."""
    values = {e["valor"]: e["tipo"].lower() for c in cases for e in c["entidades"] if e["tipo"] != drop_type}
    cat_of = {c["texto_canonico"]: c["categoria"].lower() for c in cases}

    def fn(call):
        doc = call.user["document"]
        props = call.schema["properties"]
        out = {}
        if "classification" in props:
            ids = list(props["classification"]["properties"]["scores"]["properties"])
            gold = cat_of.get(doc)
            out["classification"] = {"scores": {i: (95 if i == gold else 5) for i in ids}}
        if "detection" in props:
            out["detection"] = {"findings": [{"type_id": t, "text": v} for v, t in values.items() if v in doc]}
        return Completion(content=out)

    return fn


SMALL_SEGMENTS = {"max_segment_chars": 1000, "min_segment_chars": 200, "overlap_chars": 100}


def run_args(bench, srv, out, **kw):
    thresholds, tsha = ev._thresholds(str(ROOT / "deploy/inference/eval/thresholds.proposed.json"))
    base = dict(
        bench=bench,
        split="evaluacion",
        base_url=srv.url,
        api_key=srv.api_key,
        model=ALIAS,
        model_version="sha256-test",
        out=out,
        reps=2,
        timeout_s=10.0,
        long=2,
        protect=True,
        thresholds=thresholds,
        thresholds_sha256=tsha,
        adapter_overrides=dict(SMALL_SEGMENTS),
    )
    base.update(kw)
    return ev.RunArgs(**base)


def test_inventory_refuses_unpinned_files_and_reports_counts(bench_dir, capsys):
    pkg, _ = bench_dir
    assert ev.main(["inventory", "--bench", str(pkg)]) == 2
    assert "pinned SHA-256" in capsys.readouterr().err
    assert ev.main(["inventory", "--bench", str(pkg), "--allow-unpinned"]) == 0
    inv = json.loads(capsys.readouterr().out)
    assert inv["pinned"] is False and inv["categories"] == 3 and inv["types"] == 3
    assert inv["splits"]["calibracion"]["cases"] == 6 and inv["splits"]["evaluacion"]["negatives"] == 6


async def test_run_with_a_perfect_simulated_model(bench_dir, tmp_path):
    pkg, cases = bench_dir
    bench = ev.load_benchmark(pkg, allow_unpinned=True)
    out = tmp_path / "run-1"
    async with FakeLlamaServer(model=oracle(cases)) as srv:
        summary = await ev.run(run_args(bench, srv, out))
    m = summary["metrics"][1]["es"]
    assert m["validez"] == 1.0 and m["accuracy_categoria"] == 1.0 and m["macro_f1_categoria"] == 1.0
    assert m["entidades_micro"]["recall"] == 1.0 and m["entidades_micro"]["precision"] == 1.0
    assert m["recall_alta"] == 1.0 and m["cobertura_proteccion"] == 1.0
    assert m["posiciones_validas"] == 1.0 and m["posiciones_exactas"] == 1.0
    assert m["negativos_con_fp"] == 0 and m["negativos_limpios"] == 6
    assert m["largos"]["documents"] == 2 and m["largos"]["recall_spans"] == 1.0
    assert m["largos"]["entidades_cerca_de_cortes"] > 0 and m["largos"]["recall_cerca_de_cortes"] == 1.0
    assert m["proteccion_texto"]["ida_y_vuelta_exacta"] == 1.0 and m["proteccion_texto"]["valores_gold_en_claro"] == 0
    assert m["latencia"]["p95_s"] is not None and summary["operation"][0]["tokens_per_s"] is not None
    # proposed (not approved) thresholds: never a formal verdict
    assert summary["verdict"] == "preliminary:pass" and summary["identical_repetitions"] is True
    assert summary["evidence"].startswith("NOT EVIDENCE") and summary["adapter"]["prompt_version"] == "cce-prompt-1"
    assert "api_key" not in json.dumps(summary["adapter"]) and srv.api_key not in (out / "summary.json").read_text()
    # predictions carry ids and offsets, never texts or values
    for f in out.glob("predictions*.jsonl"):
        raw = f.read_text(encoding="utf-8")
        assert not any(e["valor"] in raw for c in cases for e in c["entidades"])
        assert not any(c["texto_canonico"][:20] in raw for c in cases)
    # offline re-scoring gives the same verdict
    again = ev.score(bench, out, *ev._thresholds(str(ROOT / "deploy/inference/eval/thresholds.proposed.json")))
    assert again["verdict"] == "preliminary:pass" and again["metrics"][1]["es"] == summary["metrics"][1]["es"]


async def test_run_with_approved_thresholds_and_a_model_that_misses_a_type(bench_dir, tmp_path):
    pkg, cases = bench_dir
    bench = pinned(ev.load_benchmark(pkg, allow_unpinned=True))
    approved, asha, _ = thresholds_file(tmp_path, "approved.json", approved=True)
    async with FakeLlamaServer(model=oracle(cases, drop_type="CLAVE")) as srv:
        summary = await ev.run(
            run_args(bench, srv, tmp_path / "run-2", thresholds=approved, thresholds_sha256=asha, reps=1, protect=False)
        )
    m = summary["metrics"][1]["es"]
    assert m["entidades_micro"]["recall"] == pytest.approx(2 / 3) and m["recall_alta"] == 0.0
    assert m["por_tipo"]["CLAVE"]["recall"] == 0.0 and m["proteccion_texto"] is None
    assert summary["verdict"] == "fail" and summary["scoring"]["formal"] is True
    # the same run scored against the unpinned (synthetic) package is never formal
    bench.pinned = False
    again = ev.score(bench, tmp_path / "run-2", approved, asha)
    assert again["verdict"] == "preliminary:fail" and "benchmark not pinned" in again["scoring"]["formal_blockers"]
    failed = {
        c["metric"] for r in [summary] for c in ev.verdict({"es": m}, approved)["checks"] if c["status"] == "fail"
    }
    assert {"entidades_micro.recall", "recall_alta", "cobertura_proteccion"} <= failed


async def test_errors_are_recorded_by_code(bench_dir, tmp_path):
    pkg, cases = bench_dir
    bench = ev.load_benchmark(pkg, allow_unpinned=True)
    async with FakeLlamaServer(model=lambda c: Completion(content="no es JSON")) as srv:
        summary = await ev.run(run_args(bench, srv, tmp_path / "run-3", reps=1, long=0, protect=False))
    m = summary["metrics"][1]["es"]
    assert m["validez"] == 0.0 and m["errores"] == {"inference_output_invalid": 12}
    assert m["entidades_micro"]["tp"] == 0 and summary["verdict"] == "preliminary:fail"


async def test_run_refusals(bench_dir, tmp_path):
    pkg, cases = bench_dir
    bench = ev.load_benchmark(pkg, allow_unpinned=True)
    async with FakeLlamaServer(model=oracle(cases)) as srv:
        with pytest.raises(ev.EvalError, match="requires --thresholds"):
            await ev.run(run_args(bench, srv, tmp_path / "x", thresholds=None))
        with pytest.raises(ev.EvalError, match="outside the repository"):
            await ev.run(run_args(bench, srv, ROOT / "should-not-exist", split="calibracion", thresholds=None))
        (tmp_path / "exists").mkdir()
        with pytest.raises(ev.EvalError, match="must not exist"):
            await ev.run(run_args(bench, srv, tmp_path / "exists"))
        with pytest.raises(ev.EvalError, match="served alias"):
            await ev.run(run_args(bench, srv, tmp_path / "y", model="another-model"))
    assert not (ROOT / "should-not-exist").exists()


async def test_calibration_split_and_memory_commands(bench_dir, tmp_path):
    pkg, cases = bench_dir
    bench = ev.load_benchmark(pkg, allow_unpinned=True)
    cmd = f'{sys.executable} -c "print(1); print(\'{{\\"status\\": \\"measured\\"}}\')"'
    async with FakeLlamaServer(model=oracle(cases)) as srv:
        summary = await ev.run(
            run_args(
                bench,
                srv,
                tmp_path / "cal",
                split="calibracion",
                thresholds=None,
                reps=1,
                long=0,
                protect=False,
                memory_start_cmd=cmd,
                memory_stop_cmd=cmd,
            )
        )
    assert summary["verdict"] == "no_thresholds" and summary["benchmark"]["cases"] == 6
    assert summary["memory"]["stop"]["status"] == "ok" and summary["memory"]["stop"]["summary"] == {
        "status": "measured"
    }


def test_compose_long_shifts_gold_offsets(bench_dir):
    pkg, cases = bench_dir
    bench = ev.load_benchmark(pkg, allow_unpinned=True)
    doc = ev.compose_long(bench.split("evaluacion"), 3)
    text = doc["texto_canonico"]
    assert len(text) <= ev.MAX_DOC_CHARS and len(doc["cases"]) == 12
    assert all(text[e["inicio"] : e["fin"]] == e["valor"] for e in doc["entidades"])
    assert ev.compose_long(bench.split("evaluacion"), 3) == doc  # deterministic


def test_verdict_and_worst():
    t = {"approved_by_user": True, "metrics": {"validez": {"min": 0.9}, "errores.inference_timeout": {"max": 0}}}
    ok = {"es": {"validez": 0.95, "errores": {}}}
    assert ev.verdict(ok, t)["status"] == "pass"
    assert ev.verdict({"es": {"validez": 0.5, "errores": {}}}, t)["status"] == "fail"
    assert ev.verdict({"es": {"errores": {}}}, t)["status"] == "incomplete"
    assert ev.verdict(ok, {**t, "approved_by_user": False})["status"] == "preliminary:pass"
    assert ev.verdict(ok, t, formal=False)["status"] == "preliminary:pass"
    assert (
        ev.verdict({"es": {"validez": 0.5, "errores": {}}}, t, coverage=["x: missing file"])["status"] == "incomplete"
    )
    assert ev.verdict(ok, None, coverage=["x: missing file"])["status"] == "incomplete"
    assert ev.worst(["pass", "fail"]) == "fail" and ev.worst(["preliminary:pass", "preliminary:incomplete"]) == (
        "preliminary:incomplete"
    )


def test_cli_run_end_to_end(bench_dir, tmp_path, capsys):
    """The documented command (``evaluate.py run …``) with a key file, overrides and the proposed thresholds."""
    import asyncio
    import threading

    pkg, cases = bench_dir
    ready = threading.Event()
    stop: dict = {}

    def serve():
        loop = asyncio.new_event_loop()
        srv = FakeLlamaServer(model=oracle(cases))
        loop.run_until_complete(srv.start())
        stop.update(loop=loop, srv=srv)
        ready.set()
        loop.run_forever()
        loop.run_until_complete(srv.stop())
        loop.close()

    t = threading.Thread(target=serve, daemon=True)
    t.start()
    assert ready.wait(5)
    try:
        key = tmp_path / "api-key"
        key.write_text("# operator key\n" + stop["srv"].api_key + "\n")
        argv = [
            "run",
            "--bench",
            str(pkg),
            "--allow-unpinned",
            "--split",
            "evaluacion",
            "--base-url",
            stop["srv"].url,
            "--key-file",
            str(key),
            "--model",
            ALIAS,
            "--model-version",
            "sha256-test",
            "--thresholds",
            str(ROOT / "deploy/inference/eval/thresholds.proposed.json"),
            "--out",
            str(tmp_path / "cli"),
            "--protect",
            "--reps",
            "1",
            "--long",
            "1",
            "--timeout",
            "10",
            "--adapter-setting",
            "max_segment_chars=1000",
            "--adapter-setting",
            "min_segment_chars=200",
            "--adapter-setting",
            "overlap_chars=100",
        ]
        assert ev.main(argv) == 0
        out = json.loads(capsys.readouterr().out)
        assert out["verdict"] == "preliminary:pass"
        summary = json.loads((tmp_path / "cli" / "summary.json").read_text())
        assert summary["thresholds_sha256"] and summary["adapter"]["settings"]["max_segment_chars"] == 1000
        assert "operator key" not in (tmp_path / "cli" / "summary.json").read_text()
    finally:
        stop["loop"].call_soon_threadsafe(stop["loop"].stop)
        t.join(5)


# --- score: expected predictions and recorded thresholds (regressions) ------------------------------------------------


def variant(src: Path, dst: Path, mutate) -> Path:
    """A copy of a finished run directory with one defect introduced by ``mutate(dir)``."""
    shutil.copytree(src, dst)
    mutate(dst)
    return dst


def drop_lines(path: Path, keep) -> None:
    lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
    path.write_text("".join(line for i, line in enumerate(lines) if keep(i)), encoding="utf-8")


def set_run(path: Path, **changes) -> None:
    meta = json.loads((path / "run.json").read_text(encoding="utf-8"))
    for k, v in changes.items():
        if v is None:
            meta.pop(k, None)
        else:
            meta[k] = v
    (path / "run.json").write_text(json.dumps(meta), encoding="utf-8")


async def test_score_verifies_every_expected_prediction(bench_dir, tmp_path):
    """Empty, partial and complete runs: only a complete one can pass; foreign or duplicated ids are refused."""
    pkg, cases = bench_dir
    bench = pinned(ev.load_benchmark(pkg, allow_unpinned=True))
    approved, asha, apath = thresholds_file(tmp_path, "approved.json", approved=True)
    full = tmp_path / "full"
    async with FakeLlamaServer(model=oracle(cases)) as srv:
        summary = await ev.run(run_args(bench, srv, full, thresholds=approved, thresholds_sha256=asha, long=1))
    assert summary["verdict"] == "pass" and summary["scoring"]["formal"] is True
    assert all(r["coverage"] == [] for r in summary["repetitions"])
    assert summary["scope"]["case_ids"] == [c["id"] for c in bench.split("evaluacion")]

    def rescore(d: Path):
        return ev.score(bench, d, approved, asha)

    incomplete = {
        "empty": lambda d: [(d / f"predictions-r{r}.jsonl").write_text("") for r in (1, 2)],
        "missing-file": lambda d: (d / "predictions-r2.jsonl").unlink(),
        "partial-cases": lambda d: drop_lines(d / "predictions-r1.jsonl", lambda i: i != 3),
        "partial-protection": lambda d: drop_lines(d / "protection-r2.jsonl", lambda i: i > 0),
        "missing-long": lambda d: (d / "predictions-long-r1.jsonl").unlink(),
        "missing-long-meta": lambda d: (d / "long-documents.json").unlink(),
        "not-finished": lambda d: set_run(d, state="started"),
    }
    for name, mutate in incomplete.items():
        s = rescore(variant(full, tmp_path / name, mutate))
        assert s["verdict"] == "incomplete", name
        assert any(r["coverage"] for r in s["repetitions"]), name
    empty = rescore(tmp_path / "empty")
    assert all("predictions-r" in " ".join(r["coverage"]) for r in empty["repetitions"])
    assert ev.main(["score", "--bench", str(pkg), "--allow-unpinned", "--run-dir", str(tmp_path / "empty")]) == 1

    def foreign(d: Path):
        with (d / "predictions-r1.jsonl").open("a", encoding="utf-8") as f:
            f.write(json.dumps({"id": "X999", "status": "completed"}) + "\n")

    def calibration_id(d: Path):
        with (d / "predictions-r2.jsonl").open("a", encoding="utf-8") as f:
            f.write(json.dumps({"id": bench.split("calibracion")[0]["id"], "status": "completed"}) + "\n")

    def duplicated(d: Path):
        first = (d / "predictions-r1.jsonl").read_text(encoding="utf-8").splitlines()[0]
        with (d / "predictions-r1.jsonl").open("a", encoding="utf-8") as f:
            f.write(first + "\n")

    refused = {
        "foreign": (foreign, "outside the recorded scope"),
        "other-split": (calibration_id, "outside the recorded scope"),
        "duplicated": (duplicated, "duplicated id"),
        "extra-rep": (lambda d: shutil.copy(d / "predictions-r1.jsonl", d / "predictions-r3.jsonl"), "outside the"),
        "no-scope": (lambda d: set_run(d, scope=None), "no recorded scope"),
        "other-scope": (lambda d: set_run(d, scope={**summary["scope"], "case_ids": ["S006"]}), "reproduce the scope"),
    }
    for name, (mutate, match) in refused.items():
        with pytest.raises(ev.EvalError, match=match):
            rescore(variant(full, tmp_path / name, mutate))


async def test_score_requires_every_expected_language(tmp_path):
    pkg, cases = write_bench(tmp_path, en_ids=("S004", "S005"))
    bench = ev.load_benchmark(pkg, allow_unpinned=True)
    out = tmp_path / "cal"
    async with FakeLlamaServer(model=oracle(cases)) as srv:
        args = run_args(bench, srv, out, split="calibracion", thresholds=None, reps=1, long=0, protect=False)
        summary = await ev.run(args)
    assert summary["scope"]["languages"] == ["en", "es"] and set(summary["metrics"][1]) == {"en", "es"}
    assert summary["verdict"] == "no_thresholds"
    english = {"S004", "S005"}
    d = variant(
        out,
        tmp_path / "no-en",
        lambda d: drop_lines(
            d / "predictions-r1.jsonl",
            lambda i: json.loads((out / "predictions-r1.jsonl").read_text().splitlines()[i])["id"] not in english,
        ),
    )
    s = ev.score(bench, d, None, None)
    assert s["verdict"] == "incomplete" and "language en: no predictions" in s["repetitions"][0]["coverage"]


async def test_score_formal_verdict_only_with_the_thresholds_recorded_at_start(bench_dir, tmp_path):
    """Regression: re-scoring with other thresholds (even approved ones) is preliminary and keeps the original hash."""
    pkg, cases = bench_dir
    bench = pinned(ev.load_benchmark(pkg, allow_unpinned=True))
    approved, asha, _ = thresholds_file(tmp_path, "approved.json", approved=True)
    other, osha, opath = thresholds_file(tmp_path, "other.json", approved=True, validez={"min": 0.5})
    assert osha != asha
    out = tmp_path / "run"
    async with FakeLlamaServer(model=oracle(cases)) as srv:
        summary = await ev.run(run_args(bench, srv, out, thresholds=approved, thresholds_sha256=asha, reps=1))
    assert summary["verdict"] == "pass" and summary["thresholds_sha256"] == asha
    started = json.loads((out / "run.json").read_text())
    assert started["thresholds_sha256"] == asha and started["scope"]["case_ids"]

    s = ev.score(bench, out, other, osha)
    assert s["verdict"] == "preliminary:pass"
    assert s["thresholds_sha256"] == asha and s["scoring"]["thresholds_sha256"] == osha
    assert s["scoring"]["matches_run_thresholds"] is False and s["scoring"]["formal"] is False
    assert "thresholds differ from the ones recorded when the run started" in s["scoring"]["formal_blockers"]
    on_disk = json.loads((out / "summary.json").read_text())
    assert on_disk["thresholds_sha256"] == asha and on_disk["verdict"] == "preliminary:pass"
    # the same content under another hash is still not the recorded file
    assert ev.score(bench, out, approved, osha)["verdict"] == "preliminary:pass"
    # the CLI path computes the hash from the file
    assert (
        ev.main(["score", "--bench", str(pkg), "--allow-unpinned", "--run-dir", str(out), "--thresholds", str(opath)])
        == 0
    )
    assert json.loads((out / "summary.json").read_text())["verdict"] == "preliminary:pass"
    # the recorded thresholds give the formal verdict back; no thresholds gives none
    assert ev.score(bench, out, approved, asha)["verdict"] == "pass"
    none = ev.score(bench, out, None, None)
    assert none["verdict"] == "no_thresholds" and none["thresholds_sha256"] == asha

    # a run started WITHOUT thresholds can never become formal afterwards
    cal = tmp_path / "cal"
    async with FakeLlamaServer(model=oracle(cases)) as srv:
        await ev.run(run_args(bench, srv, cal, split="calibracion", thresholds=None, thresholds_sha256=None, reps=1))
    late = ev.score(bench, cal, approved, asha)
    assert late["verdict"].startswith("preliminary:") and late["thresholds_sha256"] is None
