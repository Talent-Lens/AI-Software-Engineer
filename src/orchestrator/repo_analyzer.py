"""
Repository Orchestrator — prioritized file selection, bounded parallel LangGraph
execution, shared LLM/sandbox semaphores, global budget, caching, deduplication,
and static-only fallback on budget exhaustion.
"""
from __future__ import annotations

import ast
import concurrent.futures
from datetime import datetime, timezone
import hashlib
import inspect
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence

from src.config.settings import get_settings
from src.context.repository_context import RepositoryContextService
from src.orchestrator.job_store import JobStore

logger = logging.getLogger("ai_engineer.orchestrator")

SUPPORTED_CODE_EXTENSIONS = {
    ".py", ".js", ".jsx", ".ts", ".tsx", ".java", ".go", ".rs", ".cpp", ".c", ".sql",
}

IGNORED_DIR_PARTS = {
    "node_modules", "venv", ".venv", ".git", "dist", "build", "__pycache__",
    ".pytest_cache", ".mypy_cache", "vendor", "third_party", "target",
}

GENERATED_SUFFIXES = (".min.js", ".min.css", "_pb2.py", ".pb.go", ".g.dart", ".lock")

SECURITY_SENSITIVE_KEYWORDS = (
    "auth", "login", "passwd", "password", "secret", "token", "jwt", "session",
    "sql", "db", "query", "exec", "eval", "pickle", "upload", "admin", "api",
    "crypto", "oauth", "webhook", "sanitize", "parse",
)

SEVERITY_ORDER = {"CRITICAL": 0, "HIGH": 1, "MEDIUM": 2, "LOW": 3, "INFO": 4}


def compute_effective_pipeline_version() -> str:
    """
    Compute a deterministic hash covering pipeline_version, graph/agent/context/sandbox
    source files (including embedded prompts and limits), and output-affecting settings.
    Any edit to code or prompts invalidates prior cached results automatically.
    """
    settings = get_settings()
    root = Path(__file__).resolve().parents[2]
    watched_files = (
        "graph.py",
        "src/agents/bug_detection.py",
        "src/agents/review_agent.py",
        "src/agents/security_auditor.py",
        "src/agents/test_generation.py",
        "src/agents/llm_client.py",
        "src/context/repository_context.py",
        "src/sandbox/runner.py",
        "src/orchestrator/repo_analyzer.py",
    )
    h = hashlib.sha256()
    h.update(f"base_version={settings.pipeline_version}|".encode("utf-8"))
    h.update(
        f"settings={settings.groq_model}|{settings.groq_fallback_models}|{settings.groq_model_limits_json}|"
        f"{settings.context_token_budget}|{settings.embedding_model}|{settings.reranker_enabled}|".encode("utf-8")
    )
    for rel in watched_files:
        p = root / rel
        if p.is_file():
            h.update(rel.encode("utf-8"))
            h.update(p.read_bytes())
    return h.hexdigest()[:16]


def _is_binary_file(path: Path) -> bool:
    try:
        with open(path, "rb") as f:
            chunk = f.read(2048)
        return b"\x00" in chunk
    except Exception:
        return True


def _compute_file_hash(path: Path) -> str:
    try:
        data = path.read_bytes()
    except Exception:
        data = b""
    return hashlib.sha256(data).hexdigest()


