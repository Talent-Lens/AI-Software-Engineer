"""Phase 3 tests: RepoAnalyzer orchestrator, budgets, caching, concurrency, job lifecycle, PR wiring."""
from __future__ import annotations

import threading
import time
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from src.config.settings import get_settings
from src.orchestrator.job_store import JobStore
from src.orchestrator.repo_analyzer import (
    RepoAnalyzer,
    dedupe_and_sort_findings,
    run_integration_check,
    select_and_prioritize_files,
)


def _build_30_file_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "big_repo"
    repo.mkdir()
    (repo / "auth.py").write_text("def login(u, p):\n    return u == p\n", encoding="utf-8")
    (repo / "db_query.py").write_text("def run_sql(q):\n    return q\n", encoding="utf-8")
    (repo / "node_modules").mkdir()
    (repo / "node_modules" / "pkg.js").write_text("console.log(1);\n", encoding="utf-8")
    (repo / "bundle.min.js").write_text("var a=1;\n", encoding="utf-8")
    for i in range(30):
        (repo / f"mod_{i:02d}.py").write_text(f"def fn_{i}(x):\n    return x + {i}\n", encoding="utf-8")
    return repo


def test_file_selection_prioritizes_security_and_skips_ignored(tmp_path: Path):
    repo = _build_30_file_repo(tmp_path)
    selected, skipped = select_and_prioritize_files(repo, max_files=25)
    assert len(selected) == 25
    top_paths = [s["relpath"] for s in selected[:3]]
    assert "auth.py" in top_paths
    assert "db_query.py" in top_paths
    skip_reasons = {s["path"]: s["reason"] for s in skipped}
    assert "bundle.min.js" in skip_reasons
    assert any("budget_file_limit" in r for r in skip_reasons.values())


def test_parallel_execution_and_concurrency_safety(tmp_path: Path, monkeypatch):
    get_settings.cache_clear()
    monkeypatch.setenv("MAX_PARALLEL_FILES", "4")
    monkeypatch.setenv("GLOBAL_LLM_CONCURRENCY", "2")
    repo = _build_30_file_repo(tmp_path)
    store = JobStore(db_path=str(tmp_path / "jobs.db"))

    active_calls = 0
    max_observed = 0
    lock = threading.Lock()

    def fake_runner(filepath, progress_state=None, repo_id=None, tenant_id=None, context_service=None):
        nonlocal active_calls, max_observed
        with lock:
            active_calls += 1
            max_observed = max(max_observed, active_calls)
        time.sleep(0.02)
        with lock:
            active_calls -= 1
        fname = Path(filepath).name
        return {
            "filepath": filepath,
            "context_status": "partial",
            "sandbox_status": "skipped",
            "fix_status": "no_fix_proposed",
            "patch_status": "no_fix_proposed",
            "agent_response": {"summary": f"ok:{fname}", "details": {"bug_detected": False}},
            "security_response": {"details": {"scorecard": {"vulnerabilities": []}}},
            "llm_calls_used": 1,
        }

    orch = RepoAnalyzer(job_store=store, pipeline_runner=fake_runner)
    report = orch.analyze_directory(repo, repo_id="r_conc", max_files=12)

    assert report["files_analyzed"] == 12
    assert max_observed <= 2  # GLOBAL_LLM_CONCURRENCY respected
    for f in report["files"]:
        assert f["agent_response"]["summary"] == f"ok:{f['name']}"
    get_settings.cache_clear()


def test_budget_exhaustion_falls_back_to_static_only(tmp_path: Path, monkeypatch):
    get_settings.cache_clear()
    monkeypatch.setenv("JOB_LLM_BUDGET", "2")
    monkeypatch.setenv("MAX_PARALLEL_FILES", "1")
    repo = tmp_path / "budget_repo"
    repo.mkdir()
    for i in range(5):
        (repo / f"f{i}.py").write_text(f"try:\n    x = {i}\nexcept:\n    pass\n", encoding="utf-8")

    store = JobStore(db_path=str(tmp_path / "jobs.db"))
    llm_runner_calls = 0

    def fake_runner(filepath, *args, **kwargs):
        nonlocal llm_runner_calls
        llm_runner_calls += 1
        return {
            "context_status": "unavailable",
            "sandbox_status": "skipped",
            "fix_status": "no_fix_proposed",
            "patch_status": "no_fix_proposed",
            "agent_response": {"summary": "ok", "details": {}},
            "security_response": {"details": {"scorecard": {"vulnerabilities": []}}},
            "llm_calls_used": 2,
        }

    orch = RepoAnalyzer(job_store=store, pipeline_runner=fake_runner)
    report = orch.analyze_directory(repo, repo_id="r_budget", max_files=5)
    assert llm_runner_calls == 1  # Remaining 4 files never invoked the LLM pipeline
    assert report["coverage"]["analyzed_langgraph"] == 1
    assert report["coverage"]["static_only"] == 4
    static_files = [f for f in report["files"] if f["analysis_mode"] == "static-only"]
    assert len(static_files) == 4
    assert static_files[0]["has_bug"] is True
    get_settings.cache_clear()


