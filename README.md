# CodeGuardian — Autonomous AI Code Security & Verification Engine

CodeGuardian is a multi-agent code analysis, repair, and verification platform built with FastAPI, an 8-node LangGraph StateGraph, hybrid RAG + GraphRAG context grounding, tiered LLM routing, and dual isolated sandbox execution (hardened local/remote Docker containers and zero-card E2B Firecracker microVMs) with a React + Vite workbench.

---

## Architecture & 8-Node Pipeline

CodeGuardian executes analysis and repair verification through the 8-node LangGraph workflow defined in [`pipeline_spec.py`](pipeline_spec.py) and [`graph.py`](graph.py), exposed to the frontend via `GET /api/v1/pipeline/spec` and real-time job events:

```mermaid
flowchart TD
    A["Source Code / GitHub Repository"] --> B["Multi-Language AST Chunker (Tree-Sitter: Python, JS, TS, Go, Java)"]
    B --> C["Hybrid Index (PgVector or ChromaDB + Rank-BM25 + CodebaseGraph)"]
    C --> D["RepositoryContextService (Imports + RRF + GraphRAG Expansion)"]

    subgraph P ["8-Node LangGraph StateGraph"]
        N1["1. context"] --> N2["2. detect (Strong Tier)"]
        N2 --> N3["3. review (Fast Tier Gate)"]
        N3 --> N4["4. security (AST Scanner + Fast Tier)"]
        N4 --> N5["5. generate_tests (Strong Tier)"]
        N5 --> N6["6. sandbox (Original vs Patched)"]
        N6 --> N7["7. analyze_results"]
        N7 -- "Needs Repair (max 2 loops)" --> N8["8. prepare_repair"]
        N8 --> N2
    end

    D --> N1
    N7 --> G["Verified Patch, Diagnostics & GitHub PR Automation"]
```

### Key Subsystems

1. **Multi-Language AST & Context Grounding** ([`src/context/repository_context.py`](src/context/repository_context.py), [`src/retrieval/graph_rag.py`](src/retrieval/graph_rag.py))
   - Parses Python, JavaScript, TypeScript, Go, and Java with Tree-Sitter into hierarchical AST chunks.
   - Resolves local imports, combines dense retrieval + BM25 via Reciprocal Rank Fusion ($k=60$) and 1-hop `CodebaseGraph` caller/callee expansion (`GraphRetriever`), and formats a deterministic `context_prefix` bounded by `CONTEXT_TOKEN_BUDGET` with verified file/line provenance.
2. **Tiered Model Routing ("Weak for Easy, Strong for Hard")** ([`src/config/settings.py`](src/config/settings.py), [`src/agents/llm_client.py`](src/agents/llm_client.py), [`src/agents/model_router.py`](src/agents/model_router.py))
   - **Strong Tier (`GROQ_STRONG_MODEL`, default `openai/gpt-oss-120b`)**: `detect` (bug detection & patch synthesis), `generate_tests` (pytest suite generation), and `DEEP_REASONING` code chat queries.
   - **Fast Tier (`GROQ_FAST_MODEL`, default `openai/gpt-oss-20b`)**: `review` (fail-closed citation/patch verification), `security` (LLM pass over custom `SecurityASTScanner` findings), `documentation_agent`, and `FAST`/`BALANCED` chat queries.
   - **Local Dev Fallback**: Supports optional local Ollama (`OLLAMA_BASE_URL`) when cloud API keys are omitted.
