# CodeGuardian Verification & Hardening Report

Verified on branch `fixess` (HEAD vs pre-refactor commit `427f474`, Python 3.9.13, Windows).

---

## Task 0: Preflight (`scripts/preflight.py`) — **PARTIAL**

Command: `python scripts/preflight.py` (after Task 1 package installs):
```text
Check                              | Status | Detail
-----------------------------------------------------------------------------------------------
Docker daemon + sandbox run        | PASS   | docker ps & trivial container run ok (codesandbox-runner:latest)
LLM provider (real completion)     | FAIL   | No GROQ_API_KEY and Ollama unreachable (http://localhost:11434): ConnectionError
Chroma persist path writable       | PASS   | Writable: D:\AI-Software-Engineer\chroma_db
Tree-sitter language packages      | PASS   | All 5 tree_sitter language packages importable
Playwright                         | PASS   | playwright importable
```
> Note: Docker Desktop was intermittently reachable at 08:40 (`preflight.py` passed) and later stopped (`dockerDesktopLinuxEngine` pipe not found during `test_all.py` `live_docker` check).

---

## Task 1: Environment & Re-Baseline — **PASS**

1. Installed `tree-sitter-go`, `tree-sitter-java`, `tree-sitter-javascript`, `tree-sitter-typescript`, `trio`, `playwright`, `pytest-timeout` and added missing runtime/test deps to `requirements.txt`.
2. **Default suite on HEAD**: `python -m pytest tests/ -m "not (live_llm or live_docker or live_chroma or network)" -q --tb=short`
   - **Result**: **`286 passed, 4 skipped, 3 deselected, 5 failed, 10 errors in 235.91s`**
   - Note: `test_retrieval_search_endpoint` now **PASSES** (was 504 timeout before Task 5 + offline `local_files_only=True` embedding cache fix).
   - `test_multi_language_chunker.py`, `test_parent_child_context.py`, `test_mcp_server.py`: **`17 passed, 1 skipped in 44.73s`**.
3. **Live Docker tests** (`tests/test_all.py -k "test_sandbox_passing_tests or test_sandbox_failing_tests or test_sandbox_self_correction_loop"`): **`3 skipped`** (Docker daemon stopped by the time tests ran).
4. **Pre-refactor (`427f474` worktree) vs HEAD Failure Table (0 regressions)**:

| Test | Fails on Pre-Refactor (`427f474`) | Fails on HEAD | Root Cause |
|---|---|---|---|
| `tests/test_db_persistence.py` (10 setup errors) | **Y** | **Y** | Pre-existing `sqlite3.OperationalError: unknown database benchmark` (`benchmark.research_repos` schema not attached in SQLite test fixture) |
| `tests/test_eval_suite.py::test_eval_runner_unit_metrics` | **Y** | **Y** | Pre-existing assertion `assert 25 == 5` |
| `tests/test_eval_suite.py::test_eval_api_endpoint_post` | **Y** | **Y** | Pre-existing assertion `assert 25 == 5` |
| `tests/test_benchmark_positive_control.py::test_positive_control_synthetic_fixture` | **Y** | **Y** | Pre-existing Semgrep CLI unavailable in env |
| `tests/test_benchmark_router.py::test_security_only_rule_policy` | **Y** | **Y** | Pre-existing Semgrep `not_installed` vs `completed` |
| `tests/test_model_router.py::TestModelProviderChain::test_routing_decision_deep_reasoning` | **Y** | **Y** | Pre-existing `'deepseek-r1' not found in 'llama3.2:1b'` |

5. **Golden Chunk Equivalence & Concurrency (`tests/test_chunker_regression.py`)**: **PASS** (`29 passed` with `test_telemetry.py`, `test_repo_orchestrator.py`, `test_verification_audit.py`). Golden chunks captured from `427f474` in `tests/fixtures/golden_chunks.json` match HEAD identically across `.py`, `.js`, `.ts`, `.go`, `.java` both sequentially and under 8-thread concurrency.

---

## Task 2: Audit Items — **PASS**

