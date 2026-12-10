"""
Full Repair-and-Verify LangGraph Pipeline:
Detect (structured fix + patch) -> Review (line/AST/signature) -> Security (original + patched diff)
-> Test Generation (original-only) -> Dual Docker Sandbox (original + patched) -> Analyze Results -> END

Bounded loops:
  1. Review loop: detect <-> review (MAX_ATTEMPTS = 3 per repair pass)
  2. Test refinement loop: analyze_results -> generate_tests (MAX_TEST_ATTEMPTS = 2, broken_test only)
  3. Repair loop: analyze_results -> prepare_repair -> detect (MAX_REPAIR_ATTEMPTS = 2, fix_regression/fix_insufficient)
  Global budget: MAX_LLM_CALLS and MAX_WALL_CLOCK_SECONDS stop all loops cleanly.
"""

from __future__ import annotations

from datetime import datetime, timezone
import logging
import os
import shutil
import tempfile
import time
import uuid
from typing import Any, Callable, Optional, TypedDict, cast
from langgraph.graph import END, StateGraph

from src.agents import test_generation
from src.agents.bug_detection import analyze_and_explain
from src.agents.review_agent import review_bug_detection_output
from src.agents.security_auditor import audit_file, diff_security_scorecards
from src.config.settings import get_settings
from src.context.repository_context import ContextBundle, RepositoryContextService
from src.telemetry.tracer import trace_span

logger = logging.getLogger("ai_engineer.pipeline")

_SETTINGS = get_settings()
MAX_ATTEMPTS = 3
MAX_TEST_ATTEMPTS = 2
MAX_REPAIR_ATTEMPTS = 2
MAX_LLM_CALLS = _SETTINGS.max_pipeline_llm_calls
MAX_WALL_CLOCK_SECONDS = _SETTINGS.max_pipeline_wall_clock_seconds


class PipelineState(TypedDict):
    filepath: str
    repo_id: Optional[str]
    tenant_id: Optional[str]
    preferred_model: Optional[str]
    context_bundle: dict
    context_prefix: str
    dependency_files: list[str]
    context_status: str
    context_reason: str
    agent_response: dict
    review: dict
    review_status: str
    security_response: dict
    security_diff: dict
    proposed_fix: list[dict]
    patched_code: Optional[str]
    patched_filepath: Optional[str]
    _temp_patch_dir: Optional[str]
    patch_status: str
    patch_error: Optional[str]
    attempts: int
    test_generation: dict
    sandbox_results: dict
    sandbox_results_original: dict
    sandbox_results_patched: dict
    sandbox_status: str
    sandbox_reason: str
    test_analysis: dict
    test_attempts: int
    repair_attempts: int
    repair_feedback: Optional[str]
    llm_calls_used: int
    pipeline_start_time: float
    throttle_wait_baseline: float
    throttle_wait_seconds: float
    active_elapsed_seconds: float
    wall_clock_seconds: float
    _reviewed_patch_cache: dict[str, dict]
    _cached_orig_security: dict
    fix_status: str
    pipeline_status: str
    exit_reason: str
    errors: list[str]


def build_initial_state(
    filepath: str,
    repo_id: str | None = None,
    tenant_id: str | None = None,
    preferred_model: str | None = None,
) -> PipelineState:
    """Creates a complete initial PipelineState shared by REST, WebSocket, and GitHub callers."""
    from src.agents.llm_client import get_throttle_wait_seconds

    return {
        "filepath": filepath,
        "repo_id": repo_id,
        "tenant_id": tenant_id or "default",
        "preferred_model": preferred_model,
        "context_bundle": {},
        "context_prefix": "",
        "dependency_files": [],
        "context_status": "unavailable",
        "context_reason": "",
        "agent_response": {},
        "review": {},
        "review_status": "unreviewed",
        "security_response": {},
        "security_diff": {},
        "proposed_fix": [],
        "patched_code": None,
        "patched_filepath": None,
        "_temp_patch_dir": None,
        "patch_status": "no_fix_proposed",
        "patch_error": None,
        "attempts": 0,
        "test_generation": {},
        "sandbox_results": {},
        "sandbox_results_original": {},
        "sandbox_results_patched": {},
        "sandbox_status": "skipped",
        "sandbox_reason": "",
        "test_analysis": {},
        "test_attempts": 0,
        "repair_attempts": 0,
        "repair_feedback": None,
        "llm_calls_used": 0,
        "pipeline_start_time": time.monotonic(),
        "throttle_wait_baseline": get_throttle_wait_seconds(),
        "throttle_wait_seconds": 0.0,
        "active_elapsed_seconds": 0.0,
        "wall_clock_seconds": 0.0,
        "_reviewed_patch_cache": {},
        "_cached_orig_security": {},
        "fix_status": "no_fix_proposed",
        "pipeline_status": "in_progress",
        "exit_reason": "in_progress",
        "errors": [],
    }


def _pipeline_timing(state: PipelineState) -> tuple[float, float, float]:
    """Return `(wall_clock_seconds, throttle_wait_seconds, active_compute_seconds)`."""
    from src.agents.llm_client import get_throttle_wait_seconds

    wall_elapsed = max(0.0, time.monotonic() - float(state.get("pipeline_start_time", time.monotonic())))
    baseline = float(state.get("throttle_wait_baseline", 0.0))
    wait_elapsed = max(0.0, get_throttle_wait_seconds() - baseline)
    active_elapsed = max(0.0, wall_elapsed - wait_elapsed)
    return round(wall_elapsed, 3), round(wait_elapsed, 3), round(active_elapsed, 3)


def _budget_exceeded_reason(state: PipelineState) -> str | None:
    eff_settings = get_settings()
    eff_max_llm = MAX_LLM_CALLS if MAX_LLM_CALLS != _SETTINGS.max_pipeline_llm_calls else eff_settings.max_pipeline_llm_calls
    eff_max_wc = MAX_WALL_CLOCK_SECONDS if MAX_WALL_CLOCK_SECONDS != _SETTINGS.max_pipeline_wall_clock_seconds else eff_settings.max_pipeline_wall_clock_seconds

    if int(state.get("llm_calls_used", 0)) >= eff_max_llm:
        return "llm_budget_exceeded"
    _wall, _wait, active_elapsed = _pipeline_timing(state)
    if active_elapsed >= eff_max_wc:
        return "wall_clock_budget_exceeded"
    return None


def _cleanup_temp_patch_dir(temp_dir: str | None) -> None:
    if temp_dir and os.path.exists(temp_dir):
        shutil.rmtree(temp_dir, ignore_errors=True)


