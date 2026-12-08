"""
Real End-to-End Verification Script (Tasks 1, 2, 3).
Uses a fresh temporary JobStore + ChromaDB collection by default so stale cache
results can never leak, fails loudly if analyzed_langgraph==0 / llm_calls_used==0 / cached>0,
and records per-file outcomes + per-assertion results + throttle stats.
"""
from __future__ import annotations

import argparse
import gc
import json
import os
import shutil
import stat
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

import requests

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.agents.llm_client import (
    GroqAuthError,
    get_throttle_stats,
    reset_throttle_stats,
    resolve_groq_chain,
)
from src.config.settings import get_settings
from src.indexing.repo_manager import RepositoryManager
from src.indexing.vector_store import get_collection, make_repo_collection_name, release_chroma_client
from src.orchestrator.job_store import JobStore
from src.orchestrator.repo_analyzer import RepoAnalyzer
from src.sandbox.backends import get_sandbox_health


def _handle_remove_readonly(func, path, exc_info):
    try:
        os.chmod(path, stat.S_IWRITE)
        func(path)
    except Exception:
        pass


def _safe_cleanup_dir(path: str, retries: int = 5, delay: float = 0.15) -> bool:
    """
    Release GC handles and remove temporary E2E directory with Windows-safe retries.
    Never raises or changes process exit code on lingering file locks (e.g. data_level0.bin).
    """
    if not path or not os.path.exists(path):
        return True
    gc.collect()
    for attempt in range(max(1, retries)):
        try:
            shutil.rmtree(path, onerror=_handle_remove_readonly)
            if not os.path.exists(path):
                return True
        except PermissionError:
            pass
        except Exception:
            pass
        gc.collect()
        if attempt + 1 < retries:
            time.sleep(delay)
    try:
        shutil.rmtree(path, ignore_errors=True)
    except Exception:
        pass
    if os.path.exists(path):
        print(f"[e2e cleanup warning] Temp dir still locked on Windows (ignored): {path}")
        return False
    return True


