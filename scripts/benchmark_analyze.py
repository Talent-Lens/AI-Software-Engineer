"""
Latency Benchmark Script (Task 4).
Measures single-file pipeline wall time (N=5 median & p95), per-node breakdown,
cold vs warm context cache, and unchanged-repo re-analysis cache hits.
"""
from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

_CWD = Path.cwd()
ROOT = _CWD if (_CWD / "graph.py").is_file() else Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from graph import build_graph, build_initial_state
from src.context.repository_context import RepositoryContextService
from src.orchestrator.job_store import JobStore
from src.orchestrator.repo_analyzer import RepoAnalyzer


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    idx = min(len(s) - 1, max(0, int(round((pct / 100.0) * (len(s) - 1)))))
    return s[idx]


def _run_single_file_bench(filepath: str, n: int, ctx_svc: RepositoryContextService | None) -> dict:
    from src.agents.llm_client import get_throttle_stats, reset_throttle_stats

    compiled = build_graph(context_service=ctx_svc)
    totals_ms: list[float] = []
    adjusted_ms: list[float] = []
    node_timings: dict[str, list[float]] = {}

    for _ in range(n):
        reset_throttle_stats()
        initial = build_initial_state(filepath, repo_id="bench")
        t0 = time.perf_counter()
        last = t0
        for chunk in compiled.stream(initial, config={"recursion_limit": 60}):
            now = time.perf_counter()
            for node_name in chunk.keys():
                node_timings.setdefault(node_name, []).append((now - last) * 1000.0)
            last = now
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        th = get_throttle_stats()
        wait_ms = float(th.get("throttle_wait_seconds", 0.0)) * 1000.0
        totals_ms.append(elapsed_ms)
        adjusted_ms.append(max(0.0, elapsed_ms - wait_ms))

    return {
        "n": n,
        "median_ms": round(statistics.median(totals_ms), 2),
        "p95_ms": round(_percentile(totals_ms, 95), 2),
        "throttle_adjusted_median_ms": round(statistics.median(adjusted_ms), 2),
        "throttle_adjusted_p95_ms": round(_percentile(adjusted_ms, 95), 2),
        "per_node_median_ms": {k: round(statistics.median(v), 2) for k, v in node_timings.items()},
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Benchmark single-file and repo-level pipeline latency.")
    parser.add_argument("--n", type=int, default=5)
    parser.add_argument("--offline", action="store_true", help="Stub LLM & Docker to measure pure pipeline/context/cache overhead")
    parser.add_argument("--provider", choices=["groq", "ollama"], default="groq")
    parser.add_argument("--max-wait", type=float, default=60.0)
    parser.add_argument("--max-wall-clock", type=float, default=None)
    parser.add_argument("--no-cache", action="store_true")
    parser.add_argument("--json-out", default="")
    args = parser.parse_args()

    if args.provider == "ollama":
        os.environ.pop("GROQ_API_KEY", None)
    os.environ["GROQ_MAX_RETRY_WAIT_SECONDS"] = str(args.max_wait)
    if args.max_wall_clock is not None:
        os.environ["MAX_PIPELINE_WALL_CLOCK_SECONDS"] = str(args.max_wall_clock)
        os.environ["JOB_WALL_CLOCK_SECONDS"] = str(args.max_wall_clock)
    from src.config.settings import get_settings
    get_settings.cache_clear()

    fixture_dir = ROOT / "tests" / "fixtures" / "crossfile_repo"
    cross_file = str(fixture_dir / "checkout.py")
    standalone_file = str(fixture_dir / "utils.py")

    # 1. Context cold vs warm cache
    svc = RepositoryContextService(repo_id="bench", repo_root=fixture_dir, commit_sha="bench_sha")
    t_cold0 = time.perf_counter()
    svc.build_context(cross_file)
    cold_ms = round((time.perf_counter() - t_cold0) * 1000.0, 3)

    t_warm0 = time.perf_counter()
    svc.build_context(cross_file)
    warm_ms = round((time.perf_counter() - t_warm0) * 1000.0, 3)

    if args.offline:
        with (
            patch("src.agents.bug_detection._is_ollama_available_or_mocked", return_value=False),
            patch("src.agents.review_agent.LLMReviewVerifier.verify", return_value=None),
            patch("src.agents.security_auditor.GroqSecurityAuditor.audit_code", return_value=[]),
            patch("src.agents.test_generation._is_ollama_available_or_mocked", return_value=False),
            patch("src.sandbox.runner.execute_tests_in_sandbox", return_value={"status": "SKIPPED", "passed_count": 0, "failed_count": 0, "executed_in_container": False, "cleanup_verified": True}),
        ):
            cross_bench = _run_single_file_bench(cross_file, args.n, svc)
            standalone_bench = _run_single_file_bench(standalone_file, args.n, svc)
    else:
        cross_bench = _run_single_file_bench(cross_file, args.n, svc)
        standalone_bench = _run_single_file_bench(standalone_file, args.n, svc)

    # 2. Repo re-analysis cache hit benchmark
    with tempfile.TemporaryDirectory(prefix="cg_bench_") as tmpdir:
        store = JobStore(db_path=os.path.join(tmpdir, "jobs.db"))

        def fast_runner(filepath, *a, **kw):
            return {
                "context_status": "partial",
                "sandbox_status": "skipped",
                "fix_status": "no_fix_proposed",
                "patch_status": "no_fix_proposed",
                "agent_response": {"summary": "ok", "details": {}},
                "security_response": {"details": {"scorecard": {"vulnerabilities": []}}},
                "llm_calls_used": 1,
            }

        orch = RepoAnalyzer(job_store=store, pipeline_runner=fast_runner)
        t_r1 = time.perf_counter()
        r1 = orch.analyze_directory(fixture_dir, repo_id="bench", commit_sha="sha1", use_cache=not args.no_cache)
        repo_cold_ms = round((time.perf_counter() - t_r1) * 1000.0, 2)

        t_r2 = time.perf_counter()
        r2 = orch.analyze_directory(fixture_dir, repo_id="bench", commit_sha="sha1", use_cache=not args.no_cache)
        repo_warm_ms = round((time.perf_counter() - t_r2) * 1000.0, 2)
        store.close()

    output = {
        "mode": "offline_overhead" if args.offline else "live",
        "context_cache": {"cold_ms": cold_ms, "warm_ms": warm_ms},
        "cross_file": cross_bench,
        "standalone_file": standalone_bench,
        "repo_reanalysis": {
            "cold_ms": repo_cold_ms,
            "warm_ms": repo_warm_ms,
            "cold_cached_count": r1["coverage"]["cached"],
            "warm_cached_count": r2["coverage"]["cached"],
        },
    }
    out_text = json.dumps(output, indent=2)
    print(out_text)
    if args.json_out:
        Path(args.json_out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.json_out).write_text(out_text, encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
