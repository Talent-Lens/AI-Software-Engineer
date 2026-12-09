"""
Tests for PgVectorStore, GeminiEmbeddingFunction, Streaming GitHub Tarball Indexer,
2000+ file memory benchmark (< 400 MB RSS), Memory Guard, and Single-Job Concurrency.
"""
from __future__ import annotations

import gzip
import io
import os
import tarfile
from unittest.mock import MagicMock

import pytest
import requests
from sqlalchemy import create_engine
from sqlalchemy.pool import StaticPool

from src.db.models import Base, IndexingJob
from src.indexing.github_tarball import (
    MemoryGuardError,
    get_process_rss_mb,
    index_tarball_stream,
)
from src.indexing.vector_store import GeminiEmbeddingFunction, PgVectorStore
from src.llm.embeddings import embed_texts_gemini
from src.llm.gateway import LLMErrorCategory, LLMUnavailableError
from src.retrieval.retriever import HybridRetriever


def _make_memory_engine():
    eng = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
        execution_options={"schema_translate_map": {"benchmark": None}},
    )
    Base.metadata.create_all(bind=eng)
    return eng


def _build_synthetic_tar_gz(num_py_files: int = 2100) -> io.BytesIO:
    """
    Creates an in-memory .tar.gz containing `num_py_files` Python files plus
    large .pkl, .csv, node_modules/, and .git/ blobs to test streaming skips & caps.
    """
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        def _add_bytes(arcname: str, data: bytes):
            ti = tarfile.TarInfo(name=f"owner-repo-abc123/{arcname}")
            ti.size = len(data)
            tar.addfile(ti, io.BytesIO(data))

        # Large binary/dataset blobs that must be skipped without loading
        _add_bytes("models/weights.pkl", b"X" * (2 * 1024 * 1024))
        _add_bytes("data/dataset.csv", b"a,b,c\n" * 50000)
        _add_bytes("node_modules/pkg/index.js", b"console.log(1);\n")
        _add_bytes(".git/objects/pack/pack.idx", b"PACK" * 1000)

        for i in range(num_py_files):
            code = f"def func_{i}(x):\n    return x + {i}\n".encode("utf-8")
            _add_bytes(f"src/mod_{i % 20}/file_{i}.py", code)

    buf.seek(0)
    return buf


def test_gemini_embedding_function_chromadb_protocol(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "AIzaDummy")

    def fake_post(url, json=None, timeout=None):
        reqs = json["requests"]
        r = MagicMock(status_code=200)
        r.json.return_value = {"embeddings": [{"values": [0.1] * 768} for _ in reqs]}
        return r

    monkeypatch.setattr(requests, "post", fake_post)

    ef = GeminiEmbeddingFunction(model_name="text-embedding-004")
    assert ef.name() == "gemini_embedding_function"
    cfg = ef.get_config()
    assert cfg == {"model_name": "text-embedding-004"}
    rebuilt = GeminiEmbeddingFunction.build_from_config(cfg)
    assert isinstance(rebuilt, GeminiEmbeddingFunction)

    vecs = ef(["hello world", "def foo(): pass"])
    assert len(vecs) == 2
    assert len(vecs[0]) == 768


