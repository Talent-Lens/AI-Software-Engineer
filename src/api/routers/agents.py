"""
Agents Router — SAST Security, Test Generation, & Docstring Generation (TASK-FS1)
"""
from __future__ import annotations

import asyncio
import logging
import os
from fastapi import APIRouter, Depends, HTTPException
from fastapi.concurrency import run_in_threadpool
from src.api.schemas import (
    SecurityAuditRequest,
    SecurityAuditResponse,
    TestGenRequest,
    TestGenResponse,
    DocGenRequest,
    DocGenResponse,
    CodeChatRequest,
    CodeChatResponse,
)
from src.api.services.auth_service import get_tenant_id
from src.api.services.path_guard import resolve_safe_workspace_path

code_chat = None  # Lazy-loaded at runtime; kept at module level for test patching

logger = logging.getLogger("ai_engineer.api.agents")
router = APIRouter(tags=["Agents & Tools"])


@router.post("/chat/code", response_model=CodeChatResponse)
async def chat_with_code(
    request: CodeChatRequest,
    tenant_id: str = Depends(get_tenant_id),
) -> CodeChatResponse:
    """
    Interactive Q&A agent for code, security findings, and diffs.
    """
    _ = tenant_id
    try:
        safe_path = (
            str(resolve_safe_workspace_path(request.filepath, allow_virtual_name=True))
            if request.filepath
            else ""
        )
        history_dicts = [m.model_dump() for m in request.history] if request.history else []
        chat_fn = code_chat
        if chat_fn is None:
            from src.agents.code_chat import code_chat as chat_fn
        res = await run_in_threadpool(
            chat_fn,
            question=request.question,
            filepath=safe_path,
            file_code=request.file_code or "",
            proposed_fix=request.proposed_fix or "",
            security_findings=request.security_findings or [],
            history=history_dicts,
            model=request.model,
        )
        return CodeChatResponse(
            answer=res.get("answer", ""),
            model_used=res.get("model_used", "auto"),
            provider_used=res.get("provider_used", "codeguardian-engine"),
            line_references=res.get("line_references", []),
            files_referenced=res.get("files_referenced", []),
            status="completed",
            mode=res.get("mode", "llm"),
            degraded_reason=res.get("degraded_reason"),
        )
    except HTTPException:
        raise
    except Exception as err:
        logger.error("Code chat failed: %s", err, exc_info=True)
        raise HTTPException(status_code=500, detail=f"Code chat failed: {err}")


@router.post("/security/audit", response_model=SecurityAuditResponse)
async def audit_security(
    request: SecurityAuditRequest,
    tenant_id: str = Depends(get_tenant_id),
) -> SecurityAuditResponse:
    """
    Run SAST Security & Vulnerability Auditor on a file against OWASP Top 10 risks.
    """
    _ = tenant_id
    try:
        from src.agents.security_auditor import audit_file

        safe_path = str(resolve_safe_workspace_path(request.filepath))
        res = await run_in_threadpool(audit_file, safe_path)
        details = res.get("details", {}) or {}
        scorecard = details.get("scorecard", {})
        return SecurityAuditResponse(
            filepath=request.filepath,
            status="completed",
            scorecard=scorecard,
            raw_response=res,
            mode=details.get("mode", "llm"),
            degraded_reason=details.get("degraded_reason"),
        )
    except HTTPException:
        raise
    except Exception as err:
        logger.error("Security audit failed: %s", err, exc_info=True)
        raise HTTPException(status_code=500, detail=f"Security audit failed: {err}")


@router.post("/tests/generate", response_model=TestGenResponse)
async def generate_tests(
    request: TestGenRequest,
    tenant_id: str = Depends(get_tenant_id),
) -> TestGenResponse:
    """
    Generate pytest test cases for functions and run them in isolated sandbox.
    """
    _ = tenant_id
    try:
        safe_path = str(resolve_safe_workspace_path(request.filepath))
        from src.agents.test_generation import analyze_and_generate

        timeout_s = float(os.getenv("ANALYZE_TIMEOUT_SECONDS", "120"))
        res = await asyncio.wait_for(
            asyncio.to_thread(analyze_and_generate, safe_path),
            timeout=timeout_s,
        )
        summary = res.get("summary", "")
        details = res.get("details", {})
        return TestGenResponse(
            filepath=request.filepath,
            status="completed",
            generated_test_code=summary,
            execution_result=details,
            mode=details.get("mode", "llm"),
            degraded_reason=details.get("degraded_reason"),
        )
    except HTTPException:
        raise
    except asyncio.TimeoutError:
        raise HTTPException(status_code=504, detail="Test generation timed out")
    except Exception as err:
        logger.error("Test generation failed: %s", err, exc_info=True)
        raise HTTPException(status_code=500, detail=f"Test generation failed: {err}")


@router.post("/docstrings/generate", response_model=DocGenResponse)
async def generate_docstrings(
    request: DocGenRequest,
    tenant_id: str = Depends(get_tenant_id),
) -> DocGenResponse:
    """
    Generate Google-style/JSDoc docstrings for undocumented functions in a file.
    """
    _ = tenant_id
    try:
        from src.agents.documentation_agent import generate_docs

        safe_path = str(resolve_safe_workspace_path(request.filepath))
        res = await run_in_threadpool(generate_docs, safe_path)
        summary = res.summary
        details = res.details
        return DocGenResponse(
            filepath=request.filepath,
            status="completed",
            updated_code=summary,
            verifier_report=details,
            mode=details.get("mode", "llm"),
            degraded_reason=details.get("degraded_reason"),
        )
    except HTTPException:
        raise
    except Exception as err:
        logger.error("Docstring generation failed: %s", err, exc_info=True)
        raise HTTPException(status_code=500, detail=f"Docstring generation failed: {err}")


from typing import Any, Dict, Optional

@router.api_route("/security/launch-checklist", methods=["GET", "POST"])
async def run_launch_security_checklist(
    payload: Optional[Dict[str, Any]] = None,
    tenant_id: str = Depends(get_tenant_id),
) -> Dict[str, Any]:
    """
    Audit repository or code files against the 20 Essential Pre-Launch Production Readiness Checks.
    """
    _ = tenant_id
    try:
        from src.agents.launch_checklist import LAUNCH_SECURITY_AUDITOR, PreLaunchSecurityAuditor

        req_payload = payload or {}
        repo_path = req_payload.get("repo_path")
        safe_repo = str(resolve_safe_workspace_path(repo_path)) if repo_path else None
        files_dict = req_payload.get("files")

        auditor = PreLaunchSecurityAuditor(repo_path=safe_repo) if safe_repo else LAUNCH_SECURITY_AUDITOR
        report = await run_in_threadpool(auditor.audit, file_contents=files_dict)
        return report.to_dict()
    except HTTPException:
        raise
    except Exception as err:
        logger.error("Launch security checklist failed: %s", err, exc_info=True)
        raise HTTPException(status_code=500, detail=f"Launch security checklist failed: {err}")
