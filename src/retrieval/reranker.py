"""
Cross-Encoder Re-Ranker Module — Production Enterprise Edition.
Task: TASK-R4 (Cross-Encoder Re-Ranking Pipeline)

Uses sentence-transformers CrossEncoder to compute query-code cross-attention scores
and re-scores retrieved candidate chunks for maximum precision.

Features:
- Lazy model loading & global model instance caching across instances.
- Robust exception handling & graceful fallback when inference fails.
- Batch processing & device (CPU/CUDA) selection.
- Configurable minimum score threshold filtering.
- Comprehensive logging and type annotations.
"""
from __future__ import annotations

import logging
import math
import threading
from typing import Any, Sequence
from src.config.settings import get_settings
from src.schema import Chunk, RetrievalResult

logger = logging.getLogger("ai_engineer.retrieval.reranker")

# Thread-safe in-memory cache and readiness state for stateless CrossEncoder
_MODEL_LOCK = threading.Lock()
_MODEL_CACHE: dict[str, Any] = {}
_READY_EVENT = threading.Event()
_RERANKER_STATE: dict[str, Any] = {"status": "loading", "error": None, "model": None}


def get_reranker_status() -> dict[str, Any]:
    settings = get_settings()
    if not settings.reranker_enabled:
        return {"status": "disabled", "model": settings.reranker_model}
    with _MODEL_LOCK:
        return dict(_RERANKER_STATE)


def is_reranker_ready(timeout: float = 0.0) -> bool:
    settings = get_settings()
    if not settings.reranker_enabled:
        return False
    with _MODEL_LOCK:
        if _RERANKER_STATE["status"] == "ready":
            return True
        if _RERANKER_STATE["status"] in ("failed", "disabled"):
            return False
    if timeout > 0:
        _READY_EVENT.wait(timeout=timeout)
    with _MODEL_LOCK:
        return _RERANKER_STATE["status"] == "ready"


def start_reranker_background_load(model_name: str | None = None) -> None:
    """Start loading the CrossEncoder model in a background daemon thread at app startup."""
    import importlib.util
    import sys

    settings = get_settings()
    target_model = model_name or settings.reranker_model
    if not settings.reranker_enabled:
        with _MODEL_LOCK:
            _RERANKER_STATE.update({"status": "disabled", "error": None, "model": target_model})
        _READY_EVENT.set()
        return

    if "sentence_transformers" not in sys.modules and importlib.util.find_spec("sentence_transformers") is None:
        logger.info("Optional package 'sentence_transformers' not installed; reranker disabled (using RRF).")
        with _MODEL_LOCK:
            _RERANKER_STATE.update({"status": "disabled", "error": "sentence_transformers not installed", "model": target_model})
        _READY_EVENT.set()
        return

    with _MODEL_LOCK:
        if _RERANKER_STATE["status"] == "ready" or _RERANKER_STATE.get("_started"):
            return
        _RERANKER_STATE.update({"status": "loading", "error": None, "model": target_model, "_started": True})
        _READY_EVENT.clear()

    def _bg() -> None:
        try:
            CrossEncoderReRanker(model_name=target_model).load_model()
            with _MODEL_LOCK:
                _RERANKER_STATE.update({"status": "ready", "error": None, "model": target_model})
        except Exception as err:
            logger.warning("Background CrossEncoder load failed (%s): %s", target_model, err)
            with _MODEL_LOCK:
                _RERANKER_STATE.update({"status": "failed", "error": str(err), "model": target_model})
        finally:
            _READY_EVENT.set()

    threading.Thread(target=_bg, daemon=True, name="crossencoder-loader").start()


def format_chunk_for_reranking(chunk: Chunk) -> str:
    """
    Formats a Chunk into a clean text representation optimized for cross-encoder scoring.
    Includes file path, metadata context, and source code.
    """
    parts = []
    if chunk.file_path:
        parts.append(f"File: {chunk.file_path}")
    if chunk.name:
        parts.append(f"Name: {chunk.name} ({chunk.type})")
    parts.append(f"Code:\n{chunk.code}")
    return "\n".join(parts)