def _materialize_patched_file(orig_filepath: str, patched_code: str, existing_dir: str | None) -> tuple[str, str]:
    """Writes `patched_code` to an isolated server temp directory, never modifying `orig_filepath`."""
    _cleanup_temp_patch_dir(existing_dir)
    patch_dir = tempfile.mkdtemp(prefix="cg_patch_")
    filename = os.path.basename(orig_filepath) or "patched_target.py"
    patched_path = os.path.join(patch_dir, filename)
    with open(patched_path, "w", encoding="utf-8") as f:
        f.write(patched_code)
    return patch_dir, patched_path


def context_node(state: PipelineState, context_service: RepositoryContextService | None = None) -> dict:
    """
    Resolves local imports and retrieves semantic neighbors for `filepath`,
    populating `context_bundle`, `context_prefix`, `dependency_files`, `context_status`.
    Never crashes if the index/retriever is unavailable; falls back to single-file mode.
    """
    filepath = state["filepath"]
    repo_id = state.get("repo_id") or "default"
    tenant_id = state.get("tenant_id") or "default"

    if _budget_exceeded_reason(state):
        return {
            "context_bundle": {},
            "context_prefix": "",
            "dependency_files": [],
            "context_status": "unavailable",
            "context_reason": "Budget exceeded before context retrieval.",
        }

    with trace_span("agent_node:context", attributes={"filepath": filepath, "repo_id": repo_id}):
        try:
            svc = context_service or RepositoryContextService(
                repo_id=repo_id,
                tenant_id=tenant_id,
            )
            bundle = svc.build_context(filepath=filepath)
            prefix = bundle.format_prefix()
            logger.info(
                "[context_node] repo=%s file=%s status=%s imports=%d neighbors=%d",
                repo_id,
                filepath,
                bundle.status,
                len(bundle.resolved_imports),
                len(bundle.neighbors),
            )
            return {
                "context_bundle": bundle.model_dump(),
                "context_prefix": prefix,
                "dependency_files": list(bundle.dependency_files),
                "context_status": bundle.status,
                "context_reason": bundle.reason,
            }
        except Exception as err:
            logger.warning("[context_node] unavailable for %s: %s", filepath, err)
            return {
                "context_bundle": {},
                "context_prefix": "",
                "dependency_files": [],
                "context_status": "unavailable",
                "context_reason": f"Context resolution error: {err}",
            }


def detect_node(state: PipelineState) -> dict:
    attempt = state["attempts"] + 1
    filepath = state["filepath"]
    tracker = {"count": 0}

    feedback_parts: list[str] = []
    if state.get("repair_feedback"):
        feedback_parts.append(f"Sandbox repair feedback:\n{state['repair_feedback']}")
    prev_review = state.get("review") or {}
    if attempt > 1 and prev_review.get("issues"):
        feedback_parts.append("Prior review issues:\n- " + "\n- ".join(str(x) for x in prev_review["issues"]))
    feedback = "\n\n".join(feedback_parts) if feedback_parts else None

    with trace_span("agent_node:bug_detection", attributes={"filepath": filepath, "attempt": attempt}) as span:
        print(f"[detect_node] attempt {attempt} (repair {state.get('repair_attempts', 0)}): analyzing {filepath}")
        import inspect
        detect_kwargs: dict[str, Any] = {"feedback": feedback, "llm_call_tracker": tracker}
        _se = getattr(analyze_and_explain, "side_effect", None)
        _inspect_fn = _se if callable(_se) else analyze_and_explain
        sig_params = inspect.signature(_inspect_fn).parameters
        if state.get("context_prefix") and ("context_prefix" in sig_params or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig_params.values())):
            detect_kwargs["context_prefix"] = state["context_prefix"]
        if state.get("context_bundle") and ("context_bundle" in sig_params or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig_params.values())):
            detect_kwargs["context_bundle"] = state["context_bundle"]
        if state.get("preferred_model") and ("preferred_model" in sig_params or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig_params.values())):
            detect_kwargs["preferred_model"] = state["preferred_model"]
        result = analyze_and_explain(filepath, **detect_kwargs)

        details = result.get("details") or {}
        proposed_fix = details.get("applied_fixes") or details.get("proposed_fixes") or []
        patched_code = details.get("patched_code")
        patch_status = details.get("patch_status") or "no_fix_proposed"
        patch_error = details.get("patch_error")
        root_cause_file = details.get("root_cause_file") or filepath
        root_cause_abspath = details.get("root_cause_abspath") or filepath

        temp_dir = state.get("_temp_patch_dir")
        patched_filepath: str | None = None
        if patch_status == "applied" and isinstance(patched_code, str):
            temp_dir, patched_filepath = _materialize_patched_file(root_cause_abspath, patched_code, temp_dir)
        else:
            _cleanup_temp_patch_dir(temp_dir)
            temp_dir = None

        det_mode = result.get("mode") or details.get("mode") or "llm"
        det_provider = details.get("llm_provider") or ("static" if det_mode == "deterministic_fallback" else "unknown")
        det_model = details.get("llm_model") or "none"
        print(
            f"[detect_node] patch_status={patch_status} mode={det_mode} "
            f"provider={det_provider} model={det_model} file={filepath}"
        )

        prompt_len = len(filepath) * 4
        comp_len = len(str(result)) // 3
        span.record_tokens(prompt_tokens=max(prompt_len, 100), completion_tokens=max(comp_len, 50), model="qwen2.5-coder:7b")
        return {
            "agent_response": result,
            "attempts": attempt,
            "proposed_fix": proposed_fix,
            "patched_code": patched_code,
            "patched_filepath": patched_filepath,
            "_temp_patch_dir": temp_dir,
            "patch_status": patch_status,
            "patch_error": patch_error,
            "llm_calls_used": int(state.get("llm_calls_used", 0)) + tracker["count"],
        }


