"""
Unified Rate-Limit- & Token-Budget-Aware LLM Client (Task 3).
Handles per-model TPM/OTPM/max_output_tokens limits, Retry-After / 'try again in Ns'
waiting with jitter, HTTP 400 json_validate_failed fallback, and throttle accounting.
"""
from __future__ import annotations

import json
import logging
import os
import random
import re
import threading
import time
from typing import Any, Dict, List, Optional

import requests

from src.config.settings import get_settings

logger = logging.getLogger("ai_engineer.agents.llm_client")

DEFAULT_GROQ_MODEL_LIMITS: Dict[str, Dict[str, int]] = {
    "llama-3.3-70b-versatile": {"tpm": 12000, "otpm": 12000, "max_output_tokens": 2048, "context_window": 32768},
    "llama-3.1-8b-instant": {"tpm": 20000, "otpm": 20000, "max_output_tokens": 2048, "context_window": 32768},
    "openai/gpt-oss-120b": {"tpm": 8000, "otpm": 8000, "max_output_tokens": 1500, "context_window": 32768},
    "openai/gpt-oss-20b": {"tpm": 8000, "otpm": 8000, "max_output_tokens": 1500, "context_window": 32768},
    "qwen/qwen3.8-27b": {"tpm": 6000, "otpm": 1000, "max_output_tokens": 900, "context_window": 32768},
    "qwen/qwen3.6-27b": {"tpm": 6000, "otpm": 1000, "max_output_tokens": 900, "context_window": 32768},
}
_FALLBACK_LIMIT = {"tpm": 8000, "otpm": 2000, "max_output_tokens": 1024, "context_window": 16384}

_STATS_LOCK = threading.Lock()
_THROTTLE_STATS: Dict[str, Any] = {
    "throttled_calls": 0,
    "throttle_wait_seconds": 0.0,
    "model_fallbacks": [],
    "skipped_models": [],
    "json_400_retries": 0,
}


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
    Execute a Groq chat completion across the configured model chain, respecting
    per-model TPM/OTPM/max_output_tokens limits, Retry-After backoff, and
    HTTP 400 json_validate_failed fallback. Returns response text or None.
    """
    settings = get_settings()
    key = (groq_api_key or os.getenv("GROQ_API_KEY") or settings.groq_api_key or "").strip().strip("'\"")
    if not key:
        return None

    eff_timeout = timeout if timeout is not None else settings.llm_timeout_seconds
    wait_budget = max_wait_seconds if max_wait_seconds is not None else settings.groq_max_retry_wait_seconds

    primary = os.getenv("GROQ_MODEL", settings.groq_model).strip() or settings.groq_model
    chain = [primary] + [
        m.strip() for m in settings.groq_fallback_models.split(",") if m.strip() and m.strip() != primary
    ]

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