def _static_only_scan(filepath: str, relpath: str) -> Dict[str, Any]:
    """Fallback static-only AST/regex scan used ONLY when LLM/wall-clock budget is exhausted."""
    from src.agents.security_auditor import SecurityASTScanner

    try:
        content = Path(filepath).read_text(encoding="utf-8", errors="ignore")
    except Exception:
        content = ""

    security_issues: List[Dict[str, Any]] = []
    bug_issues: List[Dict[str, Any]] = []

    if relpath.endswith(".py") and content.strip():
        try:
            scanner = SecurityASTScanner(content, filename=relpath)
            scanner.visit(ast.parse(content))
            for finding in scanner.findings:
                security_issues.append({
                    "title": finding.title,
                    "rule": finding.owasp_category,
                    "severity": finding.severity,
                    "line": finding.line_number,
                    "description": finding.description,
                    "remediation": finding.remediation,
                })
        except Exception:
            pass

        for idx, line in enumerate(content.splitlines(), start=1):
            stripped = line.strip()
            if stripped == "except:" or stripped.startswith("except:"):
                bug_issues.append({
                    "rule": "BARE_EXCEPT",
                    "line": idx,
                    "message": "Bare except clause catches SystemExit and KeyboardInterrupt silently.",
                })

    return {
        "filepath": relpath,
        "name": os.path.basename(relpath),
        "path": relpath,
        "language": "python" if relpath.endswith(".py") else os.path.splitext(relpath)[1].lstrip("."),
        "analysis_mode": "static-only",
        "context_status": "unavailable",
        "context_reason": "Budget exhausted; static-only fallback.",
        "sandbox_status": "skipped",
        "sandbox_reason": "Budget exhausted; static-only fallback.",
        "test_generation": {"status": "SKIPPED", "summary": "Budget exhausted; static-only fallback."},
        "sandbox_results": {
            "status": "SKIPPED",
            "exit_code": 0,
            "passed_count": 0,
            "failed_count": 0,
            "duration": 0.0,
            "stdout": "",
            "stderr": "",
            "executed_in_container": False,
        },
        "fix_status": "no_fix_proposed",
        "patch_status": "no_fix_proposed",
        "proposed_fix": [],
        "patched_code": None,
        "original_code": content,
        "has_security_risk": bool(security_issues),
        "has_bug": bool(bug_issues),
        "security_issues": security_issues,
        "bug_issues": bug_issues,
        "llm_calls_used": 0,
        "cached": False,
    }


class GlobalJobBudget:
    """Thread-safe shared budget across all parallel file workers."""

    def __init__(self, max_llm_calls: int, max_wall_clock_seconds: float) -> None:
        from src.agents.llm_client import get_throttle_wait_seconds

        self.max_llm_calls = max(0, int(max_llm_calls))
        self.max_wall_clock_seconds = max(1.0, float(max_wall_clock_seconds))
        self.start_time = time.monotonic()
        self.start_throttle_wait = get_throttle_wait_seconds()
        self._lock = threading.Lock()
        self.llm_calls_used = 0

    def remaining_llm_calls(self) -> int:
        with self._lock:
            return max(0, self.max_llm_calls - self.llm_calls_used)

    def consume_llm_calls(self, count: int) -> None:
        with self._lock:
            self.llm_calls_used += max(0, int(count))

    def timing_snapshot(self) -> Dict[str, float]:
        from src.agents.llm_client import get_throttle_wait_seconds

        wall_elapsed = max(0.0, time.monotonic() - self.start_time)
        wait_elapsed = max(0.0, get_throttle_wait_seconds() - self.start_throttle_wait)
        active_elapsed = max(0.0, wall_elapsed - wait_elapsed)
        return {
            "wall_clock_seconds": round(wall_elapsed, 3),
            "throttle_wait_seconds": round(wait_elapsed, 3),
            "active_compute_seconds": round(active_elapsed, 3),
        }

    def is_exhausted(self) -> Optional[str]:
        if self.timing_snapshot()["active_compute_seconds"] >= self.max_wall_clock_seconds:
            return "wall_clock_budget_exceeded"
        with self._lock:
            if self.llm_calls_used >= self.max_llm_calls:
                return "llm_budget_exceeded"
        return None


