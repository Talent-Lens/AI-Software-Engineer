"""Tests for dynamic pipeline_version cache invalidation, Groq /models discovery & 404 skip, and all SQLi shapes."""
from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

from src.agents.llm_client import (
    call_groq_chat,
    discover_accessible_groq_models,
    get_model_limits,
    reset_models_cache,
    reset_throttle_stats,
    resolve_groq_chain,
)
from src.agents.security_auditor import audit_code_string
from src.config.settings import get_settings
from src.orchestrator.job_store import JobStore
from src.orchestrator.repo_analyzer import RepoAnalyzer, compute_effective_pipeline_version


def test_pipeline_version_changes_on_setting_or_prompt_change(tmp_path: Path, monkeypatch):
    get_settings.cache_clear()
    monkeypatch.setenv("GROQ_MODEL", "openai/gpt-oss-120b")
    v1 = compute_effective_pipeline_version()

    get_settings.cache_clear()
    monkeypatch.setenv("GROQ_MODEL", "openai/gpt-oss-20b")
    v2 = compute_effective_pipeline_version()
    assert v1 != v2
    get_settings.cache_clear()

    # Verify cache invalidation when version changes + --no-cache bypass
    repo = tmp_path / "r"
    repo.mkdir()
    (repo / "a.py").write_text("def f(): return 1\n", encoding="utf-8")
    store = JobStore(db_path=str(tmp_path / "jobs.db"))

    calls = 0

    def fake_runner(*a, **kw):
        nonlocal calls
        calls += 1
        return {
            "context_status": "unavailable",
            "sandbox_status": "skipped",
            "fix_status": "no_fix_proposed",
            "patch_status": "no_fix_proposed",
            "agent_response": {"summary": "ok", "details": {}},
            "security_response": {"details": {"scorecard": {"vulnerabilities": []}}},
            "llm_calls_used": 1,
        }

    orch = RepoAnalyzer(job_store=store, pipeline_runner=fake_runner)
    with patch("src.orchestrator.repo_analyzer.compute_effective_pipeline_version", return_value="ver_1"):
        r1 = orch.analyze_directory(repo, repo_id="r1", tenant_id="t1")
    with patch("src.orchestrator.repo_analyzer.compute_effective_pipeline_version", return_value="ver_2"):
        r2 = orch.analyze_directory(repo, repo_id="r1", tenant_id="t1")
    assert calls == 2
    assert r1["coverage"]["cached"] == 0
    assert r2["coverage"]["cached"] == 0

    # use_cache=False bypasses even when version matches
    r3 = orch.analyze_directory(repo, repo_id="r1", tenant_id="t1", use_cache=False)
    assert r3["coverage"]["cached"] == 0
    assert calls == 3
    store.close()


def test_groq_models_discovery_filters_non_chat_and_skips_404(monkeypatch):
    get_settings.cache_clear()
    reset_models_cache()
    reset_throttle_stats()
    monkeypatch.setenv("GROQ_API_KEY", "gsk_discovery_test")
    monkeypatch.setenv("GROQ_MODEL", "openai/gpt-oss-120b")
    monkeypatch.setenv("GROQ_FALLBACK_MODELS", "openai/gpt-oss-20b,qwen/qwen3.8-27b")
    monkeypatch.setenv("GROQ_MODELS_DISCOVERY_ENABLED", "true")

    models_resp = MagicMock()
    models_resp.status_code = 200
    models_resp.json.return_value = {
        "data": [
            {"id": "openai/gpt-oss-120b"},
            {"id": "openai/gpt-oss-20b"},
            {"id": "whisper-large-v3"},
            {"id": "playai-orpheus-v1"},
            {"id": "meta-llama/llama-prompt-guard-2-86m"},
            {"id": "safeguard-1b"},
        ]
    }

    with patch("src.agents.llm_client.requests.get", return_value=models_resp):
        acc = discover_accessible_groq_models("gsk_discovery_test")
        assert acc == ["openai/gpt-oss-120b", "openai/gpt-oss-20b"]
        chain, skipped, _ = resolve_groq_chain("gsk_discovery_test")

    assert chain == ["openai/gpt-oss-120b", "openai/gpt-oss-20b"]
    assert any("qwen/qwen3.8-27b" in s for s in skipped)
    assert get_model_limits("openai/gpt-oss-120b")["context_window"] == 131072

    # Fake chat server returns 404 on gpt-oss-120b and 200 on gpt-oss-20b
    seen = []

    def fake_post(url, headers=None, json=None, timeout=None):
        seen.append(json["model"])
        r = MagicMock()
        if json["model"] == "openai/gpt-oss-120b":
            r.status_code = 404
            r.text = "model_not_found"
            return r
        r.status_code = 200
        r.json.return_value = {"choices": [{"message": {"content": '{"ok": true}'}}]}
        return r

    with patch("src.agents.llm_client.requests.post", side_effect=fake_post):
        out = call_groq_chat([{"role": "user", "content": "hi"}], requested_max_tokens=100)
    assert out == '{"ok": true}'
    assert seen == ["openai/gpt-oss-120b", "openai/gpt-oss-20b"]
    reset_models_cache()
    get_settings.cache_clear()