def test_per_file_timeout_falls_back_to_static_only(tmp_path: Path, monkeypatch):
    get_settings.cache_clear()
    monkeypatch.setenv("PER_FILE_TIMEOUT_SECONDS", "0.1")
    repo = tmp_path / "timeout_repo"
    repo.mkdir()
    (repo / "slow.py").write_text("try:\n    pass\nexcept:\n    pass\n", encoding="utf-8")

    store = JobStore(db_path=str(tmp_path / "jobs.db"))

    def slow_runner(*args, **kwargs):
        time.sleep(0.5)
        return {}

    orch = RepoAnalyzer(job_store=store, pipeline_runner=slow_runner)
    report = orch.analyze_directory(repo, repo_id="r_to", max_files=1)
    assert report["files"][0]["analysis_mode"] == "static-only"
    assert "per_file_timeout" in report["files"][0]["static_only_reason"]
    get_settings.cache_clear()


def test_result_cache_serves_unchanged_files(tmp_path: Path):
    repo = tmp_path / "cache_repo"
    repo.mkdir()
    (repo / "a.py").write_text("def a(): return 1\n", encoding="utf-8")
    store = JobStore(db_path=str(tmp_path / "jobs.db"))

    calls = 0

    def counting_runner(*args, **kwargs):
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

    orch = RepoAnalyzer(job_store=store, pipeline_runner=counting_runner)
    r1 = orch.analyze_directory(repo, repo_id="r_cache", commit_sha="sha1")
    r2 = orch.analyze_directory(repo, repo_id="r_cache", commit_sha="sha1")
    assert calls == 1
    assert r1["coverage"]["cached"] == 0
    assert r2["coverage"]["cached"] == 1


def test_dedupe_findings_and_integration_check(tmp_path: Path):
    deduped = dedupe_and_sort_findings([
        {"path": "a.py", "security_issues": [{"title": "SQLi", "rule": "A03", "severity": "HIGH", "line": 10}]},
        {"path": "b.py", "security_issues": [{"title": "SQLi", "rule": "A03", "severity": "HIGH", "line": 25}]},
        {"path": "c.py", "security_issues": [{"title": "RCE", "rule": "A08", "severity": "CRITICAL", "line": 5}]},
    ])
    assert len(deduped) == 2
    assert deduped[0]["severity"] == "CRITICAL"
    assert len(deduped[1]["related_locations"]) == 2

    repo = tmp_path / "integ"
    repo.mkdir()
    (repo / "app.py").write_text("def f(): return 1\n", encoding="utf-8")
    (repo / "test_app.py").write_text("from app import f\ndef test_f(): assert f() == 2\n", encoding="utf-8")

    import subprocess
    import sys
    from src.sandbox.backends.base import SandboxBackend, SandboxResult, SandboxSpec
    from src.sandbox.backends.docker_backend import _materialize_sandbox_workspace

    class _LocalTestSandboxBackend(SandboxBackend):
        name = "test_local"

        def health_check(self):
            return {"available": True, "backend": self.name, "reason": "ok"}

        def run(self, spec: SandboxSpec) -> SandboxResult:
            import tempfile

            with tempfile.TemporaryDirectory() as ws:
                _materialize_sandbox_workspace(ws, spec)
                proc = subprocess.run(
                    [sys.executable, "-m", "pytest", "-q", "--tb=short", "-p", "no:cacheprovider"],
                    cwd=ws,
                    capture_output=True,
                    text=True,
                    timeout=spec.timeout_seconds,
                )
                return SandboxResult(
                    status="PASSED" if proc.returncode == 0 else "FAILED",
                    exit_code=proc.returncode,
                    passed_count=1 if proc.returncode == 0 else 0,
                    failed_count=0 if proc.returncode == 0 else 1,
                    stdout=proc.stdout,
                    stderr=proc.stderr,
                    executed_in_container=True,
                    cleanup_verified=True,
                    backend=self.name,
                )

    with patch("src.sandbox.backends.select_sandbox_backend", return_value=_LocalTestSandboxBackend()):
        res = run_integration_check(repo, [{"path": "app.py", "patched_code": "def f(): return 2\n"}])
    assert res["tests_passed"] is True
    assert res["executed_in_sandbox"] is True
    assert res["conflicts"] == []


