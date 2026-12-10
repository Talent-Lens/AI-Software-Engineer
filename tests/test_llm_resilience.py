"""
Resilience & Graceful Degradation Test Suite for CodeGuardian LLM Gateway.

Verifies:
1. App boots and serves auth/login + health endpoints with zero LLM keys or LLM_ENABLED=false.
2. Error classification (429/insufficient_quota, 401, timeout, 5xx, malformed JSON).
3. Circuit breaker state transitions (CLOSED -> OPEN -> HALF_OPEN -> CLOSED) and no-retry on quota.
4. TTL input-hash caching.
5. Deterministic fallback for every LLM-powered feature.
6. Non-blocking event loop: slow LLM calls do not stall /health/live or /auth/login.
"""
from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import MagicMock

import pytest
import requests
from fastapi.testclient import TestClient

from src.llm.gateway import (
    CircuitState,
    LLMErrorCategory,
    LLMGateway,
    LLMUnavailableError,
    get_llm_gateway,
    reset_llm_gateway,
)


@pytest.fixture(autouse=True)
def _fresh_gateway(monkeypatch):
    reset_llm_gateway()
    monkeypatch.setenv("LLM_ENABLED", "true")
    monkeypatch.setenv("LLM_TIMEOUT_SECONDS", "2.0")
    monkeypatch.setenv("LLM_MAX_RETRIES", "1")
    monkeypatch.setenv("LLM_CIRCUIT_BREAKER_THRESHOLD", "2")
    monkeypatch.setenv("LLM_COOLDOWN_SECONDS", "0.2")
    monkeypatch.setenv("LLM_CACHE_TTL_SECONDS", "60")
    yield
    reset_llm_gateway()


def test_app_starts_and_auth_works_with_no_llm_keys(monkeypatch):
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("OLLAMA_BASE_URL", raising=False)
    monkeypatch.setenv("LLM_ENABLED", "false")

    from src.api.server import app

    client = TestClient(app)

    # Health liveness & readiness must never fail when LLM is disabled/unconfigured
    h = client.get("/api/v1/health")
    assert h.status_code == 200
    assert h.json()["status"] == "ok"

    live = client.get("/api/v1/health/live")
    assert live.status_code == 200
    assert live.json()["status"] == "ok"

    ready = client.get("/api/v1/health/ready")
    assert ready.status_code == 200
    assert ready.json()["llm"]["enabled"] is False
    assert ready.json()["llm"]["status"] == "disabled"

    # Register + login + /auth/me must work with zero LLM dependency
    uniq = str(int(time.time() * 1000))
    reg = client.post(
        "/api/v1/auth/register",
        json={
            "email": f"resilient_{uniq}@example.com",
            "username": f"resilient_{uniq}",
            "password": "StrongPassword123!",
            "display_name": "Resilient User",
        },
    )
    assert reg.status_code == 200
    token = reg.json()["access_token"]

    login = client.post(
        "/api/v1/auth/login",
        json={"login": f"resilient_{uniq}", "password": "StrongPassword123!"},
    )
    assert login.status_code == 200

    me = client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {token}"})
    assert me.status_code == 200
    assert me.json()["username"] == f"resilient_{uniq}"


def test_gateway_quota_exhausted_opens_circuit_without_retry(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "gsk_dummy")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("OLLAMA_BASE_URL", raising=False)

    calls = 0

    def fake_post(*args, **kwargs):
        nonlocal calls
        calls += 1
        resp = MagicMock()
        resp.status_code = 429
        resp.text = '{"error":{"code":"insufficient_quota","message":"You exceeded your current quota"}}'
        return resp

    monkeypatch.setattr(requests, "post", fake_post)
    gw = get_llm_gateway()

    with pytest.raises(LLMUnavailableError) as exc_info:
        gw.generate("hello")
    assert exc_info.value.category == LLMErrorCategory.QUOTA_RATE_LIMIT
    assert calls == 1  # Never retry quota-exhausted errors

    status = gw.get_status()
    assert status["circuit_breakers"]["groq"]["state"] == CircuitState.OPEN.value

    # Subsequent call while circuit is OPEN must not hit HTTP at all
    with pytest.raises(LLMUnavailableError) as exc_info2:
        gw.generate("hello 2")
    assert exc_info2.value.category == LLMErrorCategory.CIRCUIT_OPEN
    assert calls == 1


