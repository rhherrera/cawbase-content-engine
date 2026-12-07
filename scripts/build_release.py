"""Build the release candidate from a CLEAN export of one commit (A10, AC-A10-02..04, E-A10-03/04).

    uv run python scripts/build_release.py [--ref HEAD] [--out dist/release]

1. ``git archive <commit>`` into a temporary directory (no working tree, no untracked or ignored files);
2. ``uv build`` of the wheel and the sdist from that export (``SOURCE_DATE_EPOCH`` = commit time);
3. the deployment reference ``cawbase-content-engine-deploy-<version>.tar.gz`` from the same export, deterministic
   (sorted members, fixed owner, normalised modes, commit time, gzip without timestamp) with an internal
   ``BUNDLE-FILES.sha256`` (per-file hashes for auditing);
4. ``scripts/audit_artifacts.py`` over the three artifacts (accidental files, secret-looking content);
5. AFTER the build, outside the hashed files: ``<out>/<version>/release-manifest.json`` (version, source commit,
   names, sizes, SHA-256, tools) and ``<out>/<version>/SHA256SUMS`` (``cd <out>/<version> && shasum -a 256 -c
   SHA256SUMS``).

Refuses to write into an existing ``<out>/<version>``: a changed candidate gets the next RC (D-A10-01). Binaries stay
out of Git (``dist/`` is ignored). Publishing is NOT part of this script.
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import io
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
#: what the operator needs to deploy and operate (E-A10-04); the controller tests and the A09-2 evaluator stay out
BUNDLE_INCLUDE = (
    "deploy/inference/",
    "deploy/service/",
    "docs/operator-guide.md",
    "docs/inference-deployment.md",
    "docs/a09-1-aws-validation-automation.md",
    "docs/installation-and-operations.md",
    "examples/worker_host.py",
    "LICENSE",
    "NOTICE",
    "THIRD_PARTY_NOTICES.md",
    "CHANGELOG.md",
    "SECURITY.md",
)
BUNDLE_EXCLUDE = ("deploy/inference/controller/tests/", "deploy/inference/eval/")


def sh(*cmd: str, cwd: Path | None = None, env: dict[str, str] | None = None) -> str:
    return subprocess.run(cmd, cwd=cwd, env=env, check=True, capture_output=True, text=True).stdout.strip()


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def bundle_members(src: Path) -> list[str]:
    out = []
    for path in sorted(p for p in src.rglob("*") if p.is_file() or p.is_symlink()):
        rel = path.relative_to(src).as_posix()
        if any(rel == i or (i.endswith("/") and rel.startswith(i)) for i in BUNDLE_INCLUDE) and not any(
            rel.startswith(e) for e in BUNDLE_EXCLUDE
        ):
            out.append(rel)
    return out


def build_bundle(src: Path, version: str, mtime: int, dest: Path) -> int:
    top = f"cawbase-content-engine-deploy-{version}"
    files = bundle_members(src)
    index = "".join(f"{hashlib.sha256((src / f).read_bytes()).hexdigest()}  {f}\n" for f in files)
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w", format=tarfile.PAX_FORMAT) as tar:

        def add(name: str, data: bytes, executable: bool) -> None:
            info = tarfile.TarInfo(f"{top}/{name}")
            info.size, info.mtime, info.uid, info.gid, info.uname, info.gname = len(data), mtime, 0, 0, "", ""
            info.mode = 0o755 if executable else 0o644
            tar.addfile(info, io.BytesIO(data))

        for f in files:
            path = src / f
            if path.is_symlink():
                raise SystemExit(f"refusing a symbolic link in the bundle: {f}")
            add(f, path.read_bytes(), os.access(path, os.X_OK))
        add("BUNDLE-FILES.sha256", index.encode(), False)
    with dest.open("wb") as fh, gzip.GzipFile(filename="", mode="wb", fileobj=fh, mtime=0, compresslevel=9) as gz:
        gz.write(raw.getvalue())
    return len(files)


def release_files(artifacts: Path) -> list[Path]:
    files = sorted(p for p in artifacts.iterdir() if p.name.endswith((".whl", ".tar.gz")))
    assert len(files) == 3, [p.name for p in artifacts.iterdir()]  # wheel, sdist, deployment bundle
    return files


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--ref", default="HEAD")
    ap.add_argument("--out", default=str(ROOT / "dist" / "release"))
    args = ap.parse_args()
    commit = sh("git", "rev-parse", "--verify", f"{args.ref}^{{commit}}", cwd=ROOT)
    commit_time = int(sh("git", "show", "-s", "--format=%ct", commit, cwd=ROOT))
    dirty = bool(sh("git", "status", "--porcelain", "--untracked-files=no", cwd=ROOT))
    with tempfile.TemporaryDirectory(prefix="cce-release-") as tmp:
        src = Path(tmp) / "src"
        src.mkdir()
        git = shutil.which("git") or "git"
        archive = subprocess.run([git, "archive", "--format=tar", commit], cwd=ROOT, check=True, capture_output=True)
        with tarfile.open(fileobj=io.BytesIO(archive.stdout)) as t:
            t.extractall(src, filter="data")
        m = re.search(r'__version__ = "([^"]+)"', (src / "src/cawbase_content_engine/_version.py").read_text())
        assert m, "version not found"
        version = m.group(1)
        out = Path(args.out) / version
        if out.exists():
            raise SystemExit(f"{out} exists: a changed candidate gets the next RC (D-A10-01); remove it deliberately")
        artifacts = out / "artifacts"
        artifacts.mkdir(parents=True)
        env = {**os.environ, "SOURCE_DATE_EPOCH": str(commit_time)}
        sh("uv", "build", "--no-cache", "--out-dir", str(artifacts), str(src), env=env)
        (artifacts / ".gitignore").unlink(missing_ok=True)  # written by uv build; not an artifact
        bundle = artifacts / f"cawbase-content-engine-deploy-{version}.tar.gz"
        n_files = build_bundle(src, version, commit_time, bundle)
        audit = subprocess.run(
            [sys.executable, str(src / "scripts" / "audit_artifacts.py"), *map(str, release_files(artifacts))],
            capture_output=True,
            text=True,
        )
        if audit.returncode != 0:
            shutil.rmtree(out)
            raise SystemExit("audit failed:\n" + audit.stdout + audit.stderr)
    # the manifest comes AFTER the build and lives outside the hashed directory
    items = []
    for path in release_files(artifacts):
        kind = "wheel" if path.suffix == ".whl" else ("deployment" if "-deploy-" in path.name else "sdist")
        items.append({"name": path.name, "kind": kind, "bytes": path.stat().st_size, "sha256": sha256(path)})
    manifest = {
        "manifest_version": 1,
        "package": "cawbase-content-engine",
        "version": version,
        "source_commit": commit,
        "source_commit_time": datetime.fromtimestamp(commit_time, UTC).isoformat(),
        "source_tree_dirty_at_build": dirty,  # informative: the build used the commit export, never the tree
        "built_at": datetime.now(UTC).replace(microsecond=0).isoformat(),
        "built_from": "git archive of source_commit (clean export)",
        "tools": {"uv": sh("uv", "--version"), "python": platform.python_version(), "platform": platform.platform()},
        "deployment_bundle_files": n_files,
        "artifacts": items,
        "milestones": {"prepared": True, "accepted": False, "published": False},
        "audit": audit.stdout.strip().splitlines()[-1],
    }
    (out / "release-manifest.json").write_text(json.dumps(manifest, indent=1) + "\n", encoding="utf-8")
    (out / "SHA256SUMS").write_text("".join(f"{i['sha256']}  artifacts/{i['name']}\n" for i in items), encoding="utf-8")
    print(json.dumps({"out": str(out), "version": version, "commit": commit, "artifacts": items}, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
