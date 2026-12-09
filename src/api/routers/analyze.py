"""
Analyze Pipeline Router (TASK-FS1 & TASK-FS6)
"""
from __future__ import annotations

import asyncio
import inspect
import logging
import os
import shutil
import tempfile
import time
import uuid
from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from src.api.schemas import AnalyzeRequest, AnalyzeResponse
from src.api.services.auth_service import get_tenant_id
from src.api.services.path_guard import resolve_safe_workspace_path
from src.db import crud
from src.db.session import get_db
from src.orchestrator.job_store import JobStore

logger = logging.getLogger("ai_engineer.api.analyze")
router = APIRouter(tags=["Analysis"])

ANALYZE_TIMEOUT_SECONDS = float(os.getenv("ANALYZE_TIMEOUT_SECONDS", "180"))

_LANGUAGE_SUFFIX_MAP = {
    "python": ".py",
    "py": ".py",
    "javascript": ".js",
    "js": ".js",
    "typescript": ".ts",
    "ts": ".ts",
    "tsx": ".tsx",
    "jsx": ".jsx",
    "java": ".java",
    "go": ".go",
    "sql": ".sql",
    "rust": ".rs",
    "rs": ".rs",
}
_ALLOWED_SUFFIXES = set(_LANGUAGE_SUFFIX_MAP.values())


def _resolve_safe_suffix(filepath: str, language: str | None) -> str:
    if language:
        lang_suffix = _LANGUAGE_SUFFIX_MAP.get(language.strip().lower())
        if lang_suffix:
            return lang_suffix
    ext = os.path.splitext(os.path.basename(filepath))[1].lower()
    if ext in _ALLOWED_SUFFIXES:
        return ext
    return ".py"


def _build_analyze_response(filepath: str, result: dict) -> AnalyzeResponse:
    agent_response = result.get("agent_response", {})
    review = result.get("review", {})
    security_response = result.get("security_response", {})
    security_diff = result.get("security_diff", {})
    attempts = int(result.get("attempts", 1) or 1)
    proposed_fix = list(result.get("proposed_fix") or [])
    patched_code = result.get("patched_code")
    patch_status = result.get("patch_status", "no_fix_proposed")
    patch_error = result.get("patch_error")
    fix_status = result.get("fix_status", "no_fix_proposed")
    test_generation = result.get("test_generation", {})
    sandbox_results = result.get("sandbox_results", {})
    sandbox_results_original = result.get("sandbox_results_original", {})
    sandbox_results_patched = result.get("sandbox_results_patched", {})
    test_analysis = result.get("test_analysis", {})
    test_attempts = int(result.get("test_attempts", 0) or 0)
    repair_attempts = int(result.get("repair_attempts", 0) or 0)
    exit_reason = result.get("exit_reason", "completed")
    errors = list(result.get("errors", []) or [])
    pipeline_status = result.get("pipeline_status", "completed")
    review_approved = bool(review.get("approved", False))
    modes = {
        agent_response.get("mode", "llm"),
        review.get("mode", "llm"),
        security_response.get("details", {}).get("mode", "llm")
        if isinstance(security_response.get("details"), dict)
        else "llm",
    }
    mode = "deterministic_fallback" if "deterministic_fallback" in modes else "llm"
    degraded_reason = (
        agent_response.get("degraded_reason")
        or (
            security_response.get("details", {}).get("degraded_reason")
            if isinstance(security_response.get("details"), dict)
            else None
        )
    )

    return AnalyzeResponse(
        filepath=filepath,
        status="completed",
        pipeline_status=pipeline_status,
        review_approved=review_approved,
        review_status=result.get("review_status") or review.get("review_status"),
        agent_response=agent_response,
        review=review,
        security_response=security_response,
        security_diff=security_diff,
        attempts=attempts,
        mode=mode,
        degraded_reason=degraded_reason,
        proposed_fix=proposed_fix,
        patched_code=patched_code,
        patch_status=patch_status,
        patch_error=patch_error,
        fix_status=fix_status,
        test_generation=test_generation,
        sandbox_results=sandbox_results,
        sandbox_results_original=sandbox_results_original,
        sandbox_results_patched=sandbox_results_patched,
        test_analysis=test_analysis,
        test_attempts=test_attempts,
        repair_attempts=repair_attempts,
        exit_reason=exit_reason,
        errors=errors,
        context_status=result.get("context_status"),
        context_reason=result.get("context_reason"),
        sandbox_status=result.get("sandbox_status"),
        sandbox_reason=result.get("sandbox_reason"),
    )


def _materialize_target_filepath(request: AnalyzeRequest) -> tuple[str, str | None]:
    if request.code is None:
        return str(resolve_safe_workspace_path(request.filepath)), None
    suffix = _resolve_safe_suffix(request.filepath, request.language)
    inline_tmpdir = tempfile.mkdtemp(prefix="cg_inline_")
    server_filename = f"cg_target_{uuid.uuid4().hex[:12]}{suffix}"
    target_filepath = os.path.join(inline_tmpdir, server_filename)
    with open(target_filepath, "w", encoding="utf-8") as f:
        f.write(request.code)
    return target_filepath, inline_tmpdir


