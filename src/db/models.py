"""
SQLAlchemy Database Models (TASK-FS6)
Enterprise Persistence for Repositories, Analysis Runs, Eval Experiments, Feedback, and Audit Logs.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional
from sqlalchemy import (
    Column,
    String,
    Integer,
    Float,
    Boolean,
    Text,
    DateTime,
    JSON,
    ForeignKey,
    Index,
)
from sqlalchemy.orm import declarative_base, relationship

Base = declarative_base()


def generate_uuid() -> str:
    return str(uuid.uuid4())


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


class Repository(Base):
    """
    Codebase repository metadata and indexing state.
    """
    __tablename__ = "repositories"

    id = Column(String(36), primary_key=True, default=generate_uuid)
    tenant_id = Column(String(128), nullable=False, default="default", index=True)
    name = Column(String(255), nullable=False, index=True)
    owner = Column(String(255), nullable=True)
    url = Column(String(1024), nullable=True)
    default_branch = Column(String(100), default="main")
    primary_language = Column(String(50), nullable=True)
    total_files = Column(Integer, default=0)
    total_chunks = Column(Integer, default=0)
    last_indexed_at = Column(DateTime(timezone=True), nullable=True)
    metadata_json = Column(JSON, default=dict)
    created_at = Column(DateTime(timezone=True), default=utc_now)
    updated_at = Column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)

    # Relationships
    analysis_runs = relationship("AnalysisRun", back_populates="repository", cascade="all, delete-orphan")

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "tenant_id": self.tenant_id,
            "name": self.name,
            "owner": self.owner,
            "url": self.url,
            "default_branch": self.default_branch,
            "primary_language": self.primary_language,
            "total_files": self.total_files,
            "total_chunks": self.total_chunks,
            "last_indexed_at": self.last_indexed_at.isoformat() if self.last_indexed_at else None,
            "metadata": self.metadata_json or {},
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
        }


class AnalysisRun(Base):
    """
    Historical record of LangGraph analysis & multi-agent pipeline executions.
    """
    __tablename__ = "analysis_runs"

    id = Column(String(36), primary_key=True, default=generate_uuid)
    tenant_id = Column(String(128), nullable=False, default="default", index=True)
    repo_id = Column(String(36), ForeignKey("repositories.id", ondelete="SET NULL"), nullable=True, index=True)
    filepath = Column(String(1024), nullable=False, index=True)
    status = Column(String(50), default="completed", index=True)  # completed, failed, in_progress
    attempts = Column(Integer, default=1)
    duration_ms = Column(Float, default=0.0)
    has_vulnerabilities = Column(Boolean, default=False, index=True)
    has_bugs = Column(Boolean, default=False)
    
    agent_response = Column(JSON, default=dict)
    review = Column(JSON, default=dict)
    security_response = Column(JSON, default=dict)
    patch_diff = Column(Text, nullable=True)
    summary = Column(Text, nullable=True)
    
    created_at = Column(DateTime(timezone=True), default=utc_now, index=True)

    # Relationships
    repository = relationship("Repository", back_populates="analysis_runs")

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "tenant_id": self.tenant_id,
            "repo_id": self.repo_id,
            "filepath": self.filepath,
            "status": self.status,
            "attempts": self.attempts,
            "duration_ms": self.duration_ms,
            "has_vulnerabilities": self.has_vulnerabilities,
            "has_bugs": self.has_bugs,
            "agent_response": self.agent_response or {},
            "review": self.review or {},
            "security_response": self.security_response or {},
            "patch_diff": self.patch_diff,
            "summary": self.summary,
            "created_at": self.created_at.isoformat() if self.created_at else None,
        }


class EvalExperiment(Base):
    """
    RAG Triad & Benchmark evaluation runs for regression tracking.
    """
    __tablename__ = "eval_experiments"

    id = Column(String(36), primary_key=True, default=generate_uuid)
    tenant_id = Column(String(128), nullable=False, default="default", index=True)
    experiment_name = Column(String(255), default="rag_triad_benchmark", index=True)
    test_cases_file = Column(String(1024), nullable=True)
    total_test_cases = Column(Integer, default=0)
    
    mean_context_recall = Column(Float, default=0.0)
    mean_context_precision = Column(Float, default=0.0)
    mean_faithfulness = Column(Float, default=0.0)
    mean_mrr = Column(Float, default=0.0)
    hits_at_1_rate = Column(Float, default=0.0)
    hits_at_3_rate = Column(Float, default=0.0)
    hits_at_5_rate = Column(Float, default=0.0)
    hits_at_10_rate = Column(Float, default=0.0)
    
    results_summary = Column(JSON, default=list)  # Detailed list of test case outputs
    created_at = Column(DateTime(timezone=True), default=utc_now, index=True)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "tenant_id": self.tenant_id,
            "experiment_name": self.experiment_name,
            "test_cases_file": self.test_cases_file,
            "total_test_cases": self.total_test_cases,
            "mean_context_recall": self.mean_context_recall,
            "mean_context_precision": self.mean_context_precision,
            "mean_faithfulness": self.mean_faithfulness,
            "mean_mrr": self.mean_mrr,
            "hits_at_1_rate": self.hits_at_1_rate,
            "hits_at_3_rate": self.hits_at_3_rate,
            "hits_at_5_rate": self.hits_at_5_rate,
            "hits_at_10_rate": self.hits_at_10_rate,
            "results_summary": self.results_summary or [],
            "created_at": self.created_at.isoformat() if self.created_at else None,
        }


class UserFeedback(Base):
    """
    Human-in-the-loop feedback (Accept/Reject) on code chunk retrieval and AI generated fixes.
    """
    __tablename__ = "user_feedback"

    id = Column(String(36), primary_key=True, default=generate_uuid)
    tenant_id = Column(String(128), nullable=False, default="default", index=True)
    query = Column(Text, nullable=False)
    chunk_id = Column(String(255), nullable=False, index=True)
    file_path = Column(String(1024), nullable=False)
    code_snippet = Column(Text, nullable=True)
    feedback_type = Column(String(20), nullable=False, index=True)  # accept, reject
    user_comment = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), default=utc_now, index=True)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "tenant_id": self.tenant_id,
            "query": self.query,
            "chunk_id": self.chunk_id,
            "file_path": self.file_path,
            "code_snippet": self.code_snippet,
            "feedback_type": self.feedback_type,
            "user_comment": self.user_comment,
            "created_at": self.created_at.isoformat() if self.created_at else None,
        }


class AuditLog(Base):
    """
    Enterprise audit logs for compliance, security scans, and agent modifications.
    """
    __tablename__ = "audit_logs"

    id = Column(String(36), primary_key=True, default=generate_uuid)
    tenant_id = Column(String(128), nullable=False, default="default", index=True)
    action = Column(String(100), nullable=False, index=True)  # e.g., "analyze_code", "eval_run", "user_feedback"
    actor = Column(String(100), default="system")
    entity_type = Column(String(50), nullable=True)  # e.g., "analysis_run", "eval_experiment"
    entity_id = Column(String(36), nullable=True, index=True)
    details = Column(JSON, default=dict)
    created_at = Column(DateTime(timezone=True), default=utc_now, index=True)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "tenant_id": self.tenant_id,
            "action": self.action,
            "actor": self.actor,
            "entity_type": self.entity_type,
            "entity_id": self.entity_id,
            "details": self.details or {},
            "created_at": self.created_at.isoformat() if self.created_at else None,
        }


class User(Base):
    """
    Enterprise user account model supporting authentication,
    RBAC, and security audit logs.
    """
    __tablename__ = "users"

    id = Column(String(36), primary_key=True, default=generate_uuid)
    email = Column(String(320), unique=True, nullable=False, index=True)
    username = Column(String(100), unique=True, nullable=False, index=True)
    display_name = Column(String(200), nullable=True)
    hashed_password = Column(String(255), nullable=False)
    avatar_url = Column(String(1024), nullable=True)
    role = Column(String(20), default="user", nullable=False)  # "user" | "admin" | "viewer"
    is_active = Column(Boolean, default=True, nullable=False)
    is_verified = Column(Boolean, default=False, nullable=False)
    last_login_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), default=utc_now, index=True)
    updated_at = Column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)

    def to_dict(self) -> Dict[str, Any]:
        """Convert model to public dict without exposing password hash."""
        return {
            "id": self.id,
            "email": self.email,
            "username": self.username,
            "display_name": self.display_name or self.username,
            "avatar_url": self.avatar_url,
            "role": self.role,
            "is_active": self.is_active,
            "is_verified": self.is_verified,
            "last_login_at": self.last_login_at.isoformat() if self.last_login_at else None,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
        }


class GitHubInstallation(Base):
    """
    Linked GitHub App installation record for an authenticated user.
    Enables server-side installation access tokens and repository access without PATs.
    """
    __tablename__ = "github_installations"

    id = Column(String(36), primary_key=True, default=generate_uuid)
    user_id = Column(String(36), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, unique=True, index=True)
    installation_id = Column(Integer, nullable=False, index=True)
    account_login = Column(String(255), nullable=True)
    account_avatar_url = Column(String(1024), nullable=True)
    account_type = Column(String(50), default="User")
    repository_selection = Column(String(50), default="selected")
    created_at = Column(DateTime(timezone=True), default=utc_now)
    updated_at = Column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)

    user = relationship("User", backref="github_installation")

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "user_id": self.user_id,
            "installation_id": self.installation_id,
            "account_login": self.account_login,
            "account_avatar_url": self.account_avatar_url,
            "account_type": self.account_type,
            "repository_selection": self.repository_selection,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
        }


class IndexingJob(Base):
    """
    Persistent background indexing job record for idempotency, progress tracking,
    and restart recovery.
    """
    __tablename__ = "indexing_jobs"

    id = Column(String(64), primary_key=True, default=lambda: f"job_{uuid.uuid4().hex[:12]}")
    repo_path = Column(String(1024), nullable=False, index=True)
    collection_name = Column(String(255), default="repo_index", nullable=False)
    force_reindex = Column(Boolean, default=False)
    status = Column(String(32), default="queued", nullable=False, index=True)  # queued | running | completed | failed
    progress = Column(Float, default=0.0)
    total_files = Column(Integer, default=0)
    processed_files = Column(Integer, default=0)
    indexed_files = Column(Integer, default=0)
    total_chunks = Column(Integer, default=0)
    error_message = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), default=utc_now, index=True)
    updated_at = Column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)
    completed_at = Column(DateTime(timezone=True), nullable=True)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "job_id": self.id,
            "repo_path": self.repo_path,
            "collection_name": self.collection_name,
            "force_reindex": bool(self.force_reindex),
            "status": self.status,
            "progress": round(float(self.progress or 0.0), 4),
            "total_files": self.total_files or 0,
            "processed_files": self.processed_files or 0,
            "indexed_files": self.indexed_files or 0,
            "total_chunks": self.total_chunks or 0,
            "error_message": self.error_message,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
            "completed_at": self.completed_at.isoformat() if self.completed_at else None,
        }


class CodeChunk(Base):
    """
    Persisted AST code chunk for hosted pgvector / SQLite hybrid retrieval.
    """
    __tablename__ = "code_chunks"

    id = Column(String(512), primary_key=True)
    repo_name = Column(String(255), nullable=False, default="default", index=True)
    file_path = Column(String(1024), nullable=False, index=True)
    start_line = Column(Integer, nullable=False, default=0)
    end_line = Column(Integer, nullable=False, default=0)
    chunk_type = Column(String(64), nullable=False, default="code_block")
    name = Column(String(255), nullable=False, default="")
    parent_name = Column(String(255), nullable=True)
    imports = Column(JSON, default=list)
    code = Column(Text, nullable=False)
    embedding_json = Column(JSON, nullable=True)
    created_at = Column(DateTime(timezone=True), default=utc_now)


class AnalysisJob(Base):
    """Unified background analysis job state (PostgreSQL in prod, SQLite in dev/tests)."""
    __tablename__ = "analysis_jobs"

    job_id = Column(String(64), primary_key=True)
    tenant_id = Column(String(128), nullable=False, default="default", index=True)
    repo_id = Column(String(255), nullable=False)
    status = Column(String(32), nullable=False, default="queued", index=True)
    total_files = Column(Integer, nullable=False, default=0)
    completed_files = Column(Integer, nullable=False, default=0)
    cancelled = Column(Boolean, nullable=False, default=False)
    partial_results_json = Column(Text, nullable=False, default="[]")
    final_report_json = Column(Text, nullable=True)
    error = Column(Text, nullable=True)
    created_at = Column(Float, nullable=False)
    updated_at = Column(Float, nullable=False)


class JobEventRecord(Base):
    """Persisted pipeline lifecycle events keyed by job_id, tenant_id, and file."""
    __tablename__ = "job_events"
    __table_args__ = (Index("idx_job_events_job_seq", "job_id", "seq"),)

    seq = Column(Integer, primary_key=True, autoincrement=True)
    job_id = Column(String(64), nullable=False, index=True)
    tenant_id = Column(String(128), nullable=False, default="default", index=True)
    file = Column(String(1024), nullable=False)
    event_json = Column(Text, nullable=False)
    created_at = Column(Float, nullable=False)


class FileResultCacheRecord(Base):
    """Deterministic per-file analysis result cache."""
    __tablename__ = "file_result_cache"

    cache_key = Column(String(128), primary_key=True)
    result_json = Column(Text, nullable=False)
    created_at = Column(Float, nullable=False)


class ManagedRepository(Base):
    """Tenant-scoped repository indexing registry (replaces isolated sqlite repositories table)."""
    __tablename__ = "managed_repositories"

    tenant_id = Column(String(128), primary_key=True)
    repo_id = Column(String(255), primary_key=True)
    source_url = Column(String(1024), nullable=False, default="")
    default_branch = Column(String(128), nullable=False, default="main")
    local_path = Column(String(1024), nullable=True)
    last_indexed_commit = Column(String(64), nullable=True)
    index_status = Column(String(32), nullable=False, default="pending")
    index_error = Column(Text, nullable=True)
    updated_at = Column(Float, nullable=False)


class VectorCollectionMeta(Base):
    """Collection provenance metadata for pgvector / DB-backed vector storage."""
    __tablename__ = "vector_collections"

    name = Column(String(128), primary_key=True)
    tenant_id = Column(String(128), nullable=False, default="default", index=True)
    repo_id = Column(String(255), nullable=False, default="default")
    metadata_json = Column(JSON, default=dict)
    created_at = Column(Float, nullable=False)
    updated_at = Column(Float, nullable=False)


class CodeChunkVector(Base):
    """Code chunk text + metadata + embedding vector stored in Postgres/DB."""
    __tablename__ = "code_chunk_vectors"
    __table_args__ = (Index("idx_code_chunk_col_file", "collection_name", "file_path"),)

    collection_name = Column(String(128), primary_key=True)
    chunk_id = Column(String(255), primary_key=True)
    file_path = Column(String(1024), nullable=False, default="")
    document = Column(Text, nullable=False)
    metadata_json = Column(JSON, default=dict)
    embedding_json = Column(JSON, nullable=False, default=list)
    created_at = Column(Float, nullable=False)


class HardNegativeFeedbackRecord(Base):
    """Tenant-scoped HITL hard-negative feedback store persisted in the database."""
    __tablename__ = "hard_negative_feedback"

    event_id = Column(String(64), primary_key=True)
    tenant_id = Column(String(128), nullable=False, default="default", index=True)
    query = Column(Text, nullable=False)
    chunk_id = Column(String(255), nullable=False)
    file_path = Column(String(1024), nullable=False)
    code_snippet = Column(Text, nullable=False, default="")
    feedback_type = Column(String(20), nullable=False, index=True)
    user_comment = Column(Text, nullable=True)
    created_at = Column(Float, nullable=False)

