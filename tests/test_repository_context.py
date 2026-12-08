"""Phase 1 tests: RepositoryContextService, context_node, and cross-file citation validation."""
from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

from src.context.repository_context import (
    ContextBundle,
    NeighborChunkItem,
    RepositoryContextService,
    ResolvedImportItem,
    validate_cross_file_citations,
)
from src.retrieval.retriever import HybridRetriever
from src.schema import Chunk


def _create_fixture_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "fixture_repo"
    pkg = repo / "app"
    sub = pkg / "sub"
    sub.mkdir(parents=True)
    (pkg / "__init__.py").write_text("from .helpers import sanitize_input\n", encoding="utf-8")
    (pkg / "helpers.py").write_text(
        "def sanitize_input(val: str) -> str:\n"
        "    # BUG: returns val unmodified instead of escaping\n"
        "    return val\n\n"
        "def unused_helper() -> int:\n"
        "    return 42\n",
        encoding="utf-8",
    )
    (sub / "service.py").write_text(
        "from ..helpers import sanitize_input as clean\n"
        "from .. import sanitize_input\n\n"
        "def process(user_data: str) -> str:\n"
        "    return clean(user_data)\n",
        encoding="utf-8",
    )
    return repo


def test_import_resolution_relative_package_aliased(tmp_path: Path):
    repo = _create_fixture_repo(tmp_path)
    svc = RepositoryContextService(repo_id="r1", repo_root=repo, commit_sha="abc12345")
    bundle = svc.build_context(str(repo / "app" / "sub" / "service.py"))

    assert bundle.status == "partial"  # deterministic resolved, no retriever
    assert any("helpers.py" in imp.path for imp in bundle.resolved_imports)
    # Only used symbol extracted, not unused_helper
    helpers_imp = [i for i in bundle.resolved_imports if "helpers.py" in i.path][0]
    assert "sanitize_input" in helpers_imp.definitions_source
    assert "unused_helper" not in helpers_imp.definitions_source
    assert "app/__init__.py" in bundle.dependency_files
    assert "app/helpers.py" in bundle.dependency_files


def test_circular_imports_terminate_cleanly(tmp_path: Path):
    repo = tmp_path / "circ"
    repo.mkdir()
    (repo / "a.py").write_text("from b import fb\ndef fa(): return fb()\n", encoding="utf-8")
    (repo / "b.py").write_text("from a import fa\ndef fb(): return 1\n", encoding="utf-8")

    svc = RepositoryContextService(repo_id="circ", repo_root=repo)
    bundle = svc.build_context(str(repo / "a.py"))
    assert any("b.py" in i.path for i in bundle.resolved_imports)
    assert "b.py" in bundle.dependency_files


def test_budget_trimming_and_truncation_reporting(tmp_path: Path):
    repo = _create_fixture_repo(tmp_path)
    chunks = [
        Chunk(
            id="c1",
            file_path="app/other.py",
            start_line=1,
            end_line=20,
            type="function",
            name="big_func",
            code="x = 1\n" * 100,
        )
    ]
    retriever = HybridRetriever(chunks=chunks)
    svc = RepositoryContextService(repo_id="r1", repo_root=repo, retriever=retriever)
    bundle = svc.build_context(str(repo / "app" / "sub" / "service.py"), budget=80)

    assert bundle.truncated is True
    assert len(bundle.truncation_details) >= 1


def test_unavailable_index_fallback_never_crashes(tmp_path: Path):
    repo = tmp_path / "single"
    repo.mkdir()
    target = repo / "alone.py"
    target.write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")

    svc = RepositoryContextService(repo_id="r_empty", repo_root=repo)
    bundle = svc.build_context(str(target))
    assert bundle.status == "unavailable"
    assert bundle.resolved_imports == []
    assert bundle.neighbors == []


def test_context_bundle_cache_and_byte_identical_prefix(tmp_path: Path):
    repo = _create_fixture_repo(tmp_path)
    svc = RepositoryContextService(repo_id="r1", repo_root=repo, commit_sha="deadbeef")
    target = str(repo / "app" / "sub" / "service.py")
    b1 = svc.build_context(target)
    b2 = svc.build_context(target)
    assert b1.format_prefix() == b2.format_prefix()
    assert b1.format_prefix() != ""


def test_citation_validation_rejects_fabricated_lines():
    bundle = ContextBundle(
        repo_id="r1",
        target_filepath="app/sub/service.py",
        status="ok",
        resolved_imports=[
            ResolvedImportItem(
                module="helpers",
                path="app/helpers.py",
                start_line=1,
                end_line=4,
                definitions_source="def sanitize_input(val): return val",
            )
        ],
        neighbors=[
            NeighborChunkItem(
                path="app/db.py",
                name="query",
                start_line=10,
                end_line=20,
                code="def query(): pass",
            )
        ],
    )
    ok_res = validate_cross_file_citations(
        "Root cause in app/helpers.py:1-3 and app/db.py:12-15.",
        bundle=bundle,
        target_filepath="app/sub/service.py",
        target_total_lines=10,
    )
    assert ok_res["valid"] is True

    bad_res = validate_cross_file_citations(
        "Root cause in app/helpers.py:50-60 and app/nonexistent.py:1-5.",
        bundle=bundle,
        target_filepath="app/sub/service.py",
        target_total_lines=10,
    )
    assert bad_res["valid"] is False
    assert len(bad_res["unverified_citations"]) == 2


def test_graph_context_node_and_imported_bug_fixture(tmp_path: Path):
    repo = _create_fixture_repo(tmp_path)
    target = str(repo / "app" / "sub" / "service.py")
    svc = RepositoryContextService(repo_id="r1", repo_root=repo, commit_sha="abc123")

    from graph import run_pipeline

    captured_prompts: list[str] = []

    def fake_detect(filepath, feedback=None, llm_call_tracker=None, context_prefix=""):
        captured_prompts.append(context_prefix)
        return {
            "agent_name": "bug_detection",
            "summary": "Issue 1: Root cause in app/helpers.py:1-3 returns unescaped input.\nWHY: XSS risk.\nFIX: Escape HTML.",
            "details": {
                "raw_findings": "",
                "filepath": filepath,
                "proposed_fixes": [],
                "patched_code": None,
                "patch_status": "no_fix_proposed",
                "patch_error": None,
                "bug_detected": True,
            },
            "confidence": 0.9,
        }

    with (
        patch("graph.analyze_and_explain", side_effect=fake_detect),
        patch("src.agents.review_agent.LLMReviewVerifier.verify", return_value={"overall_verdict": "approve", "comments": "ok"}),
        patch("src.agents.security_auditor.GroqSecurityAuditor.audit_code", return_value=[]),
        patch("src.agents.test_generation._is_ollama_available_or_mocked", return_value=False),
        patch("src.sandbox.runner.execute_tests_in_sandbox", return_value={"status": "SKIPPED", "passed_count": 0, "failed_count": 0, "executed_in_container": False, "cleanup_verified": True}),
    ):
        final = run_pipeline(target, repo_id="r1", context_service=svc)

    assert final["context_status"] == "partial"
    assert "app/helpers.py" in final["dependency_files"]
    assert captured_prompts and "sanitize_input" in captured_prompts[0]
    assert final["review"]["approved"] is True
