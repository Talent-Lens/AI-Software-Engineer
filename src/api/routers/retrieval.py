"""
Retrieval & Indexing Router (TASK-FS1)
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import subprocess
import sys
from typing import Any, Dict

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from src.api.schemas import (
    SearchRequest,
    SearchResponse,
    SearchResultItem,
    ChunkSchema,
    IndexRequest,
    IndexResponse,
)
from src.api.services.auth_service import get_tenant_id
from src.api.services.path_guard import resolve_safe_workspace_path
from src.db.session import get_db

logger = logging.getLogger("ai_engineer.api.retrieval")
router = APIRouter(tags=["Retrieval & Indexing"])

_BM25_FALLBACK_CHUNKS = None


def _get_bm25_fallback_chunks():
    """Lightweight BM25-only chunk corpus used when ChromaDB is unavailable."""
    global _BM25_FALLBACK_CHUNKS
    if _BM25_FALLBACK_CHUNKS is not None:
        return _BM25_FALLBACK_CHUNKS

    from src.indexing.chunker import chunk_file
    from src.indexing.git_indexer import SUPPORTED_EXTENSIONS

    chunks = []
    scan_root = "src" if os.path.isdir("src") else "."
    skip_dirs = {"benchmarks_research", "__pycache__", "venv", ".venv", "node_modules", ".git"}
    file_count = 0
    for root, dirs, files in os.walk(scan_root):
        dirs[:] = [d for d in dirs if d not in skip_dirs]
        for fname in files:
            if os.path.splitext(fname)[1].lower() in SUPPORTED_EXTENSIONS:
                fpath = os.path.join(root, fname)
                try:
                    file_chunks = chunk_file(fpath)
                    rel = os.path.relpath(fpath, ".").replace("\\", "/")
                    for c in file_chunks:
                        c.file_path = rel
                    chunks.extend(file_chunks)
                    file_count += 1
                    if file_count >= 40:
                        _BM25_FALLBACK_CHUNKS = chunks
                        return _BM25_FALLBACK_CHUNKS
                except Exception:
                    continue
    _BM25_FALLBACK_CHUNKS = chunks
    return _BM25_FALLBACK_CHUNKS


def _search_sync(
    request: SearchRequest,
    repo_id: str = "default",
    tenant_id: str = "default",
) -> SearchResponse:
    from src.indexing.vector_store import get_vector_store, make_repo_collection_name
    from src.retrieval.retriever import HybridRetriever

    target_repo = (
        make_repo_collection_name(tenant_id, repo_id)
        if (repo_id and repo_id != "default") or (tenant_id and tenant_id != "default")
        else "repo_index"
    )
    store = get_vector_store(repo_name=target_repo)
    try:
        stored_count = store.count()
    except Exception:
        stored_count = 0

    if stored_count > 0:
        retriever = HybridRetriever(vector_store=store, repo_id=repo_id)
    else:
        retriever = HybridRetriever(chunks=_get_bm25_fallback_chunks(), repo_id=repo_id)

    # Never load local PyTorch CrossEncoder unless explicitly opted in for local dev
    use_rerank = False
    if request.rerank and os.getenv("ENABLE_LOCAL_RERANKER", "false").strip().lower() == "true":
        try:
            import importlib.util

            use_rerank = importlib.util.find_spec("sentence_transformers") is not None
        except Exception:
            use_rerank = False

    results = retriever.retrieve(
        query=request.query,
        top_k=request.top_k,
        rerank=use_rerank,
    )

    items = []
    for r in results:
        chunk_data = ChunkSchema(
            id=r.chunk.id,
            file_path=r.chunk.file_path,
            start_line=r.chunk.start_line,
            end_line=r.chunk.end_line,
            type=r.chunk.type,
            name=r.chunk.name,
            code=r.chunk.code,
            parent_name=r.chunk.parent_name,
            imports=r.chunk.imports or [],
        )
        items.append(SearchResultItem(chunk=chunk_data, score=float(r.score), query=r.query))

    return SearchResponse(query=request.query, total=len(items), results=items)


@router.post("/retrieval/search", response_model=SearchResponse)
async def search_retrieval(
    request: SearchRequest,
    repo_id: str = "default",
    tenant_id: str = Depends(get_tenant_id),
) -> SearchResponse:
    """
    Hybrid dense vector + BM25 keyword search, scoped to tenant_id and repo_id.
    Offloaded to a worker thread so the event loop stays responsive.
    """
    try:
        return await asyncio.to_thread(_search_sync, request, repo_id, tenant_id)
    except Exception as err:
        logger.error("Retrieval search error: %s", err, exc_info=True)
        raise HTTPException(status_code=500, detail=f"Search failed: {err}")


def _is_github_target(repo_path: str) -> bool:
    s = (repo_path or "").strip()
    return s.startswith("http://") or s.startswith("https://") or (
        "/" in s and not os.path.exists(s) and not s.startswith(".") and not s.startswith("/")
    )


@router.post("/indexing/index", response_model=IndexResponse)
async def trigger_indexing(
    request: IndexRequest,
    repo_id: str = "default",
    tenant_id: str = Depends(get_tenant_id),
) -> IndexResponse:
    """
    Trigger repository indexing:
    - GitHub URL/slug: streams tarball in `r|gz` mode (zero git clone, zero disk) off the event loop.
    - Local directory: validated via path guard and run in an isolated worker subprocess.
    Enforces single-job concurrency.
    """
    if _is_github_target(request.repo_path):
        from src.indexing.github_tarball import MemoryGuardError, index_github_tarball

        try:
            res = await asyncio.to_thread(index_github_tarball, request.repo_path)
            return IndexResponse(
                status=res.get("status", "completed"),
                indexed_files=int(res.get("indexed_files", 0)),
                total_chunks=int(res.get("total_chunks", 0)),
                message=f"Streamed tarball indexing completed for {res.get('repo_name', request.repo_path)}.",
            )
        except MemoryGuardError as err:
            raise HTTPException(status_code=503, detail=str(err))
        except RuntimeError as err:
            if str(err).startswith("busy:"):
                raise HTTPException(status_code=429, detail=str(err))
            raise HTTPException(status_code=500, detail=f"Indexing failed: {err}")

    safe_repo_path = str(resolve_safe_workspace_path(request.repo_path))
    from src.indexing.vector_store import make_repo_collection_name

    col_name = (
        make_repo_collection_name(tenant_id, repo_id)
        if (repo_id and repo_id != "default") or (tenant_id and tenant_id != "default")
        else "repo_index"
    )
    cmd = [
        sys.executable,
        "-m",
        "src.indexing.worker",
        "--repo-path",
        safe_repo_path,
        "--collection-name",
        col_name,
    ]
    if request.force_reindex:
        cmd.append("--force-reindex")

    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout_b, stderr_b = await proc.communicate()
        stdout_txt = (stdout_b or b"").decode("utf-8", errors="replace").strip()
        stderr_txt = (stderr_b or b"").decode("utf-8", errors="replace").strip()

        payload: Dict[str, Any] = {}
        if stdout_txt:
            try:
                payload = json.loads(stdout_txt.splitlines()[-1])
            except Exception:
                payload = {}

        if proc.returncode == 2:
            raise HTTPException(
                status_code=503,
                detail=f"Vector indexing is disabled in lightweight deployment mode: {payload.get('error', stderr_txt)}",
            )
        if proc.returncode != 0:
            err_detail = payload.get("error") or stderr_txt or f"Worker exited with code {proc.returncode}"
            raise HTTPException(status_code=500, detail=f"Indexing failed: {err_detail}")

        return IndexResponse(
            status=payload.get("status", "completed"),
            indexed_files=int(payload.get("indexed_files", 0)),
            total_chunks=int(payload.get("total_chunks", 0)),
            message=payload.get("message", f"Indexing completed for {request.repo_path}."),
        )
    except HTTPException:
        raise
    except Exception as err:
        logger.error("Indexing failed: %s", err, exc_info=True)
        raise HTTPException(status_code=500, detail=f"Indexing failed: {err}")


def _create_or_reuse_job_sync(db: Session, repo_path: str, force_reindex: bool) -> Dict[str, Any]:
    from src.db.models import IndexingJob

    active_any = (
        db.query(IndexingJob)
        .filter(IndexingJob.status.in_(["queued", "running"]))
        .order_by(IndexingJob.created_at.desc())
        .first()
    )
    if active_any:
        data = active_any.to_dict()
        data["reused"] = True
        data["busy"] = active_any.repo_path != repo_path
        if data["busy"]:
            data["message"] = f"Busy: indexing job {active_any.id} is already running for {active_any.repo_path}."
        return data

    job = IndexingJob(
        repo_path=repo_path,
        collection_name="repo_index",
        force_reindex=force_reindex,
        status="queued",
    )
    db.add(job)
    db.commit()
    db.refresh(job)
    data = job.to_dict()
    data["reused"] = False
    data["busy"] = False
    return data


@router.post("/indexing/jobs")
async def start_indexing_job(
    request: IndexRequest,
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    """
    Idempotently enqueue an isolated subprocess indexing job and return immediately.
    Reuses an active job if one is already queued/running for the same repo_path.
    """
    job_data = await asyncio.to_thread(_create_or_reuse_job_sync, db, request.repo_path, request.force_reindex)
    if not job_data.get("reused"):
        cmd = [
            sys.executable,
            "-m",
            "src.indexing.worker",
            "--repo-path",
            request.repo_path,
            "--collection-name",
            "repo_index",
            "--job-id",
            job_data["job_id"],
        ]
        if request.force_reindex:
            cmd.append("--force-reindex")
        subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return job_data


def _get_job_sync(db: Session, job_id: str) -> Dict[str, Any] | None:
    from src.db.models import IndexingJob

    job = db.query(IndexingJob).filter(IndexingJob.id == job_id).first()
    return job.to_dict() if job else None


@router.get("/indexing/jobs/{job_id}")
async def get_indexing_job_status(job_id: str, db: Session = Depends(get_db)) -> Dict[str, Any]:
    """Non-blocking status endpoint for background indexing jobs."""
    data = await asyncio.to_thread(_get_job_sync, db, job_id)
    if not data:
        raise HTTPException(status_code=404, detail=f"Job '{job_id}' not found")
    return data
