-- ============================================================================
-- Migration 001: Supabase pgvector Code Chunks & Persistent Indexing Jobs
-- Run this once in Supabase SQL Editor (or psql) before enabling pgvector.
-- ============================================================================

CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE IF NOT EXISTS code_chunks (
    id TEXT PRIMARY KEY,
    repo_name TEXT NOT NULL DEFAULT 'default',
    file_path TEXT NOT NULL,
    start_line INTEGER NOT NULL DEFAULT 0,
    end_line INTEGER NOT NULL DEFAULT 0,
    chunk_type TEXT NOT NULL DEFAULT 'code_block',
    name TEXT NOT NULL DEFAULT '',
    parent_name TEXT,
    imports JSONB NOT NULL DEFAULT '[]'::jsonb,
    code TEXT NOT NULL,
    embedding_json JSONB,
    embedding vector(768),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- Ensure columns exist if SQLAlchemy Base.metadata.create_all() created code_chunks earlier
ALTER TABLE code_chunks ADD COLUMN IF NOT EXISTS embedding_json JSONB;
ALTER TABLE code_chunks ADD COLUMN IF NOT EXISTS embedding vector(768);

CREATE INDEX IF NOT EXISTS idx_code_chunks_repo ON code_chunks (repo_name);
CREATE INDEX IF NOT EXISTS idx_code_chunks_file ON code_chunks (file_path);
CREATE INDEX IF NOT EXISTS idx_code_chunks_embedding_hnsw
    ON code_chunks USING hnsw (embedding vector_cosine_ops);

CREATE TABLE IF NOT EXISTS indexing_jobs (
    id VARCHAR(64) PRIMARY KEY,
    repo_path VARCHAR(1024) NOT NULL,
    collection_name VARCHAR(255) NOT NULL DEFAULT 'repo_index',
    force_reindex BOOLEAN DEFAULT FALSE,
    status VARCHAR(32) NOT NULL DEFAULT 'queued',
    progress DOUBLE PRECISION DEFAULT 0.0,
    total_files INTEGER DEFAULT 0,
    processed_files INTEGER DEFAULT 0,
    indexed_files INTEGER DEFAULT 0,
    total_chunks INTEGER DEFAULT 0,
    error_message TEXT,
    created_at TIMESTAMPTZ DEFAULT NOW(),
    updated_at TIMESTAMPTZ DEFAULT NOW(),
    completed_at TIMESTAMPTZ
);

ALTER TABLE indexing_jobs ADD COLUMN IF NOT EXISTS progress DOUBLE PRECISION DEFAULT 0.0;
ALTER TABLE indexing_jobs ADD COLUMN IF NOT EXISTS total_files INTEGER DEFAULT 0;
ALTER TABLE indexing_jobs ADD COLUMN IF NOT EXISTS processed_files INTEGER DEFAULT 0;

CREATE INDEX IF NOT EXISTS idx_indexing_jobs_repo_path ON indexing_jobs (repo_path);
CREATE INDEX IF NOT EXISTS idx_indexing_jobs_status ON indexing_jobs (status);