def select_and_prioritize_files(
    repo_root: str | Path,
    candidate_relpaths: Optional[Sequence[str]] = None,
    max_files: Optional[int] = None,
    max_file_bytes: Optional[int] = None,
) -> tuple[List[Dict[str, Any]], List[Dict[str, str]]]:
    """
    Select and risk-rank repository files, skipping vendored, generated, minified,
    binary, and oversized files. Returns (selected_entries, skipped_entries).
    """
    settings = get_settings()
    limit = max_files if max_files is not None else settings.max_repo_files
    byte_limit = max_file_bytes if max_file_bytes is not None else settings.max_file_bytes
    root = Path(repo_root).resolve()

    discovered: List[Path] = []
    skipped: List[Dict[str, str]] = []

    if candidate_relpaths is not None:
        for rel in candidate_relpaths:
            p = (root / rel).resolve()
            if p.is_file():
                discovered.append(p)
    else:
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d not in IGNORED_DIR_PARTS]
            for fname in filenames:
                discovered.append(Path(dirpath) / fname)

    # First pass: filter out ignored/binary/oversized
    eligible: List[tuple[Path, str, int]] = []
    for p in discovered:
        try:
            rel = str(p.relative_to(root)).replace("\\", "/")
        except ValueError:
            rel = str(p).replace("\\", "/")
        lower = rel.lower()

        if any(f"/{part}/" in f"/{lower}" for part in IGNORED_DIR_PARTS):
            skipped.append({"path": rel, "reason": "vendored_or_ignored_dir"})
            continue
        if lower.endswith(GENERATED_SUFFIXES):
            skipped.append({"path": rel, "reason": "generated_or_minified"})
            continue
        ext = os.path.splitext(lower)[1]
        if ext not in SUPPORTED_CODE_EXTENSIONS:
            skipped.append({"path": rel, "reason": "unsupported_extension"})
            continue
        try:
            size = p.stat().st_size
        except OSError:
            skipped.append({"path": rel, "reason": "unreadable"})
            continue
        if size == 0:
            skipped.append({"path": rel, "reason": "empty_file"})
            continue
        if size > byte_limit:
            skipped.append({"path": rel, "reason": f"exceeds_max_file_bytes ({size} > {byte_limit})"})
            continue
        if _is_binary_file(p):
            skipped.append({"path": rel, "reason": "binary_file"})
            continue
        eligible.append((p, rel, size))

    # Compute simple import centrality for Python files
    import_counts: Dict[str, int] = {}
    for p, rel, _ in eligible:
        if rel.endswith(".py"):
            try:
                src = p.read_text(encoding="utf-8", errors="ignore")
                for m in re.findall(r"(?:from|import)\s+([a-zA-Z0-9_.]+)", src):
                    mod_stem = m.split(".")[-1]
                    import_counts[mod_stem] = import_counts.get(mod_stem, 0) + 1
            except Exception:
                pass

    scored: List[Dict[str, Any]] = []
    for p, rel, size in eligible:
        lower = rel.lower()
        stem = os.path.splitext(os.path.basename(lower))[0]
        score = 0.0
        if any(kw in lower for kw in SECURITY_SENSITIVE_KEYWORDS):
            score += 50.0
        if any(ep in lower for ep in ("app.py", "main.py", "server.py", "graph.py", "index.")):
            score += 30.0
        if lower.endswith(".py"):
            score += 15.0
        if "test" in lower:
            score -= 20.0
        score += min(25.0, float(import_counts.get(stem, 0)) * 5.0)
        score += min(10.0, size / 2000.0)
        scored.append({
            "abspath": str(p),
            "relpath": rel,
            "size": size,
            "priority_score": round(score, 2),
        })

    scored.sort(key=lambda x: (-x["priority_score"], x["relpath"]))
    selected = scored[:limit]
    for extra in scored[limit:]:
        skipped.append({"path": extra["relpath"], "reason": f"budget_file_limit (max_files={limit})"})

    return selected, skipped


