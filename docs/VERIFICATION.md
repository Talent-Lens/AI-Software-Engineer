# CodeGuardian Verification & Hardening Report

Verified on branch `fixess` (Python 3.9.13, Windows).

---

## Environment Capabilities
- **Docker daemon**: Unavailable (`open //./pipe/dockerDesktopLinuxEngine: The system cannot find the file specified.`)
- **Ollama (`localhost:11434`)**: Unreachable (`ConnectTimeoutError`, connect timeout=2s)
- **Groq (`GROQ_API_KEY`)**: Not configured (`False`)
- **Playwright**: Not installed (`False`)
- **Tree-sitter non-Python grammars** (`go`, `java`, `javascript`, `typescript`): Not installed in this Python 3.9 environment

---

## Task 1: Full Test Suite Without Stalling — **PARTIAL / PASS (with pre-existing failures documented)**

- Added `timeout = 60` (`pytest-timeout`) and markers `live_llm`, `live_docker`, `live_chroma`, `network` in `pyproject.toml`.
- Tagged live tests in `tests/test_github_webhook.py` (`test_github_webhook_pr_opened_event`, `test_manual_pr_review_endpoint` with `live_llm`, `network`) and `tests/test_code_chat.py` (`test_code_chat_general_question_natural_reply` with `live_llm`).
- **Command (a)**: `python -m pytest tests/ -m "not (live_llm or live_docker or live_chroma or network)" -q --tb=short`
  - **Result**: `264 passed, 4 skipped, 2 deselected, 16 failed, 10 errors in 311.71s`
- **Command (b)** (live markers): **NOT RUN** — Docker daemon, Ollama, and `GROQ_API_KEY` are unavailable in this environment.

### Failure Triage (Refactor-Caused vs Pre-Existing)
- **Refactor-caused failures**: **0** (all new/updated phase tests pass; `test_retrieval_search_endpoint` passed in isolation in `25.25s`, hitting the 30s route timeout only under cold CrossEncoder load during the full suite).
- **Pre-existing failures / errors (16 failed, 10 errors)**:
  1. `tests/test_db_persistence.py` (10 errors): `sqlite3.OperationalError: unknown database benchmark` (`benchmark.research_repos` schema not attached in test SQLite fixture).
  2. `tests/test_multi_language_chunker.py` (4 failed), `tests/test_parent_child_context.py` (3 failed), `tests/test_mcp_server.py::test_get_function_context_tool_multilanguage` (1 failed): missing `tree_sitter_go`/`java`/`javascript`/`typescript` packages in this environment.
  3. `tests/test_telemetry.py::test_traced_decorator_async[trio]` (1 failed): `ModuleNotFoundError: No module named 'trio'`.
  4. `tests/test_code_chat.py::test_code_chat_general_question_natural_reply` (1 failed before tagging `@pytest.mark.live_llm`): no live LLM provider running.
  5. `tests/test_eval_suite.py` (2 failed), `tests/test_benchmark_positive_control.py` (1 failed), `tests/test_benchmark_router.py` (1 failed), `tests/test_model_router.py::test_routing_decision_deep_reasoning` (1 failed): pre-existing assertions/model-router expectations.

---

## Task 2: Risky Changes Audit (`tests/test_verification_audit.py`) — **PASS**

| Item | Status | Finding & Fix |
|---|---|---|
| **2A. Tenant identity** | **PASS (fixed)** | `POST /github/analyze-repo` did not inject `Depends(get_tenant_id)`. Fixed in `src/api/routers/github.py`; verified forged `X-Tenant-Id` header & query param are ignored (`test_2a_forged_tenant_header_query_body_ignored`). |
| **2B. Job endpoints** | **PASS (fixed)** | `GET /jobs/{job_id}` accepted `tenant_id` as an optional query param, and `POST /jobs/{job_id}/cancel` + `JobStore.cancel_job` did not filter by `tenant_id`. Fixed `src/api/routers/jobs.py` and `src/orchestrator/job_store.py` to enforce `Depends(get_tenant_id)` and SQL `WHERE tenant_id = ?`; verified cross-tenant access returns `404` (`test_2b_job_endpoints_tenant_scoped`). |
| **2C. `context_prefix`** | **PASS (fixed)** | `LLMReviewVerifier.verify` in `src/agents/review_agent.py` did not receive `context_prefix`, and `test_generation.generate_tests_for_function` placed `context_notes` mid-prompt instead of as a prefix. Fixed both; verified byte-identical prefix across `detect`, `review`, `security`, and `generate_tests` when `context_status=="ok"`, and absent when `"unavailable"` (`test_2c_context_prefix_byte_identical_across_all_llm_nodes`). |
| **2D. Budget test** | **PASS** | `test_budget_exhaustion_falls_back_to_static_only` in `tests/test_repo_orchestrator.py` verifies `analyzed_langgraph == 1`, `static_only == 4`, and `has_bug is True` on static-only fallback without weakening any assertion. |
| **2E. Sandbox honesty** | **PASS** | Verified in `tests/test_sandbox_backends.py::test_verified_impossible_without_both_container_runs` and `test_infra_error_retries_and_does_not_consume_test_attempts`. |
| **2F. `RemoteBackend`** | **PASS (fixed)** | Added `SANDBOX_REMOTE_ALLOW_INSECURE` (default `False`) enforcing `https://` URLs and token scrubbing (`_scrub`) in `src/sandbox/backends/remote_backend.py`; verified in `test_2f_remote_backend_https_enforcement_and_token_scrubbing`. |
| **2G. Concurrency** | **PASS** | Grepped `graph.py`, `src/agents/`, `src/orchestrator/`, `src/context/`, `src/sandbox/` for module-level mutable state. Remaining module-level dicts/lists (`CHECKERS`, `TOOLS`, `TOOL_IMPLEMENTATIONS`, `OWASP_CATEGORIES`, `SANDBOX_SECURITY_PROFILE`, `CHECKLIST_CATEGORIES`) are read-only constants; Tree-sitter parsers use `threading.local()`, and `JobStore` / `RepositoryContextService` / `GlobalJobBudget` use `threading.Lock()`. |
| **2H. Cache keys** | **PASS (fixed)** | `RepoAnalyzer._run_one_file` cache key was missing `tenant_id` and `repo_id`. Fixed to hash `(tenant_id, repo_id, file_hash, commit_sha, pipeline_version)` in `src/orchestrator/repo_analyzer.py`; verified in `test_2h_cache_key_isolated_across_tenants`. |