3. **Zero-Card Cloud & Hardened Local Sandboxes** ([`src/sandbox/backends/`](src/sandbox/backends/__init__.py))
   - **E2B Firecracker MicroVMs (`E2BBackend`, `SANDBOX_BACKEND=e2b`)**: Ephemeral microVMs powered by `E2B_API_KEY` ($0 / no credit card free tier), suitable for PaaS hosts without a Docker daemon (e.g., Render Free).
   - **Hardened Local Docker (`DockerBackend`, `SANDBOX_BACKEND=docker`)**: Network-disabled containers (`--network none`, `--read-only`, `/sandbox:ro`, `--cap-drop=ALL`, `--security-opt=no-new-privileges`, `--tmpfs /tmp:rw,noexec,nosuid,size=64m`, `-p no:cacheprovider`).
   - **Remote HTTP Sandbox Runner (`RemoteBackend` + [`src/sandbox/remote_server.py`](src/sandbox/remote_server.py) + [`Dockerfile.sandbox-runner`](Dockerfile.sandbox-runner))**: Self-hosted Docker execution behind fail-closed Bearer `SANDBOX_REMOTE_TOKEN`.
   - Dual-sandbox verification runs generated tests against both `original` and `patched` code, and `run_integration_check` in [`src/orchestrator/repo_analyzer.py`](src/orchestrator/repo_analyzer.py) executes repo pytest suites inside `select_sandbox_backend()` rather than host subprocesses.
4. **Lightweight Cloud Storage & Migrations**
   - Uses PostgreSQL/Supabase (`PgVectorCollection` + Gemini API or HTTP embeddings via `EMBEDDING_PROVIDER` / `VECTOR_STORE_BACKEND`) with [`requirements-lite.txt`](requirements-lite.txt) to run within 512 MB RAM without `torch`, `sentence-transformers`, or `chromadb`.
   - Manages unified tenant-scoped schema via Alembic ([`alembic.ini`](alembic.ini), [`alembic/versions/0001_unified_schema.py`](alembic/versions/0001_unified_schema.py)), recovers orphaned `running`/`queued` jobs on startup, and fails fast if `ALLOW_SQLITE_FALLBACK=false` when Postgres is unreachable.
5. **Security, Auth & Spec-Driven React UI**
   - Enforces JWT authentication (`register`, `login`, `refresh`, `me`), `tenant_id` scoping across routes & database tables, path traversal/sensitive-file checks (`resolve_safe_workspace_path`), and fail-closed `APP_ENV=production` startup (`JWT_SECRET_KEY` required, `ALLOW_ANON_DEV=false`, `GITHUB_WEBHOOK_SECRET` required unless `ALLOW_UNSIGNED_WEBHOOKS=true` in dev).
   - React + Vite frontend drives [`LangGraphCanvas.tsx`](frontend/src/components/LangGraphCanvas.tsx) and [`PipelineProgressPanel.tsx`](frontend/src/components/PipelineProgressPanel.tsx) dynamically from `/api/v1/pipeline/spec` and `/api/v1/jobs/{job_id}` events, with single-flight `401` token refresh in [`api.ts`](frontend/src/services/api.ts).

---

## Installation & Setup

### Prerequisites
- **Python**: `3.9` – `3.11` (tested locally on `3.9.13`; Render blueprint targets `3.11.0`)
- **Node.js**: `18.x` or `20.x` with `npm`
- **Git**
- *(Optional)* **Docker Desktop / Engine** for local container sandboxing, or an **E2B API key** for cloud microVM sandboxing
- *(Optional)* **Ollama** for offline local LLM inference

### 1. Backend Setup

```bash
git clone https://github.com/Talent-Lens/AI-Software-Engineer.git
cd AI-Software-Engineer

python -m venv venv
# Windows:
venv\Scripts\activate
# Linux/macOS:
source venv/bin/activate

pip install --upgrade pip
# Full local ML stack (includes local ChromaDB & SentenceTransformers):
pip install -r requirements.txt
# OR lightweight 512 MB cloud stack (uses Gemini/HTTP embeddings + PgVector + E2B):
pip install -r requirements-lite.txt
```

### 2. Frontend Setup

```bash
cd frontend
npm install
cd ..
```

### 3. Environment Configuration

Copy [`.env.example`](.env.example) to `.env` at the repository root (keep backend secrets out of `frontend/.env`, which only accepts public `VITE_*` variables):

