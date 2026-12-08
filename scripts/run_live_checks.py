"""
Live Checks Runner (Task 1 & Task 3).
Runs preflight -> ensures sandbox image exists -> runs e2e_check.py 3x (streaming
output live & teeing to docs/live_results/e2e_run_N.log) -> runs benchmark_analyze.py
(N=5) on HEAD and optional --baseline -> writes docs/LIVE_RESULTS.md + raw JSON.
Fails loudly (non-zero exit) if E2E produces no output, crashes, or writes no JSON.
"""
from __future__ import annotations

import argparse
import json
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


def _stream_and_tee(cmd: list[str], log_path: Path, cwd: Path | None = None) -> tuple[int, str]:
    proc = subprocess.Popen(
        cmd,
        cwd=str(cwd) if cwd else None,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
    )
    lines: list[str] = []
    assert proc.stdout is not None
    with open(log_path, "w", encoding="utf-8") as log_f:
        for line in proc.stdout:
            sys.stdout.write(line)
            sys.stdout.flush()
            log_f.write(line)
            lines.append(line)
    rc = proc.wait(timeout=300)
    return rc, "".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description="Run full live-service E2E (3x) and latency benchmarks.")
    parser.add_argument("--provider", choices=["groq", "ollama"], default="groq")
    parser.add_argument("--max-wait", type=float, default=60.0, help="Max total throttle wait seconds per run")
    parser.add_argument("--max-wall-clock", type=float, default=None, help="Max active compute seconds per run (excludes Retry-After wait)")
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

    print("[2/4] Running e2e_check.py 3 times (streaming live)...")
    e2e_runs = []
    e2e_failures: list[str] = []

    for i in range(1, 4):
        print(f"\n--- E2E Trial {i}/3 ---")
        json_path = raw_dir / f"e2e_run_{i}_{ts}.json"
        log_path = raw_dir / f"e2e_run_{i}.log"
        t0 = time.perf_counter()
        e2e_cmd = [
            sys.executable,
            str(ROOT / "scripts" / "e2e_check.py"),
            "--provider",
            args.provider,
            "--max-wait",
            str(args.max_wait),
            "--no-cache",
            "--json-out",
            str(json_path),
        ]
        if args.max_wall_clock is not None:
            e2e_cmd.extend(["--max-wall-clock", str(args.max_wall_clock)])
        rc, output = _stream_and_tee(
            e2e_cmd,
            log_path=log_path,
        )
        duration = round(time.perf_counter() - t0, 2)
        payload = None
        if json_path.is_file():
            try:
                payload = json.loads(json_path.read_text(encoding="utf-8"))
            except Exception as err:
                e2e_failures.append(f"Trial {i}: invalid JSON ({err})")
        else:
            e2e_failures.append(f"Trial {i}: wrote no JSON (rc={rc})")

        if not output.strip():
            e2e_failures.append(f"Trial {i}: produced no output (rc={rc})")
        elif rc != 0:
            e2e_failures.append(f"Trial {i}: exited with code {rc}")

        e2e_runs.append({
            "trial": i,
            "returncode": rc,
            "duration_s": duration,
            "log_file": str(log_path.relative_to(ROOT)),
            "payload": payload,
        })

    print(f"\n[3/4] Running benchmark_analyze.py (N={args.n}) on HEAD...")
    head_bench_path = raw_dir / f"bench_head_{ts}.json"
    _stream_and_tee(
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
        log_path=raw_dir / f"bench_head_{ts}.log",
        cwd=ROOT,
    )

    baseline_bench_path = None
    if args.baseline:
        print(f"\n[4/4] Running benchmark_analyze.py on baseline ({args.baseline})...")
        baseline_bench_path = raw_dir / f"bench_baseline_{ts}.json"
        wt_dir = ROOT.parent / f"wt_bench_{ts}"
        created_wt = False
        try:
            target_dir = Path(args.baseline)
            if not target_dir.is_dir():
                subprocess.run(["git", "worktree", "add", str(wt_dir), args.baseline], check=True)
                created_wt = True
                target_dir = wt_dir
            _stream_and_tee(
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
                log_path=raw_dir / f"bench_baseline_{ts}.log",
                cwd=target_dir,
            )
        finally:
            if created_wt and wt_dir.exists():
                subprocess.run(["git", "worktree", "remove", str(wt_dir), "--force"], check=False)

    # Build LIVE_RESULTS.md
    summary_md = [
        f"# Live Verification Results ({ts})",
        "",
        f"- Provider: `{args.provider}` | Max throttle wait: `{args.max_wait}s`",
        "",
        "## E2E Trials (3x)",
        "| Trial | Exit Code | Duration (s) | Throttled Calls | Throttle Wait (s) | Log |",
        "|---|---|---|---|---|---|",
    ]
    assertion_counts: dict[str, int] = {}
    trials_with_assertions = 0

    for r in e2e_runs:
        p = r["payload"] or {}
        th = p.get("throttle_stats") or {}
        summary_md.append(
            f"| {r['trial']} | {r['returncode']} | {r['duration_s']} | {th.get('throttled_calls', 0)} | {th.get('throttle_wait_seconds', 0.0)} | `{r['log_file']}` |"
        )
        assertions = p.get("assertions")
        if isinstance(assertions, dict):
            trials_with_assertions += 1
            for k, v in assertions.items():
                assertion_counts[k] = assertion_counts.get(k, 0) + (1 if v else 0)

    summary_md.append("")
    if trials_with_assertions > 0:
        summary_md.extend(["## Per-Assertion Pass Rate", "| Assertion | Passed |", "|---|---|"])
        for k, cnt in assertion_counts.items():
            summary_md.append(f"| `{k}` | {cnt}/3 |")
        last_outcomes = (e2e_runs[-1].get("payload") or {}).get("per_file_outcomes") or []
        if last_outcomes:
            summary_md.extend([
                "",
                "## Per-File Outcomes (Latest Trial)",
                "| File | context | review | patch | fix | sandbox | orig_run | patch_run | exit_reason | sqli |",
                "|---|---|---|---|---|---|---|---|---|---|",
            ])
            for o in last_outcomes:
                sr = o.get("sandbox_runs") or {}
                summary_md.append(
                    f"| `{o.get('file')}` | {o.get('context_status')} | {o.get('review_status')} | {o.get('patch_status')} | "
                    f"{o.get('fix_status')} | {o.get('sandbox_status')} | {sr.get('original')} | {sr.get('patched')} | "
                    f"{o.get('exit_reason')} | {o.get('has_security_risk')} |"
                )
    else:
        reason = "; ".join(e2e_failures) if e2e_failures else "No assertion data captured."
        summary_md.append(f"**E2E DID NOT PRODUCE RESULTS: {reason}**")

    if head_bench_path.is_file():
        summary_md.extend(["", "## HEAD Benchmark JSON", "```json", head_bench_path.read_text(encoding="utf-8"), "```"])
    if baseline_bench_path and baseline_bench_path.is_file():
        summary_md.extend(["", "## Baseline Benchmark JSON", "```json", baseline_bench_path.read_text(encoding="utf-8"), "```"])

    (ROOT / "docs" / "LIVE_RESULTS.md").write_text("\n".join(summary_md), encoding="utf-8")
    print(f"\nWrote {ROOT / 'docs' / 'LIVE_RESULTS.md'}")

    if e2e_failures:
        print("E2E FAILURES:", "; ".join(e2e_failures))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
