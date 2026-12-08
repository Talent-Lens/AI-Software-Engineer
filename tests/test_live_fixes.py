"""Regression tests for live-run fixes (Tasks 2, 3, 4, 5)."""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

from src.agents.bug_detection import analyze_and_explain
from src.agents.llm_client import call_groq_chat, get_throttle_stats, reset_models_cache, reset_throttle_stats
from src.agents.review_agent import review_bug_detection_output
from src.agents.security_auditor import audit_file
from src.config.settings import get_settings
from src.context.repository_context import RepositoryContextService
from src.sandbox.backends.base import SandboxSpec
from src.sandbox.backends.docker_backend import _materialize_sandbox_workspace


# --- Task 2: Review gate fail-closed ---

def test_task2_review_gate_fail_closed_and_outcomes(tmp_path: Path):
    src = tmp_path / "m.py"
    src.write_text("def f(x):\n    return x + 1\n", encoding="utf-8")
    agent_resp = {
        "summary": "Issue 1: bug\nWHY: bad\nFIX: fix",
        "details": {
            "raw_findings": "",
            "filepath": str(src),
            "patched_code": "def f(x):\n    return x + 2\n",
            "patch_status": "applied",
        },
    }

    # 1. All providers fail (429/unavailable) -> review_status="unreviewed", approved=False
    with patch("src.agents.review_agent.LLMReviewVerifier.verify", return_value=None):
        res_unrev = review_bug_detection_output(agent_resp, filepath=str(src))
    assert res_unrev["review_status"] == "unreviewed"
    assert res_unrev["approved"] is False

    # 2. Valid LLM approval -> review_status="approved", approved=True
    with patch("src.agents.review_agent.LLMReviewVerifier.verify", return_value={"overall_verdict": "approve", "comments": "ok"}):
        res_app = review_bug_detection_output(agent_resp, filepath=str(src))
    assert res_app["review_status"] == "approved"
    assert res_app["approved"] is True

    # 3. LLM rejection -> review_status="rejected", approved=False
    with patch("src.agents.review_agent.LLMReviewVerifier.verify", return_value={"overall_verdict": "reject", "comments": "wrong fix"}):
        res_rej = review_bug_detection_output(agent_resp, filepath=str(src))
    assert res_rej["review_status"] == "rejected"
    assert res_rej["approved"] is False


# --- Task 3: Fake Groq HTTP boundary tests ---

def _fake_resp(status: int, json_body: dict | None = None, text: str = "", headers: dict | None = None):
    r = MagicMock()
    r.status_code = status
    r.text = text
    r.headers = headers or {}
    r.json.return_value = json_body or {}
    return r


def test_task3_groq_limits_retry_after_and_400_fallback(monkeypatch):
    get_settings.cache_clear()
    reset_models_cache()
    reset_throttle_stats()
    monkeypatch.setenv("GROQ_API_KEY", "gsk_test_fake")
    monkeypatch.setenv("GROQ_MODELS_DISCOVERY_ENABLED", "false")
    monkeypatch.setenv("GROQ_MODEL", "qwen/qwen3.8-27b")
    monkeypatch.setenv("GROQ_FALLBACK_MODELS", "llama-3.1-8b-instant")

    # 1. Large input (>6000 TPM of qwen3.8-27b) skips qwen and goes straight to llama-3.1-8b-instant
    big_msg = [{"role": "user", "content": "x" * 24000}]
    seen_models: list[str] = []

    def fake_post_skip(url, headers=None, json=None, timeout=None):
        seen_models.append(json["model"])
        return _fake_resp(200, {"choices": [{"message": {"content": '{"ok": true}'}}]})

    with patch("src.agents.llm_client.requests.post", side_effect=fake_post_skip):
        out = call_groq_chat(big_msg, requested_max_tokens=500, json_mode=True)
    assert out == '{"ok": true}'
    assert seen_models == ["llama-3.1-8b-instant"]
    assert "qwen/qwen3.8-27b" in get_throttle_stats()["skipped_models"]
    get_settings.cache_clear()

    # 2. 429 with Retry-After waits & retries, then 400 json_validate_failed retries without response_format
    reset_throttle_stats()
    monkeypatch.setenv("GROQ_MODEL", "llama-3.1-8b-instant")
    calls = {"n": 0}

    def fake_post_429_then_400(url, headers=None, json=None, timeout=None):
        calls["n"] += 1
        if calls["n"] == 1:
            return _fake_resp(429, text="Rate limit, try again in 0.05s", headers={"Retry-After": "0.05"})
        if calls["n"] == 2:
            assert "response_format" in json
            return _fake_resp(400, text='{"error":{"code":"json_validate_failed"}}')
        assert "response_format" not in json
        return _fake_resp(200, {"choices": [{"message": {"content": '{"fixed": true}'}}]})

    with (
        patch("src.agents.llm_client.requests.post", side_effect=fake_post_429_then_400),
        patch("src.agents.llm_client.time.sleep", return_value=None),
    ):
        out2 = call_groq_chat([{"role": "user", "content": "hi"}], requested_max_tokens=200, json_mode=True)
    assert out2 == '{"fixed": true}'
    stats = get_throttle_stats()
    assert stats["throttled_calls"] == 1
    assert stats["json_400_retries"] == 1
    get_settings.cache_clear()


