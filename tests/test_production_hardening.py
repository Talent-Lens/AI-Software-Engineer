"""Phase 5 tests: /health diagnostics, structured JSON logging, retry_with_backoff, and docs check."""
from __future__ import annotations

import json
import logging
from pathlib import Path

from fastapi.testclient import TestClient

from src.telemetry.structured_logging import JsonLogFormatter, retry_with_backoff


def test_health_endpoint_reports_all_subsystems():
    from src.api.server import app

    client = TestClient(app)
    resp = client.get("/api/v1/health")
    assert resp.status_code == 200
    data = resp.json()
    assert "database" in data
    assert "chroma" in data
    assert "sandbox" in data
    assert "llm_providers" in data
    assert "job_store" in data


def test_structured_json_logger_includes_trace_fields():
    formatter = JsonLogFormatter()
    record = logging.LogRecord(
        name="ai_engineer.test",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="hello",
        args=(),
        exc_info=None,
    )
    record.run_id = "run_1"
    record.job_id = "job_2"
    record.repo_id = "repo_3"
    record.file = "app.py"
    parsed = json.loads(formatter.format(record))
    assert parsed["run_id"] == "run_1"
    assert parsed["job_id"] == "job_2"
    assert parsed["repo_id"] == "repo_3"
    assert parsed["file"] == "app.py"


def test_retry_with_backoff_recovers():
    attempts = 0

    def flaky():
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            raise RuntimeError("429 rate limit")
        return "ok"

    assert retry_with_backoff(flaky, max_retries=3, base_delay=0.01) == "ok"
    assert attempts == 3


def test_docs_exist():
    assert Path("docs/FINDINGS.md").is_file()
    assert Path("docs/ARCHITECTURE.md").is_file()
