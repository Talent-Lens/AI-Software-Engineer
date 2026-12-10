"""
Centralized LLM Gateway with Error Classification, Bounded Retries,
Circuit Breaker, TTL Response Cache, and Observability Metrics.

All LLM providers (Groq, Gemini, Ollama) are accessed through this module so
quota exhaustion, timeouts, missing keys, or provider outages never block the
FastAPI event loop or crash non-LLM endpoints such as authentication.
"""
from __future__ import annotations

import enum
import hashlib
import logging
import os
import random
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

import requests

logger = logging.getLogger("ai_engineer.llm.gateway")


class LLMErrorCategory(str, enum.Enum):
    QUOTA_RATE_LIMIT = "quota_rate_limit"
    AUTH_CONFIG = "auth_config"
    TIMEOUT = "timeout"
    PROVIDER_OUTAGE = "provider_outage"
    MALFORMED_RESPONSE = "malformed_response"
    CIRCUIT_OPEN = "circuit_open"
    DISABLED = "disabled"
    UNKNOWN = "unknown"


class CircuitState(str, enum.Enum):
    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


class LLMUnavailableError(RuntimeError):
    """Raised when no LLM provider can serve a request and callers should use deterministic fallback."""

    def __init__(
        self,
        message: str,
        category: LLMErrorCategory = LLMErrorCategory.UNKNOWN,
        provider: str = "none",
        status_code: int | None = None,
    ) -> None:
        super().__init__(message)
        self.category = category
        self.provider = provider
        self.status_code = status_code


@dataclass
class LLMResult:
    text: str
    provider: str
    model: str
    cached: bool = False
    fallback_attempts: int = 0


@dataclass
class _ProviderBreaker:
    state: CircuitState = CircuitState.CLOSED
    consecutive_failures: int = 0
    opened_at: float = 0.0
    last_error_category: LLMErrorCategory | None = None
    last_error_message: str | None = None
    half_open_in_flight: bool = False


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() not in ("0", "false", "no", "off", "")


def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        return max(0.1, float(raw.strip()))
    except ValueError:
        return default


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        return max(0, int(raw.strip()))
    except ValueError:
        return default


def classify_http_error(status_code: int, body_text: str = "") -> LLMErrorCategory:
    body_lower = (body_text or "").lower()
    if status_code in (402, 429) or any(
        kw in body_lower
        for kw in (
            "insufficient_quota",
            "quota",
            "rate_limit",
            "rate limit",
            "too many requests",
            "tokens per",
            "credit",
            "billing",
        )
    ):
        return LLMErrorCategory.QUOTA_RATE_LIMIT
    if status_code in (401, 403) or "invalid_api_key" in body_lower or "unauthorized" in body_lower:
        return LLMErrorCategory.AUTH_CONFIG
    if status_code in (408, 504):
        return LLMErrorCategory.TIMEOUT
    if status_code >= 500:
        return LLMErrorCategory.PROVIDER_OUTAGE
    return LLMErrorCategory.UNKNOWN


def _is_transient(category: LLMErrorCategory) -> bool:
    return category in (LLMErrorCategory.TIMEOUT, LLMErrorCategory.PROVIDER_OUTAGE)


