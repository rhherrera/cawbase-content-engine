"""Build wheel + sdist and install them into CLEAN environments, outside the source tree.

Marked ``dist``: slow and needs a package index. Run with ``pytest -m dist``.
Covers AC-01..AC-03, AC-04 (in installed form), migration resources in the distribution (AC-20/22).
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import zipfile
from pathlib import Path

import pytest

pytestmark = pytest.mark.dist
ROOT = Path(__file__).resolve().parent.parent
UV = shutil.which("uv")
PY = "3.13"

HOST_SCRIPT = r"""
import asyncio, json, sys
from cawbase_content_engine import (ContentEngine, EngineConfig, create_initial_admin_key, __version__)
from cawbase_content_engine.migrations import upgrade
import cawbase_content_engine, pathlib

async def main(db):
    cfg = EngineConfig(database_url=f"sqlite+aiosqlite:///{db}")
    first = await upgrade(cfg)
    second = await upgrade(cfg)
    async with ContentEngine(cfg) as engine:
        key = await create_initial_admin_key(engine)
        principal = await engine.authenticate_api_key(key.secret)
        admin = engine.admin(principal.admin_context())
        await admin.create_scope("a", "A")
        ctx = engine.trusted_scope_context("a", ["scope:read"])
        scope = await engine.scoped(ctx).get_scope("a")
    print(json.dumps({"version": __version__, "applied": list(first.applied), "again": second.already_current,
                      "scope": scope.scope_id, "installed_from": str(pathlib.Path(cawbase_content_engine.__file__))}))

