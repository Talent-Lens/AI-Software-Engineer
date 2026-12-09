"""Task 5 tests: CrossEncoder background startup, RRF fallback while loading, and /health status."""
from __future__ import annotations

import time
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient

from src.config.settings import get_settings
from src.retrieval import reranker as reranker_mod
from src.retrieval.retriever import HybridRetriever
from src.schema import Chunk


def test_health_reports_reranker_status(monkeypatch):
    from src.api.server import app

    get_settings.cache_clear()
    monkeypatch.setenv("RERANKER_ENABLED", "false")
    client = TestClient(app)
    resp = client.get("/api/v1/health")
    assert resp.status_code == 200
    assert resp.json()["reranker"]["status"] == "disabled"
    get_settings.cache_clear()


def test_loading_reranker_falls_back_to_rrf_without_blocking(monkeypatch):
    get_settings.cache_clear()
    monkeypatch.setenv("RERANKER_ENABLED", "true")
    monkeypatch.setenv("RERANKER_LOAD_TIMEOUT_SECONDS", "0.05")

    chunks = [
        Chunk(id="1", file_path="a.py", start_line=1, end_line=5, type="function", name="alpha", code="def alpha(): return 1"),
        Chunk(id="2", file_path="b.py", start_line=1, end_line=5, type="function", name="beta", code="def beta(): return 2"),
    ]
    retriever = HybridRetriever(chunks=chunks)

    with reranker_mod._MODEL_LOCK:
        prev_state = dict(reranker_mod._RERANKER_STATE)
        reranker_mod._RERANKER_STATE.update({"status": "loading", "error": None})
        reranker_mod._READY_EVENT.clear()

    try:
        t0 = time.perf_counter()
        results = retriever.retrieve("alpha", top_k=2, rerank=True)
        elapsed = time.perf_counter() - t0
        assert elapsed < 1.0
        assert len(results) == 2
        assert results[0].chunk.name == "alpha"
    finally:
        with reranker_mod._MODEL_LOCK:
            reranker_mod._RERANKER_STATE.update(prev_state)
        get_settings.cache_clear()


def test_ready_reranker_is_used(monkeypatch):
    get_settings.cache_clear()
    monkeypatch.setenv("RERANKER_ENABLED", "true")
    monkeypatch.setenv("RERANKER_LOAD_TIMEOUT_SECONDS", "0.1")

    chunks = [
        Chunk(id="1", file_path="a.py", start_line=1, end_line=5, type="function", name="alpha", code="def alpha(): return 1"),
        Chunk(id="2", file_path="b.py", start_line=1, end_line=5, type="function", name="beta", code="def beta(): return 2"),
    ]
    retriever = HybridRetriever(chunks=chunks)

    fake_model = MagicMock()
    fake_model.predict.return_value = [0.1, 0.9]
    cache_key = f"{get_settings().reranker_model}::None"

    with reranker_mod._MODEL_LOCK:
        prev_state = dict(reranker_mod._RERANKER_STATE)
        reranker_mod._MODEL_CACHE[cache_key] = fake_model
        reranker_mod._RERANKER_STATE.update({"status": "ready", "error": None})
        reranker_mod._READY_EVENT.set()

    try:
        results = retriever.retrieve("alpha", top_k=2, rerank=True)
        assert fake_model.predict.called
        assert results[0].chunk.name == "beta"
    finally:
        with reranker_mod._MODEL_LOCK:
            reranker_mod._MODEL_CACHE.pop(cache_key, None)
            reranker_mod._RERANKER_STATE.update(prev_state)
        get_settings.cache_clear()


def test_background_reranker_disables_cleanly_without_sentence_transformers(monkeypatch):
    import importlib.util
    import sys

    get_settings.cache_clear()
    monkeypatch.setenv("RERANKER_ENABLED", "true")
    monkeypatch.delitem(sys.modules, "sentence_transformers", raising=False)
    orig_find_spec = importlib.util.find_spec
    monkeypatch.setattr(
        importlib.util,
        "find_spec",
        lambda name, package=None: None if name == "sentence_transformers" else orig_find_spec(name, package),
    )

    with reranker_mod._MODEL_LOCK:
        prev_state = dict(reranker_mod._RERANKER_STATE)
        reranker_mod._RERANKER_STATE.update({"status": "loading", "error": None, "_started": False})

    try:
        reranker_mod.start_reranker_background_load()
        st = reranker_mod.get_reranker_status()
        assert st["status"] == "disabled"
    finally:
        with reranker_mod._MODEL_LOCK:
            reranker_mod._RERANKER_STATE.update(prev_state)
        reranker_mod._READY_EVENT.set()
        get_settings.cache_clear()