def test_all_sqli_ast_shapes_flagged_and_scorecard_fails():
    samples = {
        "direct_fstring_exec": "def q(cur, uid):\n    cur.execute(f'SELECT * FROM users WHERE id = {uid}')\n",
        "direct_pct_exec": "def q(cur, uid):\n    cur.execute('SELECT * FROM users WHERE id = %s' % uid)\n",
        "direct_format_exec": "def q(cur, uid):\n    cur.execute('SELECT * FROM users WHERE id = {}'.format(uid))\n",
        "direct_concat_exec": "def q(cur, uid):\n    cur.execute('SELECT * FROM users WHERE id = ' + uid)\n",
        "var_then_exec": "def q(cur, uid):\n    sql = f'SELECT * FROM users WHERE id = {uid}'\n    cur.execute(sql)\n",
        "var_pct_then_exec": "def q(cur, uid):\n    sql = 'SELECT * FROM users WHERE id = %s' % uid\n    cur.execute(sql)\n",
        "return_fstring": "def q(uid):\n    return f'SELECT * FROM orders WHERE user_id = {uid}'\n",
        "return_format": "def q(uid):\n    return 'SELECT * FROM orders WHERE user_id = {}'.format(uid)\n",
        "return_concat": "def q(uid):\n    return 'SELECT * FROM orders WHERE user_id = ' + uid\n",
        "return_var": "def q(uid):\n    sql = 'SELECT * FROM orders WHERE user_id = %s' % uid\n    return sql\n",
    }

    with patch("src.agents.security_auditor.GroqSecurityAuditor.audit_code", return_value=[]):
        for name, code in samples.items():
            res = audit_code_string(code, filename=f"{name}.py")
            sc = res["details"]["scorecard"]
            assert sc["status"] == "FAIL", f"{name} unexpectedly got {sc['status']}"
            assert sc["score"] < 100, f"{name} unexpectedly got score 100"
            assert len(sc["vulnerabilities"]) >= 1, f"{name} had 0 vulnerabilities"


def test_resolve_groq_chain_empty_when_no_models_accessible(monkeypatch, caplog):
    get_settings.cache_clear()
    reset_models_cache()
    reset_throttle_stats()
    monkeypatch.setenv("GROQ_API_KEY", "gsk_empty_chain")
    monkeypatch.setenv("GROQ_MODEL", "openai/gpt-oss-120b")
    monkeypatch.setenv("GROQ_FALLBACK_MODELS", "openai/gpt-oss-20b,qwen/qwen3.8-27b")
    monkeypatch.setenv("GROQ_MODELS_DISCOVERY_ENABLED", "true")

    models_resp = MagicMock()
    models_resp.status_code = 200
    models_resp.json.return_value = {"data": [{"id": "whisper-large-v3"}]}

    post_mock = MagicMock()
    with patch("src.agents.llm_client.requests.get", return_value=models_resp):
        with patch("src.agents.llm_client.requests.post", post_mock):
            chain, skipped, accessible = resolve_groq_chain("gsk_empty_chain")
            assert chain == []
            assert len(skipped) == 3
            assert accessible == []
            with caplog.at_level("ERROR"):
                res = call_groq_chat([{"role": "user", "content": "hi"}], requested_max_tokens=50)
    assert res is None
    assert post_mock.call_count == 0
    assert any("No configured Groq models are accessible" in rec.message for rec in caplog.records)
    reset_models_cache()
    get_settings.cache_clear()