def review_node(state: PipelineState) -> dict:
    import hashlib

    with trace_span("agent_node:code_reviewer", attributes={"filepath": state.get("filepath")}) as span:
        print("[review_node] reviewing bug detection output and materialized patch")
        patched_code = state.get("patched_code")
        patch_status = state.get("patch_status")
        patch_cache = dict(state.get("_reviewed_patch_cache") or {})
        patch_hash: str | None = None
        if patch_status == "applied" and isinstance(patched_code, str) and patched_code.strip():
            patch_hash = hashlib.sha256(patched_code.encode("utf-8", errors="ignore")).hexdigest()

        cached_rev = patch_cache.get(patch_hash) if patch_hash else None

        review_kwargs: dict[str, Any] = {
            "filepath": state.get("filepath"),
            "patched_code": patched_code,
            "patch_status": patch_status,
            "patch_error": state.get("patch_error"),
            "cached_llm_review": cached_rev,
        }
        if state.get("context_bundle"):
            review_kwargs["context_bundle"] = state["context_bundle"]
        if state.get("context_prefix"):
            review_kwargs["context_prefix"] = state["context_prefix"]
        review = review_bug_detection_output(state["agent_response"], **review_kwargs)
        review_status = review.get("review_status") or ("approved" if review.get("approved") else "rejected")
        review_model = review.get("review_model")
        # Fail closed defensively: an approval without a verified LLM response must never pass as approved.
        if review.get("approved") and (not review.get("llm_available") or not review_model):
            review["approved"] = False
            review["review_status"] = "unreviewed"
            review_status = "unreviewed"
            issues = list(review.get("issues") or [])
            issues.append("Approval missing verified LLM model provenance; failed closed as unreviewed.")
            review["issues"] = issues

        if patch_hash and review.get("llm_available") and review.get("llm_review"):
            patch_cache[patch_hash] = {
                "llm_review": review["llm_review"],
                "review_model": review_model,
                "review_provider": review.get("review_provider"),
            }

        reused_note = " [reused]" if review.get("reused_cached_review") else ""
        if review.get("approved"):
            print(f"[review_node] approved (model={review_model}){reused_note}")
        else:
            print(f"[review_node] {review_status}{reused_note}: {review.get('issues')}")
        span.record_tokens(prompt_tokens=150, completion_tokens=80, model=str(review_model or "unreviewed"))
        llm_inc = 1 if (review.get("llm_available") and not review.get("reused_cached_review")) else 0
        return {
            "review": review,
            "review_status": review_status,
            "_reviewed_patch_cache": patch_cache,
            "llm_calls_used": int(state.get("llm_calls_used", 0)) + llm_inc,
        }


def security_node(state: PipelineState) -> dict:
    filepath = state["filepath"]
    with trace_span("agent_node:security_auditor", attributes={"filepath": filepath}) as span:
        print(f"[security_node] running SAST security audit on original {filepath}")
        sec_kwargs: dict[str, Any] = {}
        if state.get("context_prefix"):
            sec_kwargs["context_prefix"] = state["context_prefix"]

        cached_orig = state.get("_cached_orig_security") or {}
        if cached_orig and isinstance(cached_orig, dict) and cached_orig.get("details"):
            orig_sec = cached_orig
            print("[security_node] reusing cached original-file security audit across repair pass")
        else:
            orig_sec = audit_file(filepath, skip_llm_if_ast_fail=True, **sec_kwargs)

        patched_sec = None
        if state.get("patch_status") == "applied" and state.get("patched_filepath"):
            print("[security_node] scanning materialized patched file (AST-only)")
            patched_sec = audit_file(state["patched_filepath"], use_llm=False, **sec_kwargs)

        sec_diff = diff_security_scorecards(orig_sec, patched_sec)
        scorecard = orig_sec.get("details", {}).get("scorecard", {})
        status = scorecard.get("status", "PASS")
        score = scorecard.get("score", 100)
        print(
            f"[security_node] completed: OrigStatus={status}, Score={score}/100, "
            f"NewFindings={len(sec_diff.get('new_findings_introduced_by_patch', []))}"
        )
        span.record_tokens(prompt_tokens=200, completion_tokens=120, model="qwen2.5-coder:7b")
        return {
            "security_response": orig_sec,
            "security_diff": sec_diff,
            "_cached_orig_security": orig_sec,
        }


