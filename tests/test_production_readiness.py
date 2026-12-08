"""End-to-end production readiness tests covering RAG+GraphRAG, tiered routing,
E2B & hardened Docker/remote sandboxes, multi-tenant isolation, fail-closed config,
path traversal guards, orphan recovery, and non-blocking health checks.
"""
from __future__ import annotations

import asyncio
import json
import sys
import time
import types
from pathlib import Path
from unittest.mock import MagicMock, patch

import httpx
import pytest
from fastapi.testclient import TestClient

from src.config.settings import get_settings


@pytest.fixture(autouse=True)
def _reset_settings_cache():
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


# ---------------------------------------------------------------------------
# 1. Model Tiering ("weak for easy, strong for hard")
# ---------------------------------------------------------------------------

def test_tiered_model_routing_strong_vs_fast(monkeypatch):
    from src.agents.llm_client import resolve_groq_chain
    from src.agents.model_router import ComplexityTier, ModelProviderChain, QueryComplexityAnalyzer

    monkeypatch.setenv("GROQ_API_KEY", "test-key")
    monkeypatch.delenv("GROQ_MODEL", raising=False)
    monkeypatch.setenv("GROQ_STRONG_MODEL", "openai/gpt-oss-120b")
    monkeypatch.setenv("GROQ_FAST_MODEL", "openai/gpt-oss-20b")
    get_settings.cache_clear()

    with patch("src.agents.llm_client.discover_accessible_groq_models", return_value=["openai/gpt-oss-120b", "openai/gpt-oss-20b"]):
        strong_chain, _, _ = resolve_groq_chain(api_key="test-key", task_tier="strong")
        fast_chain, _, _ = resolve_groq_chain(api_key="test-key", task_tier="fast")
        override_chain, _, _ = resolve_groq_chain(api_key="test-key", task_tier="fast", preferred_model="openai/gpt-oss-120b")
        auto_chain, _, _ = resolve_groq_chain(api_key="test-key", task_tier="fast", preferred_model="auto")

    assert strong_chain[0] == "openai/gpt-oss-120b"
    assert fast_chain[0] == "openai/gpt-oss-20b"
    assert override_chain[0] == "openai/gpt-oss-120b"
    assert "auto" not in auto_chain
    assert auto_chain[0] == "openai/gpt-oss-20b"

    chain = ModelProviderChain()
    deep_score = QueryComplexityAnalyzer.analyze(
        "Perform a deep architectural redesign to eliminate race conditions and deadlocks"
    )
    fast_score = QueryComplexityAnalyzer.analyze("How do I format a docstring?")
    assert deep_score.tier == ComplexityTier.DEEP_REASONING
    assert fast_score.tier == ComplexityTier.FAST
    deep = chain.get_routing_decision(deep_score)
    fast = chain.get_routing_decision(fast_score)
    assert deep.primary_model == "openai/gpt-oss-120b"
    assert fast.primary_model == "openai/gpt-oss-20b"


# ---------------------------------------------------------------------------
# 2. RAG + GraphRAG + PgVector + LangGraph Context Node
# ---------------------------------------------------------------------------

