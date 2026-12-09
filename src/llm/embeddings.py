"""
Resilient Gemini Embedding API Client.

Replaces local PyTorch / SentenceTransformer / ONNX models with bounded-batch
HTTP calls to Gemini's batchEmbedContents endpoint, integrated with LLMGateway's
circuit breaker and error classification.
"""
from __future__ import annotations

import logging
import os
import random
import time
from typing import Sequence

import requests

from src.llm.gateway import (
    LLMErrorCategory,
    LLMUnavailableError,
    _is_transient,
    classify_http_error,
    get_llm_gateway,
)

logger = logging.getLogger("ai_engineer.llm.embeddings")

DEFAULT_GEMINI_EMBEDDING_MODEL = "gemini-embedding-001"
EMBEDDING_DIMENSION = 768
MAX_BATCH_SIZE = 32


def _get_batch_size(requested: int | None = None) -> int:
    if requested is not None:
        return max(1, min(MAX_BATCH_SIZE, int(requested)))
    raw = os.getenv("EMBEDDING_BATCH_SIZE", "16").strip()
    try:
        return max(1, min(MAX_BATCH_SIZE, int(raw)))
    except ValueError:
        return 16


def embed_texts_gemini(
    texts: Sequence[str],
    batch_size: int | None = None,
    model: str | None = None,
    timeout: float | None = None,
) -> list[list[float]]:
    """
    Embeds a sequence of strings using the Gemini batchEmbedContents API.
    Enforces batch_size <= 32, circuit breaker protection, and bounded retries
    for transient errors only.
    """
    if not texts:
        return []

    gateway = get_llm_gateway()
    if not gateway.enabled:
        raise LLMUnavailableError("Embeddings disabled via LLM_ENABLED=false", LLMErrorCategory.DISABLED, "gemini")

    api_key = (os.getenv("GEMINI_API_KEY") or "").strip().strip("'\"")
    if not api_key:
        raise LLMUnavailableError("GEMINI_API_KEY is not configured", LLMErrorCategory.AUTH_CONFIG, "gemini")

    breaker_key = "gemini_embedding"
    if not gateway._can_attempt(breaker_key):
        raise LLMUnavailableError("Gemini embedding circuit breaker is OPEN", LLMErrorCategory.CIRCUIT_OPEN, "gemini")

    eff_model = (model or os.getenv("GEMINI_EMBEDDING_MODEL") or DEFAULT_GEMINI_EMBEDDING_MODEL).replace("models/", "")
    eff_batch = _get_batch_size(batch_size)
    eff_timeout = timeout if timeout is not None else gateway.timeout_seconds

    def _build_request(model_name: str, batch_texts: Sequence[str]) -> tuple[str, dict]:
        req_url = (
            f"https://generativelanguage.googleapis.com/v1beta/models/"
            f"{model_name}:batchEmbedContents?key={api_key}"
        )
        req_payload = {
            "requests": [
                {
                    "model": f"models/{model_name}",
                    "content": {"parts": [{"text": (t or "")[:8000]}]},
                    "outputDimensionality": EMBEDDING_DIMENSION,
                }
                for t in batch_texts
            ]
        }
        return req_url, req_payload

    all_embeddings: list[list[float]] = []
    for start in range(0, len(texts), eff_batch):
        batch = texts[start : start + eff_batch]
        active_model = eff_model
        model_fallbacks = [DEFAULT_GEMINI_EMBEDDING_MODEL] if eff_model != DEFAULT_GEMINI_EMBEDDING_MODEL else []

        max_tries = 1 + gateway.max_retries
        last_err: LLMUnavailableError | None = None
        batch_vecs: list[list[float]] | None = None

        attempt = 0
        while attempt < max_tries:
            url, payload = _build_request(active_model, batch)
            try:
                resp = requests.post(url, json=payload, timeout=eff_timeout)
            except requests.Timeout as exc:
                last_err = LLMUnavailableError("Gemini embedding request timed out", LLMErrorCategory.TIMEOUT, "gemini")
                if attempt < max_tries - 1:
                    time.sleep(0.2 * (2 ** attempt) + random.uniform(0.0, 0.1))
                    attempt += 1
                    continue
                gateway._record_failure(breaker_key, last_err.category, str(last_err))
                raise last_err from exc
            except requests.RequestException as exc:
                last_err = LLMUnavailableError(
                    f"Gemini embedding network error: {type(exc).__name__}",
                    LLMErrorCategory.PROVIDER_OUTAGE,
                    "gemini",
                )
                if attempt < max_tries - 1:
                    time.sleep(0.2 * (2 ** attempt) + random.uniform(0.0, 0.1))
                    attempt += 1
                    continue
                gateway._record_failure(breaker_key, last_err.category, str(last_err))
                raise last_err from exc

            if resp.status_code == 404 and model_fallbacks:
                fallback_model = model_fallbacks.pop(0)
                logger.warning(
                    "Gemini embedding model '%s' returned HTTP 404; retrying with '%s'",
                    active_model,
                    fallback_model,
                )
                active_model = fallback_model
                eff_model = fallback_model
                continue

            if resp.status_code != 200:
                cat = classify_http_error(resp.status_code, resp.text)
                last_err = LLMUnavailableError(
                    f"Gemini embedding HTTP {resp.status_code}",
                    category=cat,
                    provider="gemini",
                    status_code=resp.status_code,
                )
                if _is_transient(cat) and attempt < max_tries - 1:
                    time.sleep(0.2 * (2 ** attempt) + random.uniform(0.0, 0.1))
                    attempt += 1
                    continue
                gateway._record_failure(breaker_key, cat, str(last_err))
                raise last_err

            try:
                data = resp.json()
                embs = data.get("embeddings") or []
                batch_vecs = [list(map(float, item["values"])) for item in embs]
                if len(batch_vecs) != len(batch):
                    raise ValueError(f"Expected {len(batch)} embeddings, got {len(batch_vecs)}")
            except Exception as exc:
                err = LLMUnavailableError(
                    f"Malformed Gemini embedding response: {exc}",
                    LLMErrorCategory.MALFORMED_RESPONSE,
                    "gemini",
                )
                gateway._record_failure(breaker_key, err.category, str(err))
                raise err from exc

            gateway._record_success(breaker_key)
            break

        if batch_vecs is None:
            raise last_err or LLMUnavailableError("Gemini embedding failed", LLMErrorCategory.UNKNOWN, "gemini")
        all_embeddings.extend(batch_vecs)

    return all_embeddings
