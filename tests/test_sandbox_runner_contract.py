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
