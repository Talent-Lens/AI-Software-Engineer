"""Unified persistent job store, event stream, and per-file result cache."""
from __future__ import annotations

import json
import os
import threading
import time
from typing import Any, Dict, List, Optional

from sqlalchemy import text

from src.db.models import AnalysisJob, FileResultCacheRecord, JobEventRecord
from src.db.session import get_store_session_factory


class JobStore:
    """Thread-safe persistent store for analysis jobs, lifecycle events, and file result cache."""

    def __init__(self, db_path: str | None = None) -> None:
        resolved_path = db_path or os.getenv("JOB_STORE_PATH", "").strip() or None
        self.db_path = resolved_path or "primary_db"
        self._lock = threading.Lock()
        self._session_factory, self._local_engine = get_store_session_factory(resolved_path)

    def _session(self):
        return self._session_factory()

    def create_job(
        self,
        job_id: str,
        repo_id: str,
        tenant_id: str = "default",
        total_files: int = 0,
    ) -> Dict[str, Any]:
        now = time.time()
        with self._lock:
            db = self._session()
            try:
                rec = AnalysisJob(
                    job_id=job_id,
                    tenant_id=tenant_id,
                    repo_id=repo_id,
                    status="queued",
                    total_files=total_files,
                    completed_files=0,
                    cancelled=False,
                    partial_results_json="[]",
                    created_at=now,
                    updated_at=now,
                )
                db.add(rec)
                db.commit()
            finally:
                db.close()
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
            db = self._session()
            try:
                rec = db.query(AnalysisJob).filter(AnalysisJob.job_id == job_id).first()
                if rec is None:
                    return
                rec.status = status
                rec.updated_at = now
                if total_files is not None:
                    rec.total_files = total_files
                if error is not None:
                    rec.error = error
                if final_report is not None:
                    rec.final_report_json = json.dumps(final_report, default=str)
                db.commit()
            finally:
                db.close()

    def append_partial_result(self, job_id: str, file_result: Dict[str, Any]) -> None:
        now = time.time()
        with self._lock:
            db = self._session()
            try:
                rec = db.query(AnalysisJob).filter(AnalysisJob.job_id == job_id).first()
                if rec is None:
                    return
                partials: List[Dict[str, Any]] = json.loads(rec.partial_results_json or "[]")
                partials.append(file_result)
                rec.partial_results_json = json.dumps(partials, default=str)
                rec.completed_files = int(rec.completed_files or 0) + 1
                rec.updated_at = now
                db.commit()
            finally:
                db.close()

    def cancel_job(self, job_id: str, tenant_id: str | None = None) -> bool:
        now = time.time()
        with self._lock:
            db = self._session()
            try:
                q = db.query(AnalysisJob).filter(AnalysisJob.job_id == job_id)
                if tenant_id is not None:
                    q = q.filter(AnalysisJob.tenant_id == tenant_id)
                rec = q.first()
                if rec is None:
                    return False
                rec.cancelled = True
                rec.status = "cancelled"
                rec.updated_at = now
                db.commit()
                return True
            finally:
                db.close()

    def is_cancelled(self, job_id: str) -> bool:
        with self._lock:
            db = self._session()
            try:
                rec = db.query(AnalysisJob).filter(AnalysisJob.job_id == job_id).first()
                return bool(rec and rec.cancelled)
            finally:
                db.close()

    def append_event(self, job_id: str, tenant_id: str, event: Dict[str, Any]) -> None:
        """Persist a single pipeline lifecycle event for a job."""
        now = time.time()
        file_key = str(event.get("file") or "")
        payload = json.dumps(event, default=str)
        with self._lock:
            db = self._session()
            try:
                db.add(
                    JobEventRecord(
                        job_id=job_id,
                        tenant_id=tenant_id,
                        file=file_key,
                        event_json=payload,
                        created_at=now,
                    )
                )
                rec = db.query(AnalysisJob).filter(AnalysisJob.job_id == job_id).first()
                if rec is not None:
                    rec.updated_at = now
                db.commit()
            finally:
                db.close()

    def get_events(
        self,
        job_id: str,
        tenant_id: str | None = None,
        after_seq: int = 0,
    ) -> List[Dict[str, Any]]:
        """Fetch persisted lifecycle events for `job_id`, optionally tenant-scoped."""
        with self._lock:
            db = self._session()
            try:
                q = db.query(JobEventRecord).filter(
                    JobEventRecord.job_id == job_id,
                    JobEventRecord.seq > after_seq,
                )
                if tenant_id is not None:
                    q = q.filter(JobEventRecord.tenant_id == tenant_id)
                rows = q.order_by(JobEventRecord.seq.asc()).all()
            finally:
                db.close()

        events: List[Dict[str, Any]] = []
        for r in rows:
            try:
                ev = json.loads(r.event_json)
                if isinstance(ev, dict):
                    ev["seq"] = r.seq
                    events.append(ev)
            except Exception:
                continue
        return events

    def get_job(self, job_id: str, tenant_id: str | None = None) -> Optional[Dict[str, Any]]:
        with self._lock:
            db = self._session()
            try:
                q = db.query(AnalysisJob).filter(AnalysisJob.job_id == job_id)
                if tenant_id:
                    q = q.filter(AnalysisJob.tenant_id == tenant_id)
                row = q.first()
                if row is None:
                    return None
                data = {
                    "job_id": row.job_id,
                    "tenant_id": row.tenant_id,
                    "repo_id": row.repo_id,
                    "status": row.status,
                    "total_files": row.total_files,
                    "completed_files": row.completed_files,
                    "cancelled": bool(row.cancelled),
                    "partial_results": json.loads(row.partial_results_json or "[]"),
                    "final_report": json.loads(row.final_report_json) if row.final_report_json else None,
                    "error": row.error,
                    "created_at": row.created_at,
                    "updated_at": row.updated_at,
                }
            finally:
                db.close()
        data["events"] = self.get_events(job_id, tenant_id=tenant_id)
        return data

    def recover_orphaned_jobs(self) -> int:
        """Mark any jobs left in `running`/`queued` after an unclean process restart as `failed`."""
        now = time.time()
        with self._lock:
            db = self._session()
            try:
                stuck = (
                    db.query(AnalysisJob)
                    .filter(AnalysisJob.status.in_(["running", "queued"]))
                    .all()
                )
                count = 0
                for job in stuck:
                    job.status = "failed"
                    job.error = job.error or "Job interrupted by server restart."
                    job.updated_at = now
                    count += 1
                if count:
                    db.commit()
                return count
            finally:
                db.close()

    def get_cached_file_result(self, cache_key: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            db = self._session()
            try:
                row = (
                    db.query(FileResultCacheRecord)
                    .filter(FileResultCacheRecord.cache_key == cache_key)
                    .first()
                )
                if row is None:
                    return None
                return json.loads(row.result_json)
            except Exception:
                return None
            finally:
                db.close()

    def set_cached_file_result(self, cache_key: str, result: Dict[str, Any]) -> None:
        now = time.time()
        payload = json.dumps(result, default=str)
        with self._lock:
            db = self._session()
            try:
                existing = (
                    db.query(FileResultCacheRecord)
                    .filter(FileResultCacheRecord.cache_key == cache_key)
                    .first()
                )
                if existing:
                    existing.result_json = payload
                    existing.created_at = now
                else:
                    db.add(
                        FileResultCacheRecord(
                            cache_key=cache_key,
                            result_json=payload,
                            created_at=now,
                        )
                    )
                db.commit()
            finally:
                db.close()

    def close(self) -> None:
        if self._local_engine is not None:
            self._local_engine.dispose()

    def health_check(self) -> Dict[str, Any]:
        try:
            with self._lock:
                db = self._session()
                try:
                    db.execute(text("SELECT 1")).fetchone()
                    dialect = db.bind.dialect.name if db.bind is not None else "sql"
                finally:
                    db.close()
            return {"available": True, "backend": dialect, "path": self.db_path}
        except Exception as err:
            return {"available": False, "backend": "sql", "reason": str(err)}
