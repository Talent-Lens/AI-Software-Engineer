"""
Startup Resilience, Supabase Session Pooler URL & Dev-Dependency Isolation Tests.
"""
from __future__ import annotations

import ast
import json
import os
import pathlib
import socket
import subprocess
import sys
import time
import urllib.request
from fastapi.testclient import TestClient

from src.db.session import (
    _normalize_db_url,
    _redact_secrets,
    _resolve_sqlalchemy_db_url,
    validate_database_url,
)


def test_supabase_session_pooler_url_adds_sslmode_require():
    raw = "postgres://postgres.abc123:supersecret@aws-0-us-east-1.pooler.supabase.com:5432/postgres"
    normalized = _normalize_db_url(raw)
    assert normalized.startswith("postgresql://")
    assert "aws-0-us-east-1.pooler.supabase.com:5432/postgres" in normalized
    assert "sslmode=require" in normalized


def test_supabase_psycopg3_scheme_normalizes_when_psycopg_absent(monkeypatch):
    import sys
    import types
    import sqlalchemy.dialects.postgresql as sa_pg
    from src.db.session import create_active_engine

    # Simulate broken/missing psycopg (even if partially present as namespace package without import)
    # AND simulate SQLAlchemy 2.1+ where bare postgresql:// defaults to psycopg (v3).
    broken_psycopg = types.ModuleType("psycopg")
    monkeypatch.setitem(sys.modules, "psycopg", None)
    monkeypatch.setattr(sa_pg, "dialect", sa_pg.psycopg.dialect)
    try:
        raw_variants = [
            "postgresql://postgres.abc123:supersecret@aws-0-ap-south-1.pooler.supabase.com:5432/postgres",
            "postgresql+psycopg://postgres.abc123:supersecret@aws-0-ap-south-1.pooler.supabase.com:5432/postgres",
            "PostgreSQL+psycopg://postgres.abc123:supersecret@aws-0-ap-south-1.pooler.supabase.com:5432/postgres",
            '"postgresql+psycopg://postgres.abc123:supersecret@aws-0-ap-south-1.pooler.supabase.com:5432/postgres"',
            "postgres+psycopg://postgres.abc123:supersecret@aws-0-ap-south-1.pooler.supabase.com:5432/postgres",
            "postgresql+psycopg_async://postgres.abc123:supersecret@aws-0-ap-south-1.pooler.supabase.com:5432/postgres",
        ]
        for raw in raw_variants:
            normalized = _normalize_db_url(raw)
            assert normalized.startswith("postgresql://")
            assert "+psycopg" not in normalized
            assert "sslmode=require" in normalized
            resolved = _resolve_sqlalchemy_db_url(raw)
            assert resolved.startswith("postgresql+psycopg2://")
            assert "sslmode=require" in resolved

        monkeypatch.setenv("ALLOW_SQLITE_FALLBACK", "false")
        eng = create_active_engine(raw_variants[0], allow_fallback=False)
        assert eng.dialect.name == "postgresql"
        assert eng.dialect.driver == "psycopg2"
    finally:
        _ = broken_psycopg


def test_supabase_url_preserves_existing_sslmode():
    raw = "postgresql://postgres.abc123:supersecret@aws-0-us-east-1.pooler.supabase.com:5432/postgres?sslmode=verify-full"
    normalized = _normalize_db_url(raw)
    assert "sslmode=verify-full" in normalized
    assert "sslmode=require" not in normalized


def test_redact_secrets_masks_db_passwords():
    msg = "FATAL: could not connect to postgresql://postgres.abc:my_secret_pass@db.supabase.co:5432/postgres"
    redacted = _redact_secrets(msg)
    assert "my_secret_pass" not in redacted
    assert "postgresql://postgres.abc:***@" in redacted


def test_lifespan_nonblocking_when_db_maintenance_slow_or_failing(monkeypatch):
    import src.api.server as server

    def slow_failing_init_db():
        time.sleep(0.5)
        raise RuntimeError("Simulated unreachable Supabase DB")

    monkeypatch.setattr("src.db.session.init_db", slow_failing_init_db)

    t0 = time.perf_counter()
    with TestClient(server.app) as client:
        boot_elapsed = time.perf_counter() - t0
        resp = client.get("/api/v1/health")
    assert resp.status_code == 200
    assert resp.json()["status"] == "ok"
    # Lifespan must yield immediately without waiting for slow_failing_init_db (0.5s)
    assert boot_elapsed < 0.35, f"Startup blocked on DB init: {boot_elapsed:.3f}s"


def test_no_unguarded_dev_only_imports_in_src():
    dev_only = {
        "chromadb",
        "sentence_transformers",
        "transformers",
        "torch",
        "onnxruntime",
        "gradio",
        "faiss",
        "git",
        "ollama",
        "sklearn",
        "scipy",
        "numpy",
        "rank_bm25",
    }
    violations = []
    src_root = pathlib.Path(__file__).resolve().parents[1] / "src"
    for path in sorted(src_root.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in tree.body:
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".")[0]
                    if top in dev_only:
                        violations.append(f"{path}:{node.lineno}: import {alias.name}")
            elif isinstance(node, ast.ImportFrom) and node.module:
                top = node.module.split(".")[0]
                if top in dev_only:
                    violations.append(f"{path}:{node.lineno}: from {node.module}")
    assert not violations, f"Found unguarded dev-only top-level imports: {violations}"


def test_validate_database_url_rejects_malformed_without_password_leak(caplog):
    from src.db.session import create_active_engine

    ok, reason = validate_database_url("postgresql://u:secret_pw_123@pooler.supabase.com:5432/postgres")
    assert ok is True
    assert reason is None

    bad_url = "mysql://user:secret_pw_123@badhost:3306/db"
    ok_bad, bad_reason = validate_database_url(bad_url)
    assert ok_bad is False
    assert "Unsupported" in (bad_reason or "")

    with caplog.at_level("ERROR"):
        eng = create_active_engine(bad_url)
    assert eng.dialect.name == "sqlite"
    assert "secret_pw_123" not in caplog.text


def test_unroutable_supabase_db_url_starts_and_serves_health_under_3s():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]

    env = os.environ.copy()
    env["SUPABASE_DB_URL"] = "postgresql://u:p@10.255.255.1:5432/db"
    env.pop("DATABASE_URL", None)

    t0 = time.perf_counter()
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "src.api.server:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--workers",
            "1",
            "--timeout-graceful-shutdown",
            "5",
        ],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    try:
        status_code = None
        body = None
        deadline = t0 + 3.0
        while time.perf_counter() < deadline:
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/v1/health", timeout=0.5) as resp:
                    status_code = resp.status
                    body = json.loads(resp.read().decode("utf-8"))
                    break
            except Exception:
                time.sleep(0.05)
        elapsed = time.perf_counter() - t0
        assert status_code == 200, f"Server failed to respond 200 within 3s (elapsed={elapsed:.2f}s)"
        assert body is not None and body.get("status") == "ok"
        assert elapsed < 3.0, f"Startup + /api/v1/health took {elapsed:.2f}s (>= 3.0s)"
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