def test_e2e_check_fails_when_cached_or_zero_llm_calls(tmp_path: Path, capsys):
    import scripts.e2e_check as e2e_mod

    fake_reports = [
        {"coverage": {"analyzed_langgraph": 0, "cached": 5}, "budget": {"llm_calls_used": 0}, "files": [], "findings": []},
        {"coverage": {"analyzed_langgraph": 5, "cached": 0}, "budget": {"llm_calls_used": 0}, "files": [], "findings": []},
        {"coverage": {"analyzed_langgraph": 4, "cached": 1}, "budget": {"llm_calls_used": 2}, "files": [], "findings": []},
    ]

    for idx, rep in enumerate(fake_reports):
        out_json = tmp_path / f"rep_{idx}.json"
        with patch.object(e2e_mod, "_check_live_llm", return_value=(True, "fake")), \
             patch.object(e2e_mod, "resolve_groq_chain", return_value=(["openai/gpt-oss-120b"], [], ["openai/gpt-oss-120b"])), \
             patch.object(e2e_mod, "get_sandbox_health", return_value={"available": True}), \
             patch.object(e2e_mod.RepositoryManager, "register_repo"), \
             patch.object(e2e_mod.RepositoryManager, "ensure_indexed", return_value={"index_status": "ready"}), \
             patch.object(e2e_mod, "get_collection", return_value=MagicMock()), \
             patch.object(e2e_mod.RepoAnalyzer, "analyze_directory", return_value=rep), \
             patch("sys.argv", ["e2e_check.py", "--no-cache", "--json-out", str(out_json)]):
            rc = e2e_mod.main()
        captured = capsys.readouterr()
        assert rc == 1
        assert "E2E INVALID (not a live run)" in captured.out
        assert out_json.exists()


def test_e2e_windows_cleanup_prints_tables_first_and_releases_chroma(tmp_path: Path, capsys):
    import scripts.e2e_check as e2e_mod
    from src.indexing.vector_store import get_collection, release_chroma_client

    # 1. Real Chroma handle release allows Windows temp dir deletion
    chroma_dir = tmp_path / "chroma_real"
    col = get_collection(
        name="test_win_release",
        persist_path=str(chroma_dir),
        allow_fallback=True,
    )
    col.add(ids=["1"], documents=["def f(): return 1"])
    release_chroma_client(col)
    del col
    assert e2e_mod._safe_cleanup_dir(str(chroma_dir), retries=5, delay=0.05) is True

    # 2. Even if shutil.rmtree raises PermissionError on data_level0.bin, assertion table
    # and per-file outcomes are printed BEFORE cleanup and exit code stays 0.
    valid_report = {
        "coverage": {"analyzed_langgraph": 5, "cached": 0},
        "budget": {"llm_calls_used": 4},
        "findings": [],
        "files": [
            {
                "name": "checkout.py",
                "context_status": "ok",
                "review_status": "approved",
                "patch_status": "applied",
                "fix_status": "verified",
                "sandbox_status": "verified",
                "sandbox_results_original": {"executed_in_container": True},
                "sandbox_results_patched": {"executed_in_container": True},
                "exit_reason": "fix_verified",
                "root_cause_file": "pricing.py",
                "has_security_risk": False,
                "has_bug": True,
                "cached": False,
            },
            {
                "name": "db_queries.py",
                "context_status": "ok",
                "review_status": "approved",
                "patch_status": "no_fix_proposed",
                "fix_status": "no_fix_proposed",
                "sandbox_status": "skipped",
                "sandbox_results_original": {},
                "sandbox_results_patched": {},
                "exit_reason": "no_fix_proposed",
                "root_cause_file": "db_queries.py",
                "has_security_risk": True,
                "has_bug": False,
                "cached": False,
            },
        ],
    }
    valid_report["files"][1]["security_response"] = {"details": {"scorecard": {"status": "FAIL"}}}

    cleanup_events: list[str] = []
    orig_format = e2e_mod._format_tables

    def tracked_format(*a, **kw):
        cleanup_events.append("format_tables")
        return orig_format(*a, **kw)

    def fake_rmtree(path, *a, **kw):
        cleanup_events.append("rmtree")
        raise PermissionError("WinError 32: data_level0.bin in use")

    with patch.object(e2e_mod, "_check_live_llm", return_value=(True, "fake")), \
         patch.object(e2e_mod, "resolve_groq_chain", return_value=(["openai/gpt-oss-120b"], [], ["openai/gpt-oss-120b"])), \
         patch.object(e2e_mod, "get_sandbox_health", return_value={"available": True}), \
         patch.object(e2e_mod.RepositoryManager, "register_repo"), \
         patch.object(e2e_mod.RepositoryManager, "ensure_indexed", return_value={"index_status": "ready"}), \
         patch.object(e2e_mod, "get_collection", return_value=MagicMock()), \
         patch.object(e2e_mod.RepoAnalyzer, "analyze_directory", return_value=valid_report), \
         patch.object(e2e_mod, "_format_tables", side_effect=tracked_format), \
         patch.object(e2e_mod.shutil, "rmtree", side_effect=fake_rmtree), \
         patch("sys.argv", ["e2e_check.py", "--no-cache"]):
        rc = e2e_mod.main()

    out = capsys.readouterr().out
    assert rc == 0
    assert "=== ASSERTION TABLE ===" in out
    assert "=== PER-FILE OUTCOMES ===" in out
    assert "E2E (live) PASSED." in out
    assert cleanup_events[0] == "format_tables"
    assert "rmtree" in cleanup_events[1:]