# --- Task 4: Cross-file attribution & deterministic snippet re-anchoring ---

def test_task4_cross_file_attribution_and_reanchoring():
    repo = Path("tests/fixtures/crossfile_repo").resolve()
    checkout = str(repo / "checkout.py")
    svc = RepositoryContextService(repo_id="cf", repo_root=repo)
    bundle = svc.build_context(checkout)

    # Shifted line numbers (lines 4-6 instead of 7-9), symbol 'pricing.apply_discount'
    fake_llm_json = (
        '{"summary": "Issue 1: pricing.py:6-9 returns None.\\nWHY: TypeError in checkout.\\nFIX: Return float(price).", '
        '"proposed_fixes": [{'
        '"function": "pricing.apply_discount", '
        '"file": "pricing.py", '
        '"line_start": 4, "line_end": 6, '
        '"original_snippet": "    if discount_pct <= 0:\\n        # BUG: returns None instead of float(price), causing TypeError in callers\\n        return None  # type: ignore[return-value]", '
        '"replacement_snippet": "    if discount_pct <= 0:\\n        return float(price)", '
        '"rationale": "Avoid None return"'
        '}]}'
    )
    with (
        patch("src.agents.bug_detection._is_ollama_available_or_mocked", return_value=True),
        patch("src.agents.bug_detection._call_ollama_structured", return_value=fake_llm_json),
    ):
        det = analyze_and_explain(checkout, context_prefix=bundle.format_prefix(), context_bundle=bundle.model_dump())

    details = det["details"]
    assert details["patch_status"] == "applied", details.get("patch_error")
    assert details["root_cause_file"] == "pricing.py"
    assert "return float(price)" in details["patched_code"]
    assert details["applied_fixes"][0]["reanchored"] is True

    # Review validates against pricing.py (not checkout.py)
    with patch("src.agents.review_agent.LLMReviewVerifier.verify", return_value={"overall_verdict": "approve", "comments": "ok"}):
        rev = review_bug_detection_output(det, filepath=checkout, context_bundle=bundle.model_dump())
    assert rev["approved"] is True


# --- Task 5: SQLi in visit_Return + relative-import sandbox execution ---

def test_task5_db_queries_sqli_detected_and_relative_import_sandbox(tmp_path: Path):
    repo = Path("tests/fixtures/crossfile_repo").resolve()
    sec = audit_file(str(repo / "db_queries.py"))
    vulns = sec["details"]["scorecard"]["vulnerabilities"]
    assert len(vulns) >= 1
    assert any("SQL" in v.get("title", "").upper() or "A03" in v.get("owasp_category", "") for v in vulns)

    # Real pytest execution on checkout.py with relative import `from .pricing import apply_discount`
    checkout = repo / "checkout.py"
    test_code = "def test_zero_discount():\n    assert calculate_total(100.0, 0.0, 0.1) == 110.0\n"

    # Original fails (TypeError: unsupported operand type(s) for *: 'NoneType' and 'float')
    ws_orig = tmp_path / "ws_orig"
    ws_orig.mkdir()
    tf_orig, _ = _materialize_sandbox_workspace(
        str(ws_orig),
        SandboxSpec(
            source_filepath=str(checkout),
            test_code=test_code,
            repo_root=str(repo),
            target_relpath="checkout.py",
            dependency_files=["__init__.py", "pricing.py"],
        ),
    )
    p_orig = subprocess.run([sys.executable, "-m", "pytest", tf_orig, "-q"], cwd=str(ws_orig), capture_output=True, text=True)
    assert p_orig.returncode != 0
    assert "ImportError" not in (p_orig.stdout + p_orig.stderr)

    # Patched pricing.py via file_overrides passes!
    ws_patch = tmp_path / "ws_patch"
    ws_patch.mkdir()
    patched_pricing = (repo / "pricing.py").read_text(encoding="utf-8").replace(
        "return None  # type: ignore[return-value]", "return float(price)"
    )
    tf_patch, _ = _materialize_sandbox_workspace(
        str(ws_patch),
        SandboxSpec(
            source_filepath=str(checkout),
            test_code=test_code,
            repo_root=str(repo),
            target_relpath="checkout.py",
            dependency_files=["__init__.py", "pricing.py"],
            file_overrides={"pricing.py": patched_pricing},
        ),
    )
    p_patch = subprocess.run([sys.executable, "-m", "pytest", tf_patch, "-q"], cwd=str(ws_patch), capture_output=True, text=True)
    assert p_patch.returncode == 0, p_patch.stdout + p_patch.stderr
