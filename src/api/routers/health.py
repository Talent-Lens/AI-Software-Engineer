"""
Health Router (TASK-FS1 & TASK-FS6)
Reports database, ChromaDB, sandbox backend, LLM providers, and job store status.
"""
from __future__ import annotations

import asyncio
import logging
import os
from datetime import datetime

from fastapi import APIRouter
from sqlalchemy import text

from src.api.schemas import HealthResponse
from src.db.session import engine
from src.indexing.vector_store import chroma_health_check
from src.orchestrator.job_store import JobStore
from src.sandbox.backends import get_sandbox_health

logger = logging.getLogger("ai_engineer.api.health")
router = APIRouter(tags=["Health"])


def _check_db_sync() -> None:
    with engine.connect() as conn:
        conn.execute(text("SELECT 1"))


@router.api_route("/health", methods=["GET", "HEAD"], response_model=HealthResponse)
async def health_check() -> HealthResponse:
    """Check the health status of DB, ChromaDB, sandbox backend, LLM providers, and job store."""
    async def _check_db() -> str:
        try:
            await asyncio.to_thread(_check_db_sync)
            return "connected"
        except Exception as err:
            logger.warning("Database health check failed: %s", err)
            return "disconnected"

    db_status, chroma_info, sandbox_info, job_store_info = await asyncio.gather(
        _check_db(),
        asyncio.to_thread(chroma_health_check),
        asyncio.to_thread(get_sandbox_health),
        asyncio.to_thread(lambda: JobStore().health_check()),
    )
    from src.retrieval.reranker import get_reranker_status
    reranker_info = get_reranker_status()

    groq_active = bool((os.getenv("GROQ_API_KEY") or "").strip().strip("'\""))
    gemini_active = bool((os.getenv("GEMINI_API_KEY") or "").strip().strip("'\""))

    overall = "ok" if db_status == "connected" else "degraded"
    vector_status = "ready" if chroma_info.get("available") else "unavailable"

    return HealthResponse(
        status=overall,
        version="2.0.0",
        database=db_status,
        vector_store=vector_status,
        timestamp=datetime.now().isoformat(),
        llm_providers={
            "groq_configured": groq_active,
            "gemini_configured": gemini_active,
        },
        chroma=chroma_info,
        sandbox=sandbox_info,
        job_store=job_store_info,
        reranker=reranker_info,
    )