def test_http_401_aborts_immediately_without_retry_or_fallback(monkeypatch, capsys):
    import pytest
    import scripts.e2e_check as e2e_mod
    from src.agents.llm_client import GroqAuthError

    get_settings.cache_clear()
    reset_models_cache()
    reset_throttle_stats()
    monkeypatch.setenv("GROQ_API_KEY", "gsk_bad_key")
    monkeypatch.setenv("GROQ_MODEL", "openai/gpt-oss-120b")
    monkeypatch.setenv("GROQ_FALLBACK_MODELS", "openai/gpt-oss-20b")

    # Case 1: /models returns 401 -> instant abort, zero /chat/completions calls
    r401 = MagicMock(status_code=401, text='{"error":{"code":"invalid_api_key"}}', headers={})
    post_mock = MagicMock()
    with patch("src.agents.llm_client.requests.get", return_value=r401), \
         patch("src.agents.llm_client.requests.post", post_mock), \
         patch("sys.argv", ["e2e_check.py", "--provider", "groq", "--no-cache"]):
        rc = e2e_mod.main()
    out = capsys.readouterr().out
    assert rc == 2
    assert "E2E ABORTED (HTTP 401)" in out
    assert post_mock.call_count == 0

    # Case 2: /chat/completions returns 401 on first model -> raises GroqAuthError immediately without fallback
    reset_models_cache()
    models_ok = MagicMock(status_code=200, json=lambda: {"data": [{"id": "openai/gpt-oss-120b"}, {"id": "openai/gpt-oss-20b"}]})
    calls: list[str] = []

    def fake_post_401(url, headers=None, json=None, timeout=None):
        calls.append(json["model"])
        return MagicMock(status_code=401, text='{"error":{"code":"invalid_api_key"}}', headers={})

    with patch("src.agents.llm_client.requests.get", return_value=models_ok), \
         patch("src.agents.llm_client.requests.post", side_effect=fake_post_401):
        with pytest.raises(GroqAuthError):
            call_groq_chat([{"role": "user", "content": "hi"}], requested_max_tokens=50)
    assert calls == ["openai/gpt-oss-120b"]
    reset_models_cache()
    get_settings.cache_clear()


