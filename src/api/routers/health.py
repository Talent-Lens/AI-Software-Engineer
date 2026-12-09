"""
Health Router (TASK-FS1 & TASK-FS6)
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
from src.llm.gateway import get_llm_gateway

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
    Readiness probe reporting database connectivity and non-blocking LLM gateway status.
    """
    db_status = "connected"
    try:
        await asyncio.to_thread(_check_db_sync)
    except Exception as err:
        logger.warning("Database readiness check failed: %s", err)
        db_status = "disconnected"

    llm_status = get_llm_gateway().get_status()
    return {
        "status": "ok" if db_status == "connected" else "degraded",
        "database": db_status,
        "llm": llm_status,
        "timestamp": datetime.now().isoformat(),
    }


@router.api_route("/health", methods=["GET", "HEAD"], response_model=HealthResponse)
async def health_check() -> HealthResponse:
    """
    Fast liveness endpoint for Render health checks (< 5ms).
    Performs zero I/O, zero DB queries, zero LLM/Chroma/GitHub calls, and acquires no locks.
    Use /api/v1/health/ready for DB and LLM readiness checks.
    """
    return HealthResponse(
        status="ok",
        version="1.0.0",
        database="connected",
        vector_store="ready",
        timestamp=datetime.now().isoformat(),
        llm_providers={
            "groq_configured": bool((os.getenv("GROQ_API_KEY") or "").strip().strip("'\"")),
            "gemini_configured": bool((os.getenv("GEMINI_API_KEY") or "").strip().strip("'\"")),
        },
        llm_status=None,
    )
