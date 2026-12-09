"""
Isolated Subprocess Indexing Worker.

Runs repository indexing (Git diffing, Tree-sitter chunking, ChromaDB embeddings)
in a dedicated OS process so the FastAPI web server's event loop, health checks,
and memory footprint remain completely unaffected.
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
from datetime import datetime, timezone
from typing import Optional

logger = logging.getLogger("ai_engineer.indexing.worker")


def _update_job(
    job_id: Optional[str],
    status: str,
    indexed_files: int = 0,
    total_chunks: int = 0,
    error_message: Optional[str] = None,
) -> None:
    if not job_id:
        return
    try:
        from src.db.models import IndexingJob
        from src.db.session import SessionLocal

        db = SessionLocal()
        try:
            job = db.query(IndexingJob).filter(IndexingJob.id == job_id).first()
            if job:
                job.status = status
                job.indexed_files = indexed_files
                job.total_chunks = total_chunks
                job.error_message = error_message
                if status in ("completed", "failed"):
                    job.completed_at = datetime.now(timezone.utc)
                db.commit()
        finally:
            db.close()
    except Exception as exc:
        logger.warning("Failed updating IndexingJob %s: %s", job_id, exc)


def run_indexing_task(
    repo_path: str,
    collection_name: str = "repo_index",
    force_reindex: bool = False,
    job_id: Optional[str] = None,
) -> dict:
    import os

    _update_job(job_id, status="running")
    try:
        is_github = repo_path.startswith(("http://", "https://")) or (
            "/" in repo_path and not os.path.exists(repo_path) and not repo_path.startswith((".", "/"))
        )
        if is_github:
            from src.indexing.github_tarball import index_github_tarball

            result = index_github_tarball(repo_path, job_id=job_id)
            return result

        from src.indexing.indexer import index_repository, index_repository_incremental

        if force_reindex:
            col = index_repository(folder_path=repo_path, reset=True, collection_name=collection_name)
            count = col.count() if hasattr(col, "count") else 0
            result = {
                "status": "completed",
                "indexed_files": -1,
                "total_chunks": count,
                "message": f"Full re-indexing completed for {repo_path}. Total chunks: {count}",
            }
        else:
            stats = index_repository_incremental(folder_path=repo_path, collection_name=collection_name)
            files_info = stats.get("files", {})
            chunks_info = stats.get("chunks", {})
            indexed_files = int(files_info.get("added", 0)) + int(files_info.get("modified", 0))
            total_chunks = int(chunks_info.get("added", 0))
            result = {
                "status": "completed",
                "indexed_files": indexed_files,
                "total_chunks": total_chunks,
                "message": f"Incremental indexing completed. {total_chunks} chunks updated.",
            }
        _update_job(
            job_id,
            status="completed",
            indexed_files=result["indexed_files"],
            total_chunks=result["total_chunks"],
        )
        return result
    except Exception as exc:
        _update_job(job_id, status="failed", error_message=str(exc)[:500])
        raise


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="CodeGuardian isolated indexing worker")
    parser.add_argument("--repo-path", required=True)
    parser.add_argument("--collection-name", default="repo_index")
    parser.add_argument("--force-reindex", action="store_true")
    parser.add_argument("--job-id", default=None)
    args = parser.parse_args(argv)

    try:
        res = run_indexing_task(
            repo_path=args.repo_path,
            collection_name=args.collection_name,
            force_reindex=args.force_reindex,
            job_id=args.job_id,
        )
        print(json.dumps(res))
        return 0
    except ImportError as exc:
        print(json.dumps({"status": "unavailable", "error": str(exc)}))
        return 2
    except Exception as exc:
        print(json.dumps({"status": "failed", "error": str(exc)}))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
