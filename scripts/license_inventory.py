"""License inventory of what a package manager installs with each install profile (A10, AC-A10-06, E-A10-08).

    uv run python scripts/license_inventory.py WHEEL OUT.json

For each profile (B01 profiles, SQLite, HTTP and everything) it creates a disposable virtual environment, installs the
WHEEL with that profile's extras (resolved by uv from the index, as an operator would), and records for every
installed distribution: name, version, the declared license (``License-Expression`` or ``License`` or the license
classifiers), the license files shipped in its ``.dist-info`` and the bundled native libraries (``*.libs``,
``*.dylibs`` directories or shared objects inside the package). Nothing is redistributed by this repository except the
engine's own wheel/sdist: everything listed here is **installed by the package manager** from its own source.

Exit 1 if a distribution declares no license at all (needs a manual review).
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

PROFILES = {
    "base": "",
    "api_lambda": "postgres",
    "worker": "postgres,documents,protection",
    "deploy_task": "postgres,migrations",
    "http_service": "http,postgres",
    "single_node_sqlite": "sqlite,migrations",
    "all": "postgres,sqlite,migrations,http,documents,protection",
}

PROBE = r"""
import json, sys
from importlib import metadata
from pathlib import Path
out = []
for d in sorted(metadata.distributions(), key=lambda d: d.metadata["Name"].lower()):
    m = d.metadata
    name = m["Name"]
    if name.lower() in ("pip", "setuptools", "wheel"):
        continue
    files = [str(f) for f in (d.files or [])]
    lic_files = sorted({f.split("/", 1)[1] for f in files if ".dist-info/" in f and ("licen" in f.lower() or "notice" in f.lower() or "copying" in f.lower() or "/licenses/" in f)})
    def native(f):
        return any(p.endswith((".libs", ".dylibs")) for p in f.split("/")[:-1])
    native_dirs = sorted({"/".join(p for p in f.split("/")[:-1]) for f in files if native(f)})
    shared = sorted({Path(f).name for f in files if native(f)})
    out.append({
        "name": name,
        "version": m["Version"],
        "license_expression": m.get("License-Expression"),
        "license": (m.get("License") or "").strip().splitlines()[0][:120] if m.get("License") else None,
        "license_classifiers": [c for c in (m.get_all("Classifier") or []) if c.startswith("License ::")],
        "license_files": lic_files,
        "bundled_native_libraries": shared,
        "bundled_native_dirs": native_dirs,
    })
print(json.dumps(out))
"""


def main() -> int:
    wheel, out_path = Path(sys.argv[1]).resolve(), Path(sys.argv[2])
    uv = shutil.which("uv") or "uv"
    report: dict[str, object] = {"wheel": wheel.name, "profiles": {}}
    unknown: set[str] = set()
    with tempfile.TemporaryDirectory(prefix="cce-licenses-") as tmp:
        for profile, extras in PROFILES.items():
            venv = Path(tmp) / profile
            subprocess.run([uv, "venv", "-q", "--python", "3.13", str(venv)], check=True)
            py = venv / "bin" / "python"
            spec = f"cawbase-content-engine[{extras}] @ {wheel.as_uri()}" if extras else str(wheel)
            subprocess.run([uv, "pip", "install", "-q", "--python", str(py), spec], check=True)
            dists = json.loads(
                subprocess.run([str(py), "-c", PROBE], check=True, capture_output=True, text=True).stdout
            )
            for d in dists:
                if not (d["license_expression"] or d["license"] or d["license_classifiers"]):
                    unknown.add(d["name"])
            report["profiles"][profile] = {"extras": extras, "distributions": dists}  # type: ignore[index]
    union: dict[str, dict] = {}
    for prof in report["profiles"].values():  # type: ignore[attr-defined]
        for d in prof["distributions"]:
            union.setdefault(d["name"], d)
    report["union"] = sorted(union.values(), key=lambda d: d["name"].lower())
    report["undeclared"] = sorted(unknown)
    out_path.write_text(json.dumps(report, indent=1) + "\n", encoding="utf-8")
    for d in report["union"]:  # type: ignore[attr-defined]
        lic = (
            d["license_expression"] or d["license"] or "; ".join(c.split(" :: ")[-1] for c in d["license_classifiers"])
        )
        native = f"  [native: {', '.join(d['bundled_native_libraries'])}]" if d["bundled_native_libraries"] else ""
        print(f"{d['name']}=={d['version']}: {lic}{native}")
    return 1 if unknown else 0


if __name__ == "__main__":
    raise SystemExit(main())