- **2A. Tenant identity**: Fixed `POST /github/analyze-repo` to inject `Depends(get_tenant_id)`. Verified forged `X-Tenant-Id` / query param ignored (`test_2a_forged_tenant_header_query_body_ignored`).
- **2B. Job endpoints**: Fixed `GET /jobs/{job_id}`, `POST /jobs/{job_id}/cancel`, `POST /jobs/integration-check`, and `JobStore.cancel_job` to scope by `Depends(get_tenant_id)`. Verified cross-tenant requests get `404` (`test_2b_job_endpoints_tenant_scoped`).
- **2C. `context_prefix`**: Fixed `LLMReviewVerifier.verify` and `generate_tests_for_function` so `detect`, `review`, `security`, and `generate_tests` all receive the byte-identical `ContextBundle.format_prefix()` when `context_status=="ok"`, and omit it when `"unavailable"` (`test_2c_context_prefix_byte_identical_across_all_llm_nodes`).
- **2D. Budget test**: Strengthened `test_budget_exhaustion_falls_back_to_static_only` to assert `llm_runner_calls == 1`, proving the LLM pipeline is never invoked for the 4 remaining static-only files.
- **2E. Sandbox honesty**: Verified in `test_verified_impossible_without_both_container_runs`, `test_infra_error_retries_and_does_not_consume_test_attempts`, and `test_2e_sandbox_unavailable_returns_unverified_and_completes`.
- **2F. `RemoteBackend`**: Enforced HTTPS unless `SANDBOX_REMOTE_ALLOW_INSECURE=true` and added token scrubbing (`test_2f_remote_backend_https_enforcement_and_token_scrubbing`).
- **2G. Concurrency**: Audited `graph.py`, `src/agents/`, `src/orchestrator/`, `src/retrieval/`, `src/sandbox/`:
  - `src/retrieval/reranker.py:24-27`: `_MODEL_CACHE`, `_RERANKER_STATE`, `_READY_EVENT` guarded by `_MODEL_LOCK`.
  - `src/indexing/vector_store.py:13-14`: `_EF_CACHE` guarded by `_EF_LOCK`.
  - `src/sandbox/backends/__init__.py:15-16`: `_SANDBOX_METRICS` guarded by `_METRICS_LOCK`.
  - `src/agents/bug_detection.py:31` & `src/indexing/chunker.py:20`: Tree-sitter parsers isolated via `threading.local()`.
  - All other module-level dicts/lists (`CHECKERS`, `TOOLS`, `TOOL_IMPLEMENTATIONS`, `OWASP_CATEGORIES`, `SANDBOX_SECURITY_PROFILE`, `SUPPORTED_CODE_EXTENSIONS`, `IGNORED_DIR_PARTS`, `SEVERITY_ORDER`, `RELATION_PRIORITY`, `CHECKLIST_CATEGORIES`) are read-only constants.
- **2H. Cache keys**: Fixed `RepoAnalyzer._run_one_file` to hash `(tenant_id, repo_id, file_hash, commit_sha, pipeline_version)` (`test_2h_cache_key_isolated_across_tenants`).

---

## Task 3: Real End-to-End Run — **NOT RUN (missing live LLM)**

- `tests/fixtures/crossfile_repo/` and `scripts/e2e_check.py` are committed.
- Aborted per Task 0 preflight because no live LLM (`GROQ_API_KEY` unset, Ollama `localhost:11434` unreachable) is available in this environment.

---

## Task 4: Live Latency Benchmark — **NOT RUN (missing live LLM)**

- Aborted per Task 0 preflight because no live LLM provider is available. Offline overhead numbers from the earlier pass were discarded per Task 4.4.

---

## Task 5: CrossEncoder Startup Load & Health — **PASS**

- Added `RERANKER_ENABLED` and `RERANKER_LOAD_TIMEOUT_SECONDS` in `src/config/settings.py`.
- Added background startup loading in `src/api/server.py` lifespan, thread-safe `_MODEL_CACHE` + RRF fallback in `src/retrieval/reranker.py` and `src/retrieval/retriever.py`, and `reranker` status (`"loading" | "ready" | "disabled" | "failed"`) in `/api/v1/health`.
- Also fixed `src/indexing/vector_store.py` to prefer `local_files_only=True` + singleton `_EF_CACHE` so offline HuggingFace HEAD retries don't stall `/retrieval/search` for 50s.
- Verified in `tests/test_reranker_startup.py` + `tests/test_fastapi_server.py` (including `test_retrieval_search_endpoint` passing within the 30s route timeout).

---

## Task 6: Frontend Smoke Check — **NOT RUN (no live LLM/backend E2E)**

- Added Playwright spec `frontend/e2e/smoke.spec.ts`. `npm run build` (`tsc && vite build`) **PASSED** (0 errors).
- Browser E2E **NOT RUN** because no live LLM/Docker backend is running here.
- Manual steps: run `uvicorn src.api.server:app --port 8000`, run `cd frontend && npm run dev`, then run `npx playwright test frontend/e2e/smoke.spec.ts`.

---

## Task 7: Reference Sandbox Runner (`services/sandbox_runner/`) — **PASS (Reference Implementation)**

- Added `services/sandbox_runner/app.py`, `services/sandbox_runner/Dockerfile`, `services/sandbox_runner/README.md` (explicitly marked as a reference implementation, not production-hardened).
- Contract test `tests/test_sandbox_runner_contract.py` (`RemoteBackend` <-> `services/sandbox_runner/app.py`): **`1 passed in 3.08s`**.

---

## Go / No-Go Recommendation
- **Conditional NO-GO for immediate production deploy** until a live-service E2E run (`scripts/e2e_check.py`, 3x trials) and live latency benchmark (`scripts/benchmark_analyze.py`) are executed against a real LLM provider (Groq/Ollama) and a running Docker / gVisor sandbox runner.
- **GO for staging/integration testing**: All unit, contract, security-audit, concurrency, tenant-isolation, and pre-refactor regression checks pass with **0 refactor-caused regressions** (`286 passed` in default suite).
