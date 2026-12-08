"""Task 2 Verification Audit Tests (2A-2F, 2H)."""
from __future__ import annotations

import logging
from pathlib import Path
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient

from src.api.services.auth_service import create_access_token
from src.config.settings import get_settings
from src.context.repository_context import ContextBundle, RepositoryContextService, ResolvedImportItem
from src.db.models import User
from src.db.session import SessionLocal
from src.orchestrator.job_store import JobStore
from src.orchestrator.repo_analyzer import RepoAnalyzer
from src.sandbox.backends.remote_backend import RemoteBackend
from src.sandbox.backends.base import SandboxSpec


def _ensure_test_user(email: str) -> User:
    from src.db import session as db_session

    if not db_session._PRIMARY_INITIALIZED:
        db_session.init_db()
    db = SessionLocal()
    try:
        u = db.query(User).filter(User.email == email).first()
        if u is None:
            u = User(email=email, username=email.split("@")[0], hashed_password="x", is_active=True)
            db.add(u)
            db.commit()
            db.refresh(u)
        return u
    finally:
        db.close()


def test_2a_forged_tenant_header_query_body_ignored():
    from src.api.server import app

    user_a = _ensure_test_user("tenant_a_audit@example.com")
    token_a = create_access_token({"sub": str(user_a.id)})
    client = TestClient(app)

    # Send forged X-Tenant-Id header and query param; must still scope to user_{user_a.id}
    resp = client.get(
        "/api/v1/repos?tenant_id=forged_tenant",
        headers={
            "Authorization": f"Bearer {token_a}",
            "X-Tenant-Id": "forged_tenant",
        },
    )
    assert resp.status_code == 200
    assert resp.json()["tenant_id"] == f"user_{user_a.id}"


def test_2b_job_endpoints_tenant_scoped(tmp_path: Path, monkeypatch):
    get_settings.cache_clear()
    db_file = str(tmp_path / "jobs_audit.db")
    monkeypatch.setenv("JOB_STORE_PATH", db_file)

    user_a = _ensure_test_user("job_owner_a@example.com")
    user_b = _ensure_test_user("job_attacker_b@example.com")
    token_a = create_access_token({"sub": str(user_a.id)})
    token_b = create_access_token({"sub": str(user_b.id)})

    store = JobStore(db_path=db_file)
    store.create_job("job_secret_a", repo_id="r1", tenant_id=f"user_{user_a.id}", total_files=1)

    from src.api.server import app

    client = TestClient(app)

    # Tenant A can read its own job
    r_ok = client.get("/api/v1/jobs/job_secret_a", headers={"Authorization": f"Bearer {token_a}"})
    assert r_ok.status_code == 200

    # Tenant B gets 404 on GET and cannot cancel Tenant A's job
    r_b_get = client.get("/api/v1/jobs/job_secret_a", headers={"Authorization": f"Bearer {token_b}"})
    assert r_b_get.status_code == 404

    r_b_cancel = client.post("/api/v1/jobs/job_secret_a/cancel", headers={"Authorization": f"Bearer {token_b}"})
    assert r_b_cancel.status_code == 404
    assert store.is_cancelled("job_secret_a") is False
    get_settings.cache_clear()


