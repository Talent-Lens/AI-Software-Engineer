"""
Streaming GitHub Tarball Indexer with Bounded Memory & Caps.

Replaces `git clone` with `tarfile` streaming in `r|gz` mode directly from
GitHub's tarball API: zero disk usage, no git history, skips binaries/datasets/
vendor directories, batches Gemini embeddings (<= 32), enforces RSS memory
guard (~400 MB), and persists progress to IndexingJob.
"""
from __future__ import annotations

import gc
import logging
import os
import tarfile
import threading
from datetime import datetime, timezone
from typing import IO, Any, Optional

import requests

from src.indexing.chunker import chunk_source
from src.indexing.vector_store import VectorStore, get_vector_store
from src.schema import Chunk

logger = logging.getLogger("ai_engineer.indexing.tarball")

SUPPORTED_EXTENSIONS = {".py", ".js", ".jsx", ".ts", ".tsx", ".java", ".go"}
SKIP_DIR_PARTS = {
    ".git",
    "node_modules",
    "venv",
    ".venv",
    "env",
    "dist",
    "build",
    "__pycache__",
    "target",
    "vendor",
    "chroma_db",
    "benchmarks_research",
}
SKIP_EXTENSIONS = {
    ".pkl", ".pickle", ".csv", ".tsv", ".parquet", ".h5", ".hdf5",
    ".onnx", ".pt", ".pth", ".bin", ".safetensors", ".npy", ".npz",
    ".zip", ".tar", ".gz", ".bz2", ".xz", ".7z", ".rar",
    ".jpg", ".jpeg", ".png", ".gif", ".svg", ".ico", ".webp", ".pdf",
    ".exe", ".so", ".dll", ".dylib", ".whl", ".sqlite", ".sqlite3", ".db",
    ".lock", ".min.js", ".min.css", ".map",
}

# Single-job concurrency gate (only one indexing job runs at a time)
_INDEX_LOCK = threading.Lock()


class MemoryGuardError(RuntimeError):
    """Raised when process RSS approaches Render's 512 MB limit."""


