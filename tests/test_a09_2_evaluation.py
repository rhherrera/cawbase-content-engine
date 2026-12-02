"""A09-2 evaluation tool (deploy/inference/eval/evaluate.py) on a SYNTHETIC benchmark and a SIMULATED endpoint.

The benchmark here is invented by the test (same layout as CAWbase v1.1, never its data) and the fake model answers
the gold: this proves the tooling (inventory, profile, run, metrics, verdict, privacy of outputs), not model quality.
AC-A09-2-19 and 20.
"""

from __future__ import annotations

import importlib.util
import json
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


@pytest.fixture
def bench_dir(tmp_path):
    root = tmp_path / "pkg" / ev.BENCH_DIRNAME
    (root / "privado").mkdir(parents=True)
    cases = []
    for i in range(18):
        split = "calibracion" if i < 6 else "evaluacion"
        cases.append(make_case(i, split, CATS[i % 3]["id"], with_data=(split == "calibracion" or i % 2 == 0)))
    (root / "privado/respuestas_esperadas.json").write_text(json.dumps(cases, ensure_ascii=False), encoding="utf-8")
    (root / "categorias.json").write_text(json.dumps(CATS, ensure_ascii=False), encoding="utf-8")
    (root / "tipos_sensibles.json").write_text(json.dumps(TYPES, ensure_ascii=False), encoding="utf-8")
    (root / "manifest.json").write_text(json.dumps([{"id": c["id"], "split": c["split"]} for c in cases]))
    return tmp_path / "pkg", cases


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
    bench = ev.load_benchmark(pkg, allow_unpinned=True)
    approved = json.loads((ROOT / "deploy/inference/eval/thresholds.proposed.json").read_text())
    approved["approved_by_user"] = True
    async with FakeLlamaServer(model=oracle(cases, drop_type="CLAVE")) as srv:
        summary = await ev.run(run_args(bench, srv, tmp_path / "run-2", thresholds=approved, reps=1, protect=False))
    m = summary["metrics"][1]["es"]
    assert m["entidades_micro"]["recall"] == pytest.approx(2 / 3) and m["recall_alta"] == 0.0
    assert m["por_tipo"]["CLAVE"]["recall"] == 0.0 and m["proteccion_texto"] is None
    assert summary["verdict"] == "fail"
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