class LLMGateway:
    """Thread-safe gateway wrapping Groq, Gemini, and optional local Ollama."""

    GROQ_API_URL = "https://api.groq.com/openai/v1/chat/completions"

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._breakers: dict[str, _ProviderBreaker] = {
            "groq": _ProviderBreaker(),
            "gemini": _ProviderBreaker(),
            "gemini_embedding": _ProviderBreaker(),
            "ollama": _ProviderBreaker(),
        }
        self._cache: OrderedDict[str, tuple[float, LLMResult]] = OrderedDict()
        self._metrics: dict[str, Any] = {
            "calls_total": 0,
            "success_total": 0,
            "cache_hits": 0,
            "fallbacks_total": 0,
            "errors_by_category": {},
            "last_degraded_reason": None,
            "last_degraded_at": None,
        }

    # -- Dynamic config helpers (read env at call time so tests/ops can toggle) --
    @property
    def enabled(self) -> bool:
        return _env_bool("LLM_ENABLED", True)

    @property
    def timeout_seconds(self) -> float:
        return _env_float("LLM_TIMEOUT_SECONDS", 10.0)

    @property
    def max_retries(self) -> int:
        return _env_int("LLM_MAX_RETRIES", 1)

    @property
    def circuit_threshold(self) -> int:
        return max(1, _env_int("LLM_CIRCUIT_BREAKER_THRESHOLD", 3))

    @property
    def cooldown_seconds(self) -> float:
        return _env_float("LLM_COOLDOWN_SECONDS", 60.0)

    @property
    def cache_ttl_seconds(self) -> float:
        raw = os.getenv("LLM_CACHE_TTL_SECONDS")
        if raw is None or not raw.strip():
            return 300.0
        try:
            return max(0.0, float(raw.strip()))
        except ValueError:
            return 300.0

    @property
    def cache_max_size(self) -> int:
        return max(1, _env_int("LLM_CACHE_MAX_SIZE", 256))

    # -- Circuit breaker state machine --
    def _can_attempt(self, provider: str) -> bool:
        with self._lock:
            br = self._breakers.setdefault(provider, _ProviderBreaker())
            if br.state == CircuitState.CLOSED:
                return True
            if br.state == CircuitState.OPEN:
                if (time.monotonic() - br.opened_at) >= self.cooldown_seconds:
                    br.state = CircuitState.HALF_OPEN
                    br.half_open_in_flight = True
                    return True
                return False
            # HALF_OPEN: allow only one probe at a time
            if not br.half_open_in_flight:
                br.half_open_in_flight = True
                return True
            return False

    def _record_success(self, provider: str) -> None:
        with self._lock:
            br = self._breakers.setdefault(provider, _ProviderBreaker())
            br.state = CircuitState.CLOSED
            br.consecutive_failures = 0
            br.half_open_in_flight = False
            br.last_error_category = None
            br.last_error_message = None

    def _record_failure(self, provider: str, category: LLMErrorCategory, message: str) -> None:
        with self._lock:
            br = self._breakers.setdefault(provider, _ProviderBreaker())
            br.consecutive_failures += 1
            br.half_open_in_flight = False
            br.last_error_category = category
            br.last_error_message = message[:180]

            # Open immediately on quota/auth exhaustion or after threshold failures
            if (
                br.state == CircuitState.HALF_OPEN
                or category in (LLMErrorCategory.QUOTA_RATE_LIMIT, LLMErrorCategory.AUTH_CONFIG)
                or br.consecutive_failures >= self.circuit_threshold
            ):
                if br.state != CircuitState.OPEN:
                    logger.warning(
                        "LLM circuit breaker OPEN for provider=%s category=%s failures=%d",
                        provider,
                        category.value,
                        br.consecutive_failures,
                    )
                br.state = CircuitState.OPEN
                br.opened_at = time.monotonic()

            errs = self._metrics["errors_by_category"]
            errs[category.value] = errs.get(category.value, 0) + 1

    def record_fallback(self, feature: str, reason: str, category: LLMErrorCategory | str = LLMErrorCategory.UNKNOWN) -> None:
        cat_val = category.value if isinstance(category, LLMErrorCategory) else str(category)
        with self._lock:
            self._metrics["fallbacks_total"] += 1
            self._metrics["last_degraded_reason"] = f"{feature}: {cat_val}"
            self._metrics["last_degraded_at"] = datetime.now(timezone.utc).isoformat()
        logger.warning("LLM fallback activated feature=%s category=%s reason=%s", feature, cat_val, reason[:160])

    # -- Cache helpers --
    def _make_cache_key(
        self, prompt: str, system_prompt: str, preferred_model: str, json_mode: bool
    ) -> str:
        h = hashlib.sha256()
        for part in (preferred_model, str(json_mode), system_prompt, prompt):
            h.update(part.encode("utf-8", errors="ignore"))
            h.update(b"\x00")
        return h.hexdigest()

    def _get_cached(self, key: str) -> LLMResult | None:
        ttl = self.cache_ttl_seconds
        if ttl <= 0:
            return None
        with self._lock:
            entry = self._cache.get(key)
            if not entry:
                return None
            ts, result = entry
            if (time.monotonic() - ts) > ttl:
                del self._cache[key]
                return None
            self._cache.move_to_end(key)
            self._metrics["cache_hits"] += 1
            return LLMResult(
                text=result.text,
                provider=result.provider,
                model=result.model,
                cached=True,
                fallback_attempts=0,
            )

    def _put_cached(self, key: str, result: LLMResult) -> None:
        if self.cache_ttl_seconds <= 0:
            return
        with self._lock:
            self._cache[key] = (time.monotonic(), result)
            self._cache.move_to_end(key)
            while len(self._cache) > self.cache_max_size:
                self._cache.popitem(last=False)

    # -- Provider selection & single-attempt HTTP execution --
    def _build_chain(
        self,
        preferred_model: str = "",
        allow_ollama: bool = True,
        providers: list[str] | None = None,
    ) -> list[tuple[str, str]]:
        groq_key = (os.getenv("GROQ_API_KEY") or "").strip().strip("'\"")
        gemini_key = (os.getenv("GEMINI_API_KEY") or "").strip().strip("'\"")

        allowed = set(providers) if providers else {"groq", "gemini", "ollama"}
        chain: list[tuple[str, str]] = []
        pref = (preferred_model or "").lower()

        groq_default = (
            os.getenv("GROQ_FAST_MODEL")
            or os.getenv("GROQ_MODEL")
            or "openai/gpt-oss-20b"
        ).strip()
        groq_strong = (
            os.getenv("GROQ_STRONG_MODEL")
            or os.getenv("GROQ_MODEL")
            or "openai/gpt-oss-120b"
        ).strip()
        groq_coder = (os.getenv("GROQ_CODER_MODEL") or "qwen/qwen3.8-27b").strip()

        if pref:
            if "gemini" in pref and gemini_key and "gemini" in allowed:
                chain.append(("gemini", os.getenv("GEMINI_MODEL", "gemini-3-flash-preview")))
                chain.append(("gemini", "gemini-flash-lite-latest"))
            elif ("qwen" in pref or "coder" in pref) and groq_key and "groq" in allowed:
                chain.append(("groq", groq_coder))
            elif ("deepseek" in pref or "reason" in pref) and groq_key and "groq" in allowed:
                chain.append(("groq", groq_strong))

        if groq_key and "groq" in allowed:
            chain.append(("groq", groq_default))
        if gemini_key and "gemini" in allowed:
            chain.append(("gemini", os.getenv("GEMINI_MODEL", "gemini-3-flash-preview")))
            chain.append(("gemini", "gemini-flash-lite-latest"))
        ollama_url = (os.getenv("OLLAMA_BASE_URL") or "").strip()
        is_render = (os.getenv("RENDER") or "").strip().lower() in ("1", "true", "yes")
        is_local_ollama = "localhost" in ollama_url or "127.0.0.1" in ollama_url
        if allow_ollama and "ollama" in allowed and ollama_url and not (is_render and is_local_ollama):
            # Only attempt Ollama if explicitly configured (avoid localhost hangs in cloud)
            chain.append(("ollama", os.getenv("DEFAULT_LLM_MODEL", "qwen2.5-coder:7b")))

        # Deduplicate preserving order
        seen: set[tuple[str, str]] = set()
        dedup: list[tuple[str, str]] = []
        for item in chain:
            if item not in seen:
                seen.add(item)
                dedup.append(item)
        return dedup

    def _invoke_provider_once(
        self,
        provider: str,
        model: str,
        prompt: str,
        system_prompt: str,
        json_mode: bool,
        timeout: float,
    ) -> str:
        if provider == "groq":
            groq_key = (os.getenv("GROQ_API_KEY") or "").strip().strip("'\"")
            if not groq_key:
                raise LLMUnavailableError("GROQ_API_KEY not configured", LLMErrorCategory.AUTH_CONFIG, "groq")
            headers = {"Authorization": f"Bearer {groq_key}", "Content-Type": "application/json"}
            messages: list[dict[str, str]] = []
            if system_prompt:
                messages.append({"role": "system", "content": system_prompt})
            messages.append({"role": "user", "content": prompt})
            payload: dict[str, Any] = {"model": model, "messages": messages, "temperature": 0.2}
            if json_mode:
                payload["response_format"] = {"type": "json_object"}
            try:
                resp = requests.post(self.GROQ_API_URL, headers=headers, json=payload, timeout=timeout)
            except requests.Timeout as exc:
                raise LLMUnavailableError("Groq request timed out", LLMErrorCategory.TIMEOUT, "groq") from exc
            except requests.RequestException as exc:
                raise LLMUnavailableError(f"Groq network error: {type(exc).__name__}", LLMErrorCategory.PROVIDER_OUTAGE, "groq") from exc

            if resp.status_code != 200:
                cat = classify_http_error(resp.status_code, resp.text)
                raise LLMUnavailableError(
                    f"Groq HTTP {resp.status_code}",
                    category=cat,
                    provider="groq",
                    status_code=resp.status_code,
                )
            try:
                data = resp.json()
                content = data["choices"][0]["message"]["content"]
            except Exception as exc:
                raise LLMUnavailableError(
                    "Malformed Groq JSON payload",
                    category=LLMErrorCategory.MALFORMED_RESPONSE,
                    provider="groq",
                ) from exc
            if not isinstance(content, str) or not content.strip():
                raise LLMUnavailableError("Empty Groq response", LLMErrorCategory.MALFORMED_RESPONSE, "groq")
            return content.split("</think>")[-1].strip() if "</think>" in content else content.strip()

        if provider == "gemini":
            gemini_key = (os.getenv("GEMINI_API_KEY") or "").strip().strip("'\"")
            if not gemini_key:
                raise LLMUnavailableError("GEMINI_API_KEY not configured", LLMErrorCategory.AUTH_CONFIG, "gemini")
            norm_model = model.replace("models/", "")
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{norm_model}:generateContent?key={gemini_key}"
            combined_prompt = f"{system_prompt}\n\n{prompt}" if system_prompt else prompt
            gen_cfg: dict[str, Any] = {"maxOutputTokens": 8192}
            if json_mode:
                gen_cfg["responseMimeType"] = "application/json"
            payload = {"contents": [{"parts": [{"text": combined_prompt}]}], "generationConfig": gen_cfg}
            try:
                resp = requests.post(url, json=payload, timeout=timeout)
            except requests.Timeout as exc:
                raise LLMUnavailableError("Gemini request timed out", LLMErrorCategory.TIMEOUT, "gemini") from exc
            except requests.RequestException as exc:
                raise LLMUnavailableError(f"Gemini network error: {type(exc).__name__}", LLMErrorCategory.PROVIDER_OUTAGE, "gemini") from exc

            if resp.status_code != 200:
                cat = classify_http_error(resp.status_code, resp.text)
                raise LLMUnavailableError(
                    f"Gemini HTTP {resp.status_code}",
                    category=cat,
                    provider="gemini",
                    status_code=resp.status_code,
                )
            try:
                data = resp.json()
                parts = data["candidates"][0]["content"]["parts"]
                non_thought = [
                    str(p.get("text") or "")
                    for p in parts
                    if isinstance(p, dict) and not p.get("thought") and isinstance(p.get("text"), str)
                ]
                text = "".join(t for t in non_thought if t).strip() or str(parts[0]["text"])
            except Exception as exc:
                raise LLMUnavailableError(
                    "Malformed Gemini JSON payload",
                    category=LLMErrorCategory.MALFORMED_RESPONSE,
                    provider="gemini",
                ) from exc
            if not isinstance(text, str) or not text.strip():
                raise LLMUnavailableError("Empty Gemini response", LLMErrorCategory.MALFORMED_RESPONSE, "gemini")
            return text.strip()

        if provider == "ollama":
            base_url = (os.getenv("OLLAMA_BASE_URL") or "http://localhost:11434").rstrip("/")
            url = f"{base_url}/api/chat"
            messages = []
            if system_prompt:
                messages.append({"role": "system", "content": system_prompt})
            messages.append({"role": "user", "content": prompt})
            payload = {"model": model, "messages": messages, "stream": False}
            if json_mode:
                payload["format"] = "json"
            try:
                resp = requests.post(url, json=payload, timeout=min(timeout, 5.0))
            except requests.Timeout as exc:
                raise LLMUnavailableError("Ollama request timed out", LLMErrorCategory.TIMEOUT, "ollama") from exc
            except requests.RequestException as exc:
                raise LLMUnavailableError(f"Ollama unreachable: {type(exc).__name__}", LLMErrorCategory.PROVIDER_OUTAGE, "ollama") from exc

            if resp.status_code != 200:
                cat = classify_http_error(resp.status_code, resp.text)
                raise LLMUnavailableError(
                    f"Ollama HTTP {resp.status_code}",
                    category=cat,
                    provider="ollama",
                    status_code=resp.status_code,
                )
            try:
                data = resp.json()
                text = data["message"]["content"]
            except Exception as exc:
                raise LLMUnavailableError(
                    "Malformed Ollama JSON payload",
                    category=LLMErrorCategory.MALFORMED_RESPONSE,
                    provider="ollama",
                ) from exc
            if not isinstance(text, str) or not text.strip():
                raise LLMUnavailableError("Empty Ollama response", LLMErrorCategory.MALFORMED_RESPONSE, "ollama")
            return text.strip()

        raise LLMUnavailableError(f"Unknown provider: {provider}", LLMErrorCategory.AUTH_CONFIG, provider)

    def generate(
        self,
        prompt: str,
        system_prompt: str = "",
        preferred_model: str = "",
        json_mode: bool = False,
        timeout: float | None = None,
        allow_ollama: bool = True,
        providers: list[str] | None = None,
    ) -> LLMResult:
        """
        Execute an LLM request with caching, bounded retries (transient only),
        and per-provider circuit breakers. Raises LLMUnavailableError on failure.
        """
        with self._lock:
            self._metrics["calls_total"] += 1

        if not self.enabled:
            raise LLMUnavailableError("LLM calls disabled via LLM_ENABLED=false", LLMErrorCategory.DISABLED, "none")

        cache_key = self._make_cache_key(prompt, system_prompt, preferred_model, json_mode)
        cached = self._get_cached(cache_key)
        if cached is not None:
            return cached

        chain = self._build_chain(preferred_model=preferred_model, allow_ollama=allow_ollama, providers=providers)
        if not chain:
            raise LLMUnavailableError(
                "No LLM provider credentials configured",
                category=LLMErrorCategory.AUTH_CONFIG,
                provider="none",
            )

        eff_timeout = timeout if timeout is not None else self.timeout_seconds
        last_err: LLMUnavailableError | None = None
        attempts = 0
        skipped_open = 0

        for prov, mod in chain:
            if not self._can_attempt(prov):
                skipped_open += 1
                continue

            max_tries = 1 + self.max_retries
            for retry_idx in range(max_tries):
                attempts += 1
                try:
                    text = self._invoke_provider_once(
                        provider=prov,
                        model=mod,
                        prompt=prompt,
                        system_prompt=system_prompt,
                        json_mode=json_mode,
                        timeout=eff_timeout,
                    )
                    self._record_success(prov)
                    result = LLMResult(
                        text=text,
                        provider=prov,
                        model=mod,
                        cached=False,
                        fallback_attempts=max(0, attempts - 1),
                    )
                    with self._lock:
                        self._metrics["success_total"] += 1
                    self._put_cached(cache_key, result)
                    return result
                except LLMUnavailableError as err:
                    last_err = err
                    if _is_transient(err.category) and retry_idx < (max_tries - 1):
                        backoff = 0.2 * (2 ** retry_idx) + random.uniform(0.0, 0.15)
                        time.sleep(backoff)
                        continue
                    self._record_failure(prov, err.category, str(err))
                    break

        if last_err is not None:
            raise last_err
        if skipped_open > 0:
            raise LLMUnavailableError(
                "All configured LLM provider circuits are open",
                category=LLMErrorCategory.CIRCUIT_OPEN,
                provider="none",
            )
        raise LLMUnavailableError("All LLM providers failed", LLMErrorCategory.UNKNOWN, "none")

    def get_status(self) -> dict[str, Any]:
        """Non-blocking status snapshot for health/readiness and telemetry endpoints."""
        groq_key = bool((os.getenv("GROQ_API_KEY") or "").strip().strip("'\""))
        gemini_key = bool((os.getenv("GEMINI_API_KEY") or "").strip().strip("'\""))
        ollama_url = bool((os.getenv("OLLAMA_BASE_URL") or "").strip())

        with self._lock:
            breakers = {}
            any_open = False
            for name, br in self._breakers.items():
                state = br.state
                if state == CircuitState.OPEN and (time.monotonic() - br.opened_at) >= self.cooldown_seconds:
                    state = CircuitState.HALF_OPEN
                if state == CircuitState.OPEN:
                    any_open = True
                breakers[name] = {
                    "state": state.value,
                    "consecutive_failures": br.consecutive_failures,
                    "last_error_category": br.last_error_category.value if br.last_error_category else None,
                }
            metrics_copy = {
                "calls_total": self._metrics["calls_total"],
                "success_total": self._metrics["success_total"],
                "cache_hits": self._metrics["cache_hits"],
                "fallbacks_total": self._metrics["fallbacks_total"],
                "errors_by_category": dict(self._metrics["errors_by_category"]),
                "last_degraded_reason": self._metrics["last_degraded_reason"],
                "last_degraded_at": self._metrics["last_degraded_at"],
                "cache_entries": len(self._cache),
            }

        configured = groq_key or gemini_key or ollama_url
        if not self.enabled:
            overall = "disabled"
        elif not configured:
            overall = "unconfigured"
        elif any_open:
            overall = "degraded"
        else:
            overall = "available"

        return {
            "enabled": self.enabled,
            "status": overall,
            "providers": {
                "groq_configured": groq_key,
                "gemini_configured": gemini_key,
                "ollama_configured": ollama_url,
            },
            "circuit_breakers": breakers,
            "metrics": metrics_copy,
        }

    def clear_cache_and_breakers(self) -> None:
        with self._lock:
            self._cache.clear()
            for br in self._breakers.values():
                br.state = CircuitState.CLOSED
                br.consecutive_failures = 0
                br.opened_at = 0.0
                br.half_open_in_flight = False
                br.last_error_category = None
                br.last_error_message = None


_GATEWAY_INSTANCE: LLMGateway | None = None
_GATEWAY_LOCK = threading.Lock()


def get_llm_gateway() -> LLMGateway:
    global _GATEWAY_INSTANCE
    if _GATEWAY_INSTANCE is None:
        with _GATEWAY_LOCK:
            if _GATEWAY_INSTANCE is None:
                _GATEWAY_INSTANCE = LLMGateway()
    return _GATEWAY_INSTANCE


def reset_llm_gateway() -> None:
    global _GATEWAY_INSTANCE
    with _GATEWAY_LOCK:
        _GATEWAY_INSTANCE = None
