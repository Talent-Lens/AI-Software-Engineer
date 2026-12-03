"""Task 7 contract test: RemoteBackend <-> services/sandbox_runner/app.py."""
from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient

from services.sandbox_runner.app import app as runner_app
from src.config.settings import get_settings
from src.sandbox.backends.base import SandboxSpec
from src.sandbox.backends.remote_backend import RemoteBackend


def test_remote_backend_against_reference_sandbox_runner(tmp_path: Path, monkeypatch):
    get_settings.cache_clear()
    monkeypatch.setenv("SANDBOX_RUNNER_TOKEN", "ref-tok-123")
    monkeypatch.setenv("SANDBOX_REMOTE_URL", "https://runner.local")
    monkeypatch.setenv("SANDBOX_REMOTE_TOKEN", "ref-tok-123")

    client = TestClient(runner_app)

    class _AdapterClient:
        def __init__(self, *a, **kw):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def get(self, url, headers=None):
            path = "/" + url.split("://", 1)[1].split("/", 1)[1]
            return client.get(path, headers=headers)

        def post(self, url, json=None, headers=None):
            path = "/" + url.split("://", 1)[1].split("/", 1)[1]
            return client.post(path, json=json, headers=headers)

    src = tmp_path / "calc.py"
    src.write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")

    backend = RemoteBackend()
    with patch("src.sandbox.backends.remote_backend.httpx.Client", _AdapterClient):
        hc = backend.health_check()
        assert hc["available"] is True

        res = backend.run(
            SandboxSpec(
                source_filepath=str(src),
                target_relpath="calc.py",
                test_code="from calc import add\ndef test_add():\n    assert add(2, 3) == 5\n",
            )
        )
    assert res.status == "PASSED"
    assert res.passed_count == 1
    assert res.executed_in_container is True
    get_settings.cache_clear()


def test_sandbox_runner_auth_rejection(monkeypatch):
    monkeypatch.setenv("SANDBOX_RUNNER_TOKEN", "expected-secret")
    client = TestClient(runner_app)
    assert client.get("/health").status_code == 401
    assert client.get("/health", headers={"Authorization": "Bearer wrong"}).status_code == 403
    assert client.get("/health", headers={"Authorization": "Bearer expected-secret"}).status_code == 200


def test_sandbox_runner_size_limits_and_path_traversal(monkeypatch):
    monkeypatch.delenv("SANDBOX_RUNNER_TOKEN", raising=False)
    client = TestClient(runner_app)

    # Path traversal rejected
    r_trav = client.post("/run", json={"target_relpath": "../evil.py", "test_code": "def test_x(): pass"})
    assert r_trav.status_code == 400

    # Too many files rejected
    many_files = {f"f{i}.py": "x=1" for i in range(35)}
    r_many = client.post("/run", json={"target_relpath": "a.py", "test_code": "def test_x(): pass", "files": many_files})
    assert r_many.status_code == 400

    # Payload too large rejected (413)
    big = {"big.py": "a" * 600_000}
    r_big = client.post("/run", json={"target_relpath": "big.py", "test_code": "def test_x(): pass", "files": big})
    assert r_big.status_code == 413


def test_sandbox_runner_timeout_and_workspace_cleanup(monkeypatch, tmp_path):
    import glob
    import tempfile

    monkeypatch.delenv("SANDBOX_RUNNER_TOKEN", raising=False)
    client = TestClient(runner_app)

    before = set(glob.glob(str(Path(tempfile.gettempdir()) / "cg_remote_ws_*")))

    # Timeout kill
    r_to = client.post(
        "/run",
        json={
            "target_relpath": "slow.py",
            "files": {"slow.py": "import time\ndef spin(): time.sleep(5)\n"},
            "test_code": "from slow import spin\ndef test_spin(): spin()\n",
            "timeout_seconds": 1,
        },
    )
    assert r_to.status_code == 200
    assert r_to.json()["status"] == "TIMEOUT"

    # Crash / syntax error test
    r_err = client.post(
        "/run",
        json={
            "target_relpath": "bad.py",
            "files": {"bad.py": "def f(): return 1\n"},
            "test_code": "def test_bad(: pass\n",
            "timeout_seconds": 5,
        },
    )
    assert r_err.status_code == 200
    assert r_err.json()["status"] in ("FAILED", "ERROR")

    after = set(glob.glob(str(Path(tempfile.gettempdir()) / "cg_remote_ws_*")))
    assert after == before  # Zero leaked workspaces


def test_sandbox_runner_concurrent_requests_isolated(monkeypatch):
    import concurrent.futures

    monkeypatch.delenv("SANDBOX_RUNNER_TOKEN", raising=False)
    client = TestClient(runner_app)

    def _call(idx: int):
        resp = client.post(
            "/run",
            json={
                "target_relpath": "mod.py",
                "files": {"mod.py": f"VAL = {idx}\n"},
                "test_code": f"from mod import VAL\ndef test_val():\n    assert VAL == {idx}\n",
                "timeout_seconds": 10,
            },
        )
        assert resp.status_code == 200
        return resp.json()["status"]

    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        statuses = list(pool.map(_call, range(8)))
    assert all(s == "PASSED" for s in statuses)