def test_wait_budget_honors_max_wait_and_reports_seconds(monkeypatch):
    from src.agents.llm_client import get_throttle_stats

    get_settings.cache_clear()
    reset_models_cache()
    reset_throttle_stats()
    monkeypatch.setenv("GROQ_API_KEY", "gsk_wait_test")
    monkeypatch.setenv("GROQ_MODEL", "openai/gpt-oss-120b")
    monkeypatch.setenv("GROQ_FALLBACK_MODELS", "openai/gpt-oss-20b")
    monkeypatch.setenv("GROQ_MAX_RETRY_WAIT_SECONDS", "60")
    monkeypatch.setenv("GROQ_MODELS_DISCOVERY_ENABLED", "false")

    seen_models: list[str] = []
    slept: list[float] = []
    attempts = {"n": 0}

    def fake_post(url, headers=None, json=None, timeout=None):
        seen_models.append(json["model"])
        attempts["n"] += 1
        if attempts["n"] <= 2:
            # 7.41s class Retry-After twice -> ~14.6s total < 60s budget, must stay on preferred model
            return MagicMock(status_code=429, text="Rate limit: try again in 7.1s", headers={})
        r = MagicMock(status_code=200, text="ok", headers={})
        r.json.return_value = {"choices": [{"message": {"content": '{"ok": true}'}}]}
        return r

    with patch("src.agents.llm_client.requests.post", side_effect=fake_post), \
         patch("src.agents.llm_client.time.sleep", side_effect=lambda s: slept.append(s)):
        out = call_groq_chat([{"role": "user", "content": "hi"}], requested_max_tokens=50)

    assert out == '{"ok": true}'
    assert seen_models == ["openai/gpt-oss-120b", "openai/gpt-oss-120b", "openai/gpt-oss-120b"]
    stats = get_throttle_stats()
    assert stats["throttled_calls"] == 2
    assert stats["model_fallbacks"] == []
    assert 14.0 <= stats["throttle_wait_seconds"] <= 15.5

    # Now test falling through when wait exceeds max_wait budget (e.g. budget=5s vs Retry-After=10s)
    reset_throttle_stats()
    fb_models: list[str] = []

    def fake_post_exceed(url, headers=None, json=None, timeout=None):
        fb_models.append(json["model"])
        if json["model"] == "openai/gpt-oss-120b":
            return MagicMock(status_code=429, text="Rate limit: try again in 10s", headers={})
        r = MagicMock(status_code=200, text="ok", headers={})
        r.json.return_value = {"choices": [{"message": {"content": '{"fallback": true}'}}]}
        return r

    with patch("src.agents.llm_client.requests.post", side_effect=fake_post_exceed):
        out_fb = call_groq_chat([{"role": "user", "content": "hi"}], requested_max_tokens=50, max_wait_seconds=5.0)
    assert out_fb == '{"fallback": true}'
    assert fb_models == ["openai/gpt-oss-120b", "openai/gpt-oss-20b"]
    assert get_throttle_stats()["model_fallbacks"] == ["openai/gpt-oss-120b->openai/gpt-oss-20b"]
    reset_models_cache()
    get_settings.cache_clear()