asyncio.run(main(sys.argv[1]))
"""


def run(cmd, **kw) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, capture_output=True, text=True, check=kw.pop("check", True), **kw)


@pytest.fixture(scope="session")
def artifacts(tmp_path_factory) -> dict[str, Path]:
    assert UV, "uv is required"
    out = tmp_path_factory.mktemp("dist")
    run([UV, "build", "--out-dir", str(out), str(ROOT)])
    wheel = next(out.glob("*.whl"))
    sdist = next(out.glob("*.tar.gz"))
    return {"wheel": wheel, "sdist": sdist}


def make_env(tmp_path: Path, name: str, spec: str) -> Path:
    venv = tmp_path / name
    run([UV, "venv", "--python", PY, str(venv)])
    run([UV, "pip", "install", "--python", str(venv / "bin" / "python"), spec])
    return venv / "bin"


def py(bin_dir: Path, *args: str, cwd: Path, check=True) -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("PYTHON", "CAWBASE", "VIRTUAL_ENV"))}
    return run([str(bin_dir / "python"), "-I", *args], cwd=cwd, env=env, check=check)


def installed(bin_dir: Path, cwd: Path) -> set[str]:
    out = py(
        bin_dir,
        "-c",
        "import importlib.metadata as m, json; print(json.dumps(sorted(d.metadata['Name'].lower() for d in m.distributions())))",
        cwd=cwd,
    )
    return set(json.loads(out.stdout))


def test_wheel_and_sdist_contents(artifacts):
    with zipfile.ZipFile(artifacts["wheel"]) as z:
        names = set(z.namelist())
    assert "cawbase_content_engine/migrations/versions/0001_initial.py" in names  # migration resources shipped
    assert "cawbase_content_engine/py.typed" in names
    for shipped in (
        "migrations/versions/0003_jobs_files.py",
        "migrations/versions/0004_text_protection.py",
        "migrations/versions/0005_docx_protection.py",
        "migrations/versions/0006_pdf_protection.py",
        "pdf_protection/execute.py",
        "persistence/a08_schema.py",
        "documents/pdf_extract.py",
        "documents/pdf_transform.py",
        "documents/pdf_verify.py",
        "documents/ttf_ink.py",
        "documents/data/cce-candidate.ttf",
        "documents/data/cce-candidate.json",
        "documents/data/OFL.txt",
        "docx_protection/execute.py",
        "persistence/a07_schema.py",
        "documents/docx_transform.py",
        "documents/docx_verify.py",
        "protection/crypto.py",
        "protection/service.py",
        "persistence/a06_schema.py",
        "jobs/storage.py",
        "documents/child.py",
        "http/jobs_routes.py",
    ):
        assert f"cawbase_content_engine/{shipped}" in names, shipped  # A05 modules ship in the wheel
    assert not [n for n in names if "experiments" in n]  # the A04 experiments never do
    assert not [n for n in names if n.startswith("tests/")]
    import tarfile

    with tarfile.open(artifacts["sdist"]) as t:
        s = set(t.getnames())
    assert any(n.endswith("migrations/versions/0001_initial.py") for n in s) and any("/tests/" in n for n in s)
    assert not any(n.endswith((".DS_Store", ".env")) for n in s)
    assert not any("/deploy/inference/" in n for n in s)


def test_base_install_is_light_and_separate_from_http(artifacts, tmp_path):  # AC-01, AC-02
    cwd = tmp_path / "elsewhere"
    cwd.mkdir()
    base = make_env(tmp_path, "base", str(artifacts["wheel"]))
    pkgs = installed(base, cwd)
    assert not ({"fastapi", "uvicorn", "starlette", "alembic", "asyncpg", "aiosqlite", "httpx"} & pkgs), pkgs
    assert (
        py(base, "-c", "import cawbase_content_engine as c; print(c.__version__)", cwd=cwd).stdout.strip() == "0.8.0rc1"
    )
    for mod in ("fastapi", "alembic", "cawbase_content_engine.http"):
        assert py(base, "-c", f"import {mod}", cwd=cwd, check=False).returncode != 0, mod
    # the CLI is available and degrades with a clear message instead of a traceback
    cli = [str(base / "cawbase-content-engine")]
    assert run([*cli, "version"], cwd=cwd).stdout.strip() == "0.8.0rc1"
    r = run(
        [*cli, "migrate"],
        cwd=cwd,
        check=False,
        env={"PATH": os.environ["PATH"], "CAWBASE_CONTENT_ENGINE_DATABASE_URL": f"sqlite+aiosqlite:///{cwd}/x.db"},
    )
    assert r.returncode == 2 and "Traceback" not in r.stderr
    # base import in the INSTALLED form is light too (AC-04)
    probe = "import sys, cawbase_content_engine; print(sorted({m.split('.')[0] for m in sys.modules} & {'fastapi','alembic','asyncpg','aiosqlite','uvicorn','starlette'}))"
    assert py(base, "-c", probe, cwd=cwd).stdout.strip() == "[]"

    http = make_env(tmp_path, "http", f"cawbase-content-engine[http,sqlite] @ {artifacts['wheel'].as_uri()}")
    assert {"fastapi", "uvicorn", "alembic", "aiosqlite"} <= installed(http, cwd)
    assert (
        py(
            http, "-c", "import cawbase_content_engine.http as h; print(h.create_router.__name__)", cwd=cwd
        ).stdout.strip()
        == "create_router"
    )


def test_documents_extra_is_separate_and_extracts_from_the_installed_wheel(artifacts, tmp_path):  # AC-A05-27
    cwd = tmp_path / "elsewhere-docs"
    cwd.mkdir()
    base = make_env(tmp_path, "docs-base", f"cawbase-content-engine[sqlite] @ {artifacts['wheel'].as_uri()}")
    assert not {"lxml", "pikepdf"} & installed(base, cwd)  # the light install never pulls the document libraries
    docs = make_env(tmp_path, "docs", f"cawbase-content-engine[sqlite,documents] @ {artifacts['wheel'].as_uri()}")
    assert {"lxml", "pikepdf"} <= installed(docs, cwd)
    script = (
        "import io, json, dataclasses, pikepdf\n"
        "from cawbase_content_engine.documents.child import process\n"
        "from cawbase_content_engine.jobs.setup import JobsLimits\n"
        "from cawbase_content_engine.documents.common import Limits\n"
        "pdf = pikepdf.new()\n"
        "font = pdf.make_indirect(pikepdf.Dictionary(Type=pikepdf.Name.Font, Subtype=pikepdf.Name.Type1, BaseFont=pikepdf.Name.Helvetica, Encoding=pikepdf.Name.WinAnsiEncoding))\n"
        "page = pikepdf.Dictionary(Type=pikepdf.Name.Page, MediaBox=[0, 0, 612, 792], Contents=pikepdf.Stream(pdf, b'BT /F1 12 Tf 72 720 Td (Hola) Tj ET'), Resources=pikepdf.Dictionary(Font=pikepdf.Dictionary(F1=font)))\n"
        "pdf.pages.append(pikepdf.Page(page))\n"
        "buf = io.BytesIO(); pdf.save(buf, object_stream_mode=pikepdf.ObjectStreamMode.disable)\n"
        "p = dataclasses.asdict(JobsLimits())\n"
        "out = process(buf.getvalue(), {k: p[k] for k in Limits.__dataclass_fields__ if k in p})\n"
        "print(json.dumps([u['text'] for u in out['units']]))\n"
    )
    assert py(docs, "-c", script, cwd=cwd).stdout.strip() == '["Hola"]'


def test_protection_extra_is_separate_and_runs_the_example_from_the_installed_wheel(artifacts, tmp_path):  # AC-A06-53
    cwd = tmp_path / "elsewhere-protection"
    cwd.mkdir()
    base = make_env(tmp_path, "prot-base", f"cawbase-content-engine[sqlite,migrations] @ {artifacts['wheel'].as_uri()}")
    assert "cryptography" not in installed(base, cwd)  # the base install never pulls the crypto library
    probe = "import sys, cawbase_content_engine; print('cryptography' in sys.modules, 'cawbase_content_engine.protection' in sys.modules)"
    assert py(base, "-c", probe, cwd=cwd).stdout.strip() == "False False"
    prot = make_env(
        tmp_path, "prot", f"cawbase-content-engine[sqlite,migrations,protection] @ {artifacts['wheel'].as_uri()}"
    )
    assert "cryptography" in installed(prot, cwd) and not ({"fastapi", "uvicorn", "starlette"} & installed(prot, cwd))
    assert (
        py(prot, "-c", probe, cwd=cwd).stdout.strip() == "False False"
    )  # installed, still not imported by the package
    example = cwd / "protection_host.py"
    shutil.copy(ROOT / "examples" / "protection_host.py", example)
    out = py(prot, str(example), str(cwd / "protection.db"), cwd=cwd).stdout
    assert (
        "restored: Entendido: escribiré a Ana Ejemplo hoy. | restored" in out
        and "after delete: context_unavailable" in out
    )
    where = py(prot, "-c", "import cawbase_content_engine as c; print(c.__file__)", cwd=cwd).stdout
    assert "site-packages" in where and str(ROOT) not in where
    # without the extra, using A06 fails with a clear configuration error, not a traceback from the library
    missing = (
        "import asyncio\nfrom cawbase_content_engine import ContentEngine, EngineConfig, KeyRing, ProtectionSetup\n"
        "from cawbase_content_engine.errors import InvalidConfigurationError\n"
        "e = ContentEngine(EngineConfig(database_url='sqlite+aiosqlite:///x.db'), protection=ProtectionSetup(keys=KeyRing('v', {'v': bytes(32)})))\n"
        "try:\n    asyncio.run(e.start())\nexcept InvalidConfigurationError as x:\n    print('config-error', 'protection' in str(x))\n"
    )
    assert py(base, "-c", missing, cwd=cwd).stdout.strip() == "config-error True"


def test_python_host_from_installed_wheel_without_http(artifacts, tmp_path):  # AC-03, AC-07, AC-51
    cwd = tmp_path / "elsewhere"
    cwd.mkdir()
    env = make_env(tmp_path, "host", f"cawbase-content-engine[sqlite,migrations] @ {artifacts['wheel'].as_uri()}")
    pkgs = installed(env, cwd)
    assert not ({"fastapi", "uvicorn", "starlette", "asyncpg"} & pkgs), pkgs
    (cwd / "host.py").write_text(HOST_SCRIPT)
    out = json.loads(py(env, str(cwd / "host.py"), str(cwd / "db.sqlite"), cwd=cwd).stdout)
    assert (
        out["applied"] == ["0001", "0002", "0003", "0004", "0005", "0006"]
        and out["again"] is True
        and out["scope"] == "a"
    )
    assert "site-packages" in out["installed_from"] and str(ROOT) not in out["installed_from"]


def test_postgres_extra_alone_has_no_sqlite_driver(artifacts, tmp_path):  # AC-03
    cwd = tmp_path / "elsewhere"
    cwd.mkdir()
    env = make_env(tmp_path, "pg", f"cawbase-content-engine[postgres] @ {artifacts['wheel'].as_uri()}")
    pkgs = installed(env, cwd)
    assert "asyncpg" in pkgs and "aiosqlite" not in pkgs
    code = (
        "from cawbase_content_engine import ContentEngine, EngineConfig, InvalidConfigurationError\n"
        "e = ContentEngine(EngineConfig(database_url='sqlite+aiosqlite:////tmp/x.db'))\n"
        "import asyncio\n"
        "try:\n    asyncio.run(e.start())\nexcept InvalidConfigurationError as x:\n    print('config-error', 'extra' in str(x))\n"
    )
    assert py(env, "-c", code, cwd=cwd).stdout.strip() == "config-error True"


def test_sdist_builds_and_installs(artifacts, tmp_path):
    cwd = tmp_path / "elsewhere"
    cwd.mkdir()
    env = make_env(tmp_path, "sdist", f"cawbase-content-engine[sqlite,migrations] @ {artifacts['sdist'].as_uri()}")
    (cwd / "host.py").write_text(HOST_SCRIPT)
    out = json.loads(py(env, str(cwd / "host.py"), str(cwd / "db.sqlite"), cwd=cwd).stdout)
    assert out["applied"] == ["0001", "0002", "0003", "0004", "0005", "0006"]


def test_installed_service_starts_and_stops(artifacts, tmp_path):  # AC-02
    import socket
    import time

    import httpx

    cwd = tmp_path / "elsewhere"
    cwd.mkdir()
    env_dir = make_env(tmp_path, "svc", f"cawbase-content-engine[http,sqlite] @ {artifacts['wheel'].as_uri()}")
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    env = {"PATH": os.environ["PATH"], "CAWBASE_CONTENT_ENGINE_DATABASE_URL": f"sqlite+aiosqlite:///{cwd}/svc.db"}
    proc = subprocess.Popen(
        [str(env_dir / "cawbase-content-engine"), "serve", "--port", str(port)],
        env=env,
        cwd=cwd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        deadline = time.monotonic() + 40
        while time.monotonic() < deadline:
            try:
                if httpx.get(f"http://127.0.0.1:{port}/readyz", timeout=1).status_code == 200:
                    break
            except httpx.HTTPError:
                time.sleep(0.2)
        else:
            raise AssertionError("not ready")
    finally:
        proc.terminate()
        proc.wait(15)


def test_python_example_from_installed_wheel_runs_on_sqlite_and_postgres(artifacts, tmp_path, pg_url):  # AC-07
    """The documented host example, from the INSTALLED wheel, outside the source tree, without HTTP."""
    cwd = tmp_path / "elsewhere"
    cwd.mkdir()
    env = make_env(
        tmp_path, "example", f"cawbase-content-engine[postgres,sqlite,migrations] @ {artifacts['wheel'].as_uri()}"
    )
    assert not ({"fastapi", "uvicorn", "starlette"} & installed(env, cwd))  # no HTTP stack at all
    example = cwd / "python_host.py"
    shutil.copy(ROOT / "examples" / "python_host.py", example)
    for target in (str(cwd / "example.db"), pg_url):
        out = py(env, str(example), target, cwd=cwd).stdout
        assert (
            "migrated: ('0001', '0002', '0003', '0004', '0005', '0006')" in out
            and "isolation: project-a cannot read project-b" in out
        )
        assert "project-c" not in out.split("after host rollback:")[1] and "cce1." not in out
    # A02: the profiles example also runs from the installed wheel (SQLite file), without HTTP
    prof_example = cwd / "profiles_host.py"
    shutil.copy(ROOT / "examples" / "profiles_host.py", prof_example)
    out = py(env, str(prof_example), str(cwd / "profiles.db"), cwd=cwd).stdout
    assert "published: version 1" in out and "resolved: default -> version 1" in out and "cce1." not in out
    where = py(env, "-c", "import cawbase_content_engine as c; print(c.__file__)", cwd=cwd).stdout
    assert "site-packages" in where and str(ROOT) not in where
    # PostgreSQL really received the engine namespace, not just the SQLite file
    import asyncio

    import sqlalchemy as sa
    from sqlalchemy.ext.asyncio import create_async_engine

    async def tables() -> list[str]:
        eng = create_async_engine(pg_url)
        async with eng.connect() as c:
            rows = (
                (
                    await c.execute(
                        sa.text(
                            "SELECT table_name FROM information_schema.tables WHERE table_schema = 'cawbase_content_engine'"
                        )
                    )
                )
                .scalars()
                .all()
            )
        await eng.dispose()
        return sorted(rows)

    assert "scopes" in asyncio.run(tables())


def test_installed_import_cost_meets_the_decided_references(artifacts, tmp_path):  # AC-04, D-33
    """Gate decided in D-33: WARM median <= 300 ms and installed size <= 40 MiB. The COLD first import is
    measured and reported but has no threshold. Samples are logged in the failure message, never relaxed."""
    cwd = tmp_path / "elsewhere"
    cwd.mkdir()
    env = make_env(tmp_path, "measure", str(artifacts["wheel"]))
    script = cwd / "measure_import.py"
    shutil.copy(ROOT / "scripts" / "measure_import.py", script)
    data = json.loads(py(env, str(script), "--cold-runs", "3", "--warm-runs", "15", cwd=cwd).stdout)
    warm = data["warm_import (new processes, bytecode available)"]
    cold = data["cold_first_import (bytecode cleared before each sample)"]
    assert warm["samples"] == 15 and cold["samples"] == 3
    assert warm["median_ms"] <= 300, data
    assert data["installed_size_kib_excluding_pycache"] <= 40 * 1024, data
    forbidden = {"fastapi", "starlette", "uvicorn", "alembic", "asyncpg", "aiosqlite", "httpx"}
    assert not forbidden & set(data["third_party_top_level_modules_loaded_on_import"])


# ---------------------------------------------------------------- A10 (0.8.0rc1): licenses, B01 profiles, walkthrough
VERSION = "0.8.0rc1"
WHEEL_LICENSES = ("LICENSE", "NOTICE", "src/cawbase_content_engine/documents/data/OFL.txt")
HEAVY = {
    "fastapi": "fastapi",
    "uvicorn": "uvicorn",
    "starlette": "starlette",
    "alembic": "alembic",
    "lxml": "lxml",
    "pikepdf": "pikepdf",
    "pypdf": "pypdf",
    "cryptography": "cryptography",
}
PROBE = r"""
import json, sys
import cawbase_content_engine as c
from cawbase_content_engine.inference import LlamaServerAdapter, LlamaServerConfig
LlamaServerAdapter(LlamaServerConfig(base_url="http://10.0.0.1:8080", model_alias="m", api_key="k"))
print(json.dumps({"version": c.__version__, "modules": sorted(m.split(".")[0] for m in sys.modules)}))
"""


def test_a10_license_metadata_and_files(artifacts):  # AC-A10-01, AC-A10-05
    import tarfile

    with zipfile.ZipFile(artifacts["wheel"]) as z:
        names = set(z.namelist())
        dist_info = next(n.split("/")[0] for n in names if n.endswith(".dist-info/METADATA"))
        meta = z.read(f"{dist_info}/METADATA").decode()
        entry = z.read(f"{dist_info}/entry_points.txt").decode()
        notice = z.read(f"{dist_info}/licenses/NOTICE").decode()
    assert f"Version: {VERSION}\n" in meta and "License-Expression: Apache-2.0 AND OFL-1.1\n" in meta
    for lic in WHEEL_LICENSES:
        assert f"License-File: {lic}\n" in meta and f"{dist_info}/licenses/{lic}" in names, lic
    assert "Copyright 2026 Rodrigo Herrera Fernandez" in notice
    assert "cawbase-content-engine = cawbase_content_engine.cli:main" in entry
    assert not [n for n in names if n.startswith(("deploy/", "experiments/", "scripts/"))]
    with tarfile.open(artifacts["sdist"]) as t:
        top = t.getnames()[0].split("/")[0]
        s = {n.split("/", 1)[1] for n in t.getnames() if "/" in n}
        pkg_info = t.extractfile(f"{top}/PKG-INFO").read().decode()  # type: ignore[union-attr]
    assert f"Version: {VERSION}\n" in pkg_info and "License-Expression: Apache-2.0 AND OFL-1.1\n" in pkg_info
    for f in ("LICENSE", "NOTICE", "THIRD_PARTY_NOTICES.md", "CHANGELOG.md", "CONTRIBUTING.md", "SECURITY.md"):
        assert f in s, f
    assert not any(n.startswith(("deploy/inference/", "experiments/")) for n in s)
    assert "docs/STAGE_3_PLAYBOOK.md" not in s


def test_package_description_is_ready_for_pypi(artifacts):
    import tarfile

    with zipfile.ZipFile(artifacts["wheel"]) as z:
        wheel_meta = z.read(next(n for n in z.namelist() if n.endswith(".dist-info/METADATA"))).decode()
    with tarfile.open(artifacts["sdist"]) as t:
        sdist_meta = t.extractfile(next(n for n in t.getnames() if n.endswith("/PKG-INFO"))).read().decode()  # type: ignore[union-attr]
    for meta in (wheel_meta, sdist_meta):
        headers, _, description = meta.partition("\n\n")
        assert "Metadata-Version: 2.4" in headers and "Description-Content-Type: text/markdown" in headers
        links = re.findall(r"\]\(([^)\s]+)\)", description)
        assert len(links) > 50 and not [link for link in links if not link.startswith("https://")]


B01_PROFILES = {
    # profile: (extras, must be installed, must NOT be installed)
    "api_lambda": ("postgres", {"asyncpg"}, set(HEAVY) | {"aiosqlite"}),
    "worker": (
        "postgres,documents,protection",
        {"asyncpg", "lxml", "pikepdf", "pypdf", "cryptography"},
        {"fastapi", "uvicorn", "starlette", "alembic"},
    ),
    "deploy_task": (
        "postgres,migrations",
        {"asyncpg", "alembic"},
        {"fastapi", "uvicorn", "lxml", "pikepdf", "cryptography"},
    ),
}


@pytest.mark.parametrize("profile", sorted(B01_PROFILES))
async def test_a10_b01_profiles_in_separate_environments(artifacts, tmp_path, profile, pg_url):  # AC-A10-13
    extras, present, absent = B01_PROFILES[profile]
    cwd = tmp_path / "elsewhere"
    cwd.mkdir()
    env = make_env(tmp_path, profile, f"cawbase-content-engine[{extras}] @ {artifacts['wheel'].as_uri()}")
    pkgs = installed(env, cwd)
    assert present <= pkgs and not (absent & pkgs), (profile, sorted(pkgs))
    probe = json.loads(py(env, "-c", PROBE, cwd=cwd).stdout)
    assert probe["version"] == VERSION
    assert not set(HEAVY) & set(probe["modules"]), probe["modules"]  # composing llama-server loads nothing heavy
    clean = {k: v for k, v in os.environ.items() if not k.startswith(("PYTHON", "CAWBASE", "VIRTUAL_ENV"))}
    cli = str(env / "cawbase-content-engine")
    assert run([cli, "version"], cwd=cwd, env=clean).stdout.strip() == VERSION
    if profile == "deploy_task":  # the deployment task migrates PostgreSQL with the DDL credential
        out = run([cli, "migrate"], cwd=cwd, env={**clean, "CAWBASE_CONTENT_ENGINE_DATABASE_URL": pg_url})
        assert "0006" in out.stdout + out.stderr
        assert (
            run([cli, "check"], cwd=cwd, env={**clean, "CAWBASE_CONTENT_ENGINE_DATABASE_URL": pg_url}).returncode == 0
        )
    else:  # runtimes cannot migrate: no Alembic in their environment
        out = run([cli, "migrate"], cwd=cwd, env={**clean, "CAWBASE_CONTENT_ENGINE_DATABASE_URL": pg_url}, check=False)
        assert out.returncode != 0 and "alembic" in (out.stdout + out.stderr).lower()
    if profile == "worker":
        code = (
            "from cawbase_content_engine import KeyRing, ProtectionSetup\n"
            "from cawbase_content_engine.documents.runner import UnconfinedDevelopmentRunner\n"
            "import pikepdf, lxml, pypdf, cryptography; print('ok')"
        )
        assert py(env, "-c", code, cwd=cwd).stdout.strip() == "ok"


def test_a10_worker_profile_installs_from_the_sdist(artifacts, tmp_path):  # AC-A10-13 (sdist)
    cwd = tmp_path / "elsewhere"
    cwd.mkdir()
    spec = f"cawbase-content-engine[sqlite,migrations,documents,protection] @ {artifacts['sdist'].as_uri()}"
    env = make_env(tmp_path, "sdist-worker", spec)
    assert {"aiosqlite", "alembic", "lxml", "pikepdf", "cryptography"} <= installed(env, cwd)
    (cwd / "host.py").write_text(HOST_SCRIPT)
    out = json.loads(py(env, str(cwd / "host.py"), str(cwd / "db.sqlite"), cwd=cwd).stdout)
    assert out["version"] == VERSION and out["applied"][-1] == "0006"


@pytest.fixture
def walkthrough_env(artifacts, tmp_path) -> tuple[Path, Path, Path]:
    cwd = tmp_path / "elsewhere"
    cwd.mkdir()
    spec = f"cawbase-content-engine[postgres,sqlite,migrations,documents,protection] @ {artifacts['wheel'].as_uri()}"
    env = make_env(tmp_path, "walk", spec)
    fixtures = tmp_path / "fx"  # synthetic fixtures are authored with the source tree's helpers, then used as data
    import sys

    run([sys.executable, str(ROOT / "scripts" / "make_walkthrough_fixtures.py"), str(fixtures)])
    for name, src in (
        ("release_walkthrough.py", ROOT / "scripts" / "release_walkthrough.py"),
        ("worker_host.py", ROOT / "examples" / "worker_host.py"),
        ("a10_worker_prepare.py", ROOT / "tests" / "a10_worker_prepare.py"),
    ):
        shutil.copy(src, cwd / name)
    return env, cwd, fixtures


def _walk(env: Path, cwd: Path, fixtures: Path, target: str, work: Path) -> dict:
    out = py(env, str(cwd / "release_walkthrough.py"), target, str(fixtures), str(work), cwd=cwd, check=False)
    assert out.returncode == 0, out.stdout[-2000:] + out.stderr[-2000:]
    data = json.loads(out.stdout)
    assert data["passed"] is True and data["version"] == VERSION and all(data["checks"].values())
    return data


async def test_a10_walkthrough_and_worker_from_the_installed_wheel(walkthrough_env, tmp_path, pg_url):  # AC-A10-11/12
    env, cwd, fixtures = walkthrough_env
    assert _walk(env, cwd, fixtures, str(tmp_path / "walk.db"), tmp_path / "w1")["backend"] == "sqlite+aiosqlite"
    assert _walk(env, cwd, fixtures, pg_url, tmp_path / "w2")["backend"] == "postgresql+asyncpg"
    where = py(env, "-c", "import cawbase_content_engine as c; print(c.__file__)", cwd=cwd).stdout
    assert "site-packages" in where and str(ROOT) not in where
    # the generic worker example, from the installed wheel
    url = f"sqlite+aiosqlite:///{tmp_path}/worker.db"
    (tmp_path / "out").mkdir()
    ids = json.loads(
        py(
            env, str(cwd / "a10_worker_prepare.py"), url, str(tmp_path / "objects"), str(tmp_path / "out"), cwd=cwd
        ).stdout
    )
    clean = {k: v for k, v in os.environ.items() if not k.startswith(("PYTHON", "CAWBASE", "VIRTUAL_ENV"))}
    cmd = [
        str(env / "python"),
        "-I",
        str(cwd / "worker_host.py"),
        "--storage-dir",
        str(tmp_path / "objects"),
        "--keys-file",
        str(tmp_path / "out" / "keys.json"),
        "--isolation",
        "unconfined_development",
        "--inference",
        "mock",
        "--mock-fixtures",
        str(tmp_path / "out" / "fixtures.json"),
        "--once",
    ]
    out = run(cmd, cwd=cwd, env={**clean, "CAWBASE_CONTENT_ENGINE_DATABASE_URL": url})
    assert sorted(json.loads(line)["job_id"] for line in out.stdout.splitlines()) == sorted(ids)
    assert all(json.loads(line)["state"] == "succeeded" for line in out.stdout.splitlines())