def test_gateway_timeout_retries_then_recovers_after_cooldown(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "gsk_dummy")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("OLLAMA_BASE_URL", raising=False)
    monkeypatch.setenv("LLM_MAX_RETRIES", "1")
    monkeypatch.setenv("LLM_CIRCUIT_BREAKER_THRESHOLD", "2")
    monkeypatch.setenv("LLM_COOLDOWN_SECONDS", "0.15")

    mode = {"fail": True}
    calls = 0

    def fake_post(*args, **kwargs):
        nonlocal calls
        calls += 1
        if mode["fail"]:
            raise requests.Timeout("simulated timeout")
        resp = MagicMock()
        resp.status_code = 200
        resp.json.return_value = {"choices": [{"message": {"content": "recovered ok"}}]}
        return resp

    monkeypatch.setattr(requests, "post", fake_post)
    gw = get_llm_gateway()

    # 1st call: 1 initial + 1 retry = 2 HTTP calls -> failure count = 1
    with pytest.raises(LLMUnavailableError) as e1:
        gw.generate("probe1")
    assert e1.value.category == LLMErrorCategory.TIMEOUT
    assert calls == 2

    # 2nd call: 2 HTTP calls -> failure count = 2 -> circuit OPENS
    with pytest.raises(LLMUnavailableError):
        gw.generate("probe2")
    assert gw.get_status()["circuit_breakers"]["groq"]["state"] == CircuitState.OPEN.value

    # Wait for cooldown -> HALF_OPEN probe succeeds -> CLOSED
    time.sleep(0.2)
    mode["fail"] = False
    res = gw.generate("probe3")
    assert res.text == "recovered ok"
    assert gw.get_status()["circuit_breakers"]["groq"]["state"] == CircuitState.CLOSED.value


def test_gateway_5xx_malformed_and_cache(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "gsk_dummy")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("OLLAMA_BASE_URL", raising=False)

    # 503 outage
    resp_503 = MagicMock(status_code=503, text="Service Unavailable")
    monkeypatch.setattr(requests, "post", lambda *a, **k: resp_503)
    gw = get_llm_gateway()
    with pytest.raises(LLMUnavailableError) as e503:
        gw.generate("test 503")
    assert e503.value.category == LLMErrorCategory.PROVIDER_OUTAGE

    gw.clear_cache_and_breakers()

    # Malformed JSON response
    resp_bad = MagicMock(status_code=200)
    resp_bad.json.side_effect = ValueError("bad json")
    monkeypatch.setattr(requests, "post", lambda *a, **k: resp_bad)
    with pytest.raises(LLMUnavailableError) as ebad:
        gw.generate("test bad json")
    assert ebad.value.category == LLMErrorCategory.MALFORMED_RESPONSE

    gw.clear_cache_and_breakers()

    # Cache hit skips second HTTP call
    calls = 0

    def ok_post(*a, **k):
        nonlocal calls
        calls += 1
        r = MagicMock(status_code=200)
        r.json.return_value = {"choices": [{"message": {"content": "cached answer"}}]}
        return r

    monkeypatch.setattr(requests, "post", ok_post)
    r1 = gw.generate("same prompt")
    r2 = gw.generate("same prompt")
    assert r1.cached is False
    assert r2.cached is True
    assert r2.text == "cached answer"
    assert calls == 1


