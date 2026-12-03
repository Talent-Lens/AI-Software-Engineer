"""SQLite-backed persistent job store and per-file result cache."""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from typing import Any, Dict, List, Optional

from src.config.settings import get_settings


class JobStore:
    """Thread-safe persistent store for repo analysis jobs and file result cache."""

    def __init__(self, db_path: str | None = None) -> None:
        settings = get_settings()
        self.db_path = db_path or settings.job_store_path
        parent = os.path.dirname(os.path.abspath(self.db_path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            cur = self._conn.cursor()
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS analysis_jobs (
                    job_id TEXT PRIMARY KEY,
                    tenant_id TEXT NOT NULL,
                    repo_id TEXT NOT NULL,
                    status TEXT NOT NULL,
                    total_files INTEGER NOT NULL DEFAULT 0,
                    completed_files INTEGER NOT NULL DEFAULT 0,
                    cancelled INTEGER NOT NULL DEFAULT 0,
                    partial_results_json TEXT NOT NULL DEFAULT '[]',
                    final_report_json TEXT,
                    error TEXT,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                )
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS file_result_cache (
                    cache_key TEXT PRIMARY KEY,
                    result_json TEXT NOT NULL,
                    created_at REAL NOT NULL
                )
                """
            )
            self._conn.commit()

    def create_job(
        self,
        job_id: str,
        repo_id: str,
        tenant_id: str = "default",
        total_files: int = 0,
    ) -> Dict[str, Any]:
        now = time.time()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO analysis_jobs
                (job_id, tenant_id, repo_id, status, total_files, completed_files, cancelled, partial_results_json, created_at, updated_at)
                VALUES (?, ?, ?, 'queued', ?, 0, 0, '[]', ?, ?)
                """,
                (job_id, tenant_id, repo_id, total_files, now, now),
            )
            self._conn.commit()
        return self.get_job(job_id) or {}

    def update_job_status(
        self,
        job_id: str,
        status: str,
        total_files: int | None = None,
        error: str | None = None,
        final_report: Dict[str, Any] | None = None,
    ) -> None:
        now = time.time()
        with self._lock:
            fields = ["status = ?", "updated_at = ?"]
            params: list[Any] = [status, now]
            if total_files is not None:
                fields.append("total_files = ?")
                params.append(total_files)
            if error is not None:
                fields.append("error = ?")
                params.append(error)
            if final_report is not None:
                fields.append("final_report_json = ?")
                params.append(json.dumps(final_report, default=str))
            params.append(job_id)
            self._conn.execute(
                f"UPDATE analysis_jobs SET {', '.join(fields)} WHERE job_id = ?",
                tuple(params),
            )
            self._conn.commit()

    def append_partial_result(self, job_id: str, file_result: Dict[str, Any]) -> None:
        now = time.time()
        with self._lock:
            row = self._conn.execute(
                "SELECT partial_results_json, completed_files FROM analysis_jobs WHERE job_id = ?",
                (job_id,),
            ).fetchone()
            if row is None:
                return
            partials: List[Dict[str, Any]] = json.loads(row["partial_results_json"] or "[]")
            partials.append(file_result)
            completed = int(row["completed_files"] or 0) + 1
            self._conn.execute(
                """
                UPDATE analysis_jobs
                SET partial_results_json = ?, completed_files = ?, updated_at = ?
                WHERE job_id = ?
                """,
                (json.dumps(partials, default=str), completed, now, job_id),
            )
            self._conn.commit()

    def cancel_job(self, job_id: str, tenant_id: str | None = None) -> bool:
        now = time.time()
        with self._lock:
            if tenant_id is not None:
                cur = self._conn.execute(
                    "UPDATE analysis_jobs SET cancelled = 1, status = 'cancelled', updated_at = ? WHERE job_id = ? AND tenant_id = ?",
                    (now, job_id, tenant_id),
                )
            else:
                cur = self._conn.execute(
                    "UPDATE analysis_jobs SET cancelled = 1, status = 'cancelled', updated_at = ? WHERE job_id = ?",
                    (now, job_id),
                )
            self._conn.commit()
            return cur.rowcount > 0

    def is_cancelled(self, job_id: str) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT cancelled FROM analysis_jobs WHERE job_id = ?",
                (job_id,),
            ).fetchone()
            return bool(row and row["cancelled"])

    def get_job(self, job_id: str, tenant_id: str | None = None) -> Optional[Dict[str, Any]]:
        with self._lock:
            if tenant_id:
                row = self._conn.execute(
                    "SELECT * FROM analysis_jobs WHERE job_id = ? AND tenant_id = ?",
                    (job_id, tenant_id),
                ).fetchone()
            else:
                row = self._conn.execute(
                    "SELECT * FROM analysis_jobs WHERE job_id = ?",
                    (job_id,),
                ).fetchone()
        if row is None:
            return None
        return {
            "job_id": row["job_id"],
            "tenant_id": row["tenant_id"],
            "repo_id": row["repo_id"],
            "status": row["status"],
            "total_files": row["total_files"],
            "completed_files": row["completed_files"],
            "cancelled": bool(row["cancelled"]),
            "partial_results": json.loads(row["partial_results_json"] or "[]"),
            "final_report": json.loads(row["final_report_json"]) if row["final_report_json"] else None,
            "error": row["error"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def get_cached_file_result(self, cache_key: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self._conn.execute(
                "SELECT result_json FROM file_result_cache WHERE cache_key = ?",
                (cache_key,),
            ).fetchone()
        if row is None:
            return None
        try:
            return json.loads(row["result_json"])
        except Exception:
            return None

    def set_cached_file_result(self, cache_key: str, result: Dict[str, Any]) -> None:
        now = time.time()
        with self._lock:
            self._conn.execute(
                """
                INSERT OR REPLACE INTO file_result_cache (cache_key, result_json, created_at)
                VALUES (?, ?, ?)
                """,
                (cache_key, json.dumps(result, default=str), now),
            )
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def health_check(self) -> Dict[str, Any]:
        try:
            with self._lock:
                self._conn.execute("SELECT 1").fetchone()
            return {"available": True, "backend": "sqlite", "path": self.db_path}
        except Exception as err:
            return {"available": False, "backend": "sqlite", "reason": str(err)}
