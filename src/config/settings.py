"""
Centralized typed settings via pydantic-settings.
All paths, URLs, model names, timeouts, and budgets are configurable via environment variables.
"""
from __future__ import annotations

from functools import lru_cache
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        protected_namespaces=(),
    )

    # --- LLM Providers ---
    ollama_base_url: str = Field(default="http://localhost:11434", alias="OLLAMA_BASE_URL")
    ollama_model: str = Field(default="qwen2.5:7b", alias="OLLAMA_MODEL")
    ollama_coder_model: str = Field(default="qwen2.5-coder:7b", alias="OLLAMA_CODER_MODEL")
    groq_api_url: str = Field(
        default="https://api.groq.com/openai/v1/chat/completions",
        alias="GROQ_API_URL",
    )
    groq_model: str = Field(default="openai/gpt-oss-120b", alias="GROQ_MODEL")
    groq_fallback_models: str = Field(
        default="openai/gpt-oss-20b,qwen/qwen3.8-27b",
        alias="GROQ_FALLBACK_MODELS",
    )
    groq_api_key: str = Field(default="", alias="GROQ_API_KEY")
    groq_input_token_budget: int = Field(default=6000, alias="GROQ_INPUT_TOKEN_BUDGET")
    groq_models_discovery_enabled: bool = Field(
        default=True, alias="GROQ_MODELS_DISCOVERY_ENABLED"
    )
    groq_max_retry_wait_seconds: float = Field(
        default=60.0, alias="GROQ_MAX_RETRY_WAIT_SECONDS"
    )
    groq_model_limits_json: str = Field(
        default="",
        alias="GROQ_MODEL_LIMITS_JSON",
        description="Optional JSON override mapping model_name -> {tpm, otpm, max_output_tokens, context_window}",
    )
    llm_timeout_seconds: float = Field(default=30.0, alias="LLM_TIMEOUT_SECONDS")
    llm_max_retries: int = Field(default=3, alias="LLM_MAX_RETRIES")

    # --- Vector Store & Embeddings ---
    chroma_persist_path: str = Field(default="./chroma_db", alias="CHROMA_PERSIST_PATH")
    chroma_host: str = Field(default="", alias="CHROMA_HOST")
    chroma_port: int = Field(default=8000, alias="CHROMA_PORT")
    embedding_model: str = Field(default="all-MiniLM-L6-v2", alias="EMBEDDING_MODEL")
    embedding_allow_fallback: bool = Field(default=False, alias="EMBEDDING_ALLOW_FALLBACK")
    model_cache_dir: str = Field(default="./data/model_cache", alias="MODEL_CACHE_DIR")
    reranker_model: str = Field(
        default="cross-encoder/ms-marco-MiniLM-L-6-v2", alias="RERANKER_MODEL"
    )
    reranker_enabled: bool = Field(default=True, alias="RERANKER_ENABLED")
    reranker_load_timeout_seconds: float = Field(
        default=2.0, alias="RERANKER_LOAD_TIMEOUT_SECONDS"
    )

    # --- Context Service ---
    context_token_budget: int = Field(default=4000, alias="CONTEXT_TOKEN_BUDGET")
    context_max_neighbors: int = Field(default=6, alias="CONTEXT_MAX_NEIGHBORS")
    context_dep_max_depth: int = Field(default=3, alias="CONTEXT_DEP_MAX_DEPTH")
    context_dep_max_files: int = Field(default=20, alias="CONTEXT_DEP_MAX_FILES")
    context_cache_size: int = Field(default=256, alias="CONTEXT_CACHE_SIZE")

    # --- Pipeline Budgets ---
    max_pipeline_llm_calls: int = Field(default=20, alias="MAX_PIPELINE_LLM_CALLS")
    max_pipeline_wall_clock_seconds: float = Field(
        default=150.0, alias="MAX_PIPELINE_WALL_CLOCK_SECONDS"
    )
    pipeline_version: str = Field(default="2.0.0", alias="PIPELINE_VERSION")

    # --- Sandbox ---
    enable_sandbox: bool = Field(default=True, alias="ENABLE_SANDBOX")
    sandbox_backend: Literal["docker", "remote", "auto"] = Field(
        default="auto", alias="SANDBOX_BACKEND"
    )
    sandbox_image: str = Field(default="codesandbox-runner:latest", alias="SANDBOX_IMAGE")
    sandbox_timeout_seconds: int = Field(default=30, alias="SANDBOX_TIMEOUT_SECONDS")
    sandbox_memory_limit: str = Field(default="256m", alias="SANDBOX_MEMORY_LIMIT")
    sandbox_cpu_limit: str = Field(default="0.5", alias="SANDBOX_CPU_LIMIT")
    sandbox_remote_url: str = Field(default="", alias="SANDBOX_REMOTE_URL")
    sandbox_remote_token: str = Field(default="", alias="SANDBOX_REMOTE_TOKEN")
    sandbox_remote_allow_insecure: bool = Field(
        default=False, alias="SANDBOX_REMOTE_ALLOW_INSECURE"
    )
    sandbox_remote_timeout_seconds: float = Field(
        default=45.0, alias="SANDBOX_REMOTE_TIMEOUT_SECONDS"
    )
    sandbox_infra_max_retries: int = Field(default=2, alias="SANDBOX_INFRA_MAX_RETRIES")

    # --- Repo Orchestrator & Job Store ---
    max_parallel_files: int = Field(default=4, alias="MAX_PARALLEL_FILES")
    max_repo_files: int = Field(default=50, alias="MAX_REPO_FILES")
    max_file_bytes: int = Field(default=250_000, alias="MAX_FILE_BYTES")
    per_file_timeout_seconds: float = Field(default=180.0, alias="PER_FILE_TIMEOUT_SECONDS")
    global_llm_concurrency: int = Field(default=4, alias="GLOBAL_LLM_CONCURRENCY")
    global_sandbox_concurrency: int = Field(default=2, alias="GLOBAL_SANDBOX_CONCURRENCY")
    job_llm_budget: int = Field(default=200, alias="JOB_LLM_BUDGET")
    job_wall_clock_seconds: float = Field(default=600.0, alias="JOB_WALL_CLOCK_SECONDS")
    job_store_path: str = Field(default="./data/jobs.db", alias="JOB_STORE_PATH")

    # --- GitHub & Indexing ---
    github_api_base_url: str = Field(
        default="https://api.github.com", alias="GITHUB_API_BASE_URL"
    )
    github_token: str = Field(default="", alias="GITHUB_TOKEN")
    index_wait_policy: Literal["wait", "proceed"] = Field(
        default="proceed", alias="INDEX_WAIT_POLICY"
    )
    index_wait_timeout_seconds: float = Field(
        default=30.0, alias="INDEX_WAIT_TIMEOUT_SECONDS"
    )

    # --- Database ---
    database_url: str = Field(default="sqlite:///./data/ai_engineer.db", alias="DATABASE_URL")


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return cached Settings instance."""
    return Settings()