def get_process_rss_mb() -> float:
    """Returns current process RSS in MiB using psutil or Linux /proc/self/status."""
    try:
        import psutil

        return psutil.Process(os.getpid()).memory_info().rss / (1024.0 * 1024.0)
    except Exception:
        pass
    try:
        with open("/proc/self/status", "r", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("VmRSS:"):
                    kb = float(line.split()[1])
                    return kb / 1024.0
    except Exception:
        pass
    return 0.0


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        return max(1, int(raw))
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        return max(32.0, float(raw))
    except ValueError:
        return default


def _should_skip_member(tar_name: str, size: int, max_file_bytes: int) -> tuple[bool, str]:
    # GitHub tarballs wrap files in `<owner>-<repo>-<sha>/...`
    parts = [p for p in tar_name.split("/") if p]
    rel_parts = parts[1:] if len(parts) > 1 else parts
    if not rel_parts:
        return True, ""

    rel_path = "/".join(rel_parts)
    lower_parts = {p.lower() for p in rel_parts[:-1]}
    if lower_parts & SKIP_DIR_PARTS:
        return True, rel_path

    fname_lower = rel_parts[-1].lower()
    if fname_lower.endswith(".min.js") or fname_lower.endswith(".min.css"):
        return True, rel_path

    ext = os.path.splitext(fname_lower)[1]
    if ext in SKIP_EXTENSIONS or ext not in SUPPORTED_EXTENSIONS:
        return True, rel_path

    if size <= 0 or size > max_file_bytes:
        return True, rel_path

    return False, rel_path


def _update_job_progress(
    job_id: Optional[str],
    *,
    status: str | None = None,
    progress: float | None = None,
    processed_files: int | None = None,
    indexed_files: int | None = None,
    total_chunks: int | None = None,
    error_message: str | None = None,
    db_session_factory: Any = None,
) -> None:
    if not job_id:
        return
    try:
        from src.db.models import IndexingJob
        from src.db.session import SessionLocal

        factory = db_session_factory or SessionLocal
        db = factory()
        try:
            job = db.query(IndexingJob).filter(IndexingJob.id == job_id).first()
            if job:
                if status is not None:
                    job.status = status
                if progress is not None:
                    job.progress = min(1.0, max(0.0, float(progress)))
                if processed_files is not None:
                    job.processed_files = processed_files
                if indexed_files is not None:
                    job.indexed_files = indexed_files
                if total_chunks is not None:
                    job.total_chunks = total_chunks
                if error_message is not None:
                    job.error_message = error_message[:500]
                if status in ("completed", "failed"):
                    job.completed_at = datetime.now(timezone.utc)
                db.commit()
        finally:
            db.close()
    except Exception as exc:
        logger.warning("Failed updating IndexingJob %s: %s", job_id, exc)


def _flush_batch(
    batch: list[Chunk],
    store: VectorStore,
    repo_name: str,
    use_embeddings: bool,
    memory_limit_mb: float,
) -> tuple[int, bool]:
    """
    Embeds (via Gemini API when available) and upserts a bounded batch of chunks.
    Returns (upserted_count, embeddings_used).
    """
    if not batch:
        return 0, False

    rss_mb = get_process_rss_mb()
    if rss_mb > 0 and rss_mb >= memory_limit_mb:
        raise MemoryGuardError(
            f"Memory guard aborted indexing: RSS {rss_mb:.1f} MB >= limit {memory_limit_mb:.1f} MB"
        )

    embeddings: list[list[float]] | None = None
    used_emb = False
    if use_embeddings:
        try:
            from src.llm.embeddings import embed_texts_gemini

            texts = [f"File: {c.file_path}\n{c.name}\n{c.code}" for c in batch]
            embeddings = embed_texts_gemini(texts, batch_size=len(batch))
            used_emb = True
        except Exception as exc:
            logger.info("Embedding batch degraded to BM25-only storage (%s)", exc)
            embeddings = None

    count = store.upsert_chunks(batch, embeddings=embeddings, repo_name=repo_name)
    return count, used_emb


def index_tarball_stream(
    fileobj: IO[bytes],
    repo_name: str,
    vector_store: VectorStore | None = None,
    *,
    job_id: Optional[str] = None,
    max_files: int | None = None,
    max_file_bytes: int | None = None,
    max_total_bytes: int | None = None,
    batch_size: int | None = None,
    memory_limit_mb: float | None = None,
    use_embeddings: bool = True,
    db_session_factory: Any = None,
) -> dict[str, Any]:
    """
    Streams a .tar.gz archive in `r|gz` mode with bounded memory, file/byte caps,
    and RSS memory guard between batches.
    """
    eff_max_files = max_files if max_files is not None else _env_int("INDEX_MAX_FILES", 500)
    eff_max_file_bytes = max_file_bytes if max_file_bytes is not None else _env_int("INDEX_MAX_FILE_BYTES", 262_144)
    eff_max_total_bytes = max_total_bytes if max_total_bytes is not None else _env_int("INDEX_MAX_TOTAL_BYTES", 10_485_760)
    eff_batch_size = max(1, min(32, batch_size if batch_size is not None else _env_int("INDEX_BATCH_SIZE", 16)))
    eff_mem_limit = memory_limit_mb if memory_limit_mb is not None else _env_float("INDEX_MEMORY_LIMIT_MB", 400.0)

    store = vector_store or get_vector_store(repo_name=repo_name)
    _update_job_progress(job_id, status="running", progress=0.0, db_session_factory=db_session_factory)

    processed_files = 0
    indexed_files = 0
    skipped_files = 0
    total_bytes = 0
    total_chunks = 0
    capped = False
    cap_reason: str | None = None
    embeddings_used = False
    peak_rss_mb = get_process_rss_mb()
    batch: list[Chunk] = []

    try:
        with tarfile.open(fileobj=fileobj, mode="r|gz") as tar:
            for member in tar:
                if not member.isfile():
                    continue

                skip, rel_path = _should_skip_member(member.name, member.size, eff_max_file_bytes)
                if skip:
                    skipped_files += 1
                    continue

                if indexed_files >= eff_max_files:
                    capped = True
                    cap_reason = f"Reached INDEX_MAX_FILES cap ({eff_max_files})"
                    break

                if total_bytes + member.size > eff_max_total_bytes:
                    capped = True
                    cap_reason = f"Reached INDEX_MAX_TOTAL_BYTES cap ({eff_max_total_bytes})"
                    break

                extracted = tar.extractfile(member)
                if extracted is None:
                    continue
                try:
                    raw_bytes = extracted.read(eff_max_file_bytes + 1)
                finally:
                    extracted.close()

                if len(raw_bytes) > eff_max_file_bytes:
                    skipped_files += 1
                    continue

                total_bytes += len(raw_bytes)
                processed_files += 1
                source_text = raw_bytes.decode("utf-8", errors="ignore")
                del raw_bytes

                file_chunks = chunk_source(rel_path, source_text)
                del source_text

                if file_chunks:
                    indexed_files += 1
                    for c in file_chunks:
                        batch.append(c)
                        if len(batch) >= eff_batch_size:
                            upserted, used_e = _flush_batch(
                                batch, store, repo_name, use_embeddings, eff_mem_limit
                            )
                            total_chunks += upserted
                            embeddings_used = embeddings_used or used_e
                            batch.clear()
                            rss_now = get_process_rss_mb()
                            if rss_now > peak_rss_mb:
                                peak_rss_mb = rss_now
                            _update_job_progress(
                                job_id,
                                progress=min(0.95, indexed_files / float(eff_max_files)),
                                processed_files=processed_files,
                                indexed_files=indexed_files,
                                total_chunks=total_chunks,
                                db_session_factory=db_session_factory,
                            )
                            gc.collect()

        if batch:
            upserted, used_e = _flush_batch(batch, store, repo_name, use_embeddings, eff_mem_limit)
            total_chunks += upserted
            embeddings_used = embeddings_used or used_e
            batch.clear()
            rss_now = get_process_rss_mb()
            if rss_now > peak_rss_mb:
                peak_rss_mb = rss_now
            gc.collect()

        _update_job_progress(
            job_id,
            status="completed",
            progress=1.0,
            processed_files=processed_files,
            indexed_files=indexed_files,
            total_chunks=total_chunks,
            db_session_factory=db_session_factory,
        )
        return {
            "status": "completed",
            "repo_name": repo_name,
            "indexed_files": indexed_files,
            "processed_files": processed_files,
            "skipped_files": skipped_files,
            "total_bytes": total_bytes,
            "total_chunks": total_chunks,
            "embeddings_used": embeddings_used,
            "capped": capped,
            "cap_reason": cap_reason,
            "peak_rss_mb": round(peak_rss_mb, 2),
        }
    except MemoryGuardError as exc:
        batch.clear()
        gc.collect()
        _update_job_progress(
            job_id,
            status="failed",
            indexed_files=indexed_files,
            total_chunks=total_chunks,
            error_message=str(exc),
            db_session_factory=db_session_factory,
        )
        raise
    except Exception as exc:
        batch.clear()
        gc.collect()
        _update_job_progress(
            job_id,
            status="failed",
            indexed_files=indexed_files,
            total_chunks=total_chunks,
            error_message=str(exc),
            db_session_factory=db_session_factory,
        )
        raise


def index_github_tarball(
    repo_url_or_slug: str,
    *,
    ref: str = "",
    token: str | None = None,
    job_id: Optional[str] = None,
    vector_store: VectorStore | None = None,
    use_embeddings: bool = True,
) -> dict[str, Any]:
    """
    Streams a GitHub repository tarball directly from GitHub API without git clone.
    Enforces single-job concurrency lock.
    """
    if not _INDEX_LOCK.acquire(blocking=False):
        raise RuntimeError("busy: Another indexing job is currently running. Please retry shortly.")

    try:
        from src.api.services.github_service import _parse_github_url

        owner, repo = _parse_github_url(repo_url_or_slug)
        repo_name = f"{owner}/{repo}"
        gh_token = token or os.getenv("GITHUB_TOKEN", "").strip()
        headers = {
            "Accept": "application/vnd.github+json",
            "User-Agent": "CodeGuardian-Tarball-Indexer",
        }
        if gh_token:
            headers["Authorization"] = f"Bearer {gh_token}"

        url = f"https://api.github.com/repos/{owner}/{repo}/tarball/{ref}" if ref else f"https://api.github.com/repos/{owner}/{repo}/tarball"
        resp = requests.get(url, headers=headers, stream=True, timeout=30)
        if resp.status_code != 200:
            raise RuntimeError(f"GitHub tarball download failed (HTTP {resp.status_code})")

        resp.raw.decode_content = False
        try:
            return index_tarball_stream(
                resp.raw,
                repo_name=repo_name,
                vector_store=vector_store,
                job_id=job_id,
                use_embeddings=use_embeddings,
            )
        finally:
            resp.close()
    finally:
        _INDEX_LOCK.release()
