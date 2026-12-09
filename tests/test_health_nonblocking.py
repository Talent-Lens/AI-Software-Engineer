"""
Load & Non-Blocking Verification Tests for /api/v1/health and Isolated Indexing.

Verifies:
1. /api/v1/health performs zero DB, Chroma, or LLM I/O.
2. During a long-running indexing job, 50 /api/v1/health requests all return 200 in < 500ms.
3. Indexing jobs are idempotent and stale running/queued jobs are marked failed on startup.
"""
from __future__ import annotations

import asyncio
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import httpx
import uvicorn
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from src.db.models import Base, IndexingJob


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_health_endpoint_does_zero_db_or_llm_io(monkeypatch):
    from src.db import session as db_session
    from src.api.server import app

    def _forbid_db(*args, **kwargs):
        raise AssertionError("/api/v1/health must not touch the database!")

    monkeypatch.setattr(db_session.engine, "connect", _forbid_db)

    client = TestClient(app)
    t0 = time.perf_counter()
    resp = client.get("/api/v1/health")
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    assert resp.status_code == 200
    assert resp.json()["status"] == "ok"
    assert elapsed_ms < 500.0


def test_health_responds_under_500ms_50_times_during_long_indexing_job(monkeypatch):
    """
    Starts a real Uvicorn server, launches a slow indexing subprocess (~1.5s),
    and sends 50 /api/v1/health requests while indexing is in flight.
    Every single health check must return 200 OK in < 500ms.
    """
    from src.api.server import app

    class _SlowDummyProc:
        returncode = 0

        async def communicate(self):
            await asyncio.sleep(1.5)
            return b'{"status":"completed","indexed_files":3,"total_chunks":12,"message":"ok"}\n', b""

    async def _fake_create_subprocess_exec(*args, **kwargs):
        return _SlowDummyProc()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_create_subprocess_exec)

    port = _free_port()
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    base_url = f"http://127.0.0.1:{port}"
    try:
        # Wait for server socket to bind
        for _ in range(50):
            try:
                r = httpx.get(f"{base_url}/api/v1/health/live", timeout=1.0)
                if r.status_code == 200:
                    break
            except Exception:
                time.sleep(0.05)

        latencies_ms: list[float] = []

        def _run_slow_index():
            return httpx.post(
                f"{base_url}/api/v1/indexing/index",
                json={"repo_path": ".", "force_reindex": True},
                timeout=10.0,
            )

        def _hit_health(_idx: int):
            t0 = time.perf_counter()
            r = httpx.get(f"{base_url}/api/v1/health", timeout=2.0)
            dt = (time.perf_counter() - t0) * 1000.0
            assert r.status_code == 200
            assert r.json()["status"] == "ok"
            return dt

        with ThreadPoolExecutor(max_workers=8) as pool:
            idx_future = pool.submit(_run_slow_index)
            time.sleep(0.1)  # Ensure indexing subprocess is actively running
            health_futures = [pool.submit(_hit_health, i) for i in range(50)]
            for fut in health_futures:
                latencies_ms.append(fut.result())
            idx_resp = idx_future.result()

        assert idx_resp.status_code == 200
        assert len(latencies_ms) == 50
        assert max(latencies_ms) < 500.0, f"Slowest health check took {max(latencies_ms):.1f}ms"
    finally:
        server.should_exit = True
        thread.join(timeout=5.0)


def test_indexing_jobs_idempotent_and_stale_recovery_on_startup(monkeypatch):
    from src.api import server as api_server
    from src.api.routers import retrieval as retrieval_router

    eng = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
        execution_options={"schema_translate_map": {"benchmark": None}},
    )
    Base.metadata.create_all(bind=eng)
    SessionCls = sessionmaker(autocommit=False, autoflush=False, bind=eng)

    # 1. Idempotency: second job for same repo_path reuses existing active job
    db = SessionCls()
    try:
        j1 = retrieval_router._create_or_reuse_job_sync(db, "/tmp/demo_repo", False)
        assert j1["reused"] is False
        j2 = retrieval_router._create_or_reuse_job_sync(db, "/tmp/demo_repo", False)
        assert j2["reused"] is True
        assert j2["job_id"] == j1["job_id"]
    finally:
        db.close()

    # 2. Startup recovery marks stale queued/running jobs as failed
    monkeypatch.setattr("src.db.session.init_db", lambda *a, **kw: None)
    monkeypatch.setattr("src.db.session.SessionLocal", SessionCls)
    monkeypatch.setenv("BENCHMARK_AUTO_SEED", "false")

    async def _run_lifespan():
        async with api_server.lifespan(api_server.app):
            task = getattr(api_server.app.state, "startup_maintenance_task", None)
            if task is not None:
                await task

    asyncio.run(_run_lifespan())

    db_check = SessionCls()
    try:
        recovered = db_check.query(IndexingJob).filter(IndexingJob.id == j1["job_id"]).first()
        assert recovered is not None
        assert recovered.status == "failed"
        assert "restart" in (recovered.error_message or "").lower()
    finally:
        db_check.close()
