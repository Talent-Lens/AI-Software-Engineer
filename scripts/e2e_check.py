"""
Real End-to-End Verification Script (Tasks 1, 2, 3).
Uses a fresh temporary JobStore + ChromaDB collection by default so stale cache
results can never leak, fails loudly if analyzed_langgraph==0 / llm_calls_used==0 / cached>0,
and records per-file outcomes + per-assertion results + throttle stats.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.config.settings import get_settings
from src.indexing.repo_manager import RepositoryManager
from src.indexing.vector_store import get_collection, make_repo_collection_name
from src.orchestrator.job_store import JobStore
from src.orchestrator.repo_analyzer import RepoAnalyzer
from src.sandbox.backends import get_sandbox_health


def _check_live_llm() -> tuple[bool, str]:
    settings = get_settings()
    if (os.getenv("GROQ_API_KEY") or settings.groq_api_key or "").strip():
        return True, "Groq API key configured"
    try:
        r = requests.get(f"{settings.ollama_base_url.rstrip('/')}/api/tags", timeout=2.0)
        if r.status_code == 200:
            return True, f"Ollama reachable at {settings.ollama_base_url}"
    except Exception as err:
        return False, f"No GROQ_API_KEY and Ollama unreachable at {settings.ollama_base_url}: {err}"
    return False, "No live LLM provider available"


def main() -> int:
    parser = argparse.ArgumentParser(description="Real E2E check on tests/fixtures/crossfile_repo/")
    parser.add_argument("--no-docker", action="store_true", help="Force unavailable Docker to verify unverified-patch fallback")
    parser.add_argument("--no-cache", action="store_true", help="Bypass result cache during analysis")
    parser.add_argument("--provider", choices=["groq", "ollama"], default="groq")
    parser.add_argument("--max-wait", type=float, default=60.0, help="Max total 429 throttle wait seconds")
    parser.add_argument("--json-out", default="", help="Optional path to write raw JSON report")
    args = parser.parse_args()

    if args.provider == "ollama":
        os.environ.pop("GROQ_API_KEY", None)
    os.environ["GROQ_MAX_RETRY_WAIT_SECONDS"] = str(args.max_wait)
    get_settings.cache_clear()

    llm_ok, llm_msg = _check_live_llm()
    if not llm_ok:
        print(f"PREREQUISITE MISSING (LLM): {llm_msg}")
        return 2

    if args.no_docker:
        os.environ["ENABLE_SANDBOX"] = "false"
        get_settings.cache_clear()
    else:
        sb_health = get_sandbox_health()
        if not sb_health.get("available"):
            print(f"PREREQUISITE MISSING (Sandbox): {sb_health.get('reason')}")
            return 2

    fixture = ROOT / "tests" / "fixtures" / "crossfile_repo"
    tenant_id = "e2e_tenant"
    repo_id = "crossfile_repo"

    from src.agents.llm_client import get_throttle_stats, reset_throttle_stats
    reset_throttle_stats()

    with tempfile.TemporaryDirectory(prefix="cg_e2e_") as e2e_tmp:
        tmp_db = os.path.join(e2e_tmp, "jobs.db")
        tmp_chroma = os.path.join(e2e_tmp, "chroma")

        mgr = RepositoryManager(db_path=tmp_db, persist_path=tmp_chroma)
        mgr.register_repo(tenant_id=tenant_id, repo_id=repo_id, local_path=str(fixture))
        rec = mgr.ensure_indexed(
            tenant_id=tenant_id,
            repo_id=repo_id,
            local_path=str(fixture),
            background=False,
            force_full=True,
        )
        print("Index status:", rec.get("index_status"))

        col = get_collection(
            name=make_repo_collection_name(tenant_id, repo_id),
            persist_path=tmp_chroma,
        )
        store = JobStore(db_path=tmp_db)
        orch = RepoAnalyzer(job_store=store)
        try:
            report = orch.analyze_directory(
                repo_root=fixture,
                repo_id=repo_id,
                tenant_id=tenant_id,
                collection=col,
                use_cache=not args.no_cache,
            )
        finally:
            store.close()
            mgr._conn.close()

    per_file_outcomes: list[dict] = []
    any_import_err = False
    for f in report.get("files", []):
        orig_sb = f.get("sandbox_results_original") or {}
        patch_sb = f.get("sandbox_results_patched") or {}
        combined_sb_text = "\n".join([
            str(orig_sb.get("stdout") or ""),
            str(orig_sb.get("stderr") or ""),
            str(orig_sb.get("error_traceback") or ""),
            str(patch_sb.get("stdout") or ""),
            str(patch_sb.get("stderr") or ""),
            str(patch_sb.get("error_traceback") or ""),
        ])
        if "ImportError" in combined_sb_text or "ModuleNotFoundError" in combined_sb_text:
            any_import_err = True

        per_file_outcomes.append({
            "file": f.get("name"),
            "context_status": f.get("context_status"),
            "review_status": f.get("review_status"),
            "patch_status": f.get("patch_status"),
            "fix_status": f.get("fix_status"),
            "sandbox_status": f.get("sandbox_status"),
            "sandbox_runs": {
                "original": bool(orig_sb.get("executed_in_container")),
                "patched": bool(patch_sb.get("executed_in_container")),
            },
            "exit_reason": f.get("exit_reason"),
            "root_cause_file": f.get("root_cause_file"),
            "has_security_risk": bool(f.get("has_security_risk")),
            "has_bug": bool(f.get("has_bug")),
            "cached": bool(f.get("cached")),
        })

    cov = report.get("coverage") or {}
    bud = report.get("budget") or {}
    files_by_name = {f["name"]: f for f in report.get("files", [])}
    db_sec_status = (
        (files_by_name.get("db_queries.py", {}).get("security_response") or {})
        .get("details", {})
        .get("scorecard", {})
        .get("status", "")
    )

    live_exec_ok = (
        int(cov.get("analyzed_langgraph", 0)) > 0
        and int(bud.get("llm_calls_used", 0)) > 0
        and int(cov.get("cached", 0)) == 0
    )

    assertions = {
        "live_execution": live_exec_ok,
        "context_status_ok": any(f.get("context_status") == "ok" for f in report.get("files", [])),
        "cross_file_bug_found": bool(
            files_by_name.get("pricing.py", {}).get("has_bug")
            or files_by_name.get("checkout.py", {}).get("has_bug")
        ),
        "tests_no_import_error": not any_import_err,
        "sandbox_patched_verified": (
            any(
                o["sandbox_runs"]["patched"] and o["sandbox_status"] == "verified"
                for o in per_file_outcomes
            )
            if not args.no_docker
            else all(f.get("fix_status") != "verified" for f in report.get("files", []) if f.get("patched_code"))
        ),
        "sqli_detected_db_queries": bool(
            files_by_name.get("db_queries.py", {}).get("has_security_risk")
            and db_sec_status == "FAIL"
        ),
    }

    summary_payload = {
        "provider": args.provider,
        "max_wait": args.max_wait,
        "coverage": cov,
        "budget": bud,
        "findings_count": len(report.get("findings", [])),
        "per_file_outcomes": per_file_outcomes,
        "assertions": assertions,
        "throttle_stats": get_throttle_stats(),
    }
    print(json.dumps(summary_payload, indent=2))
    if args.json_out:
        Path(args.json_out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.json_out).write_text(json.dumps(summary_payload, indent=2), encoding="utf-8")

    if not live_exec_ok:
        print(
            f"E2E INVALID (not a live run): analyzed_langgraph={cov.get('analyzed_langgraph')}, "
            f"llm_calls_used={bud.get('llm_calls_used')}, cached={cov.get('cached')}"
        )
        return 1

    for k, passed in assertions.items():
        assert passed, f"E2E assertion failed: {k}"
    print("E2E (--no-docker) PASSED." if args.no_docker else "E2E (live) PASSED.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