def test_review_gate_http_boundary_unreviewed_vs_real_model_approval(tmp_path: Path, monkeypatch, capsys):
    import graph as g_mod
    from src.agents.review_agent import review_bug_detection_output

    get_settings.cache_clear()
    reset_models_cache()
    reset_throttle_stats()
    monkeypatch.setenv("GROQ_API_KEY", "gsk_review_boundary")
    monkeypatch.setenv("GROQ_MODEL", "openai/gpt-oss-120b")
    monkeypatch.setenv("GROQ_FALLBACK_MODELS", "openai/gpt-oss-20b")
    monkeypatch.setenv("GROQ_MODELS_DISCOVERY_ENABLED", "false")
    monkeypatch.setenv("GROQ_MAX_RETRY_WAIT_SECONDS", "0")

    target = tmp_path / "m.py"
    target.write_text("def f(x):\n    return None\n", encoding="utf-8")
    agent_resp = {
        "summary": "Issue 1: m.py:2\n- WHY it matters: returns None\n- WHICH LINE(S): 2\n- POSSIBLE FIX: return x",
        "details": {
            "raw_findings": "",
            "filepath": str(target),
            "patched_code": "def f(x):\n    return x\n",
            "patch_status": "applied",
        },
    }

    # 1. All providers return 429 & Ollama unreachable -> MUST be unreviewed, NEVER approved
    with patch("src.agents.llm_client.requests.post", return_value=MagicMock(status_code=429, text="try again in 20s", headers={})), \
         patch("src.agents.review_agent.LLMReviewVerifier._call_ollama_api", return_value=None):
        st = {"agent_response": agent_resp, "filepath": str(target), "patched_code": agent_resp["details"]["patched_code"], "patch_status": "applied", "llm_calls_used": 1}
        out_unrev = g_mod.review_node(st)
    captured_unrev = capsys.readouterr().out
    assert out_unrev["review_status"] == "unreviewed"
    assert out_unrev["review"]["approved"] is False
    assert out_unrev["review"]["review_model"] is None
    assert "[review_node] unreviewed" in captured_unrev
    assert "[review_node] approved" not in captured_unrev

    # 2. Primary 429 -> fallback openai/gpt-oss-20b approves -> MUST log which model approved
    def fake_review_fallback(url, headers=None, json=None, timeout=None):
        if json["model"] == "openai/gpt-oss-120b":
            return MagicMock(status_code=429, text="try again in 20s", headers={})
        r = MagicMock(status_code=200, text="ok", headers={})
        r.json.return_value = {"choices": [{"message": {"content": '{"overall_verdict": "approve", "comments": "sound"}'}}]}
        return r

    with patch("src.agents.llm_client.requests.post", side_effect=fake_review_fallback):
        out_app = g_mod.review_node({"agent_response": agent_resp, "filepath": str(target), "patched_code": agent_resp["details"]["patched_code"], "patch_status": "applied", "llm_calls_used": 1})
    captured_app = capsys.readouterr().out
    assert out_app["review_status"] == "approved"
    assert out_app["review"]["approved"] is True
    assert out_app["review"]["review_model"] == "openai/gpt-oss-20b"
    assert "[review_node] approved (model=openai/gpt-oss-20b)" in captured_app

    # 3. Ambiguous / unknown verdict from LLM must fail closed (not approve)
    def fake_unknown_verdict(url, headers=None, json=None, timeout=None):
        r = MagicMock(status_code=200, text="ok", headers={})
        r.json.return_value = {"choices": [{"message": {"content": '{"overall_verdict": "maybe", "comments": "unsure"}'}}]}
        return r

    with patch("src.agents.llm_client.requests.post", side_effect=fake_unknown_verdict), \
         patch("src.agents.review_agent.LLMReviewVerifier._call_ollama_api", return_value=None):
        rev_bad = review_bug_detection_output(agent_resp, filepath=str(target))
    assert rev_bad["approved"] is False
    assert rev_bad["review_status"] == "rejected"
    reset_models_cache()
    get_settings.cache_clear()


