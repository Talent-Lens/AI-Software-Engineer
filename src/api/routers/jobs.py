"""Analysis Jobs Router — tenant-scoped progress polling, cancellation, and integration checks."""
from __future__ import annotations

from typing import Any, Dict, List

from fastapi import APIRouter, Depends, HTTPException
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, Field

from src.api.services.auth_service import get_tenant_id
from src.api.services.path_guard import resolve_safe_workspace_path
from src.orchestrator.job_store import JobStore
from src.orchestrator.repo_analyzer import run_integration_check

router = APIRouter(tags=["Jobs"])


class IntegrationCheckRequest(BaseModel):
    repo_root: str
    patches: List[Dict[str, str]] = Field(default_factory=list)
    timeout_seconds: int = 30


@router.get("/jobs/{job_id}")
def get_job_status(
    job_id: str,
    tenant_id: str = Depends(get_tenant_id),
) -> Dict[str, Any]:
    store = JobStore()
    job = store.get_job(job_id, tenant_id=tenant_id)
    if job is not None:
        return job

    from src.db.models import IndexingJob
    from src.db.session import SessionLocal

    db = SessionLocal()
    try:
        idx_job = db.query(IndexingJob).filter(IndexingJob.id == job_id).first()
        if idx_job is not None:
            return idx_job.to_dict()
    finally:
        db.close()

    raise HTTPException(status_code=404, detail=f"Job '{job_id}' not found.")


@router.post("/jobs/{job_id}/cancel")
def cancel_job(
    job_id: str,
    tenant_id: str = Depends(get_tenant_id),
) -> Dict[str, Any]:
    store = JobStore()
    ok = store.cancel_job(job_id, tenant_id=tenant_id)
    if not ok:
        raise HTTPException(status_code=404, detail=f"Job '{job_id}' not found.")
    return {"job_id": job_id, "status": "cancelled"}


@router.post("/jobs/integration-check")
async def integration_check_endpoint(
    request: IntegrationCheckRequest,
    tenant_id: str = Depends(get_tenant_id),
) -> Dict[str, Any]:
    _ = tenant_id
    safe_root = resolve_safe_workspace_path(request.repo_root)
    return await run_in_threadpool(
        run_integration_check,
        repo_root=safe_root,
        patches=request.patches,
        timeout_seconds=request.timeout_seconds,
    )