def test_job_store_persistence_and_api_endpoints(tmp_path: Path, monkeypatch):
    get_settings.cache_clear()
    db_file = str(tmp_path / "jobs.db")
    monkeypatch.setenv("JOB_STORE_PATH", db_file)

    store1 = JobStore(db_path=db_file)
    store1.create_job("job_123", repo_id="r1", tenant_id="default", total_files=2)
    store1.append_partial_result("job_123", {"path": "a.py"})

    # Re-instantiate to verify persistence across restarts
    store2 = JobStore(db_path=db_file)
    job = store2.get_job("job_123")
    assert job is not None
    assert job["completed_files"] == 1

    from src.api.server import app

    client = TestClient(app)
    resp = client.get("/api/v1/jobs/job_123")
    assert resp.status_code == 200
    assert resp.json()["job_id"] == "job_123"

    c_resp = client.post("/api/v1/jobs/job_123/cancel")
    assert c_resp.status_code == 200
    assert c_resp.json()["status"] == "cancelled"
    get_settings.cache_clear()


def test_pr_webhook_uses_orchestrator():
    import asyncio
    from src.api.services.github_service import process_pull_request_event

    payload = {
        "action": "opened",
        "pull_request": {"number": 7},
        "repository": {"full_name": "org/repo", "name": "repo", "owner": {"login": "org"}},
    }
    fake_report = {
        "files": [
            {
                "path": "graph.py",
                "agent_response": {"summary": "ok"},
                "review": {"approved": True},
                "security_response": {},
                "patch_status": "no_fix_proposed",
                "fix_status": "no_fix_proposed",
            }
        ]
    }
    with (
        patch("src.api.services.github_service.fetch_pr_files", return_value=[{"filename": "graph.py"}]),
        patch("src.orchestrator.repo_analyzer.RepoAnalyzer.analyze_directory", return_value=fake_report) as mock_orch,
        patch("src.api.services.github_service.post_github_pr_comment", return_value=True),
    ):
        res = asyncio.run(process_pull_request_event(payload))
    assert mock_orch.called
    assert res["files_analyzed"] == 1