def generate_tests_node(state: PipelineState) -> dict:
    filepath = state["filepath"]
    errors = list(state.get("errors", []))
    prev_gen = dict(state.get("test_generation") or {})
    prev_analysis = state.get("test_analysis") or {}
    test_attempt = int(state.get("test_attempts", 0))

    # On a repair loop pass (after detect/review/security ran again), keep already-generated
    # original-source tests so we never regenerate or bias tests from the patched code.
    if test_attempt > 0 and prev_analysis.get("loop_target") != "generate_tests" and prev_gen.get("per_function"):
        print("[generate_tests_node] reusing original-source tests across repair pass (no duplicate generation)")
        return {}

    new_attempt = test_attempt + 1
    tracker = {"count": 0}

    with trace_span("agent_node:test_generation", attributes={"filepath": filepath, "test_attempt": new_attempt}) as span:
        if new_attempt == 1:
            print(f"[generate_tests_node] attempt {new_attempt}: generating pytest suites from ORIGINAL {filepath}")
            # INVARIANT: Never pass patched_code or proposed_fix to test generation.
            tg_kwargs: dict[str, Any] = {
                "filepath": filepath,
                "bug_context": None,
                "security_context": None,
                "llm_call_tracker": tracker,
            }
            if state.get("context_prefix"):
                tg_kwargs["context_prefix"] = state["context_prefix"]
            gen_res = test_generation.generate_test_suite_for_file(**tg_kwargs)
        else:
            per_function = dict(prev_gen.get("per_function") or {})
            function_code = prev_gen.get("function_code") or {}
            generation_errors = dict(prev_gen.get("generation_errors") or {})
            prev_sandbox_per_func = (state.get("sandbox_results_original") or {}).get("per_function") or {}
            refinable = list(prev_analysis.get("refinable_functions") or [])

            print(f"[generate_tests_node] attempt {new_attempt}: refining {len(refinable)} broken test(s)")
            import inspect

            _ref_se = getattr(test_generation.refine_failing_tests, "side_effect", None)
            _ref_fn = _ref_se if callable(_ref_se) else test_generation.refine_failing_tests
            try:
                _ref_params = inspect.signature(_ref_fn).parameters
                _ref_takes_fp = "filepath" in _ref_params or any(
                    p.kind == inspect.Parameter.VAR_KEYWORD for p in _ref_params.values()
                )
            except Exception:
                _ref_takes_fp = False

            for func_name in refinable:
                failing_code = per_function.get(func_name, "")
                sres = prev_sandbox_per_func.get(func_name, {})
                if sres.get("status") == "PASSED":
                    sres = ((state.get("sandbox_results_patched") or {}).get("per_function") or {}).get(func_name, sres)
                tb_parts = [
                    str(sres.get("error_traceback") or "").strip(),
                    str(sres.get("stderr") or "").strip(),
                    str(sres.get("stdout") or "").strip()[-1200:],
                ]
                tb = "\n".join(p for p in tb_parts if p) or "Test setup/syntax failure"
                refine_kwargs: dict[str, Any] = {
                    "func_code": function_code.get(func_name, ""),
                    "func_name": func_name,
                    "failing_test_code": failing_code,
                    "error_traceback": tb,
                    "llm_call_tracker": tracker,
                    "context_notes": state.get("context_prefix", ""),
                }
                if _ref_takes_fp:
                    refine_kwargs["filepath"] = filepath
                refined = test_generation.refine_failing_tests(**refine_kwargs)
                is_valid, err_msg = test_generation.validate_generated_test_code(refined)
                per_function[func_name] = refined
                if not is_valid:
                    generation_errors[func_name] = err_msg or "Refinement produced invalid test code."
                else:
                    generation_errors.pop(func_name, None)

            gen_status = (
                "ERROR"
                if len(generation_errors) == len(per_function) and per_function
                else ("PARTIAL_ERROR" if generation_errors else "GENERATED")
            )
            gen_res = {
                **prev_gen,
                "status": gen_status,
                "per_function": per_function,
                "generation_errors": generation_errors,
                "refined_functions": refinable,
                "summary": test_generation._format_test_summary(per_function, prev_sandbox_per_func, generation_errors),
            }

        for key, err_val in (gen_res.get("generation_errors") or {}).items():
            msg = f"test_generation[{key}]: {err_val}"
            if msg not in errors:
                errors.append(msg)

        span.record_tokens(
            prompt_tokens=max(len(filepath) * 4, 120),
            completion_tokens=max(len(str(gen_res.get("per_function", {}))) // 4, 50),
            model="qwen2.5:7b",
        )
        return {
            "test_generation": gen_res,
            "test_attempts": new_attempt,
            "llm_calls_used": int(state.get("llm_calls_used", 0)) + tracker["count"],
            "errors": errors,
        }


def _skipped_sandbox_payload() -> dict[str, Any]:
    return {
        "status": "SKIPPED",
        "exit_code": 0,
        "passed_count": 0,
        "failed_count": 0,
        "duration": 0.0,
        "stdout": "",
        "stderr": "",
        "error_traceback": None,
        "executed_in_container": False,
        "cleanup_verified": True,
        "per_function": {},
    }


def sandbox_execute_node(state: PipelineState) -> dict:
    filepath = state["filepath"]
    test_gen = state.get("test_generation") or {}
    errors = list(state.get("errors", []))
    patch_status = state.get("patch_status", "no_fix_proposed")
    patched_filepath = state.get("patched_filepath")

    with trace_span("agent_node:docker_sandbox", attributes={"filepath": filepath, "test_attempt": state.get("test_attempts", 1)}) as span:
        per_function = test_gen.get("per_function") or {}
        gen_errors = test_gen.get("generation_errors") or {}
        dep_files = list(state.get("dependency_files") or [])
        ctx_bundle = state.get("context_bundle") or {}
        target_relpath = ctx_bundle.get("target_filepath") if isinstance(ctx_bundle, dict) else None

        sb_ctx_kwargs: dict[str, Any] = {}
        if dep_files:
            from pathlib import Path as _Path
            from src.context.repository_context import _infer_repo_root, _norm_path

            bundle_root = ctx_bundle.get("repo_root") if isinstance(ctx_bundle, dict) else None
            if bundle_root and _Path(str(bundle_root)).is_dir():
                eff_repo_root = _Path(str(bundle_root))
            else:
                inferred = _infer_repo_root(filepath)
                sample_dep = _norm_path(dep_files[0])
                eff_repo_root = (
                    inferred
                    if (inferred / sample_dep).is_file()
                    else _Path(filepath).resolve().parent
                )
            sb_ctx_kwargs["dependency_files"] = dep_files
            sb_ctx_kwargs["repo_root"] = str(eff_repo_root)
            if target_relpath:
                sb_ctx_kwargs["target_relpath"] = target_relpath

        print(f"[sandbox_execute_node] running sandbox 1 (original) for {filepath}")
        orig_sandbox = test_generation.execute_generated_suites_in_sandbox(
            filepath, per_function, gen_errors, **sb_ctx_kwargs
        )

        if patch_status == "applied" and patched_filepath and os.path.exists(patched_filepath):
            print(f"[sandbox_execute_node] running sandbox 2 (patched) for {filepath}")
            details = (state.get("agent_response") or {}).get("details") or {}
            root_cause_file = details.get("root_cause_file")
            root_cause_abspath = details.get("root_cause_abspath")
            if root_cause_abspath and os.path.abspath(root_cause_abspath) != os.path.abspath(filepath) and state.get("patched_code"):
                # Cross-file fix: run target tests with patched dependency overridden in workspace
                from pathlib import Path as _Path
                from src.context.repository_context import _norm_path
                rel_override = _norm_path(str(root_cause_file or os.path.basename(root_cause_abspath)))
                # Strip repo_root prefix if root_cause_file was stored as an absolute/prefixed path
                if sb_ctx_kwargs.get("repo_root"):
                    try:
                        rel_override = _norm_path(str(_Path(root_cause_abspath).resolve().relative_to(_Path(sb_ctx_kwargs["repo_root"]).resolve())))
                    except Exception:
                        pass
                patched_kwargs = dict(sb_ctx_kwargs)
                patched_kwargs["file_overrides"] = {rel_override: state["patched_code"]}
                patched_sandbox = test_generation.execute_generated_suites_in_sandbox(
                    filepath,
                    per_function,
                    gen_errors,
                    **patched_kwargs,
                )
            else:
                patched_sandbox = test_generation.execute_generated_suites_in_sandbox(
                    patched_filepath,
                    per_function,
                    gen_errors,
                    sandbox_filename=os.path.basename(filepath),
                    **sb_ctx_kwargs,
                )
        else:
            patched_sandbox = _skipped_sandbox_payload()

        for label, sres in (("original", orig_sandbox), ("patched", patched_sandbox)):
            if sres.get("status") in ("ERROR", "TIMEOUT") and sres.get("stderr"):
                msg = f"sandbox({label}): {sres['stderr']}"
                if msg not in errors:
                    errors.append(msg)

        primary_sandbox = patched_sandbox if patch_status == "applied" else orig_sandbox
        span.record_tokens(prompt_tokens=50, completion_tokens=50, model="docker-sandbox")
        return {
            "sandbox_results_original": orig_sandbox,
            "sandbox_results_patched": patched_sandbox,
            "sandbox_results": primary_sandbox,
            "errors": errors,
        }


def analyze_test_results_node(state: PipelineState) -> dict:
    filepath = state["filepath"]
    test_gen = dict(state.get("test_generation") or {})
    orig_sandbox = dict(state.get("sandbox_results_original") or {})
    patch_sandbox = dict(state.get("sandbox_results_patched") or {})
    patch_status = state.get("patch_status", "no_fix_proposed")

    if not orig_sandbox:
        gen_status = test_gen.get("status", "ERROR")
        is_skipped = gen_status == "SKIPPED"
        orig_sandbox = {
            "status": "SKIPPED" if is_skipped else "ERROR",
            "exit_code": 0 if is_skipped else -1,
            "passed_count": 0,
            "failed_count": 0,
            "duration": 0.0,
            "stdout": "",
            "stderr": "" if is_skipped else (test_gen.get("summary") or "Test generation failed."),
            "error_traceback": None if is_skipped else (test_gen.get("summary") or "Test generation failed."),
            "executed_in_container": False,
            "cleanup_verified": True,
            "per_function": {},
        }
    if not patch_sandbox:
        patch_sandbox = _skipped_sandbox_payload()

    with trace_span("agent_node:test_result_analysis", attributes={"filepath": filepath}) as span:
        analysis = test_generation.analyze_dual_sandbox_results(
            filepath=filepath,
            test_generation_state=test_gen,
            sandbox_results_original=orig_sandbox,
            sandbox_results_patched=patch_sandbox if patch_status == "applied" else None,
            patch_status=patch_status,
            bug_context=state.get("agent_response"),
            security_context=state.get("security_response"),
            security_diff=state.get("security_diff"),
        )
        per_function = test_gen.get("per_function") or {}
        gen_errors = test_gen.get("generation_errors") or {}
        primary_sandbox = patch_sandbox if patch_status == "applied" else orig_sandbox
        test_gen["summary"] = test_generation._format_test_summary(
            per_function,
            primary_sandbox.get("per_function") or {},
            gen_errors,
        )

        review_approved = bool((state.get("review") or {}).get("approved", False))
        fix_status = analysis.get("fix_status", "unverified")
        classification = analysis.get("classification", analysis.get("verdict", "error"))
        loop_target = analysis.get("loop_target")

        # Enforce strict honesty: "verified" requires review approval, original FAIL -> patched PASS,
        # BOTH original and patched actually executed in sandbox, passed_count > 0, and zero new HIGH/CRITICAL security findings.
        both_executed = bool(orig_sandbox.get("executed_in_container")) and (
            patch_status != "applied" or bool(patch_sandbox.get("executed_in_container"))
        )
        is_infra_unavail = bool(orig_sandbox.get("is_infra_error")) or bool(patch_sandbox.get("is_infra_error"))

        if test_gen.get("status") == "SKIPPED" or (
            orig_sandbox.get("status") == "SKIPPED" and patch_sandbox.get("status") == "SKIPPED"
        ):
            sandbox_status = "skipped"
            sandbox_reason = test_gen.get("summary") or "Sandbox execution skipped."
        elif is_infra_unavail or (not orig_sandbox.get("executed_in_container") and orig_sandbox.get("status") == "ERROR"):
            sandbox_status = "unavailable"
            sandbox_reason = orig_sandbox.get("stderr") or patch_sandbox.get("stderr") or "Sandbox backend unavailable."
        elif classification == "dependency_unavailable":
            sandbox_status = "unavailable"
            sandbox_reason = analysis.get("summary") or "Required external module or dataset is unavailable in the isolated sandbox."
        elif fix_status == "verified" and both_executed and review_approved:
            sandbox_status = "verified"
            sandbox_reason = "Both original and patched executed in sandbox; patch verified."
        elif orig_sandbox.get("status") == "PASSED" and patch_status != "applied" and orig_sandbox.get("executed_in_container"):
            sandbox_status = "verified"
            sandbox_reason = "Original tests executed and passed in sandbox."
        elif (
            both_executed
            and orig_sandbox.get("status") == "PASSED"
            and patch_sandbox.get("status") == "PASSED"
            and (orig_sandbox.get("passed_count", 0) or 0) > 0
            and (patch_sandbox.get("passed_count", 0) or 0) > 0
            and fix_status != "rejected"
            and classification != "fix_security_regression"
        ):
            sandbox_status = "passed"
            sandbox_reason = analysis.get("summary") or "Both original and patched tests executed and passed in sandbox (no regression detected)."
        else:
            sandbox_status = "failed"
            sandbox_reason = analysis.get("summary") or "Sandbox verification did not pass."

        if sandbox_status != "verified" and fix_status == "verified":
            fix_status = "unverified"
            analysis["fix_status"] = "unverified"

        if not review_approved and fix_status == "verified":
            fix_status = "unverified"
            analysis["fix_status"] = "unverified"

        # Reduce confidence when sandbox is unavailable and a patch was proposed
        agent_resp = dict(state.get("agent_response") or {})
        if sandbox_status == "unavailable" and patch_status == "applied":
            cur_conf = agent_resp.get("confidence")
            agent_resp["confidence"] = min(float(cur_conf), 0.5) if cur_conf is not None else 0.5

        budget_reason = _budget_exceeded_reason(state)
        if budget_reason:
            exit_reason = budget_reason
        elif loop_target == "generate_tests" and int(state.get("test_attempts", 0)) >= MAX_TEST_ATTEMPTS:
            exit_reason = "test_cap_reached"
        elif loop_target == "detect" and int(state.get("repair_attempts", 0)) >= MAX_REPAIR_ATTEMPTS:
            exit_reason = "repair_cap_reached"
        elif not review_approved and int(state.get("attempts", 0)) >= MAX_ATTEMPTS and fix_status != "verified":
            exit_reason = "review_cap_reached"
        else:
            exit_reason = classification

        if review_approved and fix_status in ("verified", "no_regression", "no_fix_proposed") and classification in (
            "fix_verified",
            "fix_no_regression",
            "passed",
            "skipped",
        ):
            pipeline_status = "completed"
        else:
            pipeline_status = "completed_with_warnings"

        print(
            f"[analyze_test_results_node] classification={classification}, fix_status={fix_status}, "
            f"exit_reason={exit_reason}, pipeline_status={pipeline_status}"
        )
        span.record_tokens(prompt_tokens=60, completion_tokens=40, model="deterministic-classifier")
        wall_s, wait_s, active_s = _pipeline_timing(state)
        return {
            "agent_response": agent_resp,
            "test_generation": test_gen,
            "sandbox_results_original": orig_sandbox,
            "sandbox_results_patched": patch_sandbox,
            "sandbox_results": primary_sandbox,
            "sandbox_status": sandbox_status,
            "sandbox_reason": sandbox_reason,
            "test_analysis": analysis,
            "fix_status": fix_status,
            "repair_feedback": analysis.get("repair_feedback"),
            "pipeline_status": pipeline_status,
            "exit_reason": exit_reason,
            "wall_clock_seconds": wall_s,
            "throttle_wait_seconds": wait_s,
            "active_elapsed_seconds": active_s,
        }


def prepare_repair_node(state: PipelineState) -> dict:
    """Advances the repair counter and resets per-pass review attempts before looping to detect."""
    next_repair = int(state.get("repair_attempts", 0)) + 1
    print(f"[prepare_repair_node] starting repair attempt {next_repair}/{MAX_REPAIR_ATTEMPTS}")
    return {
        "repair_attempts": next_repair,
        "attempts": 0,
    }


def route_after_review(state: PipelineState) -> str:
    rev = state.get("review") or {}
    if rev.get("approved"):
        return "security"
    # If reviewer LLM is unavailable ("unreviewed"), do NOT consume review retry attempts;
    # proceed with review_status="unreviewed" and approved=False.
    if rev.get("review_status") == "unreviewed":
        print("[router] reviewer LLM unavailable (review_status=unreviewed); proceeding without approval")
        return "security"
    if _budget_exceeded_reason(state):
        return "security"
    if state["attempts"] >= MAX_ATTEMPTS:
        # Preserve review["approved"] == False honestly; never mark a failed review approved.
        print("[router] max review attempts reached with review still unapproved; proceeding to security audit")
        return "security"
    return "retry"


def route_after_generate(state: PipelineState) -> str:
    test_gen = state.get("test_generation") or {}
    if test_gen.get("status") in ("SKIPPED", "ERROR"):
        return "analyze_results"
    return "sandbox"


def route_after_test_analysis(state: PipelineState) -> str:
    if _budget_exceeded_reason(state):
        return "end"
    analysis = state.get("test_analysis") or {}
    loop_target = analysis.get("loop_target")

    if loop_target == "generate_tests" and int(state.get("test_attempts", 1)) < MAX_TEST_ATTEMPTS:
        return "refine_tests"
    if loop_target == "detect" and int(state.get("repair_attempts", 0)) < MAX_REPAIR_ATTEMPTS:
        return "repair"
    return "end"


def _make_node_event(
    event_type: str,
    *,
    run_id: str,
    job_id: str | None,
    tenant_id: str,
    file: str,
    node: str | None = None,
    duration_ms: float | None = None,
    summary: str | None = None,
    reason: str | None = None,
    attempt: int | None = None,
    max_attempts: int | None = None,
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    ev: dict[str, Any] = {
        "event_type": event_type,
        "run_id": run_id,
        "job_id": job_id,
        "tenant_id": tenant_id,
        "file": file,
        "node": node,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    if duration_ms is not None:
        ev["duration_ms"] = round(float(duration_ms), 2)
    if summary is not None:
        ev["summary"] = summary
    if reason is not None:
        ev["reason"] = reason
    if attempt is not None:
        ev["attempt"] = attempt
    if max_attempts is not None:
        ev["max_attempts"] = max_attempts
    if metadata:
        ev["metadata"] = metadata
    return ev


def _emit_node_completion(
    emitter: Callable[[dict[str, Any]], None],
    node_id: str,
    state: PipelineState,
    out: dict[str, Any],
    duration_ms: float,
    *,
    run_id: str,
    job_id: str | None,
    tenant_id: str,
    file: str,
) -> None:
    if node_id == "context":
        ctx_status = out.get("context_status", "unavailable")
        ctx_reason = out.get("context_reason", "")
        if ctx_status == "unavailable" and "Budget exceeded" in ctx_reason:
            emitter(_make_node_event(
                "node_skipped", run_id=run_id, job_id=job_id, tenant_id=tenant_id, file=file,
                node="context", duration_ms=duration_ms, reason=ctx_reason,
                metadata={"context_status": ctx_status, "context_reason": ctx_reason},
            ))
        else:
            deps = len(out.get("dependency_files") or [])
            emitter(_make_node_event(
                "node_finished", run_id=run_id, job_id=job_id, tenant_id=tenant_id, file=file,
                node="context", duration_ms=duration_ms,
                summary=f"Context {ctx_status} ({deps} dependencies)",
                metadata={"context_status": ctx_status, "context_reason": ctx_reason, "dependency_files": deps},
            ))
        return

    if node_id == "detect":
        att = out.get("attempts", state.get("attempts", 0) + 1)
        patch_st = out.get("patch_status", "no_fix_proposed")
        agent_resp = out.get("agent_response") or {}
        det_details = agent_resp.get("details") or {}
        bug_det = bool(det_details.get("bug_detected"))
        det_mode = agent_resp.get("mode") or det_details.get("mode") or "llm"
        summary = agent_resp.get("summary") or f"Detect attempt {att}/{MAX_ATTEMPTS} ({patch_st})"
        emitter(_make_node_event(
            "node_finished", run_id=run_id, job_id=job_id, tenant_id=tenant_id, file=file,
            node="detect", duration_ms=duration_ms, summary=str(summary)[:200],
            attempt=att, max_attempts=MAX_ATTEMPTS,
            metadata={
                "patch_status": patch_st,
                "bug_detected": bug_det,
                "repair_attempt": state.get("repair_attempts", 0),
                "mode": det_mode,
                "llm_provider": det_details.get("llm_provider"),
            },
        ))
        return

    if node_id == "review":
        rev = out.get("review") or {}
        rev_status = out.get("review_status") or rev.get("review_status") or ("approved" if rev.get("approved") else "rejected")
        emitter(_make_node_event(
            "node_finished", run_id=run_id, job_id=job_id, tenant_id=tenant_id, file=file,
            node="review", duration_ms=duration_ms,
            summary=f"Review {rev_status}",
            metadata={"review_status": rev_status, "approved": bool(rev.get("approved", False)), "issues": rev.get("issues", [])[:3]},
        ))
        return

    if node_id == "security":
        sec = out.get("security_response") or {}
        sec_diff = out.get("security_diff") or {}
        new_f = len(sec_diff.get("new_findings_introduced_by_patch") or [])
        sec_status = (sec.get("details") or {}).get("scorecard", {}).get("status", "PASS")
        emitter(_make_node_event(
            "node_finished", run_id=run_id, job_id=job_id, tenant_id=tenant_id, file=file,
            node="security", duration_ms=duration_ms,
            summary=f"Security {sec_status} ({new_f} new patch findings)",
            metadata={"security_status": sec_status, "new_findings": new_f},
        ))
        return

    if node_id == "generate_tests":
        tg = out.get("test_generation") or {}
        tg_status = tg.get("status", "READY")
        att = out.get("test_attempts", state.get("test_attempts", 0) + 1)
        skip_detail = tg.get("reason") or tg.get("summary")
        if tg_status == "SKIPPED":
            reason = skip_detail or "Test generation skipped"
            emitter(_make_node_event(
                "node_skipped", run_id=run_id, job_id=job_id, tenant_id=tenant_id, file=file,
                node="generate_tests", duration_ms=duration_ms, reason=reason,
                attempt=att, max_attempts=MAX_TEST_ATTEMPTS,
            ))
        else:
            emitter(_make_node_event(
                "node_finished", run_id=run_id, job_id=job_id, tenant_id=tenant_id, file=file,
                node="generate_tests", duration_ms=duration_ms,
                summary=f"Tests {tg_status} (attempt {att}/{MAX_TEST_ATTEMPTS})",
                attempt=att, max_attempts=MAX_TEST_ATTEMPTS,
                metadata={"test_generation_status": tg_status},
            ))
        if tg_status in ("SKIPPED", "ERROR"):
            skip_reason = skip_detail or f"Skipped because generate_tests returned {tg_status}"
            emitter(_make_node_event(
                "node_skipped", run_id=run_id, job_id=job_id, tenant_id=tenant_id, file=file,
                node="sandbox", reason=skip_reason,
                metadata={"sandbox_status": "skipped", "sandbox_reason": skip_reason},
            ))
        return

    if node_id == "sandbox":
        orig = out.get("sandbox_results_original") or {}
        patched = out.get("sandbox_results_patched") or {}
        orig_st = orig.get("status", "SKIPPED")
        patch_st = patched.get("status", "SKIPPED")
        is_infra = bool(orig.get("is_infra_error")) or bool(patched.get("is_infra_error"))
        if out.get("sandbox_status"):
            sb_status = out["sandbox_status"]
        elif is_infra:
            sb_status = "unavailable"
        elif orig_st == "SKIPPED" and patch_st == "SKIPPED":
            sb_status = "skipped"
        else:
            sb_status = "executed"
        sb_reason = out.get("sandbox_reason", "")
        cur_patch_status = state.get("patch_status", "no_fix_proposed")
        sec_vulns = (
            (state.get("security_response") or {})
            .get("details", {})
            .get("scorecard", {})
            .get("vulnerabilities", [])
        )
        has_bug = bool(((state.get("agent_response") or {}).get("details") or {}).get("bug_detected"))
        has_issues = bool(has_bug or sec_vulns or cur_patch_status == "applied")
        meta = {
            "sandbox_status": sb_status,
            "sandbox_reason": sb_reason,
            "original_status": orig.get("status"),
            "patched_status": patched.get("status"),
            "patch_status": cur_patch_status,
            "has_issues": has_issues,
            "original_executed": bool(orig.get("executed_in_container")),
            "patched_executed": bool(patched.get("executed_in_container")),
        }
        if sb_status == "skipped":
            emitter(_make_node_event(
                "node_skipped", run_id=run_id, job_id=job_id, tenant_id=tenant_id, file=file,
                node="sandbox", duration_ms=duration_ms, reason=sb_reason or "Sandbox skipped",
                metadata=meta,
            ))
        else:
            patched_label = (
                "not needed (clean)"
                if patch_st == "SKIPPED" and cur_patch_status == "no_fix_proposed" and not has_issues
                else patch_st
            )
            sb_summary = f"Sandbox {sb_status} (orig={orig.get('status', 'N/A')}, patched={patched_label})"
            if sb_status in ("failed", "unavailable") and sb_reason:
                sb_summary = f"{sb_summary} — {str(sb_reason)[:120]}"
            emitter(_make_node_event(
                "node_finished", run_id=run_id, job_id=job_id, tenant_id=tenant_id, file=file,
                node="sandbox", duration_ms=duration_ms,
                summary=sb_summary,
                metadata=meta,
            ))
        return

    if node_id == "analyze_results":
        ta = out.get("test_analysis") or {}
        classification = ta.get("classification") or ta.get("verdict") or "unknown"
        fix_status = out.get("fix_status", "no_fix_proposed")
        sb_status = out.get("sandbox_status", "skipped")
        sb_reason = str(out.get("sandbox_reason") or "").strip()
        an_summary = f"{classification} (fix={fix_status})"
        if sb_reason and sb_status not in ("verified", "passed", "skipped"):
            an_summary = f"{an_summary}: {sb_reason[:140]}"
        emitter(_make_node_event(
            "node_finished", run_id=run_id, job_id=job_id, tenant_id=tenant_id, file=file,
            node="analyze_results", duration_ms=duration_ms,
            summary=an_summary,
            metadata={
                "classification": classification,
                "fix_status": fix_status,
                "sandbox_status": sb_status,
                "sandbox_reason": out.get("sandbox_reason", ""),
                "pipeline_status": out.get("pipeline_status"),
                "exit_reason": out.get("exit_reason"),
            },
        ))
        return

    if node_id == "prepare_repair":
        next_rep = int(out.get("repair_attempts", 1))
        reason = state.get("repair_feedback") or "Repair loop triggered by result analysis"
        emitter(_make_node_event(
            "node_finished", run_id=run_id, job_id=job_id, tenant_id=tenant_id, file=file,
            node="prepare_repair", duration_ms=duration_ms,
            summary=f"Repair {next_rep} of {MAX_REPAIR_ATTEMPTS}",
            attempt=next_rep, max_attempts=MAX_REPAIR_ATTEMPTS,
        ))
        emitter(_make_node_event(
            "repair", run_id=run_id, job_id=job_id, tenant_id=tenant_id, file=file,
            node="prepare_repair", attempt=next_rep, max_attempts=MAX_REPAIR_ATTEMPTS,
            reason=str(reason)[:200],
            summary=f"Repair {next_rep} of {MAX_REPAIR_ATTEMPTS}: {str(reason)[:120]}",
        ))
        return

    emitter(_make_node_event(
        "node_finished", run_id=run_id, job_id=job_id, tenant_id=tenant_id, file=file,
        node=node_id, duration_ms=duration_ms, summary=f"{node_id} completed",
    ))


def build_graph(
    context_service: RepositoryContextService | None = None,
    event_emitter: Callable[[dict[str, Any]], None] | None = None,
    *,
    run_id: str | None = None,
    job_id: str | None = None,
    display_filepath: str | None = None,
    active_node_ref: dict[str, str | None] | None = None,
):
    def _wrap(node_id: str, fn: Callable[[PipelineState], dict]) -> Callable[[PipelineState], dict]:
        if event_emitter is None:
            return fn

        def _wrapped(state: PipelineState) -> dict:
            eff_run = run_id or "run_default"
            eff_file = display_filepath or state["filepath"]
            eff_tenant = state.get("tenant_id") or "default"
            if active_node_ref is not None:
                active_node_ref["node"] = node_id

            att: int | None = None
            max_att: int | None = None
            if node_id == "detect":
                att = int(state.get("attempts", 0)) + 1
                max_att = MAX_ATTEMPTS
                if att > 1:
                    event_emitter(_make_node_event(
                        "retry", run_id=eff_run, job_id=job_id, tenant_id=eff_tenant, file=eff_file,
                        node="detect", attempt=att, max_attempts=max_att,
                        reason="Review rejected previous patch; retrying detection",
                        summary=f"Detect: attempt {att} of {max_att}",
                    ))
            elif node_id == "generate_tests":
                att = int(state.get("test_attempts", 0)) + 1
                max_att = MAX_TEST_ATTEMPTS
                if att > 1:
                    event_emitter(_make_node_event(
                        "retry", run_id=eff_run, job_id=job_id, tenant_id=eff_tenant, file=eff_file,
                        node="generate_tests", attempt=att, max_attempts=max_att,
                        reason="Refining broken generated tests",
                        summary=f"Generate Tests: attempt {att} of {max_att}",
                    ))
            elif node_id == "prepare_repair":
                att = int(state.get("repair_attempts", 0)) + 1
                max_att = MAX_REPAIR_ATTEMPTS

            event_emitter(_make_node_event(
                "node_started", run_id=eff_run, job_id=job_id, tenant_id=eff_tenant, file=eff_file,
                node=node_id, attempt=att, max_attempts=max_att,
                summary=f"Running {node_id}" + (f" (attempt {att}/{max_att})" if att and max_att else ""),
            ))
            t0 = time.perf_counter()
            try:
                out = fn(state)
            except Exception as err:
                dur = (time.perf_counter() - t0) * 1000.0
                event_emitter(_make_node_event(
                    "node_failed", run_id=eff_run, job_id=job_id, tenant_id=eff_tenant, file=eff_file,
                    node=node_id, duration_ms=dur, reason=str(err),
                    summary=f"{node_id} failed: {err}",
                ))
                raise
            dur = (time.perf_counter() - t0) * 1000.0
            _emit_node_completion(
                event_emitter, node_id, state, out, dur,
                run_id=eff_run, job_id=job_id, tenant_id=eff_tenant, file=eff_file,
            )
            return out

        return _wrapped

    g = StateGraph(cast(Any, PipelineState))
    g.add_node("context", _wrap("context", lambda s: context_node(s, context_service=context_service)))
    g.add_node("detect", _wrap("detect", detect_node))
    g.add_node("review", _wrap("review", review_node))
    g.add_node("security", _wrap("security", security_node))
    g.add_node("generate_tests", _wrap("generate_tests", generate_tests_node))
    g.add_node("sandbox", _wrap("sandbox", sandbox_execute_node))
    g.add_node("analyze_results", _wrap("analyze_results", analyze_test_results_node))
    g.add_node("prepare_repair", _wrap("prepare_repair", prepare_repair_node))

    g.set_entry_point("context")
    g.add_edge("context", "detect")
    g.add_edge("detect", "review")

    g.add_conditional_edges(
        "review",
        route_after_review,
        {"retry": "detect", "security": "security"},
    )
    g.add_edge("security", "generate_tests")

    g.add_conditional_edges(
        "generate_tests",
        route_after_generate,
        {"sandbox": "sandbox", "analyze_results": "analyze_results"},
    )
    g.add_edge("sandbox", "analyze_results")
    g.add_conditional_edges(
        "analyze_results",
        route_after_test_analysis,
        {"refine_tests": "generate_tests", "repair": "prepare_repair", "end": END},
    )
    g.add_edge("prepare_repair", "detect")
    return g.compile()


app = build_graph()


def _sanitize_final_state(state: dict[str, Any]) -> dict[str, Any]:
    _cleanup_temp_patch_dir(state.get("_temp_patch_dir"))
    state["_temp_patch_dir"] = None
    state["patched_filepath"] = None
    return state


def run_pipeline(
    filepath: str,
    progress_state: dict[str, Any] | None = None,
    repo_id: str | None = None,
    tenant_id: str | None = None,
    context_service: RepositoryContextService | None = None,
    event_callback: Callable[[dict[str, Any]], None] | None = None,
    run_id: str | None = None,
    job_id: str | None = None,
    display_filepath: str | None = None,
    preferred_model: str | None = None,
) -> dict[str, Any]:
    from src.agents.llm_client import reset_throttle_listener, set_throttle_listener

    initial = build_initial_state(
        filepath,
        repo_id=repo_id,
        tenant_id=tenant_id,
        preferred_model=preferred_model,
    )
    accumulated: dict[str, Any] = dict(initial)
    if progress_state is not None:
        progress_state.update(accumulated)

    eff_run_id = run_id or f"run_{uuid.uuid4().hex[:12]}"
    eff_file = display_filepath or filepath
    eff_tenant = tenant_id or "default"
    active_node_ref: dict[str, str | None] = {"node": None}

    if event_callback is not None or context_service is not None:
        compiled_app = build_graph(
            context_service=context_service,
            event_emitter=event_callback,
            run_id=eff_run_id,
            job_id=job_id,
            display_filepath=eff_file,
            active_node_ref=active_node_ref,
        )
    else:
        compiled_app = app

    def _on_throttle(model: str, wait_s: float) -> None:
        if event_callback is None:
            return
        event_callback(_make_node_event(
            "throttle_wait",
            run_id=eff_run_id,
            job_id=job_id,
            tenant_id=eff_tenant,
            file=eff_file,
            node=active_node_ref.get("node"),
            reason=f"Waiting on rate limit ({int(round(wait_s))}s)",
            summary=f"Waiting on rate limit ({int(round(wait_s))}s) for {model}",
            metadata={"model": model, "wait_seconds": round(float(wait_s), 2)},
        ))

    token = set_throttle_listener(_on_throttle if event_callback is not None else None)
    with trace_span("langgraph_pipeline:run_pipeline", attributes={"filepath": filepath, "repo_id": repo_id or "default"}):
        try:
            for chunk in compiled_app.stream(initial, config={"recursion_limit": 60}):
                for _node_name, node_output in chunk.items():
                    if isinstance(node_output, dict):
                        accumulated.update(node_output)
                        if progress_state is not None:
                            progress_state.update(accumulated)
            sanitized = _sanitize_final_state(accumulated)
            if event_callback is not None:
                event_callback(_make_node_event(
                    "pipeline_finished",
                    run_id=eff_run_id,
                    job_id=job_id,
                    tenant_id=eff_tenant,
                    file=eff_file,
                    summary=f"Completed ({sanitized.get('pipeline_status', 'completed')})",
                    metadata={
                        "pipeline_status": sanitized.get("pipeline_status"),
                        "fix_status": sanitized.get("fix_status"),
                        "exit_reason": sanitized.get("exit_reason"),
                    },
                ))
            return sanitized
        except Exception as err:
            if event_callback is not None:
                event_callback(_make_node_event(
                    "pipeline_failed",
                    run_id=eff_run_id,
                    job_id=job_id,
                    tenant_id=eff_tenant,
                    file=eff_file,
                    node=active_node_ref.get("node"),
                    reason=str(err),
                    summary=f"Pipeline failed: {err}",
                ))
            raise
        finally:
            reset_throttle_listener(token)
            _cleanup_temp_patch_dir(accumulated.get("_temp_patch_dir"))


if __name__ == "__main__":
    sample_path = __file__
    final = run_pipeline(sample_path)
    print("-" * 60)
    print("FINAL SUMMARY:")
    print(final.get("agent_response", {}).get("summary", "No summary"))
    print("-" * 60)
    print("FIX STATUS:", final.get("fix_status"), "EXIT:", final.get("exit_reason"))
    print("TEST ANALYSIS:", final.get("test_analysis", {}))
