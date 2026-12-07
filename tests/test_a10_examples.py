"""A10 examples run as written in the source tree (AC-A10-11, AC-A10-12). The same scripts run from the INSTALLED
wheel in tests/test_distribution.py (marker ``dist``). Inference is the A03 mock: SIMULATED evidence only."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


def clean_env(**extra: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("CAWBASE")}
    env.update(extra)
    return env


def prepare_worker(tmp_path: Path, url: str) -> tuple[list[str], list[str]]:
    out = tmp_path / "out"
    out.mkdir()
    r = subprocess.run(
        [sys.executable, str(ROOT / "tests" / "a10_worker_prepare.py"), url, str(tmp_path / "objects"), str(out)],
        capture_output=True,
        text=True,
        env=clean_env(),
        timeout=120,
    )
    assert r.returncode == 0, r.stderr
    cmd = [
        sys.executable,
        str(ROOT / "examples" / "worker_host.py"),
        "--storage-dir",
        str(tmp_path / "objects"),
        "--keys-file",
        str(out / "keys.json"),
        "--isolation",
        "unconfined_development",
        "--inference",
        "mock",
        "--mock-fixtures",
        str(out / "fixtures.json"),
    ]
    return json.loads(r.stdout), cmd


def test_worker_example_runs_a_notified_job_then_the_rest(tmp_path):  # AC-A10-12
    url = f"sqlite+aiosqlite:///{tmp_path}/w.db"
    ids, cmd = prepare_worker(tmp_path, url)
    env = clean_env(CAWBASE_CONTENT_ENGINE_DATABASE_URL=url)
    one = subprocess.run([*cmd, "--job-id", ids[0]], capture_output=True, text=True, env=env, timeout=120)
    assert one.returncode == 0, one.stderr
    assert json.loads(one.stdout) == {"job_id": ids[0], "state": "succeeded"}
    rest = subprocess.run([*cmd, "--once"], capture_output=True, text=True, env=env, timeout=120)
    assert rest.returncode == 0, rest.stderr
    assert [json.loads(line) for line in rest.stdout.splitlines()] == [{"job_id": ids[1], "state": "succeeded"}]
    assert "Ana Ejemplo" not in rest.stdout + rest.stderr  # no content in the worker's output


def test_worker_example_polls_and_stops_on_sigterm(tmp_path):  # AC-A10-12 (drain on SIGTERM)
    url = f"sqlite+aiosqlite:///{tmp_path}/w.db"
    ids, cmd = prepare_worker(tmp_path, url)
    proc = subprocess.Popen(
        [*cmd, "--poll-interval", "0.2"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=clean_env(CAWBASE_CONTENT_ENGINE_DATABASE_URL=url),
    )
    seen: list[str] = []
    deadline = time.monotonic() + 60
    assert proc.stdout is not None
    while len(seen) < 2 and time.monotonic() < deadline:
        line = proc.stdout.readline()
        if line:
            seen.append(json.loads(line)["job_id"])
    proc.send_signal(signal.SIGTERM)
    _, err = proc.communicate(timeout=30)
    assert proc.returncode == 0, err
    assert sorted(seen) == sorted(ids) and json.loads(err.strip().splitlines()[-1]) == {"processed": 2}


@pytest.fixture
def walkthrough_fixtures(tmp_path):
    out = tmp_path / "fx"
    r = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "make_walkthrough_fixtures.py"), str(out)],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert r.returncode == 0, r.stderr
    return out


def run_walkthrough(tmp_path: Path, fixtures: Path, target: str) -> dict:
    r = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "release_walkthrough.py"), target, str(fixtures), str(tmp_path / "w")],
        capture_output=True,
        text=True,
        env=clean_env(),
        timeout=600,
    )
    assert r.returncode == 0, r.stdout[-3000:] + r.stderr[-3000:]
    out = json.loads(r.stdout)
    assert out["passed"] is True and out["version"] == "0.8.0rc1"
    assert all(out["checks"].values()) and {"docx", "pdf", "analysis"} <= set(out)
    return out


def test_release_walkthrough_sqlite(tmp_path, walkthrough_fixtures):  # AC-A10-11
    assert run_walkthrough(tmp_path, walkthrough_fixtures, str(tmp_path / "walk.db"))["backend"] == "sqlite+aiosqlite"


async def test_release_walkthrough_postgresql(tmp_path, walkthrough_fixtures, pg_url):  # AC-A10-11
    assert run_walkthrough(tmp_path, walkthrough_fixtures, pg_url)["backend"] == "postgresql+asyncpg"
