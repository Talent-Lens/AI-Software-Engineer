"""
FastAPI Server Core Application (TASK-FS1 & TASK-FS6)
"""
from __future__ import annotations

import asyncio
import gc
import logging
import os
from contextlib import asynccontextmanager
from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from src.api.routers import health, analyze, retrieval, eval as eval_router, agents, feedback, analytics, github, telemetry, chat, benchmark, auth, jobs, repos, pipeline
from src.api.websockets import manager, stream_pipeline_execution
import src.db.session as db_session
from src.llm.gateway import LLMUnavailableError
from src.telemetry.middleware import TelemetryMiddleware

logger = logging.getLogger("ai_engineer.api.server")


def _run_startup_maintenance() -> None:
    """
    Run DB schema verification, orphaned-job recovery, and optional snapshot
    auto-seeding in a background worker thread after Uvicorn binds $PORT.
    """
    try:
        from src.api.services.auth_service import validate_security_settings

        validate_security_settings()
    except Exception as err:
        logger.error("Security configuration warning: %s", err)

    try:
        db_session.init_db()
        logger.info("Database schema verified and initialized.")
    except Exception as err:
        logger.warning("Database initialization warning (continuing in degraded mode): %s", err)
        return

    try:
        from src.orchestrator.job_store import JobStore

        recovered_jobs = JobStore().recover_orphaned_jobs()
        if recovered_jobs:
            logger.warning("Recovered %d orphaned analysis job(s) on startup.", recovered_jobs)
    except Exception as err:
        logger.warning("Orphaned analysis job recovery warning: %s", err)

    try:
        from src.db.session import SessionLocal
        from src.benchmarks.read_service import BenchmarkReadService
        from src.db.models import IndexingJob
        from datetime import datetime, timezone

        db = SessionLocal()
        try:
            BenchmarkReadService(db).recover_orphaned_jobs_on_startup()
            stale_jobs = (
                db.query(IndexingJob)
                .filter(IndexingJob.status.in_(["queued", "running"]))
                .all()
            )
            if stale_jobs:
                now = datetime.now(timezone.utc)
                for j in stale_jobs:
                    j.status = "failed"
                    j.error_message = "Interrupted by server restart"
                    j.completed_at = now
                db.commit()
                logger.warning("Marked %d stale indexing job(s) as failed on startup.", len(stale_jobs))
        finally:
            db.close()
    except Exception as err:
        logger.warning("Orphaned benchmark/indexing job recovery warning: %s", err)

    auto_seed = os.getenv("BENCHMARK_AUTO_SEED", "true").strip().lower() != "false"
    if auto_seed:
        try:
            from pathlib import Path
            from src.db.session import SessionLocal
            from src.db.benchmark_models import ResearchRepo

            snapshot_path = Path(__file__).resolve().parents[2] / "benchmarks" / "snapshots" / "latest.json"
            if snapshot_path.is_file():
                db = SessionLocal()
                try:
                    if db.query(ResearchRepo.id).first() is None:
                        from src.benchmarks.snapshot_importer import import_snapshot

                        res = import_snapshot(db, snapshot_path)
                        logger.info("Auto-seeded benchmark snapshot on startup: %s", res)
                finally:
                    db.close()
        except Exception as err:
            logger.warning("Startup benchmark snapshot auto-seed warning: %s", err)

    try:
        from src.config.settings import get_settings

        if get_settings().reranker_enabled:
            from src.retrieval.reranker import start_reranker_background_load

            start_reranker_background_load()
    except Exception as err:
        logger.warning("Reranker background startup warning: %s", err)

    gc.collect()


async def _startup_maintenance_runner() -> None:
    """Run startup DB maintenance in a thread with a hard 20s timeout."""
    try:
        await asyncio.wait_for(asyncio.to_thread(_run_startup_maintenance), timeout=20.0)
    except asyncio.TimeoutError:
        logger.warning("Background startup maintenance timed out after 20s; continuing in degraded mode.")
    except asyncio.CancelledError:
        raise
    except Exception as err:
        logger.warning("Background startup maintenance failed (%s); continuing in degraded mode.", err)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """
    Application startup and shutdown lifespan handler.
    Schedules DB maintenance in the background so $PORT binds in <1s.
    """
    logger.info("Starting AI Software Engineer API Server...")
    maintenance_task = asyncio.create_task(_startup_maintenance_runner())
    app.state.startup_maintenance_task = maintenance_task
    try:
        yield
    finally:
        if not maintenance_task.done():
            maintenance_task.cancel()
            try:
                await maintenance_task
            except asyncio.CancelledError:
                pass
        logger.info("Shutting down AI Software Engineer API Server...")


app = FastAPI(
    title="AI Software Engineer Platform API",
    description="Enterprise Multi-Language AST RAG, Bug Detection, Security Audit, & Evaluation Backend",
    version="1.0.0",
    docs_url="/docs",
    redoc_url="/redoc",
    lifespan=lifespan,
)

