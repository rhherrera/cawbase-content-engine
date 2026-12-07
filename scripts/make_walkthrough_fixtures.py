"""Write the SYNTHETIC inputs of ``scripts/release_walkthrough.py`` into a directory (A10, AC-A10-11).

    uv run python scripts/make_walkthrough_fixtures.py OUT_DIR

Run from the repository (it reuses the test builders): a DOCX written by hand with the A07 builder (fictitious
values; the expected text is known by construction), the native PDF ``L1`` of the A08 corpus and its authored
occurrences (manifest 2B, template T1), and ``findings.json`` with the occurrences the simulator must report. No
real data, no network.
"""

from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from tests.a07_fixtures import MAIL, NAME, Doc, p, r  # noqa: E402

#: the A08 manifest types mapped onto the walkthrough profile (the redacted ones become ``password``)
TYPE_MAP = {"personal_data": "personal_data", "government_id": "password", "salary_compensation": "password"}


def main(out: Path) -> int:
    out.mkdir(parents=True, exist_ok=True)
    doc = Doc(
        body=[
            p(r("Contactar a An"), r("a Ej", "<w:b/>"), r(f"emplo ({MAIL}).")),
            p(r("Clave de acceso: EjemploNoReal-123.")),
        ],
        headers={"default": [p(r(f"Encabezado {NAME}"))]},
        core={"dc:title": "Informe sintetico", "dc:creator": "Autor Sintetico"},
    )
    (out / "walkthrough.docx").write_bytes(doc.build())
    shutil.copy(ROOT / "tests" / "fixtures" / "a08" / "L1.pdf", out / "walkthrough.pdf")
    manifest = json.loads((ROOT / "tests" / "fixtures" / "a08" / "manifest-2b.json").read_text(encoding="utf-8"))
    pdf = []
    for s in manifest["occurrences"]["T1"]["selected"]:
        v = manifest["values"][s["value_id"]]
        pdf.append(
            {
                "unit": s["page"] - 1,
                "value": v["value"],
                "type_id": TYPE_MAP[v["type_id"]],
                "left": s["left_context"],
                "right": s["right_context"],
            }
        )
    findings = {
        "docx": [
            {"value": NAME, "type_id": "personal_data", "left": "Contactar a", "right": "("},
            {"value": MAIL, "type_id": "personal_data", "left": "(", "right": ")"},
            {"value": "EjemploNoReal-123", "type_id": "password", "left": "acceso:", "right": "."},
            {"value": NAME, "type_id": "personal_data", "left": "Encabezado", "right": ""},
        ],
        "pdf": pdf,
    }
    (out / "findings.json").write_text(json.dumps(findings, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    print(f"wrote walkthrough.docx, walkthrough.pdf and findings.json to {out}")
    return 0


if __name__ == "__main__":
    if len(sys.argv) != 2:
        print("usage: make_walkthrough_fixtures.py OUT_DIR", file=sys.stderr)
        raise SystemExit(2)
    raise SystemExit(main(Path(sys.argv[1])))
