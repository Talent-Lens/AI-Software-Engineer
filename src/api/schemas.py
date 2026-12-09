"""
Pydantic Request & Response Schemas for FastAPI API (TASK-FS1)
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional
from pydantic import BaseModel, Field, HttpUrl


class HealthResponse(BaseModel):
    status: str = "ok"
    version: str = "1.0.0"
    database: str = "connected"
    vector_store: str = "ready"
    timestamp: str
    llm_providers: Optional[dict[str, Any]] = None
    llm_status: Optional[dict[str, Any]] = None
    chroma: Optional[dict[str, Any]] = None
    sandbox: Optional[dict[str, Any]] = None
    job_store: Optional[dict[str, Any]] = None
    reranker: Optional[dict[str, Any]] = None


class AnalyzeRequest(BaseModel):
    filepath: str = Field(..., description="Path to the file to analyze relative to repo or absolute")
    query: Optional[str] = Field(None, description="Optional custom query or instructions for analysis")
    code: Optional[str] = Field(None, description="Optional inline source code for uploaded/pasted/remote files")
    language: Optional[str] = Field(None, description="Optional language hint for inline source code")
    repo_id: Optional[str] = Field(None, description="Optional registered repository ID for RAG context retrieval")
    model: Optional[str] = Field(None, description="Optional preferred LLM model identifier")


class AnalyzeResponse(BaseModel):
    filepath: str
    status: str
    pipeline_status: str = "completed"
    review_approved: bool = False
    review_status: Optional[str] = None
    agent_response: dict[str, Any]
    review: dict[str, Any]
    security_response: dict[str, Any]
    security_diff: dict[str, Any] = Field(default_factory=dict)
    attempts: int
    mode: Optional[str] = "llm"
    degraded_reason: Optional[str] = None
    proposed_fix: list[dict[str, Any]] = Field(default_factory=list)
    patched_code: Optional[str] = None
    patch_status: str = "no_fix_proposed"
    patch_error: Optional[str] = None
    fix_status: str = "no_fix_proposed"
    test_generation: dict[str, Any] = Field(default_factory=dict)
    sandbox_results: dict[str, Any] = Field(default_factory=dict)
    sandbox_results_original: dict[str, Any] = Field(default_factory=dict)
    sandbox_results_patched: dict[str, Any] = Field(default_factory=dict)
    test_analysis: dict[str, Any] = Field(default_factory=dict)
    test_attempts: int = 0
    repair_attempts: int = 0
    exit_reason: str = "completed"
    errors: list[str] = Field(default_factory=list)
    context_status: Optional[str] = None
    context_reason: Optional[str] = None
    sandbox_status: Optional[str] = None
    sandbox_reason: Optional[str] = None


class ChunkSchema(BaseModel):
    id: str
    file_path: str
    start_line: int
    end_line: int
    type: str
    name: str
    code: str
    parent_name: Optional[str] = None
    imports: list[str] = Field(default_factory=list)


class SearchRequest(BaseModel):
    query: str = Field(..., description="Semantic or keyword query")
    top_k: int = Field(5, ge=1, le=50)
    use_hybrid: bool = Field(True, description="Enable dense + BM25 hybrid search")
    rerank: bool = Field(True, description="Enable Cross-Encoder re-ranking")


class SearchResultItem(BaseModel):
    chunk: ChunkSchema
    score: float
    query: str


class SearchResponse(BaseModel):
    query: str
    total: int
    results: list[SearchResultItem]


class IndexRequest(BaseModel):
    repo_path: str = Field(..., description="Repository directory path to index")
    force_reindex: bool = Field(False, description="Re-index all files ignoring git diff cache")


class IndexResponse(BaseModel):
    status: str
    indexed_files: int
    total_chunks: int
    message: str


class EvalRequest(BaseModel):
    test_cases_file: Optional[str] = Field(None, description="Path to benchmark test cases JSON file")


class EvalResponse(BaseModel):
    status: str
    timestamp: str
    total_test_cases: int
    mean_context_recall: float
    mean_context_precision: float
    mean_faithfulness: float
    mean_mrr: float
    hits_at_1_rate: float
    hits_at_3_rate: float
    hits_at_5_rate: float
    hits_at_10_rate: float
    metrics: Optional[dict[str, Any]] = None
    results: list[dict[str, Any]]


class SecurityAuditRequest(BaseModel):
    filepath: str = Field(..., description="Path to source code file for SAST security audit")


class SecurityAuditResponse(BaseModel):
    filepath: str
    status: str
    scorecard: dict[str, Any]
    raw_response: dict[str, Any]
    mode: Optional[str] = "llm"
    degraded_reason: Optional[str] = None


class TestGenRequest(BaseModel):
    filepath: str = Field(..., description="Path to code file requiring unit test generation")
    target_function: Optional[str] = Field(None, description="Optional target function name")


class TestGenResponse(BaseModel):
    filepath: str
    status: str
    generated_test_code: str
    execution_result: dict[str, Any]
    mode: Optional[str] = "llm"
    degraded_reason: Optional[str] = None


class DocGenRequest(BaseModel):
    filepath: str = Field(..., description="Path to code file needing docstrings")


class DocGenResponse(BaseModel):
    filepath: str
    status: str
    updated_code: str
    verifier_report: dict[str, Any]
    mode: Optional[str] = "llm"
    degraded_reason: Optional[str] = None


class FeedbackRequest(BaseModel):
    query: str
    chunk_id: str
    file_path: str
    code_snippet: str
    feedback_type: str = Field(..., description="ACCEPT or REJECT")
    user_comment: Optional[str] = None


class FeedbackResponse(BaseModel):
    status: str
    event_id: str
    feedback_type: str
    message: str


class ChatMessage(BaseModel):
    role: str = Field(..., description="Role: 'user' | 'assistant' | 'system'")
    content: str = Field(..., description="Message content")


class CodeChatRequest(BaseModel):
    question: str = Field(..., description="User question about code, diff, or security findings")
    filepath: Optional[str] = Field(None, description="Path or name of active file")
    file_code: Optional[str] = Field(None, description="Original source code of active file")
    proposed_fix: Optional[str] = Field(None, description="Proposed verified fix / diff")
    security_findings: Optional[list[dict[str, Any]]] = Field(default_factory=list, description="Security findings / OWASP issues")
    history: Optional[list[ChatMessage]] = Field(default_factory=list, description="Previous messages in the conversation")
    model: Optional[str] = Field("qwen-2.5-coder-32b", description="Target LLM model identifier")


class CodeChatResponse(BaseModel):
    model_config = {"protected_namespaces": ()}
    answer: str = Field(..., description="LLM generated answer")
    model_used: str = Field(..., description="Model used to generate response")
    provider_used: str = Field(..., description="Provider used (groq, gemini, ollama, rule-engine)")
    line_references: list[int] = Field(default_factory=list, description="Line numbers referenced in the answer")
    files_referenced: list[str] = Field(default_factory=list, description="Files referenced in the answer")
    status: str = "completed"
    mode: Optional[str] = "llm"
    degraded_reason: Optional[str] = None



class BenchmarkRequest(BaseModel):
    """Request model for the benchmark endpoint.

    repo_url: Public HTTPS URL of the GitHub repository to evaluate, GitHub slug (owner/repo), or local directory path.
    test_type: Which independent judge to use. Options:
        - "security" – run Bandit on the repo.
        - "bugfix"   – run pytest on injected/fixed bugs.
        - "rag"      – future RAG evaluator.
    cve_ids: Optional list of CVE identifiers if you want to limit the test set.
    """
    repo_url: str
    test_type: str = "security"
    cve_ids: Optional[List[str]] = None

class BenchmarkResult(BaseModel):
    """Result of a single independent judge comparison."""
    total_cases: int
    detected_cases: int
    false_positives: int
    precision: float
    recall: float
    f1_score: float
    details: Optional[List[Dict[str, Any]]] = None

class BenchmarkResponse(BaseModel):
    """Response model for the benchmark endpoint.

    The `metrics` field contains the aggregated results from the selected judge.
    """
    status: str = "completed"
    repo_url: str
    test_type: str
    metrics: BenchmarkResult
    timestamp: str


# ==========================================
# AUTHENTICATION SCHEMAS
# ==========================================

class UserPublic(BaseModel):
    id: str
    email: str
    username: str
    display_name: Optional[str] = None
    avatar_url: Optional[str] = None
    role: str = "user"
    created_at: Optional[str] = None


class RegisterRequest(BaseModel):
    email: str = Field(..., description="User email address")
    username: str = Field(..., min_length=3, max_length=30)
    password: str = Field(..., min_length=8, max_length=128)
    display_name: Optional[str] = None


class LoginRequest(BaseModel):
    login: str = Field(..., description="Email or Username")
    password: str = Field(..., min_length=1)


class TokenResponse(BaseModel):
    access_token: str
    refresh_token: str
    token_type: str = "bearer"
    user: UserPublic


class RefreshTokenRequest(BaseModel):
    refresh_token: str


class AuthMessageResponse(BaseModel):
    message: str
    status: str = "ok"


