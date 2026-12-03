"""
Repository Management Service — registers repositories per tenant, tracks
last_indexed_commit and index_status, and triggers full or incremental indexing
automatically when HEAD changes.
"""
from __future__ import annotations

import logging
import os
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from src.config.settings import get_settings
from src.indexing.indexer import index_repository, index_repository_incremental
from src.indexing.vector_store import get_collection, make_repo_collection_name

logger = logging.getLogger("ai_engineer.indexing.repo_manager")


def _get_git_head_sha(local_path: str | Path) -> Optional[str]:
    try:
        import git
        p = Path(local_path).resolve()
        if not (p / ".git").exists():
            return None
        repo = git.Repo(p)
        return repo.head.commit.hexsha
    except Exception:
        return None


class RepositoryManager:
    """Tenant-scoped repository registry and automatic background indexer."""

    def __init__(self, db_path: str | None = None, persist_path: str | None = None) -> None:
        settings = get_settings()
        self.db_path = db_path or settings.job_store_path
        self.persist_path = persist_path or settings.chroma_persist_path
        parent = os.path.dirname(os.path.abspath(self.db_path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._events: Dict[tuple[str, str], threading.Event] = {}
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS repositories (
                    tenant_id TEXT NOT NULL,
                    repo_id TEXT NOT NULL,
                    source_url TEXT NOT NULL DEFAULT '',
                    default_branch TEXT NOT NULL DEFAULT 'main',
                    local_path TEXT,
                    last_indexed_commit TEXT,
                    index_status TEXT NOT NULL DEFAULT 'pending',
                    index_error TEXT,
                    updated_at REAL NOT NULL,
                    PRIMARY KEY (tenant_id, repo_id)
                )
                """
            )
            self._conn.commit()

    def register_repo(
        self,
        tenant_id: str,
        repo_id: str,
        source_url: str = "",
        default_branch: str = "main",
        local_path: Optional[str] = None,
    ) -> Dict[str, Any]:
        now = time.time()
        with self._lock:
            existing = self._conn.execute(
                "SELECT * FROM repositories WHERE tenant_id = ? AND repo_id = ?",
                (tenant_id, repo_id),
            ).fetchone()
            if existing is None:
                self._conn.execute(
                    """
                    INSERT INTO repositories
                    (tenant_id, repo_id, source_url, default_branch, local_path, index_status, updated_at)
                    VALUES (?, ?, ?, ?, ?, 'pending', ?)
                    """,
                    (tenant_id, repo_id, source_url, default_branch, local_path, now),
                )
            else:
                self._conn.execute(
                    """
                    UPDATE repositories
                    SET source_url = COALESCE(NULLIF(?, ''), source_url),
                        default_branch = COALESCE(NULLIF(?, ''), default_branch),
                        local_path = COALESCE(?, local_path),
                        updated_at = ?
                    WHERE tenant_id = ? AND repo_id = ?
                    """,
                    (source_url, default_branch, local_path, now, tenant_id, repo_id),
                )
            self._conn.commit()
        return self.get_repo(tenant_id, repo_id) or {}

    def get_repo(self, tenant_id: str, repo_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM repositories WHERE tenant_id = ? AND repo_id = ?",
                (tenant_id, repo_id),
            ).fetchone()
        return dict(row) if row else None

    def list_repos(self, tenant_id: str) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM repositories WHERE tenant_id = ? ORDER BY updated_at DESC",
                (tenant_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    def _set_status(
        self,
        tenant_id: str,
        repo_id: str,
        status: str,
        commit_sha: Optional[str] = None,
        error: Optional[str] = None,
    ) -> None:
        now = time.time()
        with self._lock:
            fields = ["index_status = ?", "updated_at = ?", "index_error = ?"]
            params: list[Any] = [status, now, error]
            if commit_sha is not None:
                fields.append("last_indexed_commit = ?")
                params.append(commit_sha)
            params.extend([tenant_id, repo_id])
            self._conn.execute(
                f"UPDATE repositories SET {', '.join(fields)} WHERE tenant_id = ? AND repo_id = ?",
                tuple(params),
            )
            self._conn.commit()

    def ensure_indexed(
        self,
        tenant_id: str,
        repo_id: str,
        local_path: Optional[str] = None,
        background: bool = False,
        force_full: bool = False,
    ) -> Dict[str, Any]:
        """
        Ensure the repo is indexed into its tenant-scoped ChromaDB collection.
        Triggers full index on first load or incremental index when HEAD differs
        from `last_indexed_commit`.
        """
        rec = self.get_repo(tenant_id, repo_id)
        if rec is None:
            rec = self.register_repo(tenant_id, repo_id, local_path=local_path)

        eff_path = local_path or rec.get("local_path")
        if not eff_path or not os.path.isdir(eff_path):
            self._set_status(tenant_id, repo_id, "failed", error="Local repository path unavailable")
            return self.get_repo(tenant_id, repo_id) or {}

        head_sha = _get_git_head_sha(eff_path)
        last_sha = rec.get("last_indexed_commit")
        if not force_full and rec.get("index_status") == "ready" and head_sha and head_sha == last_sha:
            try:
                from src.indexing.vector_store import check_collection_embedding_compatibility

                col_name = make_repo_collection_name(tenant_id, repo_id)
                col = get_collection(name=col_name, persist_path=self.persist_path)
                compat, reason = check_collection_embedding_compatibility(col)
                if compat:
                    return rec
                logger.warning("Marking repo_id=%s needs_reindex: %s", repo_id, reason)
                self._set_status(tenant_id, repo_id, "needs_reindex", error=reason)
            except Exception as err:
                logger.warning("Embedding compatibility check failed for repo_id=%s: %s", repo_id, err)
                self._set_status(tenant_id, repo_id, "needs_reindex", error=str(err))
                return self.get_repo(tenant_id, repo_id) or {}

        ev = self._events.setdefault((tenant_id, repo_id), threading.Event())
        ev.clear()
        self._set_status(tenant_id, repo_id, "indexing")

        def _do_index() -> None:
            try:
                col_name = make_repo_collection_name(tenant_id, repo_id)
                col = get_collection(name=col_name, persist_path=self.persist_path, reset=force_full)
                if not force_full and last_sha and head_sha and (Path(eff_path) / ".git").exists():
                    index_repository_incremental(
                        folder_path=eff_path,
                        since_commit=last_sha,
                        collection_name=col_name,
                        collection=col,
                        tenant_id=tenant_id,
                        repo_id=repo_id,
                    )
                else:
                    index_repository(
                        folder_path=eff_path,
                        reset=True,
                        collection_name=col_name,
                        tenant_id=tenant_id,
                        repo_id=repo_id,
                        collection=col,
                    )
                self._set_status(tenant_id, repo_id, "ready", commit_sha=head_sha or "local", error=None)
            except Exception as err:
                logger.warning("Indexing failed for (%s, %s): %s", tenant_id, repo_id, err)
                self._set_status(tenant_id, repo_id, "failed", error=str(err))
            finally:
                ev.set()

        if background:
            t = threading.Thread(target=_do_index, daemon=True)
            t.start()
        else:
            _do_index()

        return self.get_repo(tenant_id, repo_id) or {}

    def wait_for_index(self, tenant_id: str, repo_id: str, timeout: float | None = None) -> bool:
        ev = self._events.get((tenant_id, repo_id))
        if ev is None:
            return True
        wait_to = timeout if timeout is not None else get_settings().index_wait_timeout_seconds
        return ev.wait(timeout=wait_to)

    def close(self) -> None:
        with self._lock:
            try:
                self._conn.close()
            except Exception:
                pass