```env
APP_ENV=development
JWT_SECRET_KEY=replace-with-32-plus-char-random-secret
ALLOW_ANON_DEV=true
ALLOW_SQLITE_FALLBACK=true
ALLOW_UNSIGNED_WEBHOOKS=false

# Database (PostgreSQL / Supabase; local SQLite fallback when ALLOW_SQLITE_FALLBACK=true)
SUPABASE_DB_URL=
DATABASE_URL=

# Tiered LLM Routing
GROQ_API_KEY=
GROQ_STRONG_MODEL=openai/gpt-oss-120b
GROQ_FAST_MODEL=openai/gpt-oss-20b
OLLAMA_BASE_URL=http://localhost:11434
OLLAMA_MODEL=qwen2.5:7b

# LLM Resilience & Circuit Breaker (Optional; safe defaults shown)
LLM_ENABLED=true
LLM_TIMEOUT_SECONDS=10.0
LLM_CIRCUIT_BREAKER_THRESHOLD=3
LLM_COOLDOWN_SECONDS=60.0
LLM_CACHE_TTL_SECONDS=300.0

# Zero-Card Cloud Embeddings & PgVector
GEMINI_API_KEY=
GEMINI_EMBEDDING_MODEL=text-embedding-004
EMBEDDING_PROVIDER=auto
VECTOR_STORE_BACKEND=auto

# Production & Local Sandbox Backends
ENABLE_SANDBOX=true
SANDBOX_BACKEND=auto
E2B_API_KEY=
SANDBOX_REMOTE_URL=
SANDBOX_REMOTE_TOKEN=

# GitHub Integration, Webhooks & App Integration
GITHUB_TOKEN=ghp_...
GITHUB_WEBHOOK_SECRET=
GITHUB_CLIENT_ID=
GITHUB_CLIENT_SECRET=
FRONTEND_BASE_URL=http://localhost:5173
```

### 4. Database Migrations & Running Locally

```bash
# Apply unified database migrations
alembic upgrade head

# Start FastAPI backend (Swagger UI at http://127.0.0.1:8000/docs)
python -m uvicorn src.api.server:app --host 127.0.0.1 --port 8000 --reload

# In another terminal, start React + Vite frontend (http://127.0.0.1:5173, proxies /api to :8000)
cd frontend
npm run dev
```

---

## Model Context Protocol (MCP) Server

CodeGuardian includes an MCP server (`mcp>=1.0.0`) exposing repository indexing, hybrid/graph retrieval, and AST function context to **Claude Desktop**, **Claude Code**, **Cursor**, and **Windsurf**:

| Tool Name | Parameters | Description |
| :--- | :--- | :--- |
| `index_repository` | `path: str`, `reset: bool = False`, `incremental: bool = True`, `collection_name: str = "repo_index"`, `persist_path: str = "./chroma_db"` | Indexes a codebase with Tree-Sitter AST chunking and Git-diff incremental updates. |
| `search_codebase` | `query: str`, `top_k: int = 5`, `rerank: bool = True`, `collection_name: str = "repo_index"`, `persist_path: str = "./chroma_db"`, `use_graph: bool = False` | Hybrid vector + BM25 search with RRF and optional graph expansion / re-ranking. |
| `get_function_context` | `path: str`, `function_name: str`, `collection_name: str = "repo_index"`, `persist_path: str = "./chroma_db"` | Retrieves AST context for a function or class including imports and boundaries. |

```bash
python -m src.mcp.server --transport stdio
```

---

## Usage Examples

### Programmatic Pipeline Execution

```python
from graph import run_pipeline

result = run_pipeline("tests/fixtures/crossfile_repo/checkout.py")
print("Review Status:", result["review_status"])
print("Security Score:", result["security_response"]["details"]["scorecard"]["score"])
print("Sandbox Status:", result["sandbox_status"], "Fix Status:", result["fix_status"])
```

### REST API Calls

*(When `APP_ENV=production` or `ALLOW_ANON_DEV=false`, register/login via `/api/v1/auth/register` or `/api/v1/auth/login` and pass `-H "Authorization: Bearer <access_token>"`.)*

