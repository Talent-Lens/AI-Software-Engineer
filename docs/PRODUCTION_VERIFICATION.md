# CodeGuardian Production Readiness & Verification Report

**Branch:** `fixess` (unmerged; benchmark suite & models untouched)

## 1. Summary of Architecture Changes

### RAG <-> GraphRAG <-> LangGraph <-> Sandbox Flow
- **`src/indexing/repo_manager.py` & `src/orchestrator/repo_analyzer.py`**: Unified `ManagedRepository` state in SQLAlchemy and ensured directory analysis calls `RepositoryManager.ensure_indexed(...)` (respecting `INDEX_WAIT_POLICY`) and passes the live collection into `RepositoryContextService`.
- **`src/api/schemas.py`, `src/api/routers/analyze.py`, `graph.py`**: Added optional `repo_id` and `model` to `AnalyzeRequest`, forwarded `repo_id`, `tenant_id`, and `preferred_model` through `/api/v1/analyze` and `/api/v1/analyze/jobs`, and preserved compatibility with isolated test mocks.
- **`src/context/repository_context.py`**: Connected `CodeKnowledgeGraph` (`GraphRetriever`) 1-hop expansion alongside `resolved_imports` and semantic neighbors inside `CONTEXT_TOKEN_BUDGET` to produce the shared `context_prefix`.
- **`src/indexing/vector_store.py` & `requirements-lite.txt`**: Made `chromadb`, `torch`, and `sentence-transformers` optional for 512 MB cloud deployments (Render Free), added `GeminiEmbeddingFunction`, `HttpEmbeddingFunction`, and `PgVectorCollection` (`VECTOR_STORE_BACKEND=pgvector|chroma|auto`), and coerced vector elements to Python `float` for portable SQL JSON serialization.

### Tiered Model Routing ("Weak for Easy, Strong for Hard")
- **`src/config/settings.py`, `src/agents/llm_client.py`, `src/agents/model_router.py`**: Centralized `GROQ_STRONG_MODEL` (`openai/gpt-oss-120b`) and `GROQ_FAST_MODEL` (`openai/gpt-oss-20b`), ignoring `"auto"` sentinel overrides.
- Wired `task_tier="strong"` on `bug_detection.py` (`detect_node`), `test_generation.py` (`generate_tests_node`), and deep `code_chat`; wired `task_tier="fast"` on `review_agent.py` (`review_node`), `security_auditor.py` (`security_node`), `documentation_agent.py`, and lighter `code_chat` queries.

### Sandbox Execution (`DockerBackend`, `E2BBackend`, `RemoteBackend`)
- **`src/sandbox/backends/docker_backend.py` & `src/sandbox/runner.py`**: Hardened container invocation with `/sandbox:ro`, `-p no:cacheprovider`, `--cap-drop=ALL`, `--security-opt=no-new-privileges`, `--read-only`, `--network none`, `--tmpfs /tmp:rw,noexec,nosuid,size=64m`, and support for `__REPO_PYTEST__` repo-wide integration checks.
- **`src/sandbox/backends/e2b_backend.py`**: Implemented zero-card E2B Firecracker microVM `SandboxBackend` (`SANDBOX_BACKEND=e2b` or `auto` fallback), uploading workspaces via `Sandbox.create`, executing `pytest -p no:cacheprovider`, and killing the sandbox in `finally`.
- **`src/sandbox/remote_server.py` & `Dockerfile.sandbox-runner`**: Implemented standalone HTTP runner (`GET /health`, `POST /run`) with fail-closed Bearer auth (`SANDBOX_REMOTE_TOKEN`) and relative path validation.
- **`src/orchestrator/repo_analyzer.py`**: Replaced host `subprocess.run` pytest execution in `run_integration_check` with `select_sandbox_backend().run(SandboxSpec(...))`.

### Security, Secrets, Tenant Isolation, Persistence & Deploy Config
- **Secrets & Fail-Closed Config**: Moved backend secrets out of `frontend/.env` into gitignored root `.env`, kept only `VITE_API_BASE_URL=` in `frontend/.env`, added `.env.example`, removed hardcoded JWT fallback secrets in `src/api/services/auth_service.py` and `src/api/services/github_app.py`, failed closed on missing `JWT_SECRET_KEY` when `APP_ENV=production` (`validate_security_settings`), failed closed in `verify_github_signature` / `/api/v1/github/webhook` unless `ALLOW_UNSIGNED_WEBHOOKS=true` outside production, and failed fast when remote DB fails if `ALLOW_SQLITE_FALLBACK=false`.
- **Auth, Path Guard & Multi-Tenant Scoping**: Added `tenant_id = Depends(get_tenant_id)` across `analytics.py`, `analyze.py`, `agents.py`, `chat.py`, `eval.py`, `feedback.py`, `retrieval.py`, `jobs.py`, `repos.py`, and `github.py` (`POST /github/review-pr`, `POST /github/analyze-repo`), scoped unified DB models & CRUD (`tenant_id` columns + migrations), and enforced `resolve_safe_workspace_path` (`src/api/services/path_guard.py`) against traversal and secret files.
- **Non-Blocking API & Migrations**: Converted sync blocking handlers to `def` / `run_in_threadpool`, parallelized `/api/v1/health` checks via `asyncio.gather`, added `JobStore().recover_orphaned_jobs()` in `server.py` startup `lifespan`, added Alembic migrations (`alembic.ini`, `alembic/env.py`, `alembic/versions/0001_unified_schema.py` excluding the `benchmark` schema), cleaned `requirements.txt`, added `requirements-lite.txt`, and updated `render.yaml` & `docker-compose.yml`.

