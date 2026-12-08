"""Task 1 tests: Embedding model provenance, mismatch detection, BM25 fallback, and EMBEDDING_ALLOW_FALLBACK."""
from __future__ import annotations

import logging
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from src.config.settings import get_settings
from src.context.repository_context import RepositoryContextService
from src.indexing.vector_store import (
    build_embedding_function_with_meta,
    check_collection_embedding_compatibility,
)
from src.retrieval.retriever import HybridRetriever
from src.schema import Chunk


class _FakeCollection:
    def __init__(self, metadata: dict | None, chunks: list[Chunk]):
        self.metadata = metadata
        self._chunks = chunks
        self.query_called = False

    def count(self):
        return len(self._chunks)

    def get(self):
        return {
            "ids": [c.id for c in self._chunks],
            "documents": [c.code for c in self._chunks],
            "metadatas": [
                {
                    "file_path": c.file_path,
                    "start_line": c.start_line,
                    "end_line": c.end_line,
                    "type": c.type,
                    "name": c.name,
                    "parent_name": c.parent_name or "",
                    "imports": "[]",
                }
                for c in self._chunks
            ],
        }

    def query(self, *args, **kwargs):
        self.query_called = True
        raise AssertionError("vector_search must NOT be called on embedding mismatch!")


def test_mismatch_different_dim_and_same_dim_different_name(tmp_path: Path, caplog):
    chunks = [
        Chunk(id="c1", file_path="helper.py", start_line=1, end_line=3, type="function", name="sanitize", code="def sanitize(x): return x")
    ]

    # Case 1: dim 8 vs dim 16
    col_a = _FakeCollection({"embedding_model": "model-A", "embedding_dim": 8}, chunks)
    ret_b = HybridRetriever(
        collection=col_a,
        active_embedding_meta={"embedding_model": "model-B", "embedding_dim": 16},
        repo_id="repo_dim",
    )
    with caplog.at_level(logging.WARNING):
        res = ret_b.retrieve("sanitize", top_k=3)
    assert col_a.query_called is False
    assert "embedding_model_mismatch" in (ret_b.embedding_mismatch_reason or "")
    assert len(res) >= 1  # BM25 fallback still returns results
    assert any("repo_dim" in r.message for r in caplog.records)

    # Case 2: same dim (8) but different model name
    col_c = _FakeCollection({"embedding_model": "model-A", "embedding_dim": 8}, chunks)
    ret_c = HybridRetriever(
        collection=col_c,
        active_embedding_meta={"embedding_model": "model-C", "embedding_dim": 8},
        repo_id="repo_name",
    )
    res2 = ret_c.retrieve("sanitize", top_k=3)
    assert col_c.query_called is False
    assert "embedding_model_mismatch" in (ret_c.embedding_mismatch_reason or "")
    assert len(res2) >= 1


def test_legacy_collection_without_metadata_surfaces_partial_context(tmp_path: Path):
    target = tmp_path / "app.py"
    target.write_text("def run():\n    return sanitize('hi')\n", encoding="utf-8")
    chunks = [
        Chunk(id="c1", file_path="helper.py", start_line=1, end_line=2, type="function", name="sanitize", code="def sanitize(x): return x")
    ]
    legacy_col = _FakeCollection(metadata=None, chunks=chunks)
    ret = HybridRetriever(
        collection=legacy_col,
        active_embedding_meta={"embedding_model": "model-A", "embedding_dim": 8},
        repo_id="legacy_repo",
    )
    svc = RepositoryContextService(repo_id="legacy_repo", repo_root=tmp_path, retriever=ret)
    bundle = svc.build_context(str(target))
    assert legacy_col.query_called is False
    assert bundle.status == "unavailable" or bundle.status == "partial"
    assert "embedding_metadata_missing" in bundle.reason


def test_embedding_allow_fallback_behavior(monkeypatch):
    get_settings.cache_clear()
    monkeypatch.setenv("EMBEDDING_MODEL", "nonexistent/model-xyz")
    monkeypatch.setenv("EMBEDDING_ALLOW_FALLBACK", "false")

    with patch(
        "src.indexing.vector_store.embedding_functions.SentenceTransformerEmbeddingFunction",
        side_effect=RuntimeError("offline"),
    ):
        with pytest.raises(RuntimeError, match="EMBEDDING_ALLOW_FALLBACK=false"):
            build_embedding_function_with_meta()

    get_settings.cache_clear()
    monkeypatch.setenv("EMBEDDING_ALLOW_FALLBACK", "true")
    with patch(
        "src.indexing.vector_store.embedding_functions.SentenceTransformerEmbeddingFunction",
        side_effect=RuntimeError("offline"),
    ):
        ef, meta = build_embedding_function_with_meta()
        assert meta["embedding_fallback"] is True
        assert meta["embedding_model"] == "default_embedding_function"
        assert meta["embedding_dim"] > 0
    get_settings.cache_clear()