@router.post("/analyze/jobs")
async def start_analyze_job(
    request: AnalyzeRequest,
    tenant_id: str = Depends(get_tenant_id),
) -> dict:
    """
    Start a single-file analysis pipeline in the background and return a tenant-scoped `job_id`.
    Clients poll `GET /api/v1/jobs/{job_id}` to receive real-time node events and the final report.
    """
    if request.code is None:
        resolve_safe_workspace_path(request.filepath)
    job_id = f"job_{uuid.uuid4().hex[:12]}"
    run_id = f"run_{uuid.uuid4().hex[:12]}"
    store = JobStore()
    store.create_job(job_id=job_id, repo_id=request.repo_id or "single-file", tenant_id=tenant_id, total_files=1)
    store.update_job_status(job_id, "running", total_files=1)

    async def _run_background() -> None:
        inline_tmpdir: str | None = None
        try:
            target_filepath, inline_tmpdir = _materialize_target_filepath(request)
            from graph import run_pipeline

            def _emit(ev: dict) -> None:
                try:
                    store.append_event(job_id, tenant_id, ev)
                except Exception as err:
                    logger.debug("Failed to persist single-file job event: %s", err)

            result = await asyncio.wait_for(
                asyncio.to_thread(
                    run_pipeline,
                    target_filepath,
                    repo_id=request.repo_id,
                    tenant_id=tenant_id,
                    event_callback=_emit,
                    run_id=run_id,
                    job_id=job_id,
                    display_filepath=request.filepath,
                    preferred_model=request.model,
                ),
                timeout=ANALYZE_TIMEOUT_SECONDS,
            )
            resp_dict = _build_analyze_response(request.filepath, result).model_dump()
            store.append_partial_result(job_id, resp_dict)
            store.update_job_status(job_id, "completed", final_report=resp_dict)
        except asyncio.TimeoutError:
            err_msg = f"Analysis pipeline timed out after {ANALYZE_TIMEOUT_SECONDS:.0f}s"
            store.update_job_status(job_id, "failed", error=err_msg)
        except Exception as err:
            logger.error("Background single-file job %s failed: %s", job_id, err, exc_info=True)
            store.update_job_status(job_id, "failed", error=str(err))
        finally:
            if inline_tmpdir and os.path.exists(inline_tmpdir):
                shutil.rmtree(inline_tmpdir, ignore_errors=True)

    asyncio.create_task(_run_background())
    return {"job_id": job_id, "run_id": run_id, "status": "running", "filepath": request.filepath}