class CrossEncoderReRanker:
    """
    Production Cross-Encoder Re-Ranker utilizing sentence-transformers CrossEncoder models.
    Default Model: cross-encoder/ms-marco-MiniLM-L-6-v2
    """

    def __init__(
        self,
        model_name: str = "cross-encoder/ms-marco-MiniLM-L-6-v2",
        model: Any | None = None,
        device: str | None = None,
        batch_size: int = 32,
    ) -> None:
        self.model_name = model_name
        self._model = model
        self.device = device
        self.batch_size = batch_size

    def load_model(self) -> Any:
        """
        Lazily loads and caches the sentence-transformers CrossEncoder model instance.
        """
        if self._model is not None:
            return self._model

        cache_key = f"{self.model_name}::{self.device}"
        with _MODEL_LOCK:
            if cache_key in _MODEL_CACHE:
                self._model = _MODEL_CACHE[cache_key]
                _RERANKER_STATE.update({"status": "ready", "error": None, "model": self.model_name})
                _READY_EVENT.set()
                return self._model

        logger.info("Loading CrossEncoder model '%s' (device=%s)...", self.model_name, self.device)
        try:
            from sentence_transformers import CrossEncoder

            kwargs: dict[str, Any] = {}
            if self.device:
                kwargs["device"] = self.device

            model_instance = CrossEncoder(self.model_name, **kwargs)
            with _MODEL_LOCK:
                _MODEL_CACHE[cache_key] = model_instance
                _RERANKER_STATE.update({"status": "ready", "error": None, "model": self.model_name})
            _READY_EVENT.set()
            self._model = model_instance
            logger.info("Successfully loaded and cached model '%s'.", self.model_name)
            return self._model
        except Exception as err:
            with _MODEL_LOCK:
                _RERANKER_STATE.update({"status": "failed", "error": str(err), "model": self.model_name})
            _READY_EVENT.set()
            logger.error("Failed to load CrossEncoder model '%s': %s", self.model_name, err)
            raise err

    def rerank(
        self,
        query: str,
        chunks: Sequence[Chunk],
        top_k: int = 5,
        min_score: float | None = None,
        apply_sigmoid: bool = False,
    ) -> list[RetrievalResult]:
        """
        Re-scores candidate Chunks against a query using cross-attention.

        Args:
            query: The user or agent code search query string.
            chunks: Sequence of candidate Chunk objects to re-score.
            top_k: Maximum number of high-precision results to return.
            min_score: Optional threshold to filter out results below this score.
            apply_sigmoid: Whether to map raw logit scores to [0, 1] via sigmoid.

        Returns:
            List of RetrievalResult instances sorted by descending cross-encoder score.
        """
        if not chunks:
            return []

        # Graceful fallback input validation
        valid_chunks = [c for c in chunks if c is not None and isinstance(c, Chunk)]
        if not valid_chunks:
            logger.warning("No valid Chunk objects passed for re-ranking.")
            return []

        try:
            model = self.load_model()
            pairs = [(query, format_chunk_for_reranking(chunk)) for chunk in valid_chunks]

            logger.debug(
                "Re-ranking %d candidates for query '%s' (batch_size=%d)...",
                len(pairs),
                query,
                self.batch_size,
            )

            raw_scores = model.predict(pairs, batch_size=self.batch_size)

            chunk_score_pairs: list[tuple[Chunk, float]] = []
            for chunk, score in zip(valid_chunks, raw_scores):
                val = float(score)
                if apply_sigmoid:
                    val = 1.0 / (1.0 + math.exp(-val))
                chunk_score_pairs.append((chunk, val))

            # Filter by minimum score if threshold is provided
            if min_score is not None:
                chunk_score_pairs = [pair for pair in chunk_score_pairs if pair[1] >= min_score]

            # Sort descending by cross-encoder score
            sorted_pairs = sorted(chunk_score_pairs, key=lambda x: x[1], reverse=True)

            results = [
                RetrievalResult(chunk=chunk, score=score, query=query)
                for chunk, score in sorted_pairs[:top_k]
            ]
            return results

        except Exception as err:
            logger.error("Error during cross-encoder re-ranking: %s. Falling back to input order.", err)
            # Safe production fallback: return input candidates up to top_k with default rank score
            return [
                RetrievalResult(chunk=chunk, score=1.0 / (idx + 1), query=query)
                for idx, chunk in enumerate(valid_chunks[:top_k])
            ]


__all__ = ["CrossEncoderReRanker", "format_chunk_for_reranking"]