def test_all_llm_endpoints_degrade_gracefully_when_llm_unavailable(monkeypatch, tmp_path):
    monkeypatch.setenv("LLM_ENABLED", "false")
    sample_py = tmp_path / "sample.py"
    sample_py.write_text(
        "def bad_func(x=[]):\n"
        "    try:\n"
        "        return eval(x[0])\n"
        "    except:\n"
        "        return None\n",
        encoding="utf-8",
    )

    from src.api.server import app

    client = TestClient(app)

    # 1. Code Chat
    chat_res = client.post(
        "/api/v1/chat/code",
        json={
            "question": "What does bad_func do?",
            "filepath": str(sample_py),
            "file_code": sample_py.read_text(encoding="utf-8"),
        },
    )
    assert chat_res.status_code == 200
    assert chat_res.json()["mode"] == "deterministic_fallback"
    assert "bad_func" in chat_res.json()["answer"]

    # 2. Full Analyze Pipeline
    an_res = client.post("/api/v1/analyze", json={"filepath": str(sample_py)})
    assert an_res.status_code == 200
    assert an_res.json()["mode"] == "deterministic_fallback"
    assert an_res.json()["status"] == "completed"

    # 3. Security Audit
    sec_res = client.post("/api/v1/security/audit", json={"filepath": str(sample_py)})
    assert sec_res.status_code == 200
    assert sec_res.json()["status"] == "completed"

    # 4. Docstring Generation
    doc_res = client.post("/api/v1/docstrings/generate", json={"filepath": str(sample_py)})
    assert doc_res.status_code == 200
    assert doc_res.json()["mode"] == "deterministic_fallback"
    assert doc_res.json()["verifier_report"]["function_docs"]["bad_func"]

    # 5. Test Generation
    tst_res = client.post("/api/v1/tests/generate", json={"filepath": str(sample_py)})
    assert tst_res.status_code == 200
    assert tst_res.json()["mode"] == "deterministic_fallback"
    assert "def test_bad_func" in tst_res.json()["generated_test_code"]


def test_slow_llm_does_not_block_health_or_auth(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "gsk_dummy")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("OLLAMA_BASE_URL", raising=False)

    def slow_post(*args, **kwargs):
        time.sleep(0.8)
        r = MagicMock(status_code=200)
        r.json.return_value = {"choices": [{"message": {"content": "slow ok"}}]}
        return r

    monkeypatch.setattr(requests, "post", slow_post)

    from src.api.server import app

    client = TestClient(app)

    with ThreadPoolExecutor(max_workers=2) as pool:
        slow_fut = pool.submit(
            client.post,
            "/api/v1/chat/code",
            json={"question": "explain", "filepath": "a.py", "file_code": "def f(): pass"},
        )
        time.sleep(0.05)
        t0 = time.perf_counter()
        live = client.get("/api/v1/health/live")
        elapsed = time.perf_counter() - t0
        assert live.status_code == 200
        assert elapsed < 0.5
        assert slow_fut.result().status_code == 200


def test_test_generation_skips_missing_ollama_and_uses_groq(monkeypatch):
    import src.agents.test_generation as tg

    monkeypatch.setattr(tg, "ollama", None)
    assert tg._is_ollama_available_or_mocked() is False

    monkeypatch.setenv("GROQ_API_KEY", "gsk_dummy")
    monkeypatch.setattr(
        tg,
        "_call_groq_for_tests",
        lambda prompt, timeout=15.0, task_tier="strong": "def test_ok():\n    assert True\n",
    )
    out = tg._invoke_test_llm("generate test")
    assert "def test_ok" in out


def test_gateway_build_chain_uses_live_groq_models_and_skips_render_localhost_ollama(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "gsk_dummy")
    monkeypatch.setenv("GEMINI_API_KEY", "gsk_gem")
    monkeypatch.setenv("OLLAMA_BASE_URL", "http://localhost:11434")
    monkeypatch.setenv("RENDER", "true")
    monkeypatch.delenv("GROQ_FAST_MODEL", raising=False)
    monkeypatch.delenv("GROQ_MODEL", raising=False)

    gw = get_llm_gateway()
    chain = gw._build_chain()
    assert ("groq", "openai/gpt-oss-20b") in chain
    assert all(m != "qwen/qwen3.6-27b" for _, m in chain)
    assert all(p != "ollama" for p, _ in chain)