# CORS Middleware Setup
origins = [
    "http://localhost:5173",
    "http://localhost:3000",
    "http://127.0.0.1:5173",
    "http://127.0.0.1:3000",
    "https://localhost:5173",
    "https://localhost:3000",
]

app.add_middleware(
    CORSMiddleware,
    allow_origins=origins,
    allow_origin_regex=r"^https?://.*",
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.add_middleware(TelemetryMiddleware)


REQUEST_TIMEOUT_SECONDS = float(os.getenv("REQUEST_TIMEOUT_SECONDS", "30"))
PER_ROUTE_TIMEOUT_EXEMPT_PREFIXES = (
    "/api/v1/analyze",
    "/api/v1/tests/generate",
    "/api/v1/eval/run",
    "/api/v1/indexing/index",
)


@app.exception_handler(LLMUnavailableError)
async def llm_unavailable_exception_handler(request: Request, exc: LLMUnavailableError):
    logger.warning(
        "LLM unavailable on %s %s (category=%s, provider=%s)",
        request.method,
        request.url.path,
        exc.category.value,
        exc.provider,
    )
    return JSONResponse(
        {
            "detail": "LLM provider temporarily unavailable; please retry or use deterministic mode.",
            "mode": "deterministic_fallback",
            "category": exc.category.value,
        },
        status_code=503,
    )


@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    logger.exception("Unhandled exception on %s %s", request.method, request.url.path, exc_info=exc)
    return JSONResponse({"detail": "Internal Server Error"}, status_code=500)


@app.middleware("http")
async def request_timeout_and_readonly_404_middleware(request: Request, call_next):
    try:
        if any(request.url.path.startswith(p) for p in PER_ROUTE_TIMEOUT_EXEMPT_PREFIXES):
            response = await call_next(request)
        else:
            response = await asyncio.wait_for(call_next(request), timeout=REQUEST_TIMEOUT_SECONDS)
    except asyncio.TimeoutError:
        logger.error("Request timed out after %.1fs: %s %s", REQUEST_TIMEOUT_SECONDS, request.method, request.url.path)
        return JSONResponse({"detail": "Request timed out"}, status_code=504)
    except LLMUnavailableError as exc:
        return await llm_unavailable_exception_handler(request, exc)
    except Exception as exc:
        logger.exception("Unhandled middleware exception on %s %s", request.method, request.url.path, exc_info=exc)
        return JSONResponse({"detail": "Internal Server Error"}, status_code=500)
    if (
        response.status_code == 405
        and request.url.path.startswith("/api/v1/benchmark")
        and benchmark.get_benchmark_mode() != "research"
    ):
        return JSONResponse({"detail": "Not Found"}, status_code=404)
    return response

# Include REST Routers under /api/v1
app.include_router(health.router, prefix="/api/v1")
app.include_router(analyze.router, prefix="/api/v1")
app.include_router(retrieval.router, prefix="/api/v1")
app.include_router(eval_router.router, prefix="/api/v1")
app.include_router(agents.router, prefix="/api/v1")
app.include_router(feedback.router, prefix="/api/v1")
app.include_router(analytics.router, prefix="/api/v1")
app.include_router(github.router, prefix="/api/v1")
app.include_router(telemetry.router, prefix="/api/v1")
app.include_router(chat.router, prefix="/api/v1")
app.include_router(benchmark.router, prefix="/api/v1")
app.include_router(auth.router, prefix="/api/v1")
app.include_router(jobs.router, prefix="/api/v1")
app.include_router(repos.router, prefix="/api/v1")
app.include_router(pipeline.router, prefix="/api/v1")

# Direct alias routes for GitHub callbacks to prevent 404 regardless of URL prefix configured in GitHub App
app.add_api_route("/github/callback", github.github_app_callback, methods=["GET"], include_in_schema=False)
app.add_api_route("/api/github/callback", github.github_app_callback, methods=["GET"], include_in_schema=False)



@app.api_route("/", methods=["GET", "HEAD"])
async def root():
    return {
        "name": "AI Software Engineer Platform API",
        "status": "running",
        "docs": "/docs",
        "version": "1.0.0"
    }


@app.websocket("/ws/graph-stream")
async def websocket_graph_stream(websocket: WebSocket):
    """
    WebSocket endpoint streaming live LangGraph node execution events and logs.
    """
    await manager.connect(websocket)
    try:
        while True:
            data = await websocket.receive_json()
            action = data.get("action", "")

            if action == "start_analysis":
                filepath = data.get("filepath", "graph.py")
                await stream_pipeline_execution(websocket, filepath)
            elif action == "ping":
                await manager.send_json(websocket, {"event": "pong"})
            else:
                await manager.send_json(websocket, {"event": "unknown_action", "action": action})

    except WebSocketDisconnect:
        manager.disconnect(websocket)
    except Exception as err:
        logger.warning("WebSocket error: %s", err)
        manager.disconnect(websocket)