def _format_tables(assertions: dict[str, bool], per_file_outcomes: list[dict], throttle: dict) -> str:
    lines: list[str] = ["", "=== ASSERTION TABLE ==="]
    for k, ok in assertions.items():
        lines.append(f"  {k:<28} : {'PASS' if ok else 'FAIL'}")

    lines.append("")
    lines.append("=== PER-FILE OUTCOMES ===")
    lines.append("  file           | ctx         | review     | patch       | fix        | sandbox     | orig_sb | patch_sb | exit_reason | root_cause")
    for o in per_file_outcomes:
        sruns = o.get("sandbox_runs") or {}
        lines.append(
            f"  {str(o.get('file') or ''):<14} | "
            f"{str(o.get('context_status') or ''):<11} | "
            f"{str(o.get('review_status') or ''):<10} | "
            f"{str(o.get('patch_status') or ''):<11} | "
            f"{str(o.get('fix_status') or ''):<10} | "
            f"{str(o.get('sandbox_status') or ''):<11} | "
            f"{str(bool(sruns.get('original'))):<7} | "
            f"{str(bool(sruns.get('patched'))):<8} | "
            f"{str(o.get('exit_reason') or ''):<11} | "
            f"{str(o.get('root_cause_file') or '')}"
        )

    lines.append("")
    lines.append(
        f"=== THROTTLE & BUDGET STATS ===\n"
        f"  throttled_calls={throttle.get('throttled_calls', 0)}, "
        f"throttle_wait_seconds={throttle.get('throttle_wait_seconds', 0.0)}s, "
        f"active_compute_seconds={throttle.get('active_compute_seconds', 0.0)}s, "
        f"wall_clock_seconds={throttle.get('wall_clock_seconds', 0.0)}s, "
        f"fallbacks={throttle.get('model_fallbacks', [])}, "
        f"skipped={throttle.get('skipped_models', [])}, "
        f"json_400_retries={throttle.get('json_400_retries', 0)}"
    )
    return "\n".join(lines)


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
    parser.add_argument("--max-wait", type=float, default=60.0, help="Max total 429 throttle wait seconds per LLM call")
    parser.add_argument("--max-wall-clock", type=float, default=None, help="Max active compute wall-clock seconds (excludes Retry-After waits)")
    parser.add_argument("--json-out", default="", help="Optional path to write raw JSON report")
    args = parser.parse_args()

    if args.provider == "ollama":
        os.environ.pop("GROQ_API_KEY", None)
    os.environ["GROQ_MAX_RETRY_WAIT_SECONDS"] = str(args.max_wait)
    if args.max_wall_clock is not None:
        os.environ["MAX_PIPELINE_WALL_CLOCK_SECONDS"] = str(args.max_wall_clock)
        os.environ["JOB_WALL_CLOCK_SECONDS"] = str(args.max_wall_clock)
    get_settings.cache_clear()

    llm_ok, llm_msg = _check_live_llm()
    if not llm_ok:
        print(f"PREREQUISITE MISSING (LLM): {llm_msg}")
        return 2

    if args.provider == "groq":
        try:
            chain, _skipped, _acc = resolve_groq_chain()
            if not chain:
                print("E2E ABORTED: No configured Groq models are accessible for the provided GROQ_API_KEY.")
                return 2
        except GroqAuthError as err:
            print(f"E2E ABORTED (HTTP 401): {err}")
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

    reset_throttle_stats()
    e2e_tmp = tempfile.mkdtemp(prefix="cg_e2e_")
    exit_code = 0

    try:
        tmp_db = os.path.join(e2e_tmp, "jobs.db")
        tmp_chroma = os.path.join(e2e_tmp, "chroma")

        mgr = None
        store = None
        col = None
        report: dict[str, Any] = {}
        try:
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
            except GroqAuthError as err:
                print(f"E2E ABORTED (HTTP 401): {err}")
                return 2
        finally:
            if store is not None:
                store.close()
            if mgr is not None:
                mgr.close()
            if col is not None:
                release_chroma_client(col)
            col = None
            store = None
            mgr = None
            gc.collect()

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

        throttle = get_throttle_stats()
        throttle["active_compute_seconds"] = bud.get("active_compute_seconds", bud.get("elapsed_seconds", 0.0))
        throttle["wall_clock_seconds"] = bud.get("wall_clock_seconds", 0.0)
        summary_payload = {
            "provider": args.provider,
            "max_wait": args.max_wait,
            "max_wall_clock": bud.get("max_wall_clock_seconds", get_settings().job_wall_clock_seconds),
            "coverage": cov,
            "budget": bud,
            "findings_count": len(report.get("findings", [])),
            "per_file_outcomes": per_file_outcomes,
            "assertions": assertions,
            "throttle_stats": throttle,
            "total_wait_seconds": throttle.get("throttle_wait_seconds", 0.0),
            "active_compute_seconds": throttle["active_compute_seconds"],
            "wall_clock_seconds": throttle["wall_clock_seconds"],
            "fallbacks": throttle.get("model_fallbacks", []),
        }
        # Always print JSON + tables BEFORE deleting the temp Chroma directory.
        print(json.dumps(summary_payload, indent=2))
        print(_format_tables(assertions, per_file_outcomes, throttle))
        if args.json_out:
            Path(args.json_out).parent.mkdir(parents=True, exist_ok=True)
            Path(args.json_out).write_text(json.dumps(summary_payload, indent=2), encoding="utf-8")

        if not live_exec_ok:
            print(
                f"E2E INVALID (not a live run): analyzed_langgraph={cov.get('analyzed_langgraph')}, "
                f"llm_calls_used={bud.get('llm_calls_used')}, cached={cov.get('cached')}"
            )
            exit_code = 1
        else:
            failed = [k for k, passed in assertions.items() if not passed]
            if failed:
                print(f"E2E FAILED assertions: {', '.join(failed)}")
                exit_code = 1
            else:
                print("E2E (--no-docker) PASSED." if args.no_docker else "E2E (live) PASSED.")
                exit_code = 0
    finally:
        # Cleanup failures must never suppress result output or change exit code.
        _safe_cleanup_dir(e2e_tmp)

    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