def test_top_level_script_without_functions_generates_module_tests_instead_of_skipping(tmp_path, monkeypatch):
    from src.agents.test_generation import generate_test_suite_for_file, validate_generated_test_code

    script = tmp_path / "compress.py"
    script.write_text("import json\ndata = {'a': 1}\npayload = json.dumps(data)\n", encoding="utf-8")

    # 1. Empty / comment-only Python file still skips
    empty_script = tmp_path / "empty.py"
    empty_script.write_text("# comment only\n", encoding="utf-8")
    empty_res = generate_test_suite_for_file(str(empty_script))
    assert empty_res["status"] == "SKIPPED"

    # 2. Deterministic fallback on executable script produces valid __module__ suite
    monkeypatch.setenv("LLM_ENABLED", "false")
    res_fallback = generate_test_suite_for_file(str(script))
    assert res_fallback["status"] == "GENERATED"
    assert "__module__" in res_fallback["per_function"]
    ok, err = validate_generated_test_code(res_fallback["per_function"]["__module__"])
    assert ok, err

    # 3. With LLM enabled, routes to generate_tests_for_module (not skipped)
    monkeypatch.setenv("LLM_ENABLED", "true")
    monkeypatch.setattr(
        "src.agents.test_generation._invoke_test_llm",
        lambda prompt, timeout=15.0, task_tier="fast": (
            "def test_compress_payload():\n"
            "    import compress\n"
            "    assert '\"a\": 1' in compress.payload\n"
        ),
    )
    tracker = {"count": 0}
    res_llm = generate_test_suite_for_file(str(script), llm_call_tracker=tracker)
    assert res_llm["status"] == "GENERATED"
    assert tracker["count"] == 1
    assert "__module__" in res_llm["per_function"]


def test_call_groq_for_tests_caps_retry_wait_budget_when_unset(monkeypatch):
    import src.agents.llm_client as llm_client
    import src.agents.test_generation as tg

    monkeypatch.delenv("GROQ_MAX_RETRY_WAIT_SECONDS", raising=False)
    captured = {}

    def fake_call_groq_chat(**kwargs):
        captured.update(kwargs)
        return "def test_ok():\n    assert True\n"

    monkeypatch.setattr(llm_client, "call_groq_chat", fake_call_groq_chat)
    out = tg._call_groq_for_tests("write tests")
    assert "def test_ok" in out
    assert captured["max_wait_seconds"] == 10.0

    monkeypatch.setenv("GROQ_MAX_RETRY_WAIT_SECONDS", "25")
    captured.clear()
    tg._call_groq_for_tests("write tests")
    assert captured["max_wait_seconds"] is None


