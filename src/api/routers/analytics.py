"""
Enterprise Analytics & Persistence Router (TASK-FS6)
Provides REST endpoints for querying dashboard metrics, analysis histories, eval trends, and audit trails.
"""
from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional
from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from src.api.services.auth_service import get_tenant_id
from src.db.session import get_db
from src.db import crud

logger = logging.getLogger("ai_engineer.api.analytics")
router = APIRouter(tags=["Analytics & Persistence"])


@router.get("/analytics/overview")
def get_dashboard_overview(
    db: Session = Depends(get_db),
    tenant_id: str = Depends(get_tenant_id),
) -> Dict[str, Any]:
    """
    Get aggregated analytics metrics (total repos, analysis runs, vulnerabilities, feedback acceptance rate).
    """
    try:
        return crud.get_analytics_overview(db, tenant_id=tenant_id)
    except HTTPException:
        raise
    except Exception as err:
        logger.error("Failed to fetch analytics overview: %s", err, exc_info=True)
        raise HTTPException(status_code=500, detail=str(err))


@router.get("/analytics/analysis-runs")
def get_analysis_runs(
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=200),
    status: Optional[str] = Query(None),
    has_vulnerabilities: Optional[bool] = Query(None),
    db: Session = Depends(get_db),
    tenant_id: str = Depends(get_tenant_id),
) -> List[Dict[str, Any]]:
    """
    Query historical agent analysis pipeline runs.
    """
    try:
        runs = crud.list_analysis_runs(
            db,
            skip=skip,
            limit=limit,
            status=status,
            has_vulnerabilities=has_vulnerabilities,
            tenant_id=tenant_id,
        )
        return [r.to_dict() for r in runs]
    except HTTPException:
        raise
    except Exception as err:
        logger.error("Failed to query analysis runs: %s", err, exc_info=True)
        raise HTTPException(status_code=500, detail=str(err))


@router.get("/analytics/analysis-runs/{run_id}")
def get_analysis_run_by_id(
    run_id: str,
    db: Session = Depends(get_db),
    tenant_id: str = Depends(get_tenant_id),
) -> Dict[str, Any]:
    """
    Fetch a single analysis run by ID scoped to the current tenant.
    """
    run = crud.get_analysis_run(db, run_id, tenant_id=tenant_id)
    if not run:
        raise HTTPException(status_code=404, detail=f"Analysis run '{run_id}' not found")
    return run.to_dict()


@router.get("/analytics/eval-history")
def get_evaluation_history(
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=200),
    db: Session = Depends(get_db),
    tenant_id: str = Depends(get_tenant_id),
) -> List[Dict[str, Any]]:
    """
    Query historical RAG Triad benchmark evaluation experiments.
    """
    try:
        experiments = crud.list_eval_experiments(db, skip=skip, limit=limit, tenant_id=tenant_id)
        return [e.to_dict() for e in experiments]
    except HTTPException:
        raise
    except Exception as err:
        logger.error("Failed to query eval history: %s", err, exc_info=True)
        raise HTTPException(status_code=500, detail=str(err))


@router.get("/analytics/feedback")
def get_feedback_records(
    skip: int = Query(0, ge=0),
    limit: int = Query(100, ge=1, le=500),
    feedback_type: Optional[str] = Query(None),
    db: Session = Depends(get_db),
    tenant_id: str = Depends(get_tenant_id),
) -> List[Dict[str, Any]]:
    """
    Query human-in-the-loop feedback entries.
    """
    try:
        records = crud.list_user_feedback(
            db, skip=skip, limit=limit, feedback_type=feedback_type, tenant_id=tenant_id
        )
        return [r.to_dict() for r in records]
    except HTTPException:
        raise
    except Exception as err:
        logger.error("Failed to query feedback: %s", err, exc_info=True)
        raise HTTPException(status_code=500, detail=str(err))


@router.get("/analytics/audit-logs")
def get_audit_trail(
    skip: int = Query(0, ge=0),
    limit: int = Query(100, ge=1, le=500),
    db: Session = Depends(get_db),
    tenant_id: str = Depends(get_tenant_id),
) -> List[Dict[str, Any]]:
    """
    Query system audit log trail.
    """
    try:
        logs = crud.list_audit_logs(db, skip=skip, limit=limit, tenant_id=tenant_id)
        return [log.to_dict() for log in logs]
    except HTTPException:
        raise
    except Exception as err:
        logger.error("Failed to query audit logs: %s", err, exc_info=True)
        raise HTTPException(status_code=500, detail=str(err))


@router.get("/analytics/repositories")
def get_repositories_list(
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=200),
    db: Session = Depends(get_db),
    tenant_id: str = Depends(get_tenant_id),
) -> List[Dict[str, Any]]:
    """
    Query indexed repositories metadata.
    """
    try:
        repos = crud.list_repositories(db, skip=skip, limit=limit, tenant_id=tenant_id)
        return [repo.to_dict() for repo in repos]
    except HTTPException:
        raise
    except Exception as err:
        logger.error("Failed to list repositories: %s", err, exc_info=True)
        raise HTTPException(status_code=500, detail=str(err))
