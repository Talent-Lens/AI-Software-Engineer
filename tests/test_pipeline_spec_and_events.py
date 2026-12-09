"""Tests for pipeline spec single source of truth, real lifecycle events, and tenant scoping."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

import graph
from pipeline_spec import get_pipeline_spec
from src.api.server import app as fastapi_app
from src.api.services.auth_service import get_tenant_id
from src.orchestrator.job_store import JobStore


def test_pipeline_spec_matches_compiled_graph():
    spec = get_pipeline_spec()
    graph_nodes = [n for n in graph.app.get_graph().nodes if n not in ("__start__", "__end__")]
    spec_ids = [n["id"] for n in spec["nodes"]]

    assert spec["node_count"] == len(spec_ids) == 8
    assert spec_ids == graph_nodes
    assert set(spec_ids) == {
        "context",
        "detect",
        "review",
        "security",
        "generate_tests",
        "sandbox",
        "analyze_results",
        "prepare_repair",
    }
    cond_map = {n["id"]: n["conditional"] for n in spec["nodes"]}
    assert cond_map["prepare_repair"] is True
    assert all(not cond_map[nid] for nid in spec_ids if nid != "prepare_repair")


def test_pipeline_spec_endpoint():
    client = TestClient(fastapi_app)
    res = client.get("/api/v1/pipeline/spec")
    assert res.status_code == 200
    data = res.json()
    assert data["node_count"] == 8
    assert [n["id"] for n in data["nodes"]] == [n["id"] for n in get_pipeline_spec()["nodes"]]


def test_pipeline_emits_ordered_lifecycle_events(tmp_path: Path):
    target = tmp_path / "sample.py"
    target.write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")

    events: list[dict] = []

    fake_bundle = SimpleNamespace(
        status="ok",
        reason="",
        resolved_imports=[],
        neighbors=[],
        dependency_files=[],
        format_prefix=lambda: "",
        model_dump=lambda: {"status": "ok"},
    )
    fake_detect = {
        "summary": "Found subtraction bug",
        "details": {
            "bug_detected": True,
            "proposed_fix": [{"line_start": 2, "line_end": 2, "replacement": "    return a + b"}],
        },
    }
    fake_review = {"approved": True, "review_status": "approved", "issues": []}
    fake_sec = {"status": "PASS", "summary": "Clean", "details": {"scorecard": {"status": "PASS", "vulnerabilities": []}}}
    fake_tg = {"status": "GENERATED", "per_function": {"add": "def test_add(): assert True"}}
    fake_sb = {"status": "PASSED", "executed_in_container": True, "passed_count": 1, "failed_count": 0}
    fake_analysis = {"classification": "fix_verified", "fix_status": "verified", "loop_target": None}

    with (
        patch("graph.RepositoryContextService.build_context", return_value=fake_bundle),
        patch("graph.analyze_and_explain", return_value=fake_detect),
        patch("graph.review_bug_detection_output", return_value=fake_review),
        patch("graph.audit_file", return_value=fake_sec),
        patch("graph.diff_security_scorecards", return_value={"new_findings_introduced_by_patch": []}),
        patch("graph.test_generation.generate_test_suite_for_file", return_value=fake_tg),
        patch("graph.test_generation.execute_generated_suites_in_sandbox", return_value=fake_sb),
        patch("graph.test_generation.analyze_dual_sandbox_results", return_value=fake_analysis),
    ):
        result = graph.run_pipeline(
            str(target),
            tenant_id="tenant-1",
            event_callback=events.append,
            run_id="run_test_1",
            job_id="job_test_1",
            display_filepath="sample.py",
        )

    assert result["pipeline_status"] in ("completed", "completed_with_warnings")
    started = [e["node"] for e in events if e["event_type"] == "node_started"]
    finished = [e["node"] for e in events if e["event_type"] == "node_finished"]
    expected = ["context", "detect", "review", "security", "generate_tests", "sandbox", "analyze_results"]
    assert started == expected
    assert finished == expected
    assert events[-1]["event_type"] == "pipeline_finished"

    for ev in events:
        assert ev["run_id"] == "run_test_1"
        assert ev["job_id"] == "job_test_1"
        assert ev["file"] == "sample.py"
        assert ev["timestamp"]
    for ev in [e for e in events if e["event_type"] == "node_finished"]:
        assert isinstance(ev["duration_ms"], float)
        assert ev["summary"]


def test_pipeline_emits_retry_repair_and_skipped_events(tmp_path: Path):
    target = tmp_path / "loop.py"
    target.write_text("def f(x):\n    return x\n", encoding="utf-8")

    events: list[dict] = []
    fake_bundle = SimpleNamespace(
        status="partial",
        reason="No index",
        resolved_imports=[],
        neighbors=[],
        dependency_files=[],
        format_prefix=lambda: "",
        model_dump=lambda: {"status": "partial"},
    )
    fake_detect = {
        "summary": "Bug",
        "details": {"bug_detected": True, "proposed_fix": [{"line_start": 2, "line_end": 2, "replacement": "    return x + 1"}]},
    }
    review_calls = {"n": 0}

    def _review(*args, **kwargs):
        review_calls["n"] += 1
        if review_calls["n"] == 1:
            return {"approved": False, "review_status": "rejected", "issues": ["Line mismatch"]}
        return {"approved": True, "review_status": "approved", "issues": []}

    analysis_calls = {"n": 0}

    def _analyze(*args, **kwargs):
        analysis_calls["n"] += 1
        if analysis_calls["n"] == 1:
            return {"classification": "fix_insufficient", "fix_status": "unverified", "loop_target": "detect", "repair_feedback": "Try again"}
        return {"classification": "fix_verified", "fix_status": "verified", "loop_target": None}

    with (
        patch("graph.RepositoryContextService.build_context", return_value=fake_bundle),
        patch("graph.analyze_and_explain", return_value=fake_detect),
        patch("graph.review_bug_detection_output", side_effect=_review),
        patch("graph.audit_file", return_value={"status": "PASS", "details": {"scorecard": {"status": "PASS", "vulnerabilities": []}}}),
        patch("graph.diff_security_scorecards", return_value={"new_findings_introduced_by_patch": []}),
        patch("graph.test_generation.generate_test_suite_for_file", return_value={"status": "READY", "test_code": "def test_f(): pass"}),
        patch("graph.test_generation.execute_generated_suites_in_sandbox", return_value={"status": "PASSED", "executed_in_container": True, "passed_count": 1, "failed_count": 0}),
        patch("graph.test_generation.analyze_dual_sandbox_results", side_effect=_analyze),
    ):
        graph.run_pipeline(
            str(target),
            event_callback=events.append,
            run_id="run_loop",
            job_id="job_loop",
            display_filepath="loop.py",
        )

    detect_retries = [e for e in events if e["event_type"] == "retry" and e["node"] == "detect"]
    repairs = [e for e in events if e["event_type"] == "repair"]
    assert len(detect_retries) == 1
    assert detect_retries[0]["node"] == "detect"
    assert detect_retries[0]["attempt"] == 2
    assert len(repairs) == 1
    assert repairs[0]["node"] == "prepare_repair"
    assert repairs[0]["attempt"] == 1

    # Now test SKIPPED generate_tests + sandbox
    skip_events: list[dict] = []
    with (
        patch("graph.RepositoryContextService.build_context", return_value=fake_bundle),
        patch("graph.analyze_and_explain", return_value={"summary": "Clean", "details": {"bug_detected": False}}),
        patch("graph.review_bug_detection_output", return_value={"approved": True, "review_status": "approved", "issues": []}),
        patch("graph.audit_file", return_value={"status": "PASS", "details": {"scorecard": {"status": "PASS", "vulnerabilities": []}}}),
        patch("graph.diff_security_scorecards", return_value={"new_findings_introduced_by_patch": []}),
        patch("graph.test_generation.generate_test_suite_for_file", return_value={"status": "SKIPPED", "reason": "No testable functions"}),
        patch("graph.test_generation.analyze_dual_sandbox_results", return_value={"classification": "no_fix_proposed", "fix_status": "no_fix_proposed", "loop_target": None}),
    ):
        graph.run_pipeline(
            str(target),
            event_callback=skip_events.append,
            run_id="run_skip",
            job_id="job_skip",
            display_filepath="loop.py",
        )

    skipped_nodes = {e["node"]: e["reason"] for e in skip_events if e["event_type"] == "node_skipped"}
    assert "generate_tests" in skipped_nodes
    assert "sandbox" in skipped_nodes
    assert "No testable functions" in skipped_nodes["sandbox"]

    # Also verify fallback from summary -> reason when `reason` is omitted (real test_generation behavior)
    summary_skip_events: list[dict] = []
    with (
        patch("graph.RepositoryContextService.build_context", return_value=fake_bundle),
        patch("graph.analyze_and_explain", return_value={"summary": "Clean", "details": {"bug_detected": False}}),
        patch("graph.review_bug_detection_output", return_value={"approved": True, "review_status": "approved", "issues": []}),
        patch("graph.audit_file", return_value={"status": "PASS", "details": {"scorecard": {"status": "PASS", "vulnerabilities": []}}}),
        patch("graph.diff_security_scorecards", return_value={"new_findings_introduced_by_patch": []}),
        patch("graph.test_generation.generate_test_suite_for_file", return_value={"status": "SKIPPED", "summary": "No functions found in loop.py; skipping test generation."}),
        patch("graph.test_generation.analyze_dual_sandbox_results", return_value={"classification": "no_fix_proposed", "fix_status": "no_fix_proposed", "loop_target": None}),
    ):
        graph.run_pipeline(
            str(target),
            event_callback=summary_skip_events.append,
            run_id="run_skip2",
            job_id="job_skip2",
            display_filepath="loop.py",
        )
    summary_skipped = {e["node"]: e["reason"] for e in summary_skip_events if e["event_type"] == "node_skipped"}
    assert "No functions found" in summary_skipped["generate_tests"]
    assert "No functions found" in summary_skipped["sandbox"]


def test_pipeline_emits_node_failed_on_exception(tmp_path: Path):
    target = tmp_path / "fail.py"
    target.write_text("x = 1\n", encoding="utf-8")
    events: list[dict] = []
    fake_bundle = SimpleNamespace(
        status="ok", reason="", resolved_imports=[], neighbors=[], dependency_files=[],
        format_prefix=lambda: "", model_dump=lambda: {"status": "ok"},
    )

    with (
        patch("graph.RepositoryContextService.build_context", return_value=fake_bundle),
        patch("graph.analyze_and_explain", side_effect=RuntimeError("boom")),
    ):
        with pytest.raises(RuntimeError, match="boom"):
            graph.run_pipeline(
                str(target),
                event_callback=events.append,
                run_id="run_fail",
                job_id="job_fail",
                display_filepath="fail.py",
            )

    failed = [e for e in events if e["event_type"] == "node_failed"]
    assert len(failed) == 1
    assert failed[0]["node"] == "detect"
    assert "boom" in failed[0]["reason"]
    assert events[-1]["event_type"] == "pipeline_failed"


def test_job_events_are_tenant_scoped_and_persisted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_path = tmp_path / "jobs.db"
    store = JobStore(db_path=str(db_path))
    store.create_job("job_abc", repo_id="demo", tenant_id="tenant_a", total_files=2)
    store.append_event("job_abc", "tenant_a", {"event_type": "node_started", "file": "a.py", "node": "context"})
    store.append_event("job_abc", "tenant_a", {"event_type": "node_started", "file": "b.py", "node": "context"})

    job_a = store.get_job("job_abc", tenant_id="tenant_a")
    assert job_a is not None
    assert len(job_a["events"]) == 2
    assert {e["file"] for e in job_a["events"]} == {"a.py", "b.py"}

    assert store.get_job("job_abc", tenant_id="tenant_b") is None
    assert store.get_events("job_abc", tenant_id="tenant_b") == []

    # Verify HTTP endpoint tenant isolation
    monkeypatch.setattr("src.api.routers.jobs.JobStore", lambda: JobStore(db_path=str(db_path)))
    client = TestClient(fastapi_app)
    try:
        fastapi_app.dependency_overrides[get_tenant_id] = lambda: "tenant_a"
        res_ok = client.get("/api/v1/jobs/job_abc")
        assert res_ok.status_code == 200
        assert len(res_ok.json()["events"]) == 2

        fastapi_app.dependency_overrides[get_tenant_id] = lambda: "tenant_b"
        res_denied = client.get("/api/v1/jobs/job_abc")
        assert res_denied.status_code == 404
    finally:
        fastapi_app.dependency_overrides.pop(get_tenant_id, None)
        store.close()