def dedupe_and_sort_findings(file_results: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """
    Deduplicate findings by root cause across files (surfacing related_locations)
    and sort by severity descending.
    """
    grouped: Dict[tuple[str, str], Dict[str, Any]] = {}

    for fres in file_results:
        fpath = fres.get("path") or fres.get("filepath") or ""
        for sec in fres.get("security_issues") or []:
            title = str(sec.get("title") or sec.get("rule") or "Security Issue").strip()
            rule = str(sec.get("rule") or "").strip()
            key = ("security", f"{rule.lower()}::{title.lower()}")
            loc = {"file": fpath, "line": sec.get("line", sec.get("line_number", 1))}
            if key not in grouped:
                grouped[key] = {
                    "kind": "security",
                    "title": title,
                    "rule": rule,
                    "severity": str(sec.get("severity") or "MEDIUM").upper(),
                    "primary_file": fpath,
                    "line": loc["line"],
                    "description": sec.get("description", ""),
                    "related_locations": [loc],
                }
            else:
                if loc not in grouped[key]["related_locations"]:
                    grouped[key]["related_locations"].append(loc)

        for bug in fres.get("bug_issues") or []:
            rule = str(bug.get("rule") or "BUG").strip()
            msg = str(bug.get("message") or "").strip()
            key = ("bug", f"{rule.lower()}::{msg.lower()[:80]}")
            loc = {"file": fpath, "line": bug.get("line", 1)}
            if key not in grouped:
                grouped[key] = {
                    "kind": "bug",
                    "title": rule,
                    "rule": rule,
                    "severity": "MEDIUM",
                    "primary_file": fpath,
                    "line": loc["line"],
                    "description": msg,
                    "related_locations": [loc],
                }
            else:
                if loc not in grouped[key]["related_locations"]:
                    grouped[key]["related_locations"].append(loc)

    findings = list(grouped.values())
    findings.sort(key=lambda f: (SEVERITY_ORDER.get(f["severity"], 99), f["primary_file"], int(f.get("line") or 0)))
    return findings


def run_integration_check(
    repo_root: str | Path,
    patches: List[Dict[str, str]],
    timeout_seconds: int = 30,
) -> Dict[str, Any]:
    """
    Apply all accepted patches in an isolated scratch copy of `repo_root`,
    detect conflicts, and run the repo's own pytest suite if present.
    """
    root = Path(repo_root).resolve()
    applied: List[str] = []
    conflicts: List[Dict[str, str]] = []

    with tempfile.TemporaryDirectory(prefix="cg_integ_") as tmpdir:
        scratch = Path(tmpdir) / "repo"
        shutil.copytree(
            root,
            scratch,
            ignore=shutil.ignore_patterns(".git", "node_modules", "venv", ".venv", "__pycache__"),
        )

        seen_paths: set[str] = set()
        for p in patches:
            rel = str(p.get("path") or p.get("relpath") or "").replace("\\", "/").lstrip("/")
            code = p.get("patched_code")
            if not rel or code is None:
                continue
            if rel in seen_paths:
                conflicts.append({"path": rel, "reason": "Multiple patches target the same file."})
                continue
            seen_paths.add(rel)
            dst = (scratch / rel).resolve()
            try:
                dst.relative_to(scratch.resolve())
            except ValueError:
                conflicts.append({"path": rel, "reason": "Path escapes repository root."})
                continue
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_text(code, encoding="utf-8")
            applied.append(rel)

        # Check if repo has tests
        has_tests = any(scratch.rglob("test_*.py")) or any(scratch.rglob("*_test.py"))
        tests_passed: Optional[bool] = None
        output = ""
        executed_in_sandbox = False
        sandbox_backend_name = "none"
        if has_tests and not conflicts:
            rel_files = [
                p.relative_to(scratch).as_posix()
                for p in scratch.rglob("*")
                if p.is_file()
                and not any(
                    part in {".git", "node_modules", "venv", ".venv", "__pycache__", ".pytest_cache"}
                    for part in p.parts
                )
            ]
            if rel_files:
                from src.sandbox.backends import SandboxSpec, select_sandbox_backend

                target_rel = next(
                    (r for r in rel_files if r.endswith(".py") and not Path(r).name.startswith("test_")),
                    rel_files[0],
                )
                spec = SandboxSpec(
                    source_filepath=str((scratch / target_rel).resolve()),
                    test_code="",
                    sandbox_filename="__REPO_PYTEST__",
                    repo_root=str(scratch),
                    target_relpath=target_rel,
                    dependency_files=[r for r in rel_files if r != target_rel],
                    timeout_seconds=timeout_seconds,
                )
                backend = select_sandbox_backend()
                sandbox_backend_name = backend.name
                sbx_res = backend.run(spec)
                executed_in_sandbox = bool(sbx_res.executed_in_container)
                if sbx_res.status == "PASSED":
                    tests_passed = True
                elif sbx_res.is_infra_error or sbx_res.status == "SKIPPED":
                    tests_passed = None
                else:
                    tests_passed = False
                output = "\n".join(
                    part for part in (sbx_res.stdout, sbx_res.stderr, sbx_res.error_traceback) if part
                ).strip()[:2000]

        return {
            "applied": applied,
            "conflicts": conflicts,
            "has_tests": has_tests,
            "tests_passed": tests_passed,
            "executed_in_sandbox": executed_in_sandbox,
            "sandbox_backend": sandbox_backend_name,
            "output": output,
        }


class RepoAnalyzer:
    """
    Bounded parallel orchestrator running the per-file LangGraph pipeline
    with shared semaphores, global budget, caching, and static-only fallback.
    """

    def __init__(
        self,
        job_store: Optional[JobStore] = None,
        pipeline_runner: Optional[Callable[..., Dict[str, Any]]] = None,
    ) -> None:
        self.settings = get_settings()
        self.job_store = job_store or JobStore()
        self._pipeline_runner = pipeline_runner
        self.llm_semaphore = threading.Semaphore(max(1, self.settings.global_llm_concurrency))
        self.sandbox_semaphore = threading.Semaphore(max(1, self.settings.global_sandbox_concurrency))

    def _run_one_file(
        self,
        entry: Dict[str, Any],
        repo_id: str,
        tenant_id: str,
        commit_sha: Optional[str],
        context_service: RepositoryContextService,
        budget: GlobalJobBudget,
        job_id: str,
        pipeline_version: str,
        use_cache: bool = True,
    ) -> Dict[str, Any]:
        abspath = entry["abspath"]
        relpath = entry["relpath"]

        if self.job_store.is_cancelled(job_id):
            return {
                "filepath": relpath,
                "name": os.path.basename(relpath),
                "path": relpath,
                "analysis_mode": "cancelled",
                "context_status": "unavailable",
                "sandbox_status": "skipped",
                "fix_status": "no_fix_proposed",
                "security_issues": [],
                "bug_issues": [],
                "cached": False,
            }

        file_hash = _compute_file_hash(Path(abspath))
        cache_key = hashlib.sha256(
            f"{tenant_id}|{repo_id}|{file_hash}|{commit_sha or 'head'}|{pipeline_version}".encode("utf-8")
        ).hexdigest()

        if use_cache:
            cached = self.job_store.get_cached_file_result(cache_key)
            if cached is not None:
                cached_copy = dict(cached)
                cached_copy["cached"] = True
                cached_copy["path"] = relpath
                cached_copy["filepath"] = relpath
                self.job_store.append_event(job_id, tenant_id, {
                    "event_type": "pipeline_finished",
                    "run_id": f"cache_{uuid.uuid4().hex[:8]}",
                    "job_id": job_id,
                    "tenant_id": tenant_id,
                    "file": relpath,
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                    "summary": "Loaded cached analysis result",
                    "metadata": {"cached": True, "analysis_mode": cached_copy.get("analysis_mode", "langgraph")},
                })
                return cached_copy

        exhausted = budget.is_exhausted()
        if exhausted:
            res = _static_only_scan(abspath, relpath)
            res["static_only_reason"] = exhausted
            self.job_store.append_event(job_id, tenant_id, {
                "event_type": "static_fallback",
                "run_id": f"static_{uuid.uuid4().hex[:8]}",
                "job_id": job_id,
                "tenant_id": tenant_id,
                "file": relpath,
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "reason": exhausted,
                "summary": f"Static-only fallback: {exhausted}",
                "metadata": {"analysis_mode": "static-only", "static_only_reason": exhausted},
            })
            return res

        runner_fn = self._pipeline_runner
        if runner_fn is None:
            from graph import run_pipeline
            runner_fn = run_pipeline

        # Run LangGraph pipeline under shared LLM semaphore & active-compute per-file timeout
        # (excluding time spent sleeping on provider Retry-After backoffs).
        from src.agents.llm_client import get_throttle_wait_seconds

        file_run_id = f"run_{uuid.uuid4().hex[:12]}"

        def _persist_event(ev: Dict[str, Any]) -> None:
            try:
                self.job_store.append_event(job_id, tenant_id, ev)
            except Exception as ev_err:
                logger.debug("Failed to persist job event: %s", ev_err)

        sig_params = inspect.signature(runner_fn).parameters
        accepts_events = "event_callback" in sig_params or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in sig_params.values()
        )
        runner_kwargs: Dict[str, Any] = {}
        if accepts_events:
            runner_kwargs = {
                "event_callback": _persist_event,
                "run_id": file_run_id,
                "job_id": job_id,
                "display_filepath": relpath,
            }

        with self.llm_semaphore:
            ex = concurrent.futures.ThreadPoolExecutor(max_workers=1)
            file_start = time.monotonic()
            file_wait_base = get_throttle_wait_seconds()
            fut = ex.submit(
                runner_fn,
                abspath,
                None,
                repo_id,
                tenant_id,
                context_service,
                **runner_kwargs,
            )
            try:
                active_limit = max(0.01, float(self.settings.per_file_timeout_seconds))
                hard_ceiling = active_limit + max(float(self.settings.job_wall_clock_seconds), 600.0)
                while True:
                    wall_used = time.monotonic() - file_start
                    wait_used = max(0.0, get_throttle_wait_seconds() - file_wait_base)
                    active_used = max(0.0, wall_used - wait_used)
                    slice_timeout = min(2.0, max(0.01, active_limit - active_used))
                    try:
                        raw = fut.result(timeout=slice_timeout)
                        break
                    except concurrent.futures.TimeoutError:
                        wall_used = time.monotonic() - file_start
                        wait_used = max(0.0, get_throttle_wait_seconds() - file_wait_base)
                        active_used = max(0.0, wall_used - wait_used)
                        if active_used + 1e-3 >= active_limit or wall_used >= hard_ceiling:
                            raise
                ex.shutdown(wait=False)
            except concurrent.futures.TimeoutError:
                ex.shutdown(wait=False)
                res = _static_only_scan(abspath, relpath)
                reason = f"per_file_timeout ({self.settings.per_file_timeout_seconds}s)"
                res["static_only_reason"] = reason
                _persist_event({
                    "event_type": "static_fallback",
                    "run_id": file_run_id,
                    "job_id": job_id,
                    "tenant_id": tenant_id,
                    "file": relpath,
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                    "reason": reason,
                    "summary": f"Static-only fallback: {reason}",
                    "metadata": {"analysis_mode": "static-only", "static_only_reason": reason},
                })
                return res
            except Exception as err:
                ex.shutdown(wait=False)
                if type(err).__name__ == "GroqAuthError":
                    raise
                logger.warning("Pipeline failed for %s: %s", relpath, err)
                res = _static_only_scan(abspath, relpath)
                reason = f"pipeline_error: {err}"
                res["static_only_reason"] = reason
                _persist_event({
                    "event_type": "static_fallback",
                    "run_id": file_run_id,
                    "job_id": job_id,
                    "tenant_id": tenant_id,
                    "file": relpath,
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                    "reason": reason,
                    "summary": f"Static-only fallback: {reason}",
                    "metadata": {"analysis_mode": "static-only", "static_only_reason": reason},
                })
                return res

        budget.consume_llm_calls(int(raw.get("llm_calls_used", 0) or 0))
        content = Path(abspath).read_text(encoding="utf-8", errors="ignore")

        sec_vulns = (
            (raw.get("security_response") or {})
            .get("details", {})
            .get("scorecard", {})
            .get("vulnerabilities", [])
        )
        security_issues = [
            {
                "title": v.get("title", "Security Issue"),
                "rule": v.get("owasp_category", v.get("rule", "")),
                "severity": v.get("severity", "MEDIUM"),
                "line": v.get("line_number", v.get("line", 1)),
                "description": v.get("description", ""),
                "remediation": v.get("remediation", ""),
            }
            for v in sec_vulns
        ]
        agent_resp = raw.get("agent_response") or {}
        proposed_fixes = list(raw.get("proposed_fix") or [])
        bug_issues = []
        if (agent_resp.get("details") or {}).get("bug_detected") or proposed_fixes:
            bug_issues.append({
                "rule": "LLM_BUG_DETECTION",
                "line": (proposed_fixes[0].get("line_start", 1) if proposed_fixes else 1),
                "message": agent_resp.get("summary", "Bug detected"),
            })

        formatted = {
            "id": f"file-{repo_id}-{hashlib.md5(relpath.encode()).hexdigest()[:8]}",
            "filepath": relpath,
            "name": os.path.basename(relpath),
            "path": relpath,
            "language": "python" if relpath.endswith(".py") else os.path.splitext(relpath)[1].lstrip("."),
            "analysis_mode": "langgraph",
            "context_status": raw.get("context_status", "unavailable"),
            "context_reason": raw.get("context_reason", ""),
            "review_status": raw.get("review_status") or (raw.get("review") or {}).get("review_status", "unreviewed"),
            "sandbox_status": raw.get("sandbox_status", "skipped"),
            "sandbox_reason": raw.get("sandbox_reason", ""),
            "exit_reason": raw.get("exit_reason", ""),
            "fix_status": raw.get("fix_status", "no_fix_proposed"),
            "patch_status": raw.get("patch_status", "no_fix_proposed"),
            "patch_error": raw.get("patch_error"),
            "review_approved": bool((raw.get("review") or {}).get("approved", False)),
            "pipeline_status": raw.get("pipeline_status", "completed"),
            "root_cause_file": (agent_resp.get("details") or {}).get("root_cause_file") or relpath,
            "proposed_fix": raw.get("patched_code") or content,
            "proposed_fixes": proposed_fixes,
            "patched_code": raw.get("patched_code"),
            "original_code": content,
            "has_security_risk": bool(security_issues),
            "has_bug": bool(bug_issues),
            "security_issues": security_issues,
            "bug_issues": bug_issues,
            "agent_response": agent_resp,
            "review": raw.get("review") or {},
            "security_response": raw.get("security_response") or {},
            "security_diff": raw.get("security_diff") or {},
            "test_generation": raw.get("test_generation") or {},
            "test_analysis": raw.get("test_analysis") or {},
            "test_attempts": int(raw.get("test_attempts", 0) or 0),
            "repair_attempts": int(raw.get("repair_attempts", 0) or 0),
            "sandbox_results": raw.get("sandbox_results") or raw.get("sandbox_results_original") or {},
            "sandbox_results_original": raw.get("sandbox_results_original") or {},
            "sandbox_results_patched": raw.get("sandbox_results_patched") or {},
            "errors": list(raw.get("errors") or []),
            "llm_calls_used": int(raw.get("llm_calls_used", 0) or 0),
            "wall_clock_seconds": float(raw.get("wall_clock_seconds", 0.0) or 0.0),
            "throttle_wait_seconds": float(raw.get("throttle_wait_seconds", 0.0) or 0.0),
            "active_elapsed_seconds": float(raw.get("active_elapsed_seconds", 0.0) or 0.0),
            "cached": False,
        }
        if use_cache:
            self.job_store.set_cached_file_result(cache_key, formatted)
        return formatted

    def analyze_directory(
        self,
        repo_root: str | Path,
        repo_id: str,
        tenant_id: str = "default",
        candidate_relpaths: Optional[Sequence[str]] = None,
        max_files: Optional[int] = None,
        commit_sha: Optional[str] = None,
        collection: Any | None = None,
        job_id: Optional[str] = None,
        run_integration: bool = False,
        use_cache: bool = True,
    ) -> Dict[str, Any]:
        """Run full orchestrated analysis over `repo_root`."""
        jid = job_id or f"job_{uuid.uuid4().hex[:12]}"
        selected, skipped = select_and_prioritize_files(
            repo_root=repo_root,
            candidate_relpaths=candidate_relpaths,
            max_files=max_files,
        )

        existing = self.job_store.get_job(jid)
        if existing is None:
            self.job_store.create_job(jid, repo_id=repo_id, tenant_id=tenant_id, total_files=len(selected))
        self.job_store.update_job_status(jid, "running", total_files=len(selected))

        eff_collection = collection
        if eff_collection is None and self._pipeline_runner is None:
            try:
                from src.indexing.repo_manager import RepositoryManager
                from src.indexing.vector_store import get_collection, make_repo_collection_name

                mgr = RepositoryManager()
                wait_for_index = self.settings.index_wait_policy == "wait"
                mgr.ensure_indexed(
                    tenant_id=tenant_id,
                    repo_id=repo_id,
                    local_path=str(repo_root),
                    background=not wait_for_index,
                )
                wait_limit = (
                    self.settings.index_wait_timeout_seconds
                    if wait_for_index
                    else min(float(self.settings.index_wait_timeout_seconds), 10.0)
                )
                mgr.wait_for_index(tenant_id, repo_id, timeout=wait_limit)
                rec = mgr.get_repo(tenant_id, repo_id)
                if rec and rec.get("index_status") == "ready":
                    col_name = make_repo_collection_name(tenant_id, repo_id)
                    eff_collection = get_collection(
                        name=col_name,
                        tenant_id=tenant_id,
                        repo_id=repo_id,
                    )
            except Exception as idx_err:
                logger.debug("Repo pre-index skipped for repo=%s: %s", repo_id, idx_err)

        fallback_retriever = None
        if eff_collection is None and self._pipeline_runner is None and selected:
            try:
                from src.indexing.chunker import chunk_file
                from src.retrieval.retriever import HybridRetriever

                fallback_chunks = []
                for entry in selected[:25]:
                    ep = entry.get("abspath")
                    if not ep or not os.path.isfile(ep):
                        continue
                    cs = chunk_file(ep)
                    relp = entry.get("relpath") or ep
                    for c in cs:
                        c.file_path = relp
                    fallback_chunks.extend(cs)
                    if len(fallback_chunks) >= 400:
                        break
                if fallback_chunks:
                    fallback_retriever = HybridRetriever(chunks=fallback_chunks, repo_id=repo_id)
            except Exception as ret_err:
                logger.debug("Fallback BM25 retriever skipped for repo=%s: %s", repo_id, ret_err)

        ctx_svc = RepositoryContextService(
            repo_id=repo_id,
            repo_root=repo_root,
            retriever=fallback_retriever,
            collection=eff_collection,
            commit_sha=commit_sha,
            tenant_id=tenant_id,
        )
        budget = GlobalJobBudget(
            max_llm_calls=self.settings.job_llm_budget,
            max_wall_clock_seconds=self.settings.job_wall_clock_seconds,
        )

        file_results: List[Dict[str, Any]] = []
        max_workers = max(1, min(self.settings.max_parallel_files, len(selected) or 1))
        eff_version = compute_effective_pipeline_version()

        with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
            future_to_entry = {
                pool.submit(
                    self._run_one_file,
                    entry,
                    repo_id,
                    tenant_id,
                    commit_sha,
                    ctx_svc,
                    budget,
                    jid,
                    eff_version,
                    use_cache,
                ): entry
                for entry in selected
            }
            try:
                for fut in concurrent.futures.as_completed(future_to_entry):
                    res = fut.result()
                    file_results.append(res)
                    self.job_store.append_partial_result(jid, res)
            except Exception as err:
                for pending in future_to_entry:
                    pending.cancel()
                if type(err).__name__ == "GroqAuthError":
                    self.job_store.update_job_status(jid, "failed")
                    raise
                raise

        priority_idx = {entry["relpath"]: idx for idx, entry in enumerate(selected)}
        file_results.sort(
            key=lambda r: (
                0 if (r.get("patch_status") == "applied" or r.get("has_security_risk") or r.get("has_bug")) else 1,
                priority_idx.get(str(r.get("path") or r.get("filepath") or ""), 9999),
            )
        )

        deduped = dedupe_and_sort_findings(file_results)
        analyzed_count = sum(1 for r in file_results if r.get("analysis_mode") == "langgraph" and not r.get("cached"))
        cached_count = sum(1 for r in file_results if r.get("cached"))
        static_count = sum(1 for r in file_results if r.get("analysis_mode") == "static-only")

        integration_result = None
        if run_integration:
            patches = [
                {"path": r["path"], "patched_code": r["patched_code"]}
                for r in file_results
                if r.get("patched_code")
            ]
            if patches:
                integration_result = run_integration_check(repo_root, patches)

        final_status = "cancelled" if self.job_store.is_cancelled(jid) else "completed"
        timing = budget.timing_snapshot()
        report = {
            "status": "success" if final_status == "completed" else final_status,
            "job_id": jid,
            "repo_id": repo_id,
            "tenant_id": tenant_id,
            "files_analyzed": len(file_results),
            "files": file_results,
            "skipped_files": skipped,
            "findings": deduped,
            "coverage": {
                "total_selected": len(selected),
                "analyzed_langgraph": analyzed_count,
                "cached": cached_count,
                "static_only": static_count,
                "skipped": len(skipped),
            },
            "budget": {
                "llm_calls_used": budget.llm_calls_used,
                "max_llm_calls": budget.max_llm_calls,
                "elapsed_seconds": timing["active_compute_seconds"],
                "active_compute_seconds": timing["active_compute_seconds"],
                "throttle_wait_seconds": timing["throttle_wait_seconds"],
                "wall_clock_seconds": timing["wall_clock_seconds"],
                "max_wall_clock_seconds": budget.max_wall_clock_seconds,
            },
            "integration_check": integration_result,
        }
        self.job_store.update_job_status(jid, final_status, final_report=report)
        return report