def test_repo_analyzer_preserves_test_generation_and_sandbox_fields(tmp_path: Path):
    repo = tmp_path / "sample_repo"
    repo.mkdir()
    (repo / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    store = JobStore(db_path=str(tmp_path / "jobs.db"))

    def fake_runner(filepath, *args, **kwargs):
        return {
            "filepath": filepath,
            "context_status": "full",
            "sandbox_status": "verified",
            "sandbox_reason": "Both original and patched executed in sandbox; patch verified.",
            "exit_reason": "fix_verified",
            "fix_status": "verified",
            "patch_status": "applied",
            "patched_code": "def add(a, b):\n    return int(a) + int(b)\n",
            "review": {"approved": True, "review_status": "approved"},
            "security_diff": {"patched_scanned": True, "new_findings_introduced_by_patch": []},
            "test_generation": {"status": "GENERATED", "function_count": 1, "per_function": {"add": "def test_add(): pass"}},
            "test_analysis": {"classification": "fix_verified", "fix_status": "verified"},
            "sandbox_results_original": {"status": "FAILED", "executed_in_container": True, "failed_count": 1},
            "sandbox_results_patched": {"status": "PASSED", "executed_in_container": True, "passed_count": 1},
            "sandbox_results": {"status": "PASSED", "executed_in_container": True, "passed_count": 1},
            "test_attempts": 1,
            "repair_attempts": 0,
            "agent_response": {"summary": "Fixed", "details": {"bug_detected": True}},
            "security_response": {"details": {"scorecard": {"vulnerabilities": []}}},
            "llm_calls_used": 2,
        }

    orch = RepoAnalyzer(job_store=store, pipeline_runner=fake_runner)
    report = orch.analyze_directory(repo, repo_id="r_fields", use_cache=False)
    f = report["files"][0]
    assert f["test_generation"]["status"] == "GENERATED"
    assert f["test_analysis"]["classification"] == "fix_verified"
    assert f["sandbox_results"]["status"] == "PASSED"
    assert f["sandbox_results_original"]["status"] == "FAILED"
    assert f["sandbox_results_patched"]["status"] == "PASSED"
    assert f["security_diff"]["patched_scanned"] is True
    assert f["review_approved"] is True
    assert f["test_attempts"] == 1


def test_repo_analyzer_builds_bm25_fallback_context_when_index_not_ready(tmp_path: Path):
    import graph as g_mod

    repo = tmp_path / "ml_repo"
    repo.mkdir()
    (repo / "app.py").write_text("def render_movie():\n    return recommend('Avatar')\n", encoding="utf-8")
    (repo / "movie.py").write_text("def recommend(title):\n    return [title]\n", encoding="utf-8")
    store = JobStore(db_path=str(tmp_path / "jobs.db"))

    captured_ctx_status = []

    def fake_run_pipeline(filepath, _progress=None, repo_id=None, tenant_id=None, context_service=None, **_kw):
        bundle = context_service.build_context(filepath)
        captured_ctx_status.append(bundle.status)
        return {
            "filepath": filepath,
            "context_status": bundle.status,
            "context_reason": bundle.reason,
            "sandbox_status": "skipped",
            "fix_status": "no_fix_proposed",
            "patch_status": "no_fix_proposed",
            "agent_response": {"summary": "ok", "details": {"bug_detected": False}},
            "security_response": {"details": {"scorecard": {"vulnerabilities": []}}},
            "llm_calls_used": 0,
        }

    with (
        patch("src.indexing.repo_manager.RepositoryManager.ensure_indexed", return_value={"index_status": "indexing"}),
        patch("src.indexing.repo_manager.RepositoryManager.wait_for_index", return_value=False) as mock_wait,
        patch("src.indexing.repo_manager.RepositoryManager.get_repo", return_value={"index_status": "indexing"}),
        patch.object(g_mod, "run_pipeline", side_effect=fake_run_pipeline),
    ):
        orch = RepoAnalyzer(job_store=store)
        report = orch.analyze_directory(repo, repo_id="ml_repo", use_cache=False)

    assert mock_wait.called
    assert len(captured_ctx_status) == 2
    assert all(st == "ok" for st in captured_ctx_status)
    assert all(f["context_status"] == "ok" for f in report["files"])


def test_analyze_test_results_marks_dependency_unavailable_as_sandbox_unavailable(tmp_path: Path):
    import graph as g_mod

    src = tmp_path / "app.py"
    src.write_text("def f():\n    return 1\n", encoding="utf-8")
    state = {
        "filepath": str(src),
        "test_generation": {
            "status": "GENERATED",
            "per_function": {"f": "import streamlit\ndef test_f(): assert f() == 1"},
            "generation_errors": {},
        },
        "sandbox_results_original": {
            "status": "ERROR",
            "exit_code": 2,
            "executed_in_container": True,
            "error_traceback": "ModuleNotFoundError: No module named 'streamlit'",
            "per_function": {
                "f": {
                    "status": "ERROR",
                    "exit_code": 2,
                    "executed_in_container": True,
                    "error_traceback": "ModuleNotFoundError: No module named 'streamlit'",
                }
            },
        },
        "sandbox_results_patched": {
            "status": "ERROR",
            "exit_code": 2,
            "executed_in_container": True,
            "error_traceback": "ModuleNotFoundError: No module named 'streamlit'",
            "per_function": {
                "f": {
                    "status": "ERROR",
                    "exit_code": 2,
                    "executed_in_container": True,
                    "error_traceback": "ModuleNotFoundError: No module named 'streamlit'",
                }
            },
        },
        "patch_status": "applied",
        "review": {"approved": True},
        "security_diff": {"has_new_high_or_critical": False},
        "attempts": 1,
        "test_attempts": 1,
        "repair_attempts": 0,
        "pipeline_start_time": 0.0,
        "throttle_wait_base": 0.0,
    }
    out = g_mod.analyze_test_results_node(state)
    assert out["sandbox_status"] == "unavailable"
    assert "streamlit" in out["sandbox_reason"]