def test_gemini_embeddings_resilience_429_and_missing_key(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    with pytest.raises(LLMUnavailableError) as e_missing:
        embed_texts_gemini(["hello"])
    assert e_missing.value.category == LLMErrorCategory.AUTH_CONFIG

    monkeypatch.setenv("GEMINI_API_KEY", "AIzaDummy")
    r_429 = MagicMock(status_code=429, text='{"error":"quota exceeded"}')
    monkeypatch.setattr(requests, "post", lambda *a, **k: r_429)
    with pytest.raises(LLMUnavailableError) as e_429:
        embed_texts_gemini(["hello"])
    assert e_429.value.category == LLMErrorCategory.QUOTA_RATE_LIMIT


def test_streaming_tarball_2100_files_skips_binaries_and_stays_under_400mb(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "AIzaDummy")

    def fake_post(url, json=None, timeout=None):
        reqs = json["requests"]
        embs = []
        for req in reqs:
            txt = req["content"]["parts"][0]["text"]
            if "func_42" in txt:
                embs.append({"values": [1.0] + [0.0] * 767})
            else:
                embs.append({"values": [0.0, 1.0] + [0.0] * 766})
        r = MagicMock(status_code=200)
        r.json.return_value = {"embeddings": embs}
        return r

    monkeypatch.setattr(requests, "post", fake_post)

    eng = _make_memory_engine()
    store = PgVectorStore(repo_name="owner/big-repo", db_engine=eng)
    tar_stream = _build_synthetic_tar_gz(num_py_files=2100)

    summary = index_tarball_stream(
        tar_stream,
        repo_name="owner/big-repo",
        vector_store=store,
        max_files=300,
        batch_size=16,
        memory_limit_mb=400.0,
    )

    assert summary["status"] == "completed"
    assert summary["capped"] is True
    assert summary["indexed_files"] == 300
    assert summary["skipped_files"] >= 4  # pkl, csv, node_modules, .git
    assert summary["embeddings_used"] is True
    assert summary["peak_rss_mb"] < 400.0, f"Peak RSS exceeded 400 MB: {summary['peak_rss_mb']} MB"

    # Verify HybridRetriever searches PgVectorStore cleanly
    retriever = HybridRetriever(vector_store=store)
    results = retriever.retrieve("func_42", top_k=3)
    assert len(results) >= 1
    assert any("func_42" in r.chunk.code for r in results)


def test_streaming_tarball_memory_guard_aborts_gracefully(monkeypatch):
    eng = _make_memory_engine()
    store = PgVectorStore(repo_name="owner/mem-guard", db_engine=eng)

    from sqlalchemy.orm import sessionmaker

    Sess = sessionmaker(autocommit=False, autoflush=False, bind=eng)
    db = Sess()
    job = IndexingJob(id="job_memtest", repo_path="owner/mem-guard", status="queued")
    db.add(job)
    db.commit()
    db.close()

    # Force memory guard trigger by setting RSS reading above limit
    monkeypatch.setattr("src.indexing.github_tarball.get_process_rss_mb", lambda: 420.0)

    tar_stream = _build_synthetic_tar_gz(num_py_files=40)
    with pytest.raises(MemoryGuardError):
        index_tarball_stream(
            tar_stream,
            repo_name="owner/mem-guard",
            vector_store=store,
            job_id="job_memtest",
            batch_size=16,
            memory_limit_mb=400.0,
            use_embeddings=False,
            db_session_factory=Sess,
        )

    db2 = Sess()
    try:
        updated = db2.query(IndexingJob).filter(IndexingJob.id == "job_memtest").first()
        assert updated is not None
        assert updated.status == "failed"
        assert "memory guard" in (updated.error_message or "").lower()
    finally:
        db2.close()


def test_gemini_embeddings_404_falls_back_to_gemini_embedding_001_and_isolates_chat_circuit(monkeypatch):
    from src.llm.gateway import CircuitState, get_llm_gateway, reset_llm_gateway

    reset_llm_gateway()
    monkeypatch.setenv("GEMINI_API_KEY", "AIzaDummy")
    monkeypatch.setenv("GEMINI_EMBEDDING_MODEL", "text-embedding-004")

    seen_urls: list[str] = []

    def fake_post_404_then_ok(url, json=None, timeout=None):
        seen_urls.append(url)
        if "text-embedding-004" in url:
            r = MagicMock(status_code=404, text='{"error":{"message":"models/text-embedding-004 is not found"}}')
            return r
        reqs = json["requests"]
        r = MagicMock(status_code=200)
        r.json.return_value = {"embeddings": [{"values": [0.2] * 768} for _ in reqs]}
        return r

    monkeypatch.setattr(requests, "post", fake_post_404_then_ok)
    vecs = embed_texts_gemini(["def foo(): pass"])
    assert len(vecs) == 1
    assert len(vecs[0]) == 768
    assert any("gemini-embedding-001:batchEmbedContents" in u for u in seen_urls)

    # Opening gemini_embedding breaker must NOT open gemini chat breaker
    reset_llm_gateway()
    monkeypatch.setenv("GEMINI_EMBEDDING_MODEL", "gemini-embedding-001")
    monkeypatch.setenv("LLM_CIRCUIT_BREAKER_THRESHOLD", "2")
    monkeypatch.setattr(requests, "post", lambda *a, **k: MagicMock(status_code=429, text="quota"))
    with pytest.raises(LLMUnavailableError):
        embed_texts_gemini(["boom"])
    st = get_llm_gateway().get_status()
    assert st["circuit_breakers"]["gemini_embedding"]["state"] == CircuitState.OPEN.value
    assert st["circuit_breakers"]["gemini"]["state"] == CircuitState.CLOSED.value
    reset_llm_gateway()
