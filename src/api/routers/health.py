"""
Health Router (TASK-FS1 & TASK-FS6)
Reports database, ChromaDB, sandbox backend, LLM providers, and job store status.
"""
from __future__ import annotations

import asyncio
import logging
import os
from datetime import datetime
from typing import Any, Dict

from fastapi import APIRouter
from sqlalchemy import text

from src.api.schemas import HealthResponse
from src.db.session import engine

logger = logging.getLogger("ai_engineer.api.health")
router = APIRouter(tags=["Health"])


def _check_db_sync() -> None:
    with engine.connect() as conn:
        conn.execute(text("SELECT 1"))


@router.api_route("/health/live", methods=["GET", "HEAD"])
async def liveness_check() -> Dict[str, Any]:
    """
    Pure liveness probe: confirms the API process and event loop are responsive.
    Independent of DB and LLM availability.
    """
    return {
        "status": "ok",
        "version": "1.0.0",
        "timestamp": datetime.now().isoformat(),
    }


@router.api_route("/health/ready", methods=["GET", "HEAD"])
async def readiness_check() -> Dict[str, Any]:
    """
    Readiness probe reporting database, vector store, sandbox, job store,
    reranker, and non-blocking LLM gateway status.
    """
    from src.indexing.vector_store import chroma_health_check
    from src.llm.gateway import get_llm_gateway
    from src.orchestrator.job_store import JobStore
    from src.sandbox.backends import get_sandbox_health

    async def _check_db() -> str:
        try:
            await asyncio.to_thread(_check_db_sync)
            return "connected"
        except Exception as err:
            logger.warning("Database readiness check failed: %s", err)
            return "disconnected"

    async def _check_job_store() -> Dict[str, Any]:
        try:
            return await asyncio.to_thread(lambda: JobStore().health_check())
        except Exception as err:
            logger.warning("JobStore readiness check failed: %s", err)
            return {"available": False, "backend": "error", "reason": str(err)}

    async def _check_chroma() -> Dict[str, Any]:
        try:
            return await asyncio.to_thread(chroma_health_check)
        except Exception as err:
            return {"available": False, "reason": str(err)}

    async def _check_sandbox() -> Dict[str, Any]:
        try:
            return await asyncio.to_thread(get_sandbox_health)
        except Exception as err:
            return {"available": False, "reason": str(err)}

    db_status, chroma_info, sandbox_info, job_store_info = await asyncio.gather(
        _check_db(),
        _check_chroma(),
        _check_sandbox(),
        _check_job_store(),
    )
    from src.retrieval.reranker import get_reranker_status

    reranker_info = get_reranker_status()
    llm_status = get_llm_gateway().get_status()
    return {
        "status": "ok" if db_status == "connected" else "degraded",
        "database": db_status,
        "vector_store": "ready" if chroma_info.get("available") else "unavailable",
        "chroma": chroma_info,
        "sandbox": sandbox_info,
        "job_store": job_store_info,
        "reranker": reranker_info,
        "llm": llm_status,
        "timestamp": datetime.now().isoformat(),
    }


@router.api_route("/health", methods=["GET", "HEAD"], response_model=HealthResponse)
async def health_check() -> HealthResponse:
    """
    Fast liveness endpoint for Render health checks (< 5ms).
    Performs zero I/O, zero DB queries, zero LLM/Chroma/GitHub calls, and acquires no locks.
    Use /api/v1/health/ready for DB, vector store, sandbox, and LLM readiness checks.
    """
    from src.retrieval.reranker import get_reranker_status

    return HealthResponse(
        status="ok",
        version="2.0.0",
        database="connected",
        vector_store="ready",
        timestamp=datetime.now().isoformat(),
        llm_providers={
            "groq_configured": bool((os.getenv("GROQ_API_KEY") or "").strip().strip("'\"")),
            "gemini_configured": bool((os.getenv("GEMINI_API_KEY") or "").strip().strip("'\"")),
        },
        reranker=get_reranker_status(),
        llm_status=None,
    )