### Frontend Auth, Spec Canvas & Cleanup
- **`frontend/src/services/api.ts`**: Added single-flight `refreshAccessToken()` + `authFetch()` 401 retry wrapper, plus optional `repo_id` and `model` forwarding in `startAnalyzeJob` / `analyzeCode`.
- **`frontend/src/components/LangGraphCanvas.tsx`**: Rendered the 8 canonical nodes dynamically from `pipelineState.spec` with status, latency, and logs driven by `pipelineState.fileProgressMap` and `pipelineState.events`.
- **`frontend/src/components/UnifiedWorkspace.tsx` & `App.tsx` & `Header.tsx` & `vite.config.ts`**: Stopped mixing `analyzeCodeFile` regex heuristics over backend results, added `AbortController` cleanup to polling loops, aligned the model selector options with tiered models (`auto` default), and fixed Vite proxy port `127.0.0.1:8000`.

---

## 2. Verification Results (Observed After Final Code Edits)

### Backend Automated Test Suite
- **Command:** `python -m pytest tests --ignore-glob="tests/test_benchmark_*.py" -m "not live_llm and not live_docker" -q --tb=short`
- **Result:** `316 passed, 4 skipped, 3 deselected, 2 warnings in 200.79s` (exit code `0`).
- **Scope Notes:** Deselected 3 tests marked `@pytest.mark.live_llm` / `@pytest.mark.live_docker`; excluded `tests/test_benchmark_*.py`; added `tests/test_production_readiness.py` covering model tiering, PgVector + GraphRAG + `context_node`, hardened Docker flags, mocked E2B execution & cleanup, fail-closed `remote_server.py`, production `401` + tenant isolation + path guard + no silent SQLite fallback + orphan recovery, and non-blocking `/health` under concurrent `/chat/code`.

### Alembic Schema Migration Check
- **Command:** `alembic upgrade head` against a temporary SQLite database (`ALEMBIC_DATABASE_URL`)
- **Result:** Exited `0`, applied `0001_unified_schema` (non-benchmark tables only).

### Frontend Tests & Production Build
- **Commands:** `cd frontend && npm test` and `npm run build`
- **Result:** `3 passed` test files (`5 passed` tests: `api.auth.test.ts`, `LangGraphCanvas.test.tsx`, `PipelineProgressPanel.test.tsx`) and `tsc && vite build` succeeded with exit code `0`.

### Live Full-Stack Smoke Check
- **Method:** Started Uvicorn (`127.0.0.1:8000`) and Vite dev server (`127.0.0.1:5173`), probed directly and through the Vite `/api` proxy:
  - `GET /api/v1/health` (direct & via Vite `5173`): HTTP `200`, `status: "ok"`, `database: "connected"`, `vector_store: "ready"`.
  - `GET /api/v1/pipeline/spec`: HTTP `200`, `node_count: 8`, `["context", "detect", "review", "security", "generate_tests", "sandbox", "analyze_results", "prepare_repair"]`.
  - `POST /api/v1/auth/register`, `GET /api/v1/auth/me`, `POST /api/v1/auth/refresh`: HTTP `200`, returned JWT pair and refreshed token cleanly.
  - `POST /api/v1/repos/register`, `POST /api/v1/analyze/jobs`, `GET /api/v1/jobs/{job_id}` on `tests/fixtures/crossfile_repo/checkout.py`: job completed (`status: "completed"`), emitting `context`, `detect`, `review`, `security`, `generate_tests`, `sandbox`, and `analyze_results` events (`context_status: "partial"`, `sandbox_status: "unavailable"` because Docker Desktop is stopped and no `E2B_API_KEY` was set locally).

### Live Container / Cloud MicroVM Execution (`NOT RUN`)
- **Live Docker (`DockerBackend` against Docker daemon):** **NOT RUN** — Docker Desktop daemon is not running locally (`failed to connect to the docker API at npipe:////./pipe/dockerDesktopLinuxEngine`). Verified via mocked CLI invocation tests in `tests/test_production_readiness.py` and `tests/test_sandbox_backends.py`.
- **Live E2B MicroVM (`E2BBackend` against `api.e2b.dev`):** **NOT RUN** — `E2B_API_KEY` is not yet provisioned in local `.env`. Verified end-to-end against a mocked `e2b` SDK (`Sandbox.create`, `files.write`, `commands.run`, `kill`) in `tests/test_production_readiness.py`.
- **Live PostgreSQL / pgvector migration (`SUPABASE_DB_URL`):** **NOT RUN** locally because `psycopg2` wheel is not installed in the local Python 3.9 Windows environment; `alembic upgrade head` verified cleanly on SQLite and Render deployment configures `psycopg2-binary` + `alembic upgrade head` via `requirements-lite.txt` and `render.yaml`.