def test_crossfile_checkout_resolves_pricing_and_verifies_in_sandbox(monkeypatch):
    import json
    import subprocess
    import sys
    import graph as g_mod
    from src.context.repository_context import RepositoryContextService
    from src.sandbox.backends.base import SandboxSpec
    from src.sandbox.backends.docker_backend import _materialize_sandbox_workspace

    repo = Path("tests/fixtures/crossfile_repo").resolve()
    checkout = str(repo / "checkout.py")
    svc = RepositoryContextService(repo_id="cf_reg", repo_root=repo)

    # Simulate realistic LLM response where `file` is omitted, symbol is bare `apply_discount`,
    # lines shifted to 5-10, and whitespace differs around inline comment.
    detect_json = json.dumps({
        "summary": (
            "Issue 1: pricing.apply_discount in pricing.py:5-10 returns None when discount_pct <= 0.\n"
            "- WHY it matters: Causes TypeError in checkout.calculate_total.\n"
            "- WHICH LINE(S): 5-10\n"
            "- POSSIBLE FIX: Return `float(price)`."
        ),
        "proposed_fixes": [{
            "function": "apply_discount",
            "line_start": 4,
            "line_end": 10,
            "original_snippet": (
                "def apply_discount(price: float, discount_pct: float) -> float:\n"
                "    \"\"\"Return discounted price. Intended: return `price` unchanged when discount_pct <= 0.\"\"\"\n"
                "    if discount_pct <= 0:\n"
                "        # BUG: returns None instead of float(price), causing TypeError in callers\n"
                "        return None # type: ignore[return-value]\n"
                "    return round(price * (1.0 - discount_pct / 100.0), 2)"
            ),
            "replacement_snippet": (
                "def apply_discount(price: float, discount_pct: float) -> float:\n"
                "    \"\"\"Return discounted price. Intended: return `price` unchanged when discount_pct <= 0.\"\"\"\n"
                "    if discount_pct <= 0:\n"
                "        return float(price)\n"
                "    return round(price * (1.0 - discount_pct / 100.0), 2)"
            ),
            "rationale": "Return float(price) instead of None when discount_pct <= 0.",
        }],
    })

    # Include `from checkout import calculate_total` explicitly to prove _pkg sys.modules alias works!
    generated_test = (
        "from checkout import calculate_total\n\n"
        "def test_calculate_total_zero_discount():\n"
        "    assert calculate_total(100.0, 0.0, 0.1) == 110.0\n"
    )

    def local_pytest_sandbox(source_filepath, test_code, **kwargs):
        import tempfile
        with tempfile.TemporaryDirectory(prefix="cg_sb_reg_") as td:
            tf, _ = _materialize_sandbox_workspace(
                td,
                SandboxSpec(
                    source_filepath=source_filepath,
                    test_code=test_code,
                    sandbox_filename=kwargs.get("sandbox_filename"),
                    repo_root=kwargs.get("repo_root"),
                    target_relpath=kwargs.get("target_relpath"),
                    dependency_files=kwargs.get("dependency_files") or [],
                    file_overrides=kwargs.get("file_overrides") or {},
                ),
            )
            proc = subprocess.run([sys.executable, "-m", "pytest", tf, "-q"], cwd=td, capture_output=True, text=True)
            out = proc.stdout + "\n" + proc.stderr
            assert "ImportError" not in out and "ModuleNotFoundError" not in out, out
            if proc.returncode == 0:
                return {
                    "status": "PASSED",
                    "exit_code": 0,
                    "passed_count": 1,
                    "failed_count": 0,
                    "duration": 0.1,
                    "stdout": proc.stdout,
                    "stderr": proc.stderr,
                    "error_traceback": None,
                    "executed_in_container": True,
                    "cleanup_verified": True,
                }
            return {
                "status": "FAILED",
                "exit_code": proc.returncode,
                "passed_count": 0,
                "failed_count": 1,
                "duration": 0.1,
                "stdout": proc.stdout,
                "stderr": proc.stderr,
                "error_traceback": out[-400:],
                "executed_in_container": True,
                "cleanup_verified": True,
            }

    monkeypatch.setenv("GROQ_API_KEY", "")
    with patch("src.agents.bug_detection._is_ollama_available_or_mocked", return_value=True), \
         patch("src.agents.bug_detection._call_ollama_structured", return_value=detect_json), \
         patch("src.agents.review_agent.LLMReviewVerifier.verify", return_value={"overall_verdict": "approve", "_review_provider": "ollama", "_review_model": "qwen2.5:7b", "comments": "ok"}), \
         patch("src.agents.security_auditor.GroqSecurityAuditor.audit_code", return_value=[]), \
         patch("src.agents.test_generation._is_ollama_available_or_mocked", return_value=True), \
         patch("src.agents.test_generation._call_ollama_with_timeout", return_value=generated_test), \
         patch("src.agents.test_generation.execute_tests_in_sandbox", side_effect=local_pytest_sandbox):
        final = g_mod.run_pipeline(checkout, repo_id="cf_reg", context_service=svc)

    details = final["agent_response"]["details"]
    assert details["patch_status"] == "applied", details.get("patch_error")
    assert details["root_cause_file"] == "pricing.py"
    assert details["applied_fixes"][0]["resolved_file"] == "pricing.py"
    assert final["review_status"] == "approved"
    assert final["review"]["review_model"] == "qwen2.5:7b"
    assert final["sandbox_results_original"]["status"] == "FAILED"
    assert final["sandbox_results_patched"]["status"] == "PASSED"
    assert final["sandbox_status"] == "verified"
    assert final["fix_status"] == "verified"
