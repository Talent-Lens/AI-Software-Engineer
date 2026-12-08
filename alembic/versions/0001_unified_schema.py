"""Unified multi-tenant core schema for CodeGuardian (excluding benchmark schema).

Revision ID: 0001_unified_schema
Revises:
Create Date: 2026-12-08
"""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0001_unified_schema"
down_revision = None
branch_labels = None
depends_on = None


def _ensure_tenant_column(inspector: sa.Inspector, table_name: str, existing_tables: set[str]) -> None:
    if table_name not in existing_tables:
        return
    cols = {c["name"] for c in inspector.get_columns(table_name)}
    if "tenant_id" not in cols:
        op.add_column(
            table_name,
            sa.Column("tenant_id", sa.String(length=128), nullable=False, server_default="default"),
        )


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing = set(inspector.get_table_names())

    if "users" not in existing:
        op.create_table(
            "users",
            sa.Column("id", sa.String(length=36), primary_key=True),
            sa.Column("email", sa.String(length=320), nullable=False, unique=True),
            sa.Column("username", sa.String(length=100), nullable=False, unique=True),
            sa.Column("display_name", sa.String(length=200), nullable=True),
            sa.Column("hashed_password", sa.String(length=255), nullable=False),
            sa.Column("avatar_url", sa.String(length=1024), nullable=True),
            sa.Column("role", sa.String(length=20), nullable=False, server_default="user"),
            sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
            sa.Column("is_verified", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("last_login_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True)),
            sa.Column("updated_at", sa.DateTime(timezone=True)),
        )

    if "repositories" not in existing:
        op.create_table(
            "repositories",
            sa.Column("id", sa.String(length=36), primary_key=True),
            sa.Column("tenant_id", sa.String(length=128), nullable=False, server_default="default"),
            sa.Column("name", sa.String(length=255), nullable=False),
            sa.Column("owner", sa.String(length=255), nullable=True),
            sa.Column("url", sa.String(length=1024), nullable=True),
            sa.Column("default_branch", sa.String(length=100), server_default="main"),
            sa.Column("primary_language", sa.String(length=50), nullable=True),
            sa.Column("total_files", sa.Integer(), server_default="0"),
            sa.Column("total_chunks", sa.Integer(), server_default="0"),
            sa.Column("last_indexed_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("metadata_json", sa.JSON()),
            sa.Column("created_at", sa.DateTime(timezone=True)),
            sa.Column("updated_at", sa.DateTime(timezone=True)),
        )

    if "analysis_runs" not in existing:
        op.create_table(
            "analysis_runs",
            sa.Column("id", sa.String(length=36), primary_key=True),
            sa.Column("tenant_id", sa.String(length=128), nullable=False, server_default="default"),
            sa.Column("repo_id", sa.String(length=36), sa.ForeignKey("repositories.id", ondelete="SET NULL"), nullable=True),
            sa.Column("filepath", sa.String(length=1024), nullable=False),
            sa.Column("status", sa.String(length=50), server_default="completed"),
            sa.Column("attempts", sa.Integer(), server_default="1"),
            sa.Column("duration_ms", sa.Float(), server_default="0"),
            sa.Column("has_vulnerabilities", sa.Boolean(), server_default=sa.false()),
            sa.Column("has_bugs", sa.Boolean(), server_default=sa.false()),
            sa.Column("agent_response", sa.JSON()),
            sa.Column("review", sa.JSON()),
            sa.Column("security_response", sa.JSON()),
            sa.Column("patch_diff", sa.Text(), nullable=True),
            sa.Column("summary", sa.Text(), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True)),
        )

    if "eval_experiments" not in existing:
        op.create_table(
            "eval_experiments",
            sa.Column("id", sa.String(length=36), primary_key=True),
            sa.Column("tenant_id", sa.String(length=128), nullable=False, server_default="default"),
            sa.Column("experiment_name", sa.String(length=255), server_default="rag_triad_benchmark"),
            sa.Column("test_cases_file", sa.String(length=1024), nullable=True),
            sa.Column("total_test_cases", sa.Integer(), server_default="0"),
            sa.Column("mean_context_recall", sa.Float(), server_default="0"),
            sa.Column("mean_context_precision", sa.Float(), server_default="0"),
            sa.Column("mean_faithfulness", sa.Float(), server_default="0"),
            sa.Column("mean_mrr", sa.Float(), server_default="0"),
            sa.Column("hits_at_1_rate", sa.Float(), server_default="0"),
            sa.Column("hits_at_3_rate", sa.Float(), server_default="0"),
            sa.Column("hits_at_5_rate", sa.Float(), server_default="0"),
            sa.Column("hits_at_10_rate", sa.Float(), server_default="0"),
            sa.Column("results_summary", sa.JSON()),
            sa.Column("created_at", sa.DateTime(timezone=True)),
        )

    if "user_feedback" not in existing:
        op.create_table(
            "user_feedback",
            sa.Column("id", sa.String(length=36), primary_key=True),
            sa.Column("tenant_id", sa.String(length=128), nullable=False, server_default="default"),
            sa.Column("query", sa.Text(), nullable=False),
            sa.Column("chunk_id", sa.String(length=255), nullable=False),
            sa.Column("file_path", sa.String(length=1024), nullable=False),
            sa.Column("code_snippet", sa.Text(), nullable=True),
            sa.Column("feedback_type", sa.String(length=20), nullable=False),
            sa.Column("user_comment", sa.Text(), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True)),
        )

    if "audit_logs" not in existing:
        op.create_table(
            "audit_logs",
            sa.Column("id", sa.String(length=36), primary_key=True),
            sa.Column("tenant_id", sa.String(length=128), nullable=False, server_default="default"),
            sa.Column("action", sa.String(length=100), nullable=False),
            sa.Column("actor", sa.String(length=100), server_default="system"),
            sa.Column("entity_type", sa.String(length=50), nullable=True),
            sa.Column("entity_id", sa.String(length=36), nullable=True),
            sa.Column("details", sa.JSON()),
            sa.Column("created_at", sa.DateTime(timezone=True)),
        )

    if "github_installations" not in existing:
        op.create_table(
            "github_installations",
            sa.Column("id", sa.String(length=36), primary_key=True),
            sa.Column("user_id", sa.String(length=36), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False, unique=True),
            sa.Column("installation_id", sa.Integer(), nullable=False),
            sa.Column("account_login", sa.String(length=255), nullable=True),
            sa.Column("account_avatar_url", sa.String(length=1024), nullable=True),
            sa.Column("account_type", sa.String(length=50), server_default="User"),
            sa.Column("repository_selection", sa.String(length=50), server_default="selected"),
            sa.Column("created_at", sa.DateTime(timezone=True)),
            sa.Column("updated_at", sa.DateTime(timezone=True)),
        )

    if "analysis_jobs" not in existing:
        op.create_table(
            "analysis_jobs",
            sa.Column("job_id", sa.String(length=64), primary_key=True),
            sa.Column("tenant_id", sa.String(length=128), nullable=False, server_default="default"),
            sa.Column("repo_id", sa.String(length=255), nullable=False),
            sa.Column("status", sa.String(length=32), nullable=False, server_default="queued"),
            sa.Column("total_files", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("completed_files", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("cancelled", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("partial_results_json", sa.Text(), nullable=False, server_default="[]"),
            sa.Column("final_report_json", sa.Text(), nullable=True),
            sa.Column("error", sa.Text(), nullable=True),
            sa.Column("created_at", sa.Float(), nullable=False),
            sa.Column("updated_at", sa.Float(), nullable=False),
        )

    if "job_events" not in existing:
        op.create_table(
            "job_events",
            sa.Column("seq", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("job_id", sa.String(length=64), nullable=False),
            sa.Column("tenant_id", sa.String(length=128), nullable=False, server_default="default"),
            sa.Column("file", sa.String(length=1024), nullable=False),
            sa.Column("event_json", sa.Text(), nullable=False),
            sa.Column("created_at", sa.Float(), nullable=False),
        )
        op.create_index("idx_job_events_job_seq", "job_events", ["job_id", "seq"])

    if "file_result_cache" not in existing:
        op.create_table(
            "file_result_cache",
            sa.Column("cache_key", sa.String(length=128), primary_key=True),
            sa.Column("result_json", sa.Text(), nullable=False),
            sa.Column("created_at", sa.Float(), nullable=False),
        )

    if "managed_repositories" not in existing:
        op.create_table(
            "managed_repositories",
            sa.Column("tenant_id", sa.String(length=128), primary_key=True),
            sa.Column("repo_id", sa.String(length=255), primary_key=True),
            sa.Column("source_url", sa.String(length=1024), nullable=False, server_default=""),
            sa.Column("default_branch", sa.String(length=128), nullable=False, server_default="main"),
            sa.Column("local_path", sa.String(length=1024), nullable=True),
            sa.Column("last_indexed_commit", sa.String(length=64), nullable=True),
            sa.Column("index_status", sa.String(length=32), nullable=False, server_default="pending"),
            sa.Column("index_error", sa.Text(), nullable=True),
            sa.Column("updated_at", sa.Float(), nullable=False),
        )

    if "vector_collections" not in existing:
        op.create_table(
            "vector_collections",
            sa.Column("name", sa.String(length=128), primary_key=True),
            sa.Column("tenant_id", sa.String(length=128), nullable=False, server_default="default"),
            sa.Column("repo_id", sa.String(length=255), nullable=False, server_default="default"),
            sa.Column("metadata_json", sa.JSON()),
            sa.Column("created_at", sa.Float(), nullable=False),
            sa.Column("updated_at", sa.Float(), nullable=False),
        )

    if "code_chunk_vectors" not in existing:
        op.create_table(
            "code_chunk_vectors",
            sa.Column("collection_name", sa.String(length=128), primary_key=True),
            sa.Column("chunk_id", sa.String(length=255), primary_key=True),
            sa.Column("file_path", sa.String(length=1024), nullable=False, server_default=""),
            sa.Column("document", sa.Text(), nullable=False),
            sa.Column("metadata_json", sa.JSON()),
            sa.Column("embedding_json", sa.JSON(), nullable=False),
            sa.Column("created_at", sa.Float(), nullable=False),
        )
        op.create_index("idx_code_chunk_col_file", "code_chunk_vectors", ["collection_name", "file_path"])

    if "hard_negative_feedback" not in existing:
        op.create_table(
            "hard_negative_feedback",
            sa.Column("event_id", sa.String(length=64), primary_key=True),
            sa.Column("tenant_id", sa.String(length=128), nullable=False, server_default="default"),
            sa.Column("query", sa.Text(), nullable=False),
            sa.Column("chunk_id", sa.String(length=255), nullable=False),
            sa.Column("file_path", sa.String(length=1024), nullable=False),
            sa.Column("code_snippet", sa.Text(), nullable=False, server_default=""),
            sa.Column("feedback_type", sa.String(length=20), nullable=False),
            sa.Column("user_comment", sa.Text(), nullable=True),
            sa.Column("created_at", sa.Float(), nullable=False),
        )

    for tbl in ("repositories", "analysis_runs", "eval_experiments", "user_feedback", "audit_logs"):
        _ensure_tenant_column(inspector, tbl, existing)


def downgrade() -> None:
    for tbl in (
        "hard_negative_feedback",
        "code_chunk_vectors",
        "vector_collections",
        "managed_repositories",
        "file_result_cache",
        "job_events",
        "analysis_jobs",
        "github_installations",
        "audit_logs",
        "user_feedback",
        "eval_experiments",
        "analysis_runs",
        "repositories",
        "users",
    ):
        op.drop_table(tbl)
