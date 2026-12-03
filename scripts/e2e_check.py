"""
Real End-to-End Verification Script (Task 3).
Registers & indexes tests/fixtures/crossfile_repo/ into a tenant-scoped ChromaDB
collection, runs RepoAnalyzer with real LLM + real sandbox, and asserts all E2E criteria.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.config.settings import get_settings
from src.indexing.repo_manager import RepositoryManager
from src.indexing.vector_store import get_collection, make_repo_collection_name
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
    parser.add_argument("--provider", choices=["groq", "ollama"], default="groq")
    parser.add_argument("--max-wait", type=float, default=60.0, help="Max total 429 throttle wait seconds")
    parser.add_argument("--json-out", default="", help="Optional path to write raw JSON report")
    args = parser.parse_args()

    if args.provider == "ollama":
        os.environ.pop("GROQ_API_KEY", None)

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

    mgr = RepositoryManager()
    mgr.register_repo(tenant_id=tenant_id, repo_id=repo_id, local_path=str(fixture))
    rec = mgr.ensure_indexed(tenant_id=tenant_id, repo_id=repo_id, local_path=str(fixture), background=False, force_full=True)
    print("Index status:", rec.get("index_status"))

    from src.agents.llm_client import get_throttle_stats, reset_throttle_stats
    reset_throttle_stats()

    col = get_collection(name=make_repo_collection_name(tenant_id, repo_id))
    orch = RepoAnalyzer()
    report = orch.analyze_directory(
        repo_root=fixture,
        repo_id=repo_id,
        tenant_id=tenant_id,
        collection=col,
    )

    files_by_name = {f["name"]: f for f in report["files"]}
    assertions = {
        "context_status_ok": any(f.get("context_status") == "ok" for f in report["files"]),
        "sqli_detected_db_queries": bool(files_by_name.get("db_queries.py", {}).get("has_security_risk")),
        "cross_file_bug_detected": bool(
            files_by_name.get("pricing.py", {}).get("has_bug")
            or files_by_name.get("checkout.py", {}).get("has_bug")
        ),
        "sandbox_verified_patch": (
            any(f.get("sandbox_status") == "verified" for f in report["files"])
            if not args.no_docker
            else all(f.get("fix_status") != "verified" for f in report["files"] if f.get("patched_code"))
        ),
    }

    summary_payload = {
        "provider": args.provider,
        "max_wait": args.max_wait,
        "coverage": report["coverage"],
        "budget": report["budget"],
        "findings_count": len(report["findings"]),
        "assertions": assertions,
        "throttle_stats": get_throttle_stats(),
    }
    print(json.dumps(summary_payload, indent=2))
    if args.json_out:
        Path(args.json_out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.json_out).write_text(json.dumps(summary_payload, indent=2), encoding="utf-8")

    for k, passed in assertions.items():
        assert passed, f"E2E assertion failed: {k}"
    print("E2E (--no-docker) PASSED." if args.no_docker else "E2E (live) PASSED.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
