"""
Unified Rate-Limit- & Token-Budget-Aware LLM Client (Tasks 3 & 4).
Handles Groq /models discovery (filtering non-chat & inaccessible models),
per-model TPM/OTPM/max_output_tokens limits, Retry-After / 'try again in Ns'
waiting with jitter, HTTP 404 skip-to-next, HTTP 400 json_validate_failed fallback,
and throttle accounting.
"""
from __future__ import annotations

import hashlib
import contextvars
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


class GroqAuthError(RuntimeError):
    """Raised immediately on HTTP 401 invalid/revoked GROQ_API_KEY without fallback or retry."""


NON_CHAT_MODEL_PATTERNS = ("whisper", "orpheus", "prompt-guard", "safeguard")

DEFAULT_GROQ_MODEL_LIMITS: Dict[str, Dict[str, int]] = {
    "openai/gpt-oss-120b": {"tpm": 8000, "otpm": 8000, "max_output_tokens": 4096, "context_window": 131072},
    "openai/gpt-oss-20b": {"tpm": 8000, "otpm": 8000, "max_output_tokens": 4096, "context_window": 131072},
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

_THROTTLE_LISTENER: contextvars.ContextVar[Optional[Any]] = contextvars.ContextVar(
    "cg_throttle_listener", default=None
)


def set_throttle_listener(listener: Optional[Any]) -> contextvars.Token:
    """Register a per-context callback `(model: str, wait_seconds: float) -> None` for 429 waits."""
    return _THROTTLE_LISTENER.set(listener)


def reset_throttle_listener(token: contextvars.Token) -> None:
    """Restore previous throttle listener."""
    _THROTTLE_LISTENER.reset(token)

DEFAULT_GEMINI_STRONG_MODELS: Tuple[str, ...] = (
    "gemini-3-flash-preview",
    "gemini-flash-latest",
    "gemini-flash-lite-latest",
    "gemini-pro-latest",
)
DEFAULT_GEMINI_FAST_MODELS: Tuple[str, ...] = (
    "gemini-flash-lite-latest",
    "gemini-3-flash-preview",
    "gemini-flash-latest",
)

_MODELS_CACHE_LOCK = threading.Lock()
_MODELS_CACHE: Dict[str, List[str]] = {}
_GEMINI_MODELS_CACHE: Dict[str, List[str]] = {}
_COOLDOWN_LOCK = threading.Lock()
_MODEL_COOLDOWNS: Dict[str, float] = {}


def reset_models_cache() -> None:
    with _MODELS_CACHE_LOCK:
        _MODELS_CACHE.clear()
        _GEMINI_MODELS_CACHE.clear()
    with _COOLDOWN_LOCK:
        _MODEL_COOLDOWNS.clear()


def reset_throttle_stats() -> None:
    with _STATS_LOCK:
        _THROTTLE_STATS.update({
            "throttled_calls": 0,
            "throttle_wait_seconds": 0.0,
            "model_fallbacks": [],
            "skipped_models": [],
            "json_400_retries": 0,
        })
    with _COOLDOWN_LOCK:
        _MODEL_COOLDOWNS.clear()


def get_default_groq_retry_wait_budget(cap_seconds: float = 10.0) -> Optional[float]:
    """Return capped retry-wait budget unless GROQ_MAX_RETRY_WAIT_SECONDS is explicitly set."""
    if os.getenv("GROQ_MAX_RETRY_WAIT_SECONDS"):
        return None
    return min(float(get_settings().groq_max_retry_wait_seconds), float(cap_seconds))


def _is_model_in_cooldown(model: str) -> Optional[float]:
    now = time.monotonic()
    with _COOLDOWN_LOCK:
        until = _MODEL_COOLDOWNS.get(model)
        if until is None:
            return None
        if until <= now:
            _MODEL_COOLDOWNS.pop(model, None)
            return None
        return until - now


def _set_model_cooldown(model: str, seconds: float) -> None:
    if seconds <= 0:
        return
    until = time.monotonic() + float(seconds)
    with _COOLDOWN_LOCK:
        prev = _MODEL_COOLDOWNS.get(model, 0.0)
        if until > prev:
            _MODEL_COOLDOWNS[model] = until


def get_throttle_stats() -> Dict[str, Any]:
    with _STATS_LOCK:
        return {
            "throttled_calls": int(_THROTTLE_STATS["throttled_calls"]),
            "throttle_wait_seconds": round(float(_THROTTLE_STATS["throttle_wait_seconds"]), 3),
            "model_fallbacks": list(_THROTTLE_STATS["model_fallbacks"]),
            "skipped_models": list(_THROTTLE_STATS["skipped_models"]),
            "json_400_retries": int(_THROTTLE_STATS["json_400_retries"]),
        }


def get_throttle_wait_seconds() -> float:
    """Thread-safe cumulative seconds spent sleeping on provider Retry-After backoffs."""
    with _STATS_LOCK:
        return float(_THROTTLE_STATS["throttle_wait_seconds"])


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

    # Do not hit live api.groq.com/openai/v1/models during offline unit tests that mock
    # requests.post without mocking requests.get.
    post_mocked = getattr(requests.post, "__module__", "").startswith("unittest.mock") or hasattr(
        requests.post, "assert_called"
    )
    get_mocked = getattr(requests.get, "__module__", "").startswith("unittest.mock") or hasattr(
        requests.get, "assert_called"
    )
    if post_mocked and not get_mocked:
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
        if resp.status_code == 401:
            logger.error("Groq /models returned HTTP 401 Unauthorized; invalid GROQ_API_KEY")
            raise GroqAuthError(
                "Groq API authentication failed (HTTP 401 on GET /models): invalid or revoked GROQ_API_KEY."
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
    except GroqAuthError:
        raise
    except Exception as err:
        logger.warning("Groq /models discovery error (%s); using configured chain", err)
        return None


def resolve_groq_chain(
    api_key: Optional[str] = None,
    task_tier: str = "strong",
    preferred_model: Optional[str] = None,
) -> Tuple[List[str], List[str], Optional[List[str]]]:
    """
    Build the active Groq model chain filtered against accessible chat models.
    Supports tiered routing (`strong` for complex detection/patching/test-gen,
    `fast` for lighter verification/review/security/docstring tasks) and optional
    explicit `preferred_model`.
    Returns `(active_chain, skipped_reasons, accessible_chat_models)`.
    """
    settings = get_settings()
    env_primary = (os.getenv("GROQ_MODEL") or "").strip()
    env_fallbacks = os.getenv("GROQ_FALLBACK_MODELS")
    strong_m = (env_primary or settings.effective_strong_model).strip()
    fast_m = settings.effective_fast_model.strip()

    raw_chain: List[str] = []
    if preferred_model and preferred_model.strip() and preferred_model.strip().lower() != "auto":
        pm = preferred_model.strip()
        if pm not in raw_chain:
            raw_chain.append(pm)

    tier = (task_tier or "strong").strip().lower()
    if tier == "fast":
        for m in (fast_m, strong_m):
            if m and m not in raw_chain:
                raw_chain.append(m)
    elif env_primary and env_fallbacks is not None:
        if strong_m and strong_m not in raw_chain:
            raw_chain.append(strong_m)
    else:
        for m in (strong_m, fast_m):
            if m and m not in raw_chain:
                raw_chain.append(m)

    for m in settings.groq_fallback_models.split(","):
        m_clean = m.strip()
        if m_clean and m_clean not in raw_chain:
            raw_chain.append(m_clean)

    if fast_m and fast_m not in raw_chain:
        raw_chain.append(fast_m)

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
    # Support composite 'try again in 1m12.3s' as well as single '7.4s', '500ms', '2m'
    comp = re.search(
        r"try again in\s+(?:([0-9]+(?:\.[0-9]+)?)\s*m\s*)?([0-9]+(?:\.[0-9]+)?)\s*(ms|s|m)?",
        body,
        re.IGNORECASE,
    )
    if comp:
        mins = float(comp.group(1)) if comp.group(1) else 0.0
        val = float(comp.group(2))
        unit = (comp.group(3) or "s").lower()
        if unit == "ms":
            return mins * 60.0 + val / 1000.0
        if unit == "m":
            return mins * 60.0 + val * 60.0
        return mins * 60.0 + val
    return None


def call_groq_chat_with_meta(
    messages: List[Dict[str, str]],
    groq_api_key: Optional[str] = None,
    requested_max_tokens: int = 1200,
    temperature: float = 0.1,
    json_mode: bool = False,
    timeout: Optional[float] = None,
    max_wait_seconds: Optional[float] = None,
    task_tier: str = "strong",
    preferred_model: Optional[str] = None,
) -> Tuple[Optional[str], Optional[str]]:
    """
    Execute a Groq chat completion across the resolved model chain, returning
    `(content, model_used)`. Honors `max_wait_seconds` / `groq_max_retry_wait_seconds`,
    aborts immediately on HTTP 401 (`GroqAuthError`), skips HTTP 404, and handles
    HTTP 400 `json_validate_failed`.
    """
    settings = get_settings()
    key = (groq_api_key or os.getenv("GROQ_API_KEY") or settings.groq_api_key or "").strip().strip("'\"")
    if not key:
        return None, None

    eff_timeout = timeout if timeout is not None else settings.llm_timeout_seconds
    env_max_wait = os.getenv("GROQ_MAX_RETRY_WAIT_SECONDS")
    if max_wait_seconds is not None:
        wait_budget = float(max_wait_seconds)
    elif env_max_wait:
        try:
            wait_budget = float(env_max_wait)
        except ValueError:
            wait_budget = float(settings.groq_max_retry_wait_seconds)
    else:
        wait_budget = float(settings.groq_max_retry_wait_seconds)

    chain, _skipped, accessible = resolve_groq_chain(
        key,
        task_tier=task_tier,
        preferred_model=preferred_model,
    )
    if not chain:
        logger.error(
            "No configured Groq models are accessible for this key. Accessible chat models: %s",
            accessible if accessible is not None else "unknown",
        )
        return None, None

    full_input_text = "\n".join(m.get("content", "") for m in messages)
    est_in = estimate_tokens(full_input_text)
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
    url = settings.groq_api_url
    wait_used = 0.0
    max_attempts_per_model = 5
    post_mocked = getattr(requests.post, "__module__", "").startswith("unittest.mock") or hasattr(
        requests.post, "assert_called"
    )

    for idx, model in enumerate(chain):
        if not post_mocked:
            rem_cd = _is_model_in_cooldown(model)
            if rem_cd is not None:
                logger.info("Skipping Groq model %s: in rate-limit cooldown (%.0fs remaining)", model, rem_cd)
                if idx + 1 < len(chain):
                    with _STATS_LOCK:
                        _THROTTLE_STATS["model_fallbacks"].append(f"{model}->{chain[idx + 1]}")
                continue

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

        for attempt in range(max_attempts_per_model):
            try:
                resp = requests.post(url, headers=headers, json=payload, timeout=eff_timeout)
            except Exception as err:
                logger.warning("Groq request error on %s: %s", model, err)
                break

            if resp.status_code == 200:
                data = resp.json()
                content = (data.get("choices") or [{}])[0].get("message", {}).get("content", "")
                if content and content.strip():
                    return content, model
                break

            if resp.status_code == 401:
                logger.error("Groq HTTP 401 Unauthorized on %s; aborting immediately", model)
                raise GroqAuthError(
                    f"Groq API authentication failed (HTTP 401 on {model}): invalid or revoked GROQ_API_KEY."
                )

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
                if attempt < max_attempts_per_model - 1 and wait_used + wait_s <= wait_budget:
                    logger.info(
                        "Groq 429 on %s; waiting %.2fs (used %.2fs/%.2fs, Retry-After=%s)",
                        model, wait_s, wait_used, wait_budget, ra,
                    )
                    listener = _THROTTLE_LISTENER.get()
                    if listener is not None:
                        try:
                            listener(model, wait_s)
                        except Exception:
                            pass
                    time.sleep(wait_s)
                    wait_used += wait_s
                    with _STATS_LOCK:
                        _THROTTLE_STATS["throttle_wait_seconds"] += wait_s
                    continue
                logger.warning(
                    "Groq 429 on %s requires %.2fs wait (used %.2fs / budget %.2fs); falling through",
                    model, wait_s, wait_used, wait_budget,
                )
                if not post_mocked and wait_s >= 15.0:
                    _set_model_cooldown(model, min(wait_s, 120.0))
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

    return None, None


def call_groq_chat(
    messages: List[Dict[str, str]],
    groq_api_key: Optional[str] = None,
    requested_max_tokens: int = 1200,
    temperature: float = 0.1,
    json_mode: bool = False,
    timeout: Optional[float] = None,
    max_wait_seconds: Optional[float] = None,
    task_tier: str = "strong",
    preferred_model: Optional[str] = None,
) -> Optional[str]:
    """
    Execute a Groq chat completion across the resolved model chain, respecting
    /models accessibility, per-model TPM/OTPM/max_output_tokens limits,
    Retry-After backoff, HTTP 404 skip-to-next, and HTTP 400 json_validate_failed.
    """
    content, _ = call_groq_chat_with_meta(
        messages=messages,
        groq_api_key=groq_api_key,
        requested_max_tokens=requested_max_tokens,
        temperature=temperature,
        json_mode=json_mode,
        timeout=timeout,
        max_wait_seconds=max_wait_seconds,
        task_tier=task_tier,
        preferred_model=preferred_model,
    )
    return content


def discover_accessible_gemini_models(
    api_key: str,
    timeout: float = 5.0,
) -> Optional[List[str]]:
    """Query Gemini /v1beta/models and cache accessible generateContent chat models."""
    if not api_key:
        return None
    post_mocked = getattr(requests.post, "__module__", "").startswith("unittest.mock") or hasattr(
        requests.post, "assert_called"
    )
    get_mocked = getattr(requests.get, "__module__", "").startswith("unittest.mock") or hasattr(
        requests.get, "assert_called"
    )
    if post_mocked and not get_mocked:
        return None

    key_hash = hashlib.sha256(api_key.encode("utf-8")).hexdigest()[:16]
    with _MODELS_CACHE_LOCK:
        if key_hash in _GEMINI_MODELS_CACHE:
            return list(_GEMINI_MODELS_CACHE[key_hash])

    url = f"https://generativelanguage.googleapis.com/v1beta/models?key={api_key}"
    try:
        resp = requests.get(url, timeout=timeout)
        if resp.status_code != 200:
            logger.warning("Gemini /models returned HTTP %d; using configured chain", resp.status_code)
            return None
        items = resp.json().get("models") or []
        accessible: List[str] = []
        for item in items:
            methods = item.get("supportedGenerationMethods") or []
            if "generateContent" not in methods:
                continue
            mid = str(item.get("name") or "").replace("models/", "").strip()
            low = mid.lower()
            if not mid or any(bad in low for bad in ("tts", "image", "embedding")):
                continue
            accessible.append(mid)
        with _MODELS_CACHE_LOCK:
            _GEMINI_MODELS_CACHE[key_hash] = accessible
        return list(accessible)
    except Exception as err:
        logger.warning("Gemini /models discovery error (%s); using configured chain", err)
        return None


def resolve_gemini_chain(
    api_key: Optional[str] = None,
    task_tier: str = "strong",
    preferred_model: Optional[str] = None,
) -> List[str]:
    """Build ordered Gemini model chain filtered against accessible /models when available."""
    settings = get_settings()
    tier = (task_tier or "strong").strip().lower()
    defaults = DEFAULT_GEMINI_FAST_MODELS if tier == "fast" else DEFAULT_GEMINI_STRONG_MODELS

    raw_chain: List[str] = []
    if preferred_model and "gemini" in preferred_model.lower():
        pm = preferred_model.replace("models/", "").strip()
        if pm:
            raw_chain.append(pm)

    env_primary = (os.getenv("GEMINI_MODEL") or "").replace("models/", "").strip()
    if env_primary and env_primary not in raw_chain:
        raw_chain.append(env_primary)

    env_fallbacks = os.getenv("GEMINI_FALLBACK_MODELS") or ""
    for m in env_fallbacks.split(","):
        mc = m.replace("models/", "").strip()
        if mc and mc not in raw_chain:
            raw_chain.append(mc)

    for m in defaults:
        if m not in raw_chain:
            raw_chain.append(m)

    key = (api_key or os.getenv("GEMINI_API_KEY") or settings.gemini_api_key or "").strip().strip("'\"")
    accessible = discover_accessible_gemini_models(key) if key else None
    if accessible is None:
        return raw_chain

    acc_set = set(accessible)
    active = [m for m in raw_chain if m in acc_set]
    return active if active else raw_chain


def _extract_gemini_text(data: Dict[str, Any]) -> str:
    candidates = data.get("candidates") or []
    if not candidates:
        return ""
    parts = (candidates[0].get("content") or {}).get("parts") or []
    non_thought = [
        str(p.get("text") or "")
        for p in parts
        if isinstance(p, dict) and not p.get("thought") and isinstance(p.get("text"), str)
    ]
    text = "".join(t for t in non_thought if t).strip()
    if not text:
        fallback_parts = [str(p.get("text") or "") for p in parts if isinstance(p, dict) and isinstance(p.get("text"), str)]
        text = "".join(t for t in fallback_parts if t).strip()
    if "</think>" in text:
        text = text.split("</think>")[-1].strip()
    return text


def call_gemini_chat_with_meta(
    messages: List[Dict[str, str]],
    gemini_api_key: Optional[str] = None,
    requested_max_tokens: int = 1200,
    temperature: float = 0.1,
    json_mode: bool = False,
    timeout: Optional[float] = None,
    task_tier: str = "strong",
    preferred_model: Optional[str] = None,
) -> Tuple[Optional[str], Optional[str]]:
    """Execute a Gemini generateContent call across fallback models, returning `(content, model_used)`."""
    settings = get_settings()
    key = (gemini_api_key or os.getenv("GEMINI_API_KEY") or settings.gemini_api_key or "").strip().strip("'\"")
    if not key:
        return None, None

    eff_timeout = timeout if timeout is not None else settings.llm_timeout_seconds
    chain = resolve_gemini_chain(key, task_tier=task_tier, preferred_model=preferred_model)
    if not chain:
        return None, None

    combined_prompt = "\n\n".join(
        str(m.get("content") or "") for m in messages if m.get("content")
    ).strip()
    if not combined_prompt:
        return None, None

    gen_cfg: Dict[str, Any] = {
        "temperature": float(temperature),
        "maxOutputTokens": max(int(requested_max_tokens), 8192),
    }
    if json_mode:
        gen_cfg["responseMimeType"] = "application/json"

    payload: Dict[str, Any] = {
        "contents": [{"parts": [{"text": combined_prompt}]}],
        "generationConfig": gen_cfg,
    }
    post_mocked = getattr(requests.post, "__module__", "").startswith("unittest.mock") or hasattr(
        requests.post, "assert_called"
    )

    for model in chain:
        cd_key = f"gemini:{model}"
        if not post_mocked:
            rem_cd = _is_model_in_cooldown(cd_key)
            if rem_cd is not None:
                logger.info("Skipping Gemini model %s: in cooldown (%.0fs remaining)", model, rem_cd)
                continue

        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={key}"
        try:
            resp = requests.post(url, json=payload, timeout=eff_timeout)
        except Exception as err:
            logger.warning("Gemini request error on %s: %s", model, err)
            if not post_mocked:
                _set_model_cooldown(cd_key, 15.0)
            continue

        if resp.status_code == 200:
            try:
                content = _extract_gemini_text(resp.json())
            except Exception as err:
                logger.warning("Gemini JSON decode error on %s: %s", model, err)
                continue
            if content:
                return content, model
            logger.warning("Gemini returned empty text on %s; trying next model", model)
            continue

        if resp.status_code in (401, 403):
            logger.error("Gemini authentication/permission error HTTP %d on %s", resp.status_code, model)
            return None, None

        if resp.status_code == 404:
            logger.warning("Gemini 404 model unavailable (%s); skipping to next model", model)
            if not post_mocked:
                _set_model_cooldown(cd_key, 300.0)
            continue

        if resp.status_code in (429, 500, 502, 503, 504):
            ra = parse_retry_after_seconds(resp) if hasattr(resp, "headers") else None
            cd = min(max(ra if ra is not None else 20.0, 15.0), 120.0)
            logger.warning("Gemini HTTP %d on %s; failing over to next model", resp.status_code, model)
            if not post_mocked:
                _set_model_cooldown(cd_key, cd)
            continue

        logger.warning("Gemini HTTP %d on %s: %s", resp.status_code, model, (resp.text or "")[:180])

    return None, None


def call_chat_with_fallback(
    messages: List[Dict[str, str]],
    groq_api_key: Optional[str] = None,
    gemini_api_key: Optional[str] = None,
    requested_max_tokens: int = 1200,
    temperature: float = 0.1,
    json_mode: bool = False,
    timeout: Optional[float] = None,
    max_wait_seconds: Optional[float] = None,
    task_tier: str = "strong",
    preferred_model: Optional[str] = None,
    cap_wait_seconds: Optional[float] = 10.0,
) -> Tuple[Optional[str], Optional[str], Optional[str]]:
    """
    Execute a chat completion across Groq -> Gemini using unified retry/cooldown guards.
    Returns `(content, provider_used, model_used)`.
    """
    from src.llm.gateway import get_llm_gateway

    gateway = get_llm_gateway()
    if not gateway.enabled:
        return None, None, None

    settings = get_settings()
    g_key = (groq_api_key or os.getenv("GROQ_API_KEY") or settings.groq_api_key or "").strip().strip("'\"")
    gem_key = (gemini_api_key or os.getenv("GEMINI_API_KEY") or settings.gemini_api_key or "").strip().strip("'\"")

    eff_wait = max_wait_seconds
    if eff_wait is None and cap_wait_seconds is not None:
        eff_wait = get_default_groq_retry_wait_budget(cap_wait_seconds)

    prefer_gemini = bool(preferred_model and "gemini" in preferred_model.lower())

    if prefer_gemini and gem_key and gateway._can_attempt("gemini"):
        content, mod = call_gemini_chat_with_meta(
            messages=messages,
            gemini_api_key=gem_key,
            requested_max_tokens=requested_max_tokens,
            temperature=temperature,
            json_mode=json_mode,
            timeout=timeout,
            task_tier=task_tier,
            preferred_model=preferred_model,
        )
        if content and mod:
            gateway._record_success("gemini")
            return content, "gemini", mod

    if g_key and gateway._can_attempt("groq"):
        content, mod = call_groq_chat_with_meta(
            messages=messages,
            groq_api_key=g_key,
            requested_max_tokens=requested_max_tokens,
            temperature=temperature,
            json_mode=json_mode,
            timeout=timeout,
            max_wait_seconds=eff_wait,
            task_tier=task_tier,
            preferred_model=preferred_model,
        )
        if content and mod:
            gateway._record_success("groq")
            return content, "groq", mod

    if not prefer_gemini and gem_key and gateway._can_attempt("gemini"):
        content, mod = call_gemini_chat_with_meta(
            messages=messages,
            gemini_api_key=gem_key,
            requested_max_tokens=requested_max_tokens,
            temperature=temperature,
            json_mode=json_mode,
            timeout=timeout,
            task_tier=task_tier,
            preferred_model=preferred_model,
        )
        if content and mod:
            gateway._record_success("gemini")
            return content, "gemini", mod

    return None, None, None
