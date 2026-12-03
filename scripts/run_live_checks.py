"""
Live Checks Runner (Task 3.2).
Runs preflight -> ensures sandbox image exists -> runs e2e_check.py 3x ->
runs benchmark_analyze.py (N=5) on HEAD and optional --baseline -> writes
docs/LIVE_RESULTS.md + raw JSON in docs/live_results/.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.config.settings import get_settings


def _ensure_sandbox_image() -> None:
    img = get_settings().sandbox_image
    res = subprocess.run(["docker", "image", "inspect", img], capture_output=True, text=True, timeout=15)
    if res.returncode == 0:
        print(f"[run_live_checks] Sandbox image '{img}' already present locally.")
        return
    print(f"[run_live_checks] Building sandbox image '{img}' before running checks...")
    build = subprocess.run(
        ["docker", "build", "-f", str(ROOT / "sandbox.Dockerfile"), "-t", img, str(ROOT)],
        timeout=300,
    )
    if build.returncode != 0:
        raise RuntimeError(f"Failed to build sandbox image '{img}'")


def main() -> int:
    parser = argparse.ArgumentParser(description="Run full live-service E2E (3x) and latency benchmarks.")
    parser.add_argument("--provider", choices=["groq", "ollama"], default="groq")
    parser.add_argument("--max-wait", type=float, default=60.0, help="Max total throttle wait seconds per run")
    parser.add_argument("--baseline", default="", help="Optional baseline commit SHA (e.g. 427f474) or worktree path")
    parser.add_argument("--n", type=int, default=5, help="Benchmark iterations")
    args = parser.parse_args()

    print("[1/4] Running preflight...")
    pf = subprocess.run([sys.executable, str(ROOT / "scripts" / "preflight.py")])
    if pf.returncode != 0:
        print("Preflight failed. Aborting live checks.")
        return pf.returncode

    _ensure_sandbox_image()

    raw_dir = ROOT / "docs" / "live_results"
    raw_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")

    print("[2/4] Running e2e_check.py 3 times...")
    e2e_runs = []
    for i in range(1, 4):
        t0 = time.perf_counter()
        proc = subprocess.run(
            [
                sys.executable,
                str(ROOT / "scripts" / "e2e_check.py"),
                "--provider",
                args.provider,
                "--max-wait",
                str(args.max_wait),
                "--json-out",
                str(raw_dir / f"e2e_run_{i}_{ts}.json"),
            ],
            capture_output=True,
            text=True,
            timeout=300,
        )
        e2e_runs.append({
            "trial": i,
            "returncode": proc.returncode,
            "duration_s": round(time.perf_counter() - t0, 2),
            "stdout_tail": proc.stdout[-1000:],
            "stderr_tail": proc.stderr[-500:],
        })

    print(f"[3/4] Running benchmark_analyze.py (N={args.n}) on HEAD...")
    head_bench_path = raw_dir / f"bench_head_{ts}.json"
    subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts" / "benchmark_analyze.py"),
            "--n",
            str(args.n),
            "--provider",
            args.provider,
            "--max-wait",
            str(args.max_wait),
            "--json-out",
            str(head_bench_path),
        ],
        check=False,
    )

    baseline_bench_path = None
    if args.baseline:
        print(f"[4/4] Running benchmark_analyze.py on baseline ({args.baseline})...")
        baseline_bench_path = raw_dir / f"bench_baseline_{ts}.json"
        wt_dir = ROOT.parent / f"wt_bench_{ts}"
        created_wt = False
        try:
            target_dir = Path(args.baseline)
            if not target_dir.is_dir():
                subprocess.run(["git", "worktree", "add", str(wt_dir), args.baseline], check=True)
                created_wt = True
                target_dir = wt_dir
            subprocess.run(
                [
                    sys.executable,
                    str(ROOT / "scripts" / "benchmark_analyze.py"),
                    "--n",
                    str(args.n),
                    "--provider",
                    args.provider,
                    "--max-wait",
                    str(args.max_wait),
                    "--json-out",
                    str(baseline_bench_path),
                ],
                cwd=str(target_dir),
                check=False,
            )
        finally:
            if created_wt and wt_dir.exists():
                subprocess.run(["git", "worktree", "remove", str(wt_dir), "--force"], check=False)

    summary_md = [
        f"# Live Verification Results ({ts})",
        "",
        f"- Provider: `{args.provider}` | Max throttle wait: `{args.max_wait}s`",
        "",
        "## E2E Trials (3x)",
        "| Trial | Exit Code | Duration (s) |",
        "|---|---|---|",
    ]
    for r in e2e_runs:
        summary_md.append(f"| {r['trial']} | {r['returncode']} | {r['duration_s']} |")

    if head_bench_path.is_file():
        summary_md.extend(["", "## HEAD Benchmark JSON", "```json", head_bench_path.read_text(encoding="utf-8"), "```"])
    if baseline_bench_path and baseline_bench_path.is_file():
        summary_md.extend(["", "## Baseline Benchmark JSON", "```json", baseline_bench_path.read_text(encoding="utf-8"), "```"])

    (ROOT / "docs" / "LIVE_RESULTS.md").write_text("\n".join(summary_md), encoding="utf-8")
    print(f"Wrote {ROOT / 'docs' / 'LIVE_RESULTS.md'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