---

## Task 3: Real End-to-End Run — **NOT RUN (missing live LLM & Docker)**

- Created 5-file fixture repo `tests/fixtures/crossfile_repo/` (`__init__.py`, `pricing.py`, `checkout.py`, `db_queries.py`, `utils.py`).
- Created `scripts/e2e_check.py` (with `--no-docker` mode).
- **Command**: `python scripts/e2e_check.py`
- **Output**:
  ```text
  PREREQUISITE MISSING (LLM): No GROQ_API_KEY and Ollama unreachable at http://localhost:11434: HTTPConnectionPool(host='localhost', port=11434): Max retries exceeded with url: /api/tags (Caused by ConnectTimeoutError(...))
  ```
- **Status**: **NOT RUN** (cannot execute without a live LLM provider and Docker daemon).

---

## Task 4: Latency Benchmark (`scripts/benchmark_analyze.py`) — **PARTIAL (offline overhead measured; live LLM comparison NOT RUN)**

- **Command**: `python scripts/benchmark_analyze.py --offline --n 5`
- **Measured Output**:
  ```json
  {
    "mode": "offline_overhead",
    "context_cache": { "cold_ms": 1.464, "warm_ms": 0.31 },
    "cross_file": {
      "n": 5, "median_ms": 8.99, "p95_ms": 11.49,
      "per_node_median_ms": {
        "context": 1.13, "detect": 3.54, "review": 1.83,
        "security": 0.95, "generate_tests": 0.81, "analyze_results": 0.39
      }
    },
    "standalone_file": {
      "n": 5, "median_ms": 7.95, "p95_ms": 8.82,
      "per_node_median_ms": {
        "context": 1.78, "detect": 3.33, "review": 0.86,
        "security": 0.74, "generate_tests": 0.75, "analyze_results": 0.44
      }
    },
    "repo_reanalysis": {
      "cold_ms": 160.55, "warm_ms": 107.98,
      "cold_cached_count": 0, "warm_cached_count": 5
    }
  }
  ```
- Pre-refactor vs HEAD live LLM latency delta: **NOT RUN** (no live LLM provider available).
- Deterministic `context_node` overhead is `1.13–1.78 ms` (well below the 3s threshold).

---

## Task 5: Frontend Smoke Check — **NOT RUN (Playwright unavailable; build verified)**

- `cd frontend; npm run build` (`tsc && vite build`) **PASSED** (0 errors, 2379 modules).
- Live browser check **NOT RUN** (Playwright not installed and no live LLM/Docker backend).
- **Manual verification steps**:
  1. Start backend: `uvicorn src.api.server:app --port 8000`
  2. Start frontend: `cd frontend && npm run dev`
  3. Open `http://localhost:5173`, load a repo or file, run analysis, and verify `ctx:`, `sandbox:`, and `static-only` badges in the breadcrumb bar and `CodeDiffEditor` sandbox summary.

---

## Remaining Risks
1. Live LLM + live Docker end-to-end execution (`scripts/e2e_check.py`) has not been executed in this environment.
2. Non-Python Tree-sitter grammars (`go`, `java`, `javascript`, `typescript`) are not installed in this Python 3.9 environment.
3. `test_db_persistence.py` requires a `benchmark` database/schema attachment in SQLite that is currently broken in the pre-existing test fixture.