@router.post("/analyze", response_model=AnalyzeResponse)
async def analyze_code(
    request: AnalyzeRequest,
    db: Session = Depends(get_db),
    tenant_id: str = Depends(get_tenant_id),
) -> AnalyzeResponse:
    """
    Trigger full LangGraph repair-and-verify pipeline (Detect -> Review -> Security
    -> Test Generation -> Dual Sandbox -> Analyze Results) and persist results.
    """
    start_time = time.perf_counter()
    inline_tmpdir: str | None = None
    target_filepath = (
        str(resolve_safe_workspace_path(request.filepath))
        if request.code is None
        else request.filepath
    )
    progress_state: dict = {}

    try:
        if request.code is not None:
            # Materialize inline code into a server-generated identifier-safe temp file
            suffix = _resolve_safe_suffix(request.filepath, request.language)
            inline_tmpdir = tempfile.mkdtemp(prefix="cg_inline_")
            server_filename = f"cg_target_{uuid.uuid4().hex[:12]}{suffix}"
            target_filepath = os.path.join(inline_tmpdir, server_filename)
            with open(target_filepath, "w", encoding="utf-8") as f:
                f.write(request.code)

        from graph import run_pipeline

        sig_target = getattr(run_pipeline, "side_effect", None)
        if not callable(sig_target):
            sig_target = run_pipeline
        sig = inspect.signature(sig_target)
        has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
        candidate_kwargs = {
            "progress_state": progress_state,
            "repo_id": request.repo_id,
            "tenant_id": tenant_id,
            "display_filepath": request.filepath,
            "preferred_model": request.model,
        }
        pipeline_kwargs = {
            k: v
            for k, v in candidate_kwargs.items()
            if has_varkw or k in sig.parameters
        }

        result = await asyncio.wait_for(
            asyncio.to_thread(
                run_pipeline,
                target_filepath,
                **pipeline_kwargs,
            ),
            timeout=ANALYZE_TIMEOUT_SECONDS,
        )
        duration_ms = (time.perf_counter() - start_time) * 1000.0

        agent_response = result.get("agent_response", {})
        review = result.get("review", {})
        security_response = result.get("security_response", {})
        security_diff = result.get("security_diff", {})
        attempts = int(result.get("attempts", 1) or 1)
        proposed_fix = list(result.get("proposed_fix") or [])
        patched_code = result.get("patched_code")
        patch_status = result.get("patch_status", "no_fix_proposed")
        patch_error = result.get("patch_error")
        fix_status = result.get("fix_status", "no_fix_proposed")
        test_generation = result.get("test_generation", {})
        sandbox_results = result.get("sandbox_results", {})
        sandbox_results_original = result.get("sandbox_results_original", {})
        sandbox_results_patched = result.get("sandbox_results_patched", {})
        test_analysis = result.get("test_analysis", {})
        test_attempts = int(result.get("test_attempts", 0) or 0)
        repair_attempts = int(result.get("repair_attempts", 0) or 0)
        exit_reason = result.get("exit_reason", "completed")
        errors = list(result.get("errors", []) or [])
        pipeline_status = result.get("pipeline_status", "completed")
        review_approved = bool(review.get("approved", False))

        scorecard_vulns = (
            security_response.get("details", {})
            .get("scorecard", {})
            .get("vulnerabilities", [])
        )
        has_vulnerabilities = bool(scorecard_vulns or security_response.get("vulnerabilities") or "vulnerab" in str(security_response).lower())
        raw_bug_findings = str((agent_response.get("details") or {}).get("raw_findings") or "")
        has_bugs = bool(
            (agent_response.get("details") or {}).get("bug_detected")
            or agent_response.get("bug_detected")
            or "ISSUE " in raw_bug_findings
            or bool(proposed_fix)
            or test_analysis.get("classification") in ("fix_verified", "fix_insufficient", "possible_implementation_bug")
        )
        patch_diff = patched_code or agent_response.get("proposed_fix") or agent_response.get("diff")

        try:
            crud.create_analysis_run(
                db=db,
                filepath=request.filepath,
                repo_id=request.repo_id,
                status=pipeline_status,
                attempts=attempts,
                duration_ms=duration_ms,
                has_vulnerabilities=has_vulnerabilities,
                has_bugs=has_bugs,
                agent_response=agent_response,
                review=review,
                security_response=security_response,
                patch_diff=str(patch_diff) if patch_diff else None,
                summary=agent_response.get("summary") or review.get("summary"),
                tenant_id=tenant_id,
            )
        except Exception as db_err:
            logger.warning("Failed to persist analysis run to database: %s", db_err)

        return _build_analyze_response(request.filepath, result)
    except asyncio.TimeoutError:
        logger.error("Analysis pipeline timed out after %.1fs for %s", ANALYZE_TIMEOUT_SECONDS, request.filepath)
        partial = dict(progress_state)
        partial.pop("_temp_patch_dir", None)
        partial.pop("patched_filepath", None)
        return JSONResponse(
            status_code=504,
            content={
                "detail": f"Analysis pipeline timed out after {ANALYZE_TIMEOUT_SECONDS:.0f}s",
                "filepath": request.filepath,
                "status": "timed_out",
                "pipeline_status": "timed_out",
                "exit_reason": "route_timeout_exceeded",
                "review_approved": bool((partial.get("review") or {}).get("approved", False)),
                "agent_response": partial.get("agent_response", {}),
                "review": partial.get("review", {}),
                "security_response": partial.get("security_response", {}),
                "security_diff": partial.get("security_diff", {}),
                "attempts": int(partial.get("attempts", 0) or 0),
                "proposed_fix": partial.get("proposed_fix", []),
                "patched_code": partial.get("patched_code"),
                "patch_status": partial.get("patch_status", "no_fix_proposed"),
                "patch_error": partial.get("patch_error"),
                "fix_status": partial.get("fix_status", "unverified"),
                "test_generation": partial.get("test_generation", {}),
                "sandbox_results": partial.get("sandbox_results", {}),
                "sandbox_results_original": partial.get("sandbox_results_original", {}),
                "sandbox_results_patched": partial.get("sandbox_results_patched", {}),
                "test_analysis": partial.get("test_analysis", {}),
                "test_attempts": int(partial.get("test_attempts", 0) or 0),
                "repair_attempts": int(partial.get("repair_attempts", 0) or 0),
                "errors": list(partial.get("errors", []) or []),
            },
        )
    except Exception as err:
        logger.error("Error during analysis pipeline: %s", err, exc_info=True)
        raise HTTPException(status_code=500, detail=f"Analysis pipeline failed: {err}")
    finally:
        patch_dir = progress_state.get("_temp_patch_dir")
        if patch_dir and os.path.exists(patch_dir):
            shutil.rmtree(patch_dir, ignore_errors=True)
        if inline_tmpdir and os.path.exists(inline_tmpdir):
            shutil.rmtree(inline_tmpdir, ignore_errors=True)
