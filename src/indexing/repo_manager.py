"""
Repository Management Service — registers repositories per tenant, tracks
last_indexed_commit and index_status, and triggers full or incremental indexing
automatically when HEAD changes.
"""
from __future__ import annotations

import logging
import os
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from src.config.settings import get_settings
from src.db.models import ManagedRepository
from src.db.session import get_store_session_factory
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


def _row_to_dict(row: ManagedRepository) -> Dict[str, Any]:
    return {
        "tenant_id": row.tenant_id,
        "repo_id": row.repo_id,
        "source_url": row.source_url,
        "default_branch": row.default_branch,
        "local_path": row.local_path,
        "last_indexed_commit": row.last_indexed_commit,
        "index_status": row.index_status,
        "index_error": row.index_error,
        "updated_at": row.updated_at,
    }


class RepositoryManager:
    """Tenant-scoped repository registry and automatic background indexer backed by primary DB."""

    def __init__(self, db_path: str | None = None, persist_path: str | None = None) -> None:
        settings = get_settings()
        self.db_path = db_path or "primary_db"
        self.persist_path = persist_path or settings.chroma_persist_path
        self._lock = threading.Lock()
        self._session_factory, self._local_engine = get_store_session_factory(db_path)
        self._events: Dict[tuple[str, str], threading.Event] = {}

    def _session(self):
        return self._session_factory()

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
            db = self._session()
            try:
                existing = (
                    db.query(ManagedRepository)
                    .filter(
                        ManagedRepository.tenant_id == tenant_id,
                        ManagedRepository.repo_id == repo_id,
                    )
                    .first()
                )
                if existing is None:
                    db.add(
                        ManagedRepository(
                            tenant_id=tenant_id,
                            repo_id=repo_id,
                            source_url=source_url,
                            default_branch=default_branch,
                            local_path=local_path,
                            index_status="pending",
                            updated_at=now,
                        )
                    )
                else:
                    if source_url:
                        existing.source_url = source_url
                    if default_branch:
                        existing.default_branch = default_branch
                    if local_path is not None:
                        existing.local_path = local_path
                    existing.updated_at = now
                db.commit()
            finally:
                db.close()
        return self.get_repo(tenant_id, repo_id) or {}

    def get_repo(self, tenant_id: str, repo_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            db = self._session()
            try:
                row = (
                    db.query(ManagedRepository)
                    .filter(
                        ManagedRepository.tenant_id == tenant_id,
                        ManagedRepository.repo_id == repo_id,
                    )
                    .first()
                )
                return _row_to_dict(row) if row else None
            finally:
                db.close()

    def list_repos(self, tenant_id: str) -> List[Dict[str, Any]]:
        with self._lock:
            db = self._session()
            try:
                rows = (
                    db.query(ManagedRepository)
                    .filter(ManagedRepository.tenant_id == tenant_id)
                    .order_by(ManagedRepository.updated_at.desc())
                    .all()
                )
                return [_row_to_dict(r) for r in rows]
            finally:
                db.close()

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
            db = self._session()
            try:
                row = (
                    db.query(ManagedRepository)
                    .filter(
                        ManagedRepository.tenant_id == tenant_id,
                        ManagedRepository.repo_id == repo_id,
                    )
                    .first()
                )
                if row is None:
                    return
                row.index_status = status
                row.updated_at = now
                row.index_error = error
                if commit_sha is not None:
                    row.last_indexed_commit = commit_sha
                db.commit()
            finally:
                db.close()

    def ensure_indexed(
        self,
        tenant_id: str,
        repo_id: str,
        local_path: Optional[str] = None,
        background: bool = False,
        force_full: bool = False,
    ) -> Dict[str, Any]:
        """
        Ensure the repo is indexed into its tenant-scoped vector collection.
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
                col = get_collection(
                    name=col_name,
                    persist_path=self.persist_path,
                    tenant_id=tenant_id,
                    repo_id=repo_id,
                )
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
                col = get_collection(
                    name=col_name,
                    persist_path=self.persist_path,
                    reset=force_full,
                    tenant_id=tenant_id,
                    repo_id=repo_id,
                )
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
        if self._local_engine is not None:
            self._local_engine.dispose()