def test_pgvector_rag_graphrag_and_langgraph_context_node(tmp_path: Path, monkeypatch):
    from src.context.repository_context import RepositoryContextService
    from src.indexing.indexer import index_repository
    from src.retrieval.graph_rag import CodebaseGraph, GraphRetriever
    from graph import context_node, build_initial_state

    repo = tmp_path / "sample_repo"
    repo.mkdir()
    (repo / "tax.py").write_text(
        "def compute_tax(amount: float) -> float:\n"
        "    return amount * 0.1\n",
        encoding="utf-8",
    )
    app_file = repo / "checkout.py"
    app_file.write_text(
        "from tax import compute_tax\n\n"
        "def total_price(subtotal: float) -> float:\n"
        "    return subtotal + compute_tax(subtotal)\n",
        encoding="utf-8",
    )

    # Deterministic lightweight embedding function (no torch / sentence-transformers)
    class FakeEF:
        def __call__(self, texts):
            out = []
            for t in texts:
                low = t.lower()
                out.append([
                    float(low.count("tax") + 1),
                    float(low.count("total") + 1),
                    float((len(t) % 13) + 1),
                ])
            return out

    monkeypatch.setenv("VECTOR_STORE_BACKEND", "pgvector")
    monkeypatch.setenv("ALLOW_SQLITE_FALLBACK", "true")
    get_settings.cache_clear()

    with patch("src.indexing.vector_store._build_embedding_function", return_value=FakeEF()):
        col = index_repository(
            folder_path=str(repo),
            reset=True,
            collection_name="repo_tenant_a_sample_repo",
            tenant_id="tenant_a",
            repo_id="sample_repo",
        )
        assert col.count() >= 2

        svc = RepositoryContextService(
            repo_id="sample_repo",
            repo_root=str(repo),
            collection=col,
            tenant_id="tenant_a",
        )
        bundle = svc.build_context(filepath=str(app_file))
        assert bundle.status in ("ok", "partial")
        assert len(bundle.resolved_imports) >= 1 or len(bundle.neighbors) >= 1
        assert "tax.py" in bundle.format_prefix() or "compute_tax" in bundle.format_prefix()

        # Verify LangGraph context_node populates deterministic context_prefix
        st = build_initial_state(str(app_file), repo_id="sample_repo", tenant_id="tenant_a")
        out_state = context_node(st)
        assert out_state["context_status"] in ("ok", "partial")
        assert isinstance(out_state["context_prefix"], str)
        assert len(out_state["context_prefix"]) > 0

    from src.retrieval.retriever import HybridRetriever

    kg = CodebaseGraph()
    gr = GraphRetriever(HybridRetriever(collection=col))
    assert kg is not None and gr.codebase_graph is not None
    get_settings.cache_clear()


# ---------------------------------------------------------------------------
# 3. Hardened Docker, E2BBackend & Fail-Closed Remote Sandbox Runner
# ---------------------------------------------------------------------------

def test_hardened_docker_flags_and_security_profile(tmp_path: Path, monkeypatch):
    from src.sandbox.backends.docker_backend import DockerBackend
    from src.sandbox.backends.base import SandboxSpec
    from src.sandbox.runner import SANDBOX_SECURITY_PROFILE

    assert SANDBOX_SECURITY_PROFILE["sandbox_mount"] == "ro"
    assert "ALL" in SANDBOX_SECURITY_PROFILE["cap_drop"]
    assert "no-new-privileges" in SANDBOX_SECURITY_PROFILE["security_opt"]

    src = tmp_path / "mod.py"
    src.write_text("def add(a, b): return a + b\n", encoding="utf-8")

    captured_cmd = []

    def fake_run(cmd, **kwargs):
        captured_cmd.extend(cmd)
        proc = MagicMock()
        proc.returncode = 0
        proc.stdout = "1 passed in 0.01s\n"
        proc.stderr = ""
        return proc

    get_settings.cache_clear()
    monkeypatch.setenv("ENABLE_SANDBOX", "true")
    with (
        patch("src.sandbox.runner._resolve_docker_binary", return_value="docker"),
        patch("src.sandbox.runner.check_docker_available", return_value=None),
        patch("src.sandbox.runner.ensure_sandbox_image", return_value=None),
        patch("subprocess.run", side_effect=fake_run),
    ):
        res = DockerBackend().run(SandboxSpec(source_filepath=str(src), test_code="def test_add(): assert add(1, 2) == 3"))

    assert res.status == "PASSED"
    assert "--cap-drop=ALL" in captured_cmd
    assert "--security-opt=no-new-privileges" in captured_cmd
    assert "--read-only" in captured_cmd
    assert "no:cacheprovider" in captured_cmd
    assert any(arg.endswith(":/sandbox:ro") for arg in captured_cmd)