```bash
# Inspect live 8-node pipeline specification
curl http://127.0.0.1:8000/api/v1/pipeline/spec

# Start background single-file analysis job (with optional repo_id & model)
curl -X POST http://127.0.0.1:8000/api/v1/analyze/jobs \
  -H "Content-Type: application/json" \
  -d '{"filepath": "src/api/server.py"}'

# Poll job events & final report
curl http://127.0.0.1:8000/api/v1/jobs/<job_id>

# Synchronous analysis + SAST + dual-sandbox verification
curl -X POST http://127.0.0.1:8000/api/v1/analyze \
  -H "Content-Type: application/json" \
  -d '{"filepath": "src/api/server.py"}'

# Context-aware Code Q&A (uses tiered routing when model is omitted)
curl -X POST http://127.0.0.1:8000/api/v1/chat/code \
  -H "Content-Type: application/json" \
  -d '{"question": "Where are Bare Except handlers detected?", "filepath": "src/agents/bug_detection.py"}'
```

---

## Testing & Verification

Run the offline/mocked non-benchmark backend suite, frontend tests, and production build:

```bash
# Backend non-benchmark unit & integration suite
python -m pytest tests --ignore-glob="tests/test_benchmark_*.py" -m "not live_llm and not live_docker" -q --tb=short

# Frontend Vitest suite + TypeScript & Vite production build
cd frontend
npm test
npm run build
```

Latest verified results are documented in [`docs/PRODUCTION_VERIFICATION.md`](docs/PRODUCTION_VERIFICATION.md):
- **Backend offline suite**: `316 passed, 4 skipped, 3 deselected` (`tests/test_production_readiness.py`, `tests/test_pipeline_spec_and_events.py`, `tests/test_sandbox_backends.py`, `tests/test_repository_context.py`, `tests/test_repo_orchestrator.py`, `tests/test_pipeline_integration.py`, `tests/test_fastapi_server.py`, `tests/test_github_webhook.py`, `tests/test_telemetry.py`, `tests/test_model_router.py`, `tests/test_verification_audit.py`, and supporting modules).
- **Frontend suite & build**: `3` Vitest files (`5` tests) passed (`api.auth.test.ts`, `LangGraphCanvas.test.tsx`, `PipelineProgressPanel.test.tsx`) and `tsc && vite build` exited `0`.
- **Alembic migration**: `alembic upgrade head` verified cleanly on SQLite (`0001_unified_schema`).
- **Live local smoke**: Verified Uvicorn (`:8000`) + Vite proxy (`:5173`), `/api/v1/health`, `/api/v1/pipeline/spec`, `/api/v1/auth/register|me|refresh`, `/api/v1/repos/register`, and `/api/v1/analyze/jobs` on `tests/fixtures/crossfile_repo/checkout.py`.

---

## Production Deployment (Zero-Card Render Free Blueprint)

[`render.yaml`](render.yaml) configures two Render services:

1. **Backend Web Service (`ai-software-engineer-backend`)**
   - Build: `pip install --upgrade pip && pip install -r requirements-lite.txt`
   - Start: `alembic upgrade head && uvicorn src.api.server:app --host 0.0.0.0 --port $PORT`
   - Default production flags: `APP_ENV=production`, `ALLOW_ANON_DEV=false`, `ALLOW_SQLITE_FALLBACK=false`, `ALLOW_UNSIGNED_WEBHOOKS=false`, `SANDBOX_BACKEND=e2b`, `EMBEDDING_PROVIDER=gemini`, `VECTOR_STORE_BACKEND=pgvector`.
   - Required Render Dashboard secrets (`sync: false`): `SUPABASE_DB_URL`, `JWT_SECRET_KEY`, `GROQ_API_KEY`, `GEMINI_API_KEY`, `E2B_API_KEY`, `GITHUB_WEBHOOK_SECRET`.
2. **Frontend Static Site (`ai-software-engineer-frontend`)**
   - Builds `frontend/dist` and wires `VITE_API_BASE_URL` from the backend service.

For self-hosted Docker environments, [`docker-compose.yml`](docker-compose.yml) mounts `./data`, `./chroma_db`, and `/var/run/docker.sock`, or you can deploy [`Dockerfile.sandbox-runner`](Dockerfile.sandbox-runner) separately and set `SANDBOX_BACKEND=remote`, `SANDBOX_REMOTE_URL`, and `SANDBOX_REMOTE_TOKEN`.

---

## License

This project is licensed under the MIT License. See [LICENSE](LICENSE) for details.
