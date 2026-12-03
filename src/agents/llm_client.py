"""
Unified Rate-Limit- & Token-Budget-Aware LLM Client (Tasks 3 & 4).
Handles Groq /models discovery (filtering non-chat & inaccessible models),
per-model TPM/OTPM/max_output_tokens limits, Retry-After / 'try again in Ns'
waiting with jitter, HTTP 404 skip-to-next, HTTP 400 json_validate_failed fallback,
and throttle accounting.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import random
import re
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

import requests

from src.config.settings import get_settings

logger = logging.getLogger("ai_engineer.agents.llm_client")

NON_CHAT_MODEL_PATTERNS = ("whisper", "orpheus", "prompt-guard", "safeguard")

DEFAULT_GROQ_MODEL_LIMITS: Dict[str, Dict[str, int]] = {
    "openai/gpt-oss-120b": {"tpm": 8000, "otpm": 8000, "max_output_tokens": 1500, "context_window": 131072},
    "openai/gpt-oss-20b": {"tpm": 8000, "otpm": 8000, "max_output_tokens": 1500, "context_window": 131072},
    "qwen/qwen3.8-27b": {"tpm": 6000, "otpm": 1000, "max_output_tokens": 900, "context_window": 32768},
}
_FALLBACK_LIMIT = {"tpm": 8000, "otpm": 2000, "max_output_tokens": 1024, "context_window": 32768}

_STATS_LOCK = threading.Lock()
_THROTTLE_STATS: Dict[str, Any] = {
    "throttled_calls": 0,
    "throttle_wait_seconds": 0.0,
    "model_fallbacks": [],
    "skipped_models": [],
    "json_400_retries": 0,
}

_MODELS_CACHE_LOCK = threading.Lock()
_MODELS_CACHE: Dict[str, List[str]] = {}


def reset_models_cache() -> None:
    with _MODELS_CACHE_LOCK:
        _MODELS_CACHE.clear()


def reset_throttle_stats() -> None:
    with _STATS_LOCK:
        _THROTTLE_STATS.update({
            "throttled_calls": 0,
            "throttle_wait_seconds": 0.0,
            "model_fallbacks": [],
            "skipped_models": [],
            "json_400_retries": 0,
        })


def get_throttle_stats() -> Dict[str, Any]:
    with _STATS_LOCK:
        return {
            "throttled_calls": int(_THROTTLE_STATS["throttled_calls"]),
            "throttle_wait_seconds": round(float(_THROTTLE_STATS["throttle_wait_seconds"]), 3),
            "model_fallbacks": list(_THROTTLE_STATS["model_fallbacks"]),
            "skipped_models": list(_THROTTLE_STATS["skipped_models"]),
            "json_400_retries": int(_THROTTLE_STATS["json_400_retries"]),
        }


def get_model_limits(model_name: str) -> Dict[str, int]:
    settings = get_settings()
    custom: Dict[str, Dict[str, int]] = {}
    if settings.groq_model_limits_json:
        try:
            custom = json.loads(settings.groq_model_limits_json)
        except Exception:
            custom = {}
    if model_name in custom:
        return {**_FALLBACK_LIMIT, **custom[model_name]}
    if model_name in DEFAULT_GROQ_MODEL_LIMITS:
        return dict(DEFAULT_GROQ_MODEL_LIMITS[model_name])
    return dict(_FALLBACK_LIMIT)


def estimate_tokens(text: str) -> int:
    if not text:
        return 0
    return max(1, len(text) // 4)


def _is_chat_model(model_id: str) -> bool:
    low = model_id.lower()
    return not any(pat in low for pat in NON_CHAT_MODEL_PATTERNS)


def discover_accessible_groq_models(
    api_key: str,
    timeout: float = 5.0,
) -> Optional[List[str]]:
    """
    Query GET https://api.groq.com/openai/v1/models and return accessible chat model IDs,
    excluding non-chat models (whisper, orpheus, prompt-guard, safeguard).
    Cached per API key hash; returns None if discovery fails/is disabled.
    """
    settings = get_settings()
    if not settings.groq_models_discovery_enabled or not api_key:
        return None

    key_hash = hashlib.sha256(api_key.encode("utf-8")).hexdigest()[:16]
    with _MODELS_CACHE_LOCK:
        if key_hash in _MODELS_CACHE:
            return list(_MODELS_CACHE[key_hash])

    base = settings.groq_api_url.split("/chat/completions")[0].rstrip("/")
    models_url = f"{base}/models"
    try:
        resp = requests.get(
            models_url,
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=timeout,
        )
        if resp.status_code != 200:
            logger.warning("Groq /models returned HTTP %d; using configured chain without filtering", resp.status_code)
            return None
        data = resp.json().get("data") or []
        accessible: List[str] = []
        for item in data:
            mid = str(item.get("id") or "").strip()
            if not mid:
                continue
            if not _is_chat_model(mid):
                logger.info("Skipping non-chat Groq model from /models: %s", mid)
                continue
            accessible.append(mid)
        with _MODELS_CACHE_LOCK:
            _MODELS_CACHE[key_hash] = accessible
        return list(accessible)
    except Exception as err:
        logger.warning("Groq /models discovery error (%s); using configured chain", err)
        return None


def resolve_groq_chain(
    api_key: Optional[str] = None,
) -> Tuple[List[str], List[str], Optional[List[str]]]:
    """
    Build the active Groq model chain filtered against accessible chat models.
    Returns `(active_chain, skipped_reasons, accessible_chat_models)`.
    """
    settings = get_settings()
    primary = (os.getenv("GROQ_MODEL") or settings.groq_model).strip() or settings.groq_model
    raw_chain = [primary] + [
        m.strip() for m in settings.groq_fallback_models.split(",") if m.strip() and m.strip() != primary
    ]

    key = (api_key or os.getenv("GROQ_API_KEY") or settings.groq_api_key or "").strip().strip("'\"")
    accessible = discover_accessible_groq_models(key) if key else None
    if accessible is None:
        filtered = [m for m in raw_chain if _is_chat_model(m)]
        skipped = [f"{m} (non-chat model)" for m in raw_chain if not _is_chat_model(m)]
        return filtered, skipped, None

    accessible_set = set(accessible)
    active: List[str] = []
    skipped_reasons: List[str] = []
    for m in raw_chain:
        if not _is_chat_model(m):
            skipped_reasons.append(f"{m} (non-chat model)")
        elif m not in accessible_set:
            skipped_reasons.append(f"{m} (not in accessible Groq /models)")
        else:
            active.append(m)

    for reason in skipped_reasons:
        logger.info("Groq chain skipped %s", reason)

    return active, skipped_reasons, accessible


def parse_retry_after_seconds(resp: requests.Response) -> Optional[float]:
    ra = resp.headers.get("Retry-After") or resp.headers.get("retry-after")
    if ra:
        try:
            return max(0.0, float(ra))
        except ValueError:
            pass
    body = resp.text or ""
    m = re.search(r"try again in\s+([0-9]+(?:\.[0-9]+)?)\s*(ms|s|m)?", body, re.IGNORECASE)
    if m:
        val = float(m.group(1))
        unit = (m.group(2) or "s").lower()
        if unit == "ms":
            return val / 1000.0
        if unit == "m":
            return val * 60.0
        return val
    return None


def call_groq_chat(
    messages: List[Dict[str, str]],
    groq_api_key: Optional[str] = None,
    requested_max_tokens: int = 1200,
    temperature: float = 0.1,
    json_mode: bool = False,
    timeout: Optional[float] = None,
    max_wait_seconds: Optional[float] = None,
) -> Optional[str]:
    """
    Execute a Groq chat completion across the resolved model chain, respecting
    /models accessibility, per-model TPM/OTPM/max_output_tokens limits,
    Retry-After backoff, HTTP 404 skip-to-next, and HTTP 400 json_validate_failed.
    """
    settings = get_settings()
    key = (groq_api_key or os.getenv("GROQ_API_KEY") or settings.groq_api_key or "").strip().strip("'\"")
    if not key:
        return None

    eff_timeout = timeout if timeout is not None else settings.llm_timeout_seconds
    wait_budget = max_wait_seconds if max_wait_seconds is not None else settings.groq_max_retry_wait_seconds

    chain, _skipped, accessible = resolve_groq_chain(key)
    if not chain:
        logger.error(
            "No configured Groq models are accessible for this key. Accessible chat models: %s",
            accessible if accessible is not None else "unknown",
        )
        return None

    full_input_text = "\n".join(m.get("content", "") for m in messages)
    est_in = estimate_tokens(full_input_text)
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
    url = settings.groq_api_url
    wait_used = 0.0

    for idx, model in enumerate(chain):
        lim = get_model_limits(model)
        capped_max_tokens = min(int(requested_max_tokens), int(lim["max_output_tokens"]), int(lim["otpm"]))
        if est_in + capped_max_tokens > int(lim["tpm"]) or est_in + capped_max_tokens > int(lim["context_window"]):
            logger.warning(
                "Skipping Groq model %s: est_in=%d + max_out=%d exceeds tpm=%d/ctx=%d",
                model, est_in, capped_max_tokens, lim["tpm"], lim["context_window"],
            )
            with _STATS_LOCK:
                _THROTTLE_STATS["skipped_models"].append(model)
            continue

        payload: Dict[str, Any] = {
            "model": model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": capped_max_tokens,
        }
        if json_mode:
            payload["response_format"] = {"type": "json_object"}

        for attempt in range(3):
            try:
                resp = requests.post(url, headers=headers, json=payload, timeout=eff_timeout)
            except Exception as err:
                logger.warning("Groq request error on %s: %s", model, err)
                break

            if resp.status_code == 200:
                data = resp.json()
                content = (data.get("choices") or [{}])[0].get("message", {}).get("content", "")
                if content and content.strip():
                    return content
                break

            if resp.status_code == 404:
                logger.warning("Groq 404 model not found for %s; skipping to next model", model)
                with _STATS_LOCK:
                    _THROTTLE_STATS["skipped_models"].append(f"{model}:404")
                break

            if resp.status_code == 429:
                with _STATS_LOCK:
                    _THROTTLE_STATS["throttled_calls"] += 1
                ra = parse_retry_after_seconds(resp)
                wait_s = (ra if ra is not None else 2.0) + random.uniform(0.1, 0.5)
                if attempt == 0 and wait_used + wait_s <= wait_budget:
                    logger.info("Groq 429 on %s; waiting %.2fs (Retry-After=%s)", model, wait_s, ra)
                    time.sleep(wait_s)
                    wait_used += wait_s
                    with _STATS_LOCK:
                        _THROTTLE_STATS["throttle_wait_seconds"] += wait_s
                    continue
                logger.warning("Groq 429 on %s exceeds wait budget (%.2fs); falling through", model, wait_s)
                break

            if resp.status_code == 400 and "json_validate_failed" in (resp.text or "").lower() and payload.get("response_format"):
                logger.warning("Groq 400 json_validate_failed on %s; retrying once without response_format", model)
                with _STATS_LOCK:
                    _THROTTLE_STATS["json_400_retries"] += 1
                payload = dict(payload)
                payload.pop("response_format", None)
                msgs_copy = [dict(m) for m in messages]
                msgs_copy[-1]["content"] = msgs_copy[-1].get("content", "") + "\nReturn ONLY valid JSON."
                payload["messages"] = msgs_copy
                continue

            if resp.status_code in (400, 413) and "request too large" in (resp.text or "").lower():
                logger.warning("Groq %d Request too large on %s; skipping to next model", resp.status_code, model)
                break

            logger.warning("Groq HTTP %d on %s: %s", resp.status_code, model, (resp.text or "")[:200])
            break

        if idx + 1 < len(chain):
            with _STATS_LOCK:
                _THROTTLE_STATS["model_fallbacks"].append(f"{model}->{chain[idx + 1]}")

    return None