def test_e2b_backend_execution_and_cleanup(tmp_path: Path, monkeypatch):
    from src.sandbox.backends import E2BBackend, SandboxSpec, select_sandbox_backend, DockerBackend

    get_settings.cache_clear()
    monkeypatch.setenv("ENABLE_SANDBOX", "true")
    monkeypatch.setenv("SANDBOX_BACKEND", "e2b")
    monkeypatch.setenv("E2B_API_KEY", "e2b_test_key_123")
    get_settings.cache_clear()

    be = select_sandbox_backend()
    assert isinstance(be, E2BBackend)

    src = tmp_path / "calc.py"
    src.write_text("def mul(a, b): return a * b\n", encoding="utf-8")

    mock_sbx = MagicMock()
    mock_cmd_res = MagicMock()
    mock_cmd_res.exit_code = 0
    mock_cmd_res.stdout = "1 passed in 0.02s\n"
    mock_cmd_res.stderr = ""
    mock_sbx.commands.run.return_value = mock_cmd_res

    fake_e2b = types.ModuleType("e2b")
    fake_sbx_cls = MagicMock()
    fake_sbx_cls.create.return_value = mock_sbx
    fake_e2b.Sandbox = fake_sbx_cls

    fake_ex = types.ModuleType("e2b.exceptions")
    fake_ex.TimeoutException = type("TimeoutException", (Exception,), {})
    fake_ch = types.ModuleType("e2b.sandbox.commands.command_handle")
    fake_ch.CommandExitException = type("CommandExitException", (Exception,), {})

    with patch.dict(sys.modules, {
        "e2b": fake_e2b,
        "e2b.exceptions": fake_ex,
        "e2b.sandbox": types.ModuleType("e2b.sandbox"),
        "e2b.sandbox.commands": types.ModuleType("e2b.sandbox.commands"),
        "e2b.sandbox.commands.command_handle": fake_ch,
    }):
        hc = be.health_check()
        assert hc["available"] is True
        res = be.run(SandboxSpec(source_filepath=str(src), test_code="def test_mul(): assert mul(2, 3) == 6"))

    assert res.status == "PASSED"
    assert res.executed_in_container is True
    assert res.cleanup_verified is True
    assert res.backend == "e2b"
    assert mock_sbx.files.write.call_count >= 2
    mock_sbx.kill.assert_called_once()

    # Auto selection falls back to E2B when Docker is down and E2B_API_KEY is configured
    monkeypatch.setenv("SANDBOX_BACKEND", "auto")
    get_settings.cache_clear()
    with patch.object(DockerBackend, "health_check", return_value={"available": False, "backend": "docker", "reason": "down"}):
        with patch.object(E2BBackend, "health_check", return_value={"available": True, "backend": "e2b", "reason": "ready"}):
            assert isinstance(select_sandbox_backend(), E2BBackend)
    get_settings.cache_clear()


def test_remote_sandbox_server_fail_closed_and_path_validation(monkeypatch):
    from src.sandbox.remote_server import app as runner_app
    from src.sandbox.backends.base import SandboxResult

    client = TestClient(runner_app)
    monkeypatch.delenv("SANDBOX_REMOTE_TOKEN", raising=False)
    r_unset = client.get("/health")
    assert r_unset.status_code == 503

    monkeypatch.setenv("SANDBOX_REMOTE_TOKEN", "top-secret-runner-token")
    assert client.post("/run", json={"target_relpath": "a.py", "files": {"a.py": "x=1"}}).status_code == 401
    assert client.post(
        "/run",
        headers={"Authorization": "Bearer wrong-token"},
        json={"target_relpath": "a.py", "files": {"a.py": "x=1"}},
    ).status_code == 401

    assert client.post(
        "/run",
        headers={"Authorization": "Bearer top-secret-runner-token"},
        json={"target_relpath": "../.env", "files": {"../.env": "SECRET=1"}},
    ).status_code == 400

    with patch("src.sandbox.remote_server.DockerBackend.run", return_value=SandboxResult(status="PASSED", exit_code=0, passed_count=1, executed_in_container=True)):
        ok = client.post(
            "/run",
            headers={"Authorization": "Bearer top-secret-runner-token"},
            json={
                "target_relpath": "app.py",
                "test_code": "def test_x(): assert True",
                "files": {"app.py": "x = 1\n"},
            },
        )
    assert ok.status_code == 200
    assert ok.json()["status"] == "PASSED"