def test_2c_context_prefix_byte_identical_across_all_llm_nodes(tmp_path: Path):
    repo = tmp_path / "ctx_repo"
    repo.mkdir()
    (repo / "helper.py").write_text("def clean(x):\n    return x\n", encoding="utf-8")
    target = repo / "main.py"
    target.write_text("from helper import clean\n\ndef run(v):\n    return clean(v)\n", encoding="utf-8")

    bundle = ContextBundle(
        repo_id="r_ctx",
        target_filepath="main.py",
        status="ok",
        reason="ok",
        resolved_imports=[
            ResolvedImportItem(
                module="helper",
                path="helper.py",
                start_line=1,
                end_line=2,
                symbol_signatures=["def clean(x)"],
                definitions_source="def clean(x):\n    return x",
            )
        ],
        dependency_files=["helper.py"],
    )
    expected_prefix = bundle.format_prefix()
    assert expected_prefix != ""

    svc = MagicMock(spec=RepositoryContextService)
    svc.build_context.return_value = bundle

    captured_prompts: dict[str, str] = {}

    def cap_detect(prompt):
        captured_prompts["detect"] = prompt
        return '{"summary": "Issue 1: ok.\\nWHY: test.\\nFIX: none.", "proposed_fixes": []}'

    def cap_review(prompt):
        captured_prompts["review"] = prompt
        return '{"overall_verdict": "approve", "comments": "ok"}'

    def cap_security(prompt, timeout=None):
        captured_prompts["security"] = prompt
        return "[]"

    def cap_testgen(prompt):
        captured_prompts["generate_tests"] = prompt
        return "def test_run():\n    assert run('a') == 'a'\n"

    from graph import run_pipeline

    with (
        patch("src.agents.bug_detection._is_ollama_available_or_mocked", return_value=True),
        patch("src.agents.bug_detection._call_ollama_structured", side_effect=cap_detect),
        patch("src.agents.review_agent.LLMReviewVerifier._call_ollama_api", side_effect=cap_review),
        patch("src.agents.security_auditor.GroqSecurityAuditor._call_ollama_api", side_effect=cap_security),
        patch("src.agents.test_generation._invoke_test_llm", side_effect=cap_testgen),
        patch("src.agents.test_generation.execute_generated_suites_in_sandbox", return_value={
            "status": "PASSED", "exit_code": 0, "passed_count": 1, "failed_count": 0,
            "executed_in_container": True, "cleanup_verified": True, "per_function": {"run": {"status": "PASSED", "executed_in_container": True}},
        }),
    ):
        final = run_pipeline(str(target), repo_id="r_ctx", context_service=svc)

    assert final["context_status"] == "ok"
    for node_name in ("detect", "review", "security", "generate_tests"):
        assert node_name in captured_prompts, f"Missing prompt capture for {node_name}"
        assert captured_prompts[node_name].startswith(expected_prefix), f"{node_name} missing byte-identical prefix"

    # When context_status == "unavailable", prefix is absent
    unavail_bundle = ContextBundle(repo_id="r_ctx", target_filepath="main.py", status="unavailable", reason="empty")
    svc.build_context.return_value = unavail_bundle
    captured_prompts.clear()
    with (
        patch("src.agents.bug_detection._is_ollama_available_or_mocked", return_value=True),
        patch("src.agents.bug_detection._call_ollama_structured", side_effect=cap_detect),
        patch("src.agents.review_agent.LLMReviewVerifier._call_ollama_api", side_effect=cap_review),
        patch("src.agents.security_auditor.GroqSecurityAuditor._call_ollama_api", side_effect=cap_security),
        patch("src.agents.test_generation._invoke_test_llm", side_effect=cap_testgen),
        patch("src.agents.test_generation.execute_generated_suites_in_sandbox", return_value={
            "status": "PASSED", "exit_code": 0, "passed_count": 1, "failed_count": 0,
            "executed_in_container": True, "cleanup_verified": True, "per_function": {"run": {"status": "PASSED", "executed_in_container": True}},
        }),
    ):
        final2 = run_pipeline(str(target), repo_id="r_ctx", context_service=svc)

    assert final2["context_status"] == "unavailable"
    for p in captured_prompts.values():
        assert "=== REPOSITORY CONTEXT" not in p


def test_2f_remote_backend_https_enforcement_and_token_scrubbing(tmp_path: Path, monkeypatch, caplog):
    get_settings.cache_clear()
    secret_tok = "super_secret_runner_token_xyz"
    monkeypatch.setenv("SANDBOX_REMOTE_URL", "http://insecure.local:9000")
    monkeypatch.setenv("SANDBOX_REMOTE_TOKEN", secret_tok)
    monkeypatch.setenv("SANDBOX_REMOTE_ALLOW_INSECURE", "false")

    backend = RemoteBackend()
    hc = backend.health_check()
    assert hc["available"] is False
    assert "HTTPS" in hc["reason"]
    assert secret_tok not in hc["reason"]

    src = tmp_path / "m.py"
    src.write_text("def f(): return 1\n", encoding="utf-8")
    res = backend.run(SandboxSpec(source_filepath=str(src), test_code="def test_f(): assert f() == 1"))
    assert res.is_infra_error is True
    assert secret_tok not in res.stderr
    assert secret_tok not in (res.error_traceback or "")
    get_settings.cache_clear()


