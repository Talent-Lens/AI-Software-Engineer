# CodeGuardian Verification & Hardening Report

Verified on branch `fixess` (HEAD vs pre-refactor commit `427f474`, Python 3.9.13, Windows).

---

## Summary Status Table

| Area / Claim | Status | Scope / Notes |
|---|---|---|
| **Default Test Suite (`pytest -m "not (live_llm or live_docker or live_chroma or network or semgrep or external_cli)"`)** | **PASS with mocks** | `309 passed, 1 skipped, 5 deselected, 0 failed, 0 errors` in 221.85s |
| **Task 1: Embedding model provenance & mismatch detection** | **PASS with mocks** | `tests/test_embedding_consistency.py` (`3 passed`): dim mismatch, same-dim different-name, legacy collection `needs_reindex`, `EMBEDDING_ALLOW_FALLBACK`, BM25 fallback |
| **Task 1: Model pre-download script (`scripts/download_models.py`)** | **PASS** (script & Dockerfile added) | Bakes `EMBEDDING_MODEL` & `RERANKER_MODEL` into `MODEL_CACHE_DIR` |
| **Task 2: Red test suite root-cause fixes** | **PASS** | Fixed `test_db_persistence.py` (attach `:memory:` as `benchmark`), `test_eval_suite.py` (`len(GOLDEN_BENCHMARK_DATASET)`), `test_model_router.py` (actual offline fallback chain), and marked 2 external CLI tests (`semgrep`, `external_cli`) |
| **Task 3: Preflight & live-check harness** | **PASS (scripts)** / **NOT RUN (live)** | `scripts/preflight.py`, `scripts/run_live_checks.py`, `docs/RUNBOOK_LIVE_CHECKS.md` ready; live LLM unreachable (`GROQ_API_KEY` unset, Ollama `localhost:11434` ConnectionError) |
| **Task 4: Reference sandbox runner (`services/sandbox_runner/`)** | **PASS against local process** | `tests/test_sandbox_runner_contract.py` (`5 passed`): auth 401/403, size/count/traversal 400/413, timeout kill, workspace cleanup, 8-way concurrency |
| **Task 5: CrossEncoder startup load & `/health`** | **PASS with mocks** | Background load at FastAPI lifespan, RRF fallback while loading, non-blocking `get_embedding_health()`, `test_retrieval_search_endpoint` passes <30s |
| **Multi-language Chunker Golden Equivalence & Concurrency** | **PASS against real tree-sitter** | `tests/test_chunker_regression.py` matches `427f474` golden JSON across `.py`, `.js`, `.ts`, `.go`, `.java` under 8-thread concurrency |
| **Real E2E (`scripts/e2e_check.py` 3x) & Live Latency Benchmark** | **NOT RUN** | Requires `GROQ_API_KEY` or running Ollama + Docker in owner's terminal |
| **Playwright Frontend Smoke (`frontend/e2e/smoke.spec.ts`)** | **NOT RUN** | `npm run build` (`tsc && vite build`) **PASS**; browser E2E requires running backend + frontend |

---

## Task 2 Before / After Table

| Test Group | Before | After | Root Cause & Fix |
|---|---|---|---|
| `tests/test_db_persistence.py` (10 tests) | 10 setup errors (`unknown database benchmark`) | **10 passed** | `test_engine` didn't attach `:memory:` as `benchmark` like `src/db/session.py`; added `@event.listens_for(test_engine, "connect")` |
| `tests/test_eval_suite.py` (2 tests) | 2 failed (`assert 25 == 5`) | **2 passed** | `GOLDEN_BENCHMARK_DATASET` expanded to 25 items while test hardcoded `5`; updated to `len(GOLDEN_BENCHMARK_DATASET)` |
| `tests/test_model_router.py` (1 test) | 1 failed (`'deepseek-r1' not found in 'llama3.2:1b'`) | **1 passed** | `ModelProviderChain.get_routing_decision` switched offline fallback to `llama3.2:1b`; updated assertion |
| `tests/test_benchmark_positive_control.py` & `test_benchmark_router.py` (2 tests) | 2 failed (Semgrep/Bandit CLI not installed) | **2 deselected** (`@pytest.mark.semgrep`, `@pytest.mark.external_cli`) | Marked as requiring external CLI binaries |

---

## Preflight Output (Agent Environment)

```text
Check                              | Status | Detail
-----------------------------------------------------------------------------------------------
Docker daemon + sandbox run        | PASS   | docker ps & trivial container run ok (codesandbox-runner:latest)
LLM provider (real completion)     | FAIL   | No GROQ_API_KEY and Ollama unreachable (http://localhost:11434): ConnectionError
Chroma persist path writable       | PASS   | Writable: D:\AI-Software-Engineer\chroma_db
Tree-sitter language packages      | PASS   | All 5 tree_sitter language packages importable
Playwright                         | PASS   | playwright importable
```

---

## Go / No-Go Recommendation
- **GO for staging / CI**: Default suite is **100% green (`309 passed, 0 failed, 0 errors`)**, embedding mismatch protection and offline model caching are verified, and the reference sandbox runner contract is verified.
- **Conditional NO-GO for production release** until the owner runs `scripts/run_live_checks.py` in their terminal (see `docs/RUNBOOK_LIVE_CHECKS.md`) and confirms 3/3 E2E passes and acceptable live LLM latency.


---

## Live-Run Defect Fixes (`docs/FINDINGS_LIVE.md`)

| Item | Status | Scope / Notes |
|---|---|---|
| **Task 1: E2E streaming & fail-loudly + throttle stats** | **PASS (verified)** | `scripts/run_live_checks.py` streams & tees to `docs/live_results/e2e_run_N.log`, fails loudly on empty/error/missing JSON, and writes `x/3` per-assertion + throttle tables; fixed baseline `ROOT` in `scripts/benchmark_analyze.py` |
| **Task 2: Review gate fail-closed (`unreviewed`)** | **PASS with mocks** | `review_agent.py` returns `review_status="unreviewed"`, `approved=False`; `graph.py` `route_after_review` proceeds without wasting review retries or approving |
| **Task 3: Rate-limit- & token-aware Groq client** | **PASS with fake HTTP boundary** | `src/agents/llm_client.py` enforces per-model `tpm`/`otpm`/`max_output_tokens`, honors `Retry-After` / `"try again in Ns"`, retries HTTP 400 `json_validate_failed` without `response_format`, and records `throttle_stats` (`tests/test_live_fixes.py`) |
| **Task 4: Cross-file attribution & snippet re-anchoring** | **PASS with mocks** | `bug_detection.py` resolves `file`/`pricing.apply_discount` to imported file, deterministically re-anchors shifted line numbers, and `review_agent.py` + `repository_context.py` validate `line_start`/`line_end` against `ContextBundle` |
| **Task 5: Relative-import sandbox & SQLi `visit_Return`** | **PASS against real local pytest** | `docker_backend.py` wraps flat relative-import targets in `_pkg/` (no `ImportError`), `graph.py` passes `file_overrides` for cross-file patched runs, and `SecurityASTScanner.visit_Return` flags SQL f-strings in `db_queries.py` |
| **Task 6: Pydantic warning & Python >=3.9** | **PASS** | Added `protected_namespaces=()` in `Settings`, `requires-python = ">=3.9"` in `pyproject.toml`, and Groq limit report in `scripts/preflight.py` |
| **Live rerun (`scripts/run_live_checks.py`)** | **NOT RUN** | `GROQ_API_KEY` not visible in agent environment; owner must run in terminal |