# ---------------------------------------------------------------------------
# 4. Production Fail-Closed Config, Tenant Isolation, Path Guard & Startup Recovery
# ---------------------------------------------------------------------------

def test_production_fail_closed_jwt_and_no_sqlite_fallback(monkeypatch):
    from src.api.services.auth_service import validate_security_settings
    from src.db.session import create_active_engine

    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("JWT_SECRET_KEY", "")
    get_settings.cache_clear()
    with pytest.raises(RuntimeError, match="JWT_SECRET_KEY"):
        validate_security_settings()

    monkeypatch.setenv("ALLOW_SQLITE_FALLBACK", "false")
    get_settings.cache_clear()
    with patch("src.db.session.create_engine", side_effect=RuntimeError("db unreachable")):
        with pytest.raises(RuntimeError, match="db unreachable"):
            create_active_engine("postgresql://user:pass@invalid-host:5432/postgres")
    get_settings.cache_clear()


def test_production_auth_tenant_isolation_and_path_traversal(tmp_path: Path, monkeypatch):
    from src.api.server import app
    from src.api.services.auth_service import create_access_token
    from src.db import crud
    from src.db.session import SessionLocal
    from src.orchestrator.job_store import JobStore

    db_file = str(tmp_path / "jobs_iso.db")
    monkeypatch.setenv("JOB_STORE_PATH", db_file)
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("ALLOW_ANON_DEV", "false")
    monkeypatch.setenv("JWT_SECRET_KEY", "test-production-jwt-secret-key-at-least-32-chars")
    get_settings.cache_clear()

    client = TestClient(app)

    # All protected routes reject unauthenticated traffic in production
    assert client.get("/api/v1/analytics/overview").status_code == 401
    assert client.post("/api/v1/analyze", json={"filepath": "graph.py"}).status_code == 401
    assert client.post("/api/v1/chat/code", json={"question": "hi"}).status_code == 401
    assert client.post("/api/v1/eval/run", json={}).status_code == 401
    assert client.post("/api/v1/feedback", json={"query": "q", "chunk_id": "c", "file_path": "f", "code_snippet": "x", "feedback_type": "ACCEPT"}).status_code == 401
    assert client.post("/api/v1/github/review-pr", json={"owner": "o", "repo": "r", "pull_number": 1}).status_code == 401
    assert client.get("/api/v1/jobs/nonexistent").status_code == 401

    # Create two real DB users and verify cross-tenant isolation
    db = SessionLocal()
    try:
        u1 = crud.create_user(db, email=f"u1_{int(time.time()*1000)}@test.dev", username=f"u1_{int(time.time()*1000)}", password="password123")
        u2 = crud.create_user(db, email=f"u2_{int(time.time()*1000)}@test.dev", username=f"u2_{int(time.time()*1000)}", password="password123")
        u1_id = str(u1.id)
        u2_id = str(u2.id)
        t1 = f"user_{u1_id}"
        run_a = crud.create_analysis_run(db=db, filepath="a.py", status="completed", tenant_id=t1)
        run_a_id = str(run_a.id)
    finally:
        db.close()

    h1 = {"Authorization": f"Bearer {create_access_token({'sub': u1_id})}"}
    h2 = {"Authorization": f"Bearer {create_access_token({'sub': u2_id})}"}

    store = JobStore(db_path=db_file)
    store.create_job("job_tenant_a", repo_id="r", tenant_id=t1, total_files=1)

    assert client.get("/api/v1/jobs/job_tenant_a", headers=h1).status_code == 200
    assert client.get("/api/v1/jobs/job_tenant_a", headers=h2).status_code == 404
    assert client.get(f"/api/v1/analytics/analysis-runs/{run_a_id}", headers=h1).status_code == 200
    assert client.get(f"/api/v1/analytics/analysis-runs/{run_a_id}", headers=h2).status_code == 404

    # Path traversal and secret access blocked with 400/403
    assert client.post("/api/v1/security/audit", headers=h1, json={"filepath": "../../.env"}).status_code in (400, 403)
    assert client.post("/api/v1/analyze/jobs", headers=h1, json={"filepath": ".env"}).status_code in (400, 403)
    assert client.post("/api/v1/jobs/integration-check", headers=h1, json={"repo_root": "../secret"}).status_code in (400, 403)

    # Orphaned running/queued job recovery on startup
    store.create_job("job_orphan", repo_id="r", tenant_id=t1, total_files=1)
    store.update_job_status("job_orphan", "running", total_files=1)
    recovered = store.recover_orphaned_jobs()
    assert recovered >= 1
    assert store.get_job("job_orphan", tenant_id=t1)["status"] == "failed"

    get_settings.cache_clear()


