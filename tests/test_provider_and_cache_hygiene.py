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