def test_groq_429_fails_over_to_gemini_across_detect_review_and_test_gen(monkeypatch, tmp_path):
    import json
    import src.agents.llm_client as llm_client
    from src.agents.bug_detection import analyze_and_explain
    from src.agents.review_agent import review_bug_detection_output
    from src.agents.test_generation import generate_test_suite_for_file
    from src.config.settings import get_settings

    get_settings.cache_clear()
    llm_client.reset_models_cache()
    llm_client.reset_throttle_stats()
    monkeypatch.setenv("GROQ_API_KEY", "gsk_dummy")
    monkeypatch.setenv("GEMINI_API_KEY", "gem_dummy")
    monkeypatch.setenv("GROQ_MODELS_DISCOVERY_ENABLED", "false")
    monkeypatch.setenv("GROQ_MAX_RETRY_WAIT_SECONDS", "0")
    monkeypatch.setattr("src.agents.test_generation.ollama", None)

    sample = tmp_path / "calc.py"
    sample.write_text(
        "def divide(a, b):\n"
        "    try:\n"
        "        return a / b\n"
        "    except:\n"
        "        return 0\n",
        encoding="utf-8",
    )

    seen_urls: list[str] = []

    def fake_post(url, headers=None, json=None, timeout=None):
        seen_urls.append(str(url))
        if "api.groq.com" in str(url):
            return MagicMock(status_code=429, text="Rate limit: try again in 400s", headers={})
        prompt_text = str(((json or {}).get("contents") or [{}])[0].get("parts", [{}])[0].get("text", ""))
        resp = MagicMock(status_code=200, headers={})
        if "proposed_fixes" in prompt_text or "Senior Python Bug Detection" in prompt_text:
            body = (
                '{"summary": "Issue 1: Bare except on line 4\\n'
                '- WHY it matters: catches SystemExit\\n'
                '- WHICH LINE(S): 4-4\\n'
                '- POSSIBLE FIX: catch ZeroDivisionError", '
                '"proposed_fixes": [{"function": "divide", "line_start": 4, "line_end": 4, '
                '"original_snippet": "    except:", '
                '"replacement_snippet": "    except ZeroDivisionError:", '
                '"rationale": "Catch specific exception"}]}'
            )
        elif "overall_verdict" in prompt_text or "Evaluate each issue" in prompt_text:
            body = '{"overall_verdict": "approve", "comments": "Verified safe fix."}'
        else:
            body = "def test_divide_zero_from_gemini():\n    assert divide(4, 2) == 2\n"
        resp.json.return_value = {"candidates": [{"content": {"parts": [{"text": body}]}}]}
        return resp

    monkeypatch.setattr(llm_client.requests, "post", fake_post)
    monkeypatch.setattr("src.agents.review_agent.LLMReviewVerifier._call_ollama_api", lambda self, p: None)

    det = analyze_and_explain(str(sample))
    det_details = det["details"]
    assert det["mode"] == "llm"
    assert det_details["llm_provider"] == "gemini"
    assert det_details["patch_status"] == "applied"
    assert "except ZeroDivisionError:" in (det_details["patched_code"] or "")

    rev = review_bug_detection_output(
        det,
        filepath=str(sample),
        patched_code=det_details["patched_code"],
        patch_status=det_details["patch_status"],
    )
    assert rev["approved"] is True
    assert rev["llm_review"]["_review_provider"] == "gemini"

    tgen = generate_test_suite_for_file(str(sample))
    assert tgen["status"] == "GENERATED"
    assert "test_divide_zero_from_gemini" in tgen["per_function"]["divide"]
    assert any("generativelanguage.googleapis.com" in u for u in seen_urls)
    assert all("gemini-2.5" not in u for u in seen_urls)

    llm_client.reset_models_cache()
    get_settings.cache_clear()


def test_deterministic_fallback_fixes_bare_except_and_leaves_clean_files_skipped(monkeypatch, tmp_path):
    from src.agents.bug_detection import analyze_and_explain

    monkeypatch.setenv("LLM_ENABLED", "false")

    buggy = tmp_path / "buggy.py"
    buggy.write_text(
        "def f(x):\n"
        "    try:\n"
        "        return int(x)\n"
        "    except:\n"
        "        return 0\n",
        encoding="utf-8",
    )
    res_buggy = analyze_and_explain(str(buggy))
    assert res_buggy["mode"] == "deterministic_fallback"
    assert res_buggy["details"]["patch_status"] == "applied"
    assert "except Exception:" in (res_buggy["details"]["patched_code"] or "")

    clean = tmp_path / "clean.py"
    clean.write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    res_clean = analyze_and_explain(str(clean))
    assert res_clean["mode"] == "deterministic_fallback"
    assert res_clean["details"]["patch_status"] == "no_fix_proposed"
    assert res_clean["details"]["patched_code"] is None


def test_llm_client_cooldown_and_retry_budget_helpers(monkeypatch):
    import src.agents.llm_client as llm_client
    from src.config.settings import get_settings

    get_settings.cache_clear()
    llm_client.reset_models_cache()
    monkeypatch.delenv("GROQ_MAX_RETRY_WAIT_SECONDS", raising=False)
    assert llm_client.get_default_groq_retry_wait_budget(10.0) == 10.0

    monkeypatch.setenv("GROQ_MAX_RETRY_WAIT_SECONDS", "45")
    assert llm_client.get_default_groq_retry_wait_budget(10.0) is None

    llm_client._set_model_cooldown("openai/gpt-oss-120b", 30.0)
    assert llm_client._is_model_in_cooldown("openai/gpt-oss-120b") is not None
    llm_client.reset_models_cache()
    assert llm_client._is_model_in_cooldown("openai/gpt-oss-120b") is None
    get_settings.cache_clear()