# ---------------------------------------------------------------------------
# 5. Non-Blocking /health Under Concurrent Blocking Route Work
# ---------------------------------------------------------------------------

@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.mark.anyio
async def test_health_remains_responsive_during_slow_chat_execution(monkeypatch):
    from src.api.server import app

    monkeypatch.setenv("APP_ENV", "development")
    monkeypatch.setenv("ALLOW_ANON_DEV", "true")
    monkeypatch.setenv("ENABLE_SANDBOX", "false")
    get_settings.cache_clear()

    import threading
    release_chat = threading.Event()

    def slow_code_chat(**kwargs):
        release_chat.wait(timeout=5.0)
        return {
            "answer": "ok",
            "model_used": "fast",
            "provider_used": "mock",
            "line_references": [],
            "files_referenced": [],
        }

    transport = httpx.ASGITransport(app=app)
    with patch("src.api.routers.agents.code_chat", side_effect=slow_code_chat):
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
            t_base = time.perf_counter()
            base_res = await ac.get("/api/v1/health")
            baseline_elapsed = time.perf_counter() - t_base
            assert base_res.status_code == 200

            chat_task = asyncio.create_task(
                ac.post("/api/v1/chat/code", json={"question": "explain", "filepath": "graph.py"})
            )
            await asyncio.sleep(0.05)
            t0 = time.perf_counter()
            health_res = await ac.get("/api/v1/health")
            health_elapsed = time.perf_counter() - t0
            assert not chat_task.done()
            release_chat.set()
            chat_res = await chat_task

    assert health_res.status_code == 200
    assert chat_res.status_code == 200
    assert health_elapsed < baseline_elapsed + 0.6


def test_review_inline_prose_header_snippet_does_not_false_reject():
    from src.agents.review_agent import verify_syntax_and_lint

    summary = (
        "Issue 1:\n"
        "- WHY it matters: resource leak.\n"
        "- WHICH LINE(S): 29-30\n"
        "- POSSIBLE FIX: Use `with open(... ) as f:` blocks to ensure files are closed.\n"
    )
    res = verify_syntax_and_lint(summary)
    assert res["valid"] is True
    assert res["syntax_errors"] == []


def test_nested_crossfile_relative_import_bare_module_alias(tmp_path: Path):
    import subprocess
    from src.sandbox.backends.base import SandboxSpec
    from src.sandbox.backends.docker_backend import _materialize_sandbox_workspace

    repo_root = Path.cwd()
    checkout = repo_root / "tests" / "fixtures" / "crossfile_repo" / "checkout.py"
    ws = tmp_path / "ws"
    ws.mkdir()

    spec = SandboxSpec(
        source_filepath=str(checkout),
        test_code="from checkout import calculate_total\n\ndef test_calc():\n    assert calculate_total(100.0, 10.0, tax_rate=0.1) == 99.0\n",
        repo_root=str(repo_root),
        target_relpath="tests/fixtures/crossfile_repo/checkout.py",
        dependency_files=["tests/fixtures/crossfile_repo/pricing.py"],
    )
    test_file, _ = _materialize_sandbox_workspace(str(ws), spec)
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", test_file, "-v", "-p", "no:cacheprovider"],
        cwd=str(ws),
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert proc.returncode == 0, proc.stdout + "\n" + proc.stderr
    assert "1 passed" in proc.stdout
