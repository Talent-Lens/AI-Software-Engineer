"""
Regression tests verifying low-memory startup and slim Render fallback behavior.
"""
from __future__ import annotations

import builtins
import subprocess
import sys
from pathlib import Path

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from src.db.models import Base


def test_server_import_does_not_eagerly_load_heavy_ml_or_vector_libs():
    code = (
        "import sys; "
        "import src.api.server; "
        "forbidden = ('chromadb', 'torch', 'transformers', 'sentence_transformers', 'onnxruntime'); "
        "loaded = [m for m in forbidden if any(k == m or k.startswith(m + '.') for k in sys.modules)]; "
        "assert not loaded, f'Heavy modules eagerly loaded at startup: {loaded}'"
    )
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr or proc.stdout


def test_overview_defers_snapshot_payload_json(tmp_path: Path):
    from src.benchmarks.read_service import BenchmarkReadService
    from src.benchmarks.snapshot_importer import import_snapshot
    from src.benchmarks_research.snapshot_exporter import export_snapshot_to_file

    eng = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
        execution_options={"schema_translate_map": {"benchmark": None}},
    )
    Base.metadata.create_all(bind=eng)
    SessionCls = sessionmaker(autocommit=False, autoflush=False, bind=eng)
    db = SessionCls()
    try:
        tmp_snap = tmp_path / "test_defer_snap.json"
        export_snapshot_to_file(db, tmp_snap)
        import_snapshot(db, tmp_snap, dry_run=False)
        db.expunge_all()

        executed_sql: list[str] = []

        def _record_sql(_conn, _cursor, statement, _params, _ctx, _many):
            executed_sql.append(statement)

        event.listen(eng, "before_cursor_execute", _record_sql)
        try:
            ov = BenchmarkReadService(db).get_overview_macro_metrics()
        finally:
            event.remove(eng, "before_cursor_execute", _record_sql)

        assert ov["snapshot"] is not None
        snapshot_queries = [s for s in executed_sql if "benchmark_snapshots" in s.lower()]
        assert snapshot_queries, "Expected a query against benchmark_snapshots"
        assert all("payload_json" not in q.lower() for q in snapshot_queries), (
            f"Expected payload_json to be deferred, got SQL: {snapshot_queries}"
        )
    finally:
        db.close()


def test_retrieval_search_bm25_fallback_when_chromadb_missing(monkeypatch):
    import asyncio
    from src.api.server import app

    real_import = builtins.__import__

    def _mock_import(name, globals=None, locals=None, fromlist=(), level=0):
        if name == "chromadb" or name.startswith("chromadb."):
            raise ImportError("No module named 'chromadb'")
        return real_import(name, globals, locals, fromlist, level)

    class _UnavailableWorkerProc:
        returncode = 2

        async def communicate(self):
            return b'{"status":"unavailable","error":"No module named chromadb"}\n', b""

    async def _fake_subprocess(*args, **kwargs):
        return _UnavailableWorkerProc()

    monkeypatch.setattr(builtins, "__import__", _mock_import)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_subprocess)
    from src.indexing.vector_store import PgVectorStore
    from sqlalchemy import create_engine as _ce
    from sqlalchemy.pool import StaticPool as _SP
    mem_eng = _ce("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=_SP, execution_options={"schema_translate_map": {"benchmark": None}})
    Base.metadata.create_all(bind=mem_eng)
    monkeypatch.setattr("src.indexing.vector_store.get_vector_store", lambda repo_name="repo_index": PgVectorStore(repo_name=repo_name, db_engine=mem_eng))

    client = TestClient(app)
    resp = client.post(
        "/api/v1/retrieval/search",
        json={"query": "BenchmarkReadService", "top_k": 3, "use_hybrid": True, "rerank": True},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["query"] == "BenchmarkReadService"
    assert isinstance(body["results"], list)
    assert body["total"] == len(body["results"])

    idx_resp = client.post(
        "/api/v1/indexing/index",
        json={"repo_path": ".", "force_reindex": True},
    )
    assert idx_resp.status_code == 503