def test_2h_cache_key_isolated_across_tenants(tmp_path: Path):
    repo = tmp_path / "shared"
    repo.mkdir()
    (repo / "same.py").write_text("def x(): return 1\n", encoding="utf-8")
    store = JobStore(db_path=str(tmp_path / "jobs_cache.db"))

    calls: list[str] = []

    def tracking_runner(filepath, progress_state=None, repo_id=None, tenant_id=None, context_service=None):
        calls.append(f"{tenant_id}:{repo_id}")
        return {
            "context_status": "unavailable",
            "sandbox_status": "skipped",
            "fix_status": "no_fix_proposed",
            "patch_status": "no_fix_proposed",
            "agent_response": {"summary": f"for_{tenant_id}", "details": {}},
            "security_response": {"details": {"scorecard": {"vulnerabilities": []}}},
            "llm_calls_used": 1,
        }

    orch = RepoAnalyzer(job_store=store, pipeline_runner=tracking_runner)
    r_a = orch.analyze_directory(repo, repo_id="repo1", tenant_id="tenant_A", commit_sha="sha1")
    r_b = orch.analyze_directory(repo, repo_id="repo1", tenant_id="tenant_B", commit_sha="sha1")

    assert len(calls) == 2
    assert r_a["files"][0]["agent_response"]["summary"] == "for_tenant_A"
    assert r_b["files"][0]["agent_response"]["summary"] == "for_tenant_B"
    assert r_b["coverage"]["cached"] == 0


def test_2e_sandbox_unavailable_returns_unverified_and_completes(tmp_path: Path, monkeypatch):
    get_settings.cache_clear()
    monkeypatch.setenv("SANDBOX_BACKEND", "auto")
    monkeypatch.setenv("SANDBOX_REMOTE_URL", "")
    monkeypatch.setenv("E2B_API_KEY", "")
    src = tmp_path / "mod.py"
    src.write_text("def f(x):\n    return x + 1\n", encoding="utf-8")

    from graph import run_pipeline

    fake_detect = {
        "agent_name": "bug_detection",
        "summary": "Issue 1: bug.\nWHY: bug.\nFIX: fix.",
        "details": {
            "raw_findings": "",
            "filepath": str(src),
            "proposed_fixes": [{"line_start": 2, "line_end": 2, "replacement": "    return x + 2"}],
            "patched_code": "def f(x):\n    return x + 2\n",
            "patch_status": "applied",
            "patch_error": None,
            "bug_detected": True,
        },
        "confidence": 0.9,
    }
    fake_review = {"agent_name": "review_agent", "approved": True, "issues": [], "llm_available": False}

    with (
        patch("graph.analyze_and_explain", return_value=fake_detect),
        patch("graph.review_bug_detection_output", return_value=fake_review),
        patch("graph.audit_file", return_value={"agent_name": "security_auditor", "summary": "ok", "details": {"scorecard": {"status": "PASS", "score": 100}}}),
        patch("src.agents.test_generation.generate_test_suite_for_file", return_value={
            "status": "GENERATED",
            "per_function": {"f": "def test_f(): assert f(1) == 2"},
            "function_code": {"f": "def f(x): return x + 1"},
            "generation_errors": {},
            "summary": "1 test",
        }),
        patch("src.sandbox.runner._resolve_docker_binary", side_effect=RuntimeError("Docker CLI not found")),
        patch("time.sleep", return_value=None),
    ):
        final = run_pipeline(str(src))

    assert final["pipeline_status"] in ("completed", "completed_with_warnings")
    assert final["sandbox_status"] == "unavailable"
    assert final["fix_status"] == "unverified"
    assert final["patched_code"] is not None
    get_settings.cache_clear()
