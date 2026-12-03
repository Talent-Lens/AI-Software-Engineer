# CodeGuardian Verification & Hardening Report

Verified on branch `fixess` (HEAD vs pre-refactor commit `427f474`, Python 3.9.13, Windows).

---

## Summary Status Table

| Area / Claim | Status | Scope / Notes |
|---|---|---|
| **Default Test Suite (`pytest -m "not (live_llm or live_docker or live_chroma or network or semgrep or external_cli)"`)** | **PASS with mocks** | `327 passed, 1 skipped, 5 deselected, 0 failed, 0 errors` in 266.80s (skip: `tests/test_mcp_server.py` requires Python >= 3.10 `mcp` SDK) |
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
- **GO for staging / CI**: Default suite is **100% green (`327 passed, 1 skipped, 5 deselected, 0 failed, 0 errors`)**, embedding mismatch protection, dynamic `pipeline_version` cache invalidation, Windows Chroma handle release, HTTP 401 fast-abort, full wait-budget compliance, wait-excluded wall-clock budget, fail-closed HTTP-boundary review gate, automatic review line re-anchoring across repair passes, explicit dual-sandbox failure classification, free-tier LLM call reduction, and cross-file `checkout.py -> pricing.py` Docker sandbox verification are verified.
- **Conditional NO-GO for production release** until the owner runs `scripts/e2e_check.py --provider groq --max-wait 60 --no-cache` and `scripts/run_live_checks.py` in their terminal (see `docs/RUNBOOK_LIVE_CHECKS.md`) and confirms live 3/3 E2E passes and Playwright browser checks.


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

---

## E2E Cache Integrity, SQLi AST Coverage & Groq Free-Tier Hygiene Pass

### Results Table

| Item | Status | Scope & Evidence |
|---|---|---|
| **Task 1: Dynamic `pipeline_version` cache invalidation & `--no-cache`** | **PASS with mocks** | `compute_effective_pipeline_version()` hashes `pipeline_version`, `graph.py`, agent/context/sandbox modules, and model settings; `--no-cache` added to `e2e_check.py` & `benchmark_analyze.py`; fresh temp `JobStore` + Chroma persist dir in `e2e_check.py`. Proven by `tests/test_provider_and_cache_hygiene.py::test_pipeline_version_changes_on_setting_or_prompt_change` |
| **Task 2: E2E fail-loudly live-run enforcement & outcomes table** | **PASS with mocks** | `e2e_check.py` exits `1` (`E2E INVALID (not a live run)`) if `analyzed_langgraph == 0`, `llm_calls_used == 0`, or `cached > 0`; records `per_file_outcomes` (`context_status`, `review_status`, `sandbox_status`, `sandbox_runs`, `exit_reason`); `run_live_checks.py` forwards `--no-cache` and renders `Per-File Outcomes (Latest Trial)`. Proven by `tests/test_provider_and_cache_hygiene.py::test_e2e_check_fails_when_cached_or_zero_llm_calls` |
| **Task 3: Expanded `SecurityASTScanner` SQLi detection** | **PASS (real AST parser + mocked Groq auditor)** | Covers direct f-string/`%`/`.format()`/`+` concat, tainted variable assignment -> `execute`/`executemany`/`read_sql`/`raw`, and `visit_Return`. All 10 SQLi shapes return `scorecard["status"] == "FAIL"` (`test_all_sqli_ast_shapes_flagged_and_scorecard_fails`) |
| **Task 4: Groq `/models` discovery, free-tier defaults & HTTP 404 skip** | **PASS with fake HTTP boundary** | Defaults: `openai/gpt-oss-120b` (ctx `131072`, `groq_input_token_budget=6000`), fallback `openai/gpt-oss-20b,qwen/qwen3.8-27b` (`llama-3.3-70b-versatile` removed from active defaults); `resolve_groq_chain()` filters `whisper`/`orpheus`/`prompt-guard`/`safeguard`; HTTP 404 skips cleanly to next model; empty chain logs error without POST (`test_groq_models_discovery_filters_non_chat_and_skips_404`, `test_resolve_groq_chain_empty_when_no_models_accessible`) |
| **Task 5: Localhost UI scripts & runbook checklist** | **PASS (files created)** | Added `scripts/run_local.ps1`, `scripts/run_local.sh`, and manual UI checklist in `docs/RUNBOOK_LIVE_CHECKS.md` |
| **Fresh Live E2E (`python scripts/e2e_check.py --provider groq --max-wait 60 --no-cache`)** | **NOT RUN** | Missing prerequisite in agent env: `PREREQUISITE MISSING (LLM): No GROQ_API_KEY and Ollama unreachable at http://localhost:11434` (exit code `1`) |
| **Playwright Smoke (`frontend/e2e/smoke.spec.ts`)** | **NOT RUN** | Missing Chromium binary (`BrowserType.launch: Executable doesn't exist at ...\ms-playwright\chromium_headless_shell-1223\...`), `@playwright/test` not in `frontend/package.json`, and live backend/LLM |

### Trimmed Command Outputs (Latest Pass)

1. Full default pytest suite:
```text
$ python -m pytest tests/ -m "not (live_llm or live_docker or live_chroma or network or semgrep or external_cli)" -q --tb=short
318 passed, 1 skipped, 5 deselected, 2 warnings in 268.59s (0:04:28)
```

2. Preflight & fresh E2E attempt (agent environment without `GROQ_API_KEY`):
```text
$ python scripts/preflight.py
Docker daemon + sandbox run        | PASS   | docker ps & trivial container run ok (codesandbox-runner:latest)
LLM provider (real completion)     | FAIL   | No GROQ_API_KEY and Ollama unreachable (http://localhost:11434): ConnectionError
Chroma persist path writable       | PASS   | Writable: D:\AI-Software-Engineer\chroma_db
Tree-sitter language packages      | PASS   | All 5 tree_sitter language packages importable
Playwright                         | PASS   | playwright importable

$ python scripts/e2e_check.py --provider groq --max-wait 60 --no-cache
PREREQUISITE MISSING (LLM): No GROQ_API_KEY and Ollama unreachable at http://localhost:11434: ...
```

3. Playwright browser availability check:
```text
$ python -c "from playwright.sync_api import sync_playwright; p=sync_playwright().start(); b=p.chromium.launch(headless=True); b.close(); p.stop(); print('CHROMIUM_OK')"
playwright._impl._errors.Error: BrowserType.launch: Executable doesn't exist at C:\Users\newuser123\AppData\Local\ms-playwright\chromium_headless_shell-1223\chrome-headless-shell-win64\chrome-headless-shell.exe
```

### Owner Live Verification Commands (PowerShell)
```powershell
$env:GROQ_API_KEY = "gsk_..."
python scripts/preflight.py
python scripts/e2e_check.py --provider groq --max-wait 60 --no-cache
python scripts/run_live_checks.py --provider groq --max-wait 60 --n 5 --baseline 427f474
# Optional UI + Playwright check (use manual checklist in docs/RUNBOOK_LIVE_CHECKS.md, or install @playwright/test first):
./scripts/run_local.ps1
# If running smoke.spec.ts: cd frontend; npm i -D @playwright/test; npx playwright install; npx playwright test e2e/smoke.spec.ts
```

---

## Live-E2E Failure Hardening Pass (Windows Cleanup, HTTP 401 Abort, Cross-File `checkout.py`, Wait Budget & Review Gate)

| Item | Status | Scope & Evidence |
|---|---|---|
| **1. Windows Chroma temp-dir `PermissionError` & print order** | **PASS against real Chroma + mocked `PermissionError`** | Added `release_chroma_client()` (`_system.stop()` + SharedSystemClient cache clear + `gc.collect()`), `RepositoryManager.close()`, `_safe_cleanup_dir()` retries + ignore cleanup errors; `e2e_check.py` now prints JSON, `=== ASSERTION TABLE ===`, `=== PER-FILE OUTCOMES ===`, and `=== THROTTLE STATS ===` BEFORE cleanup (`test_e2e_windows_cleanup_prints_tables_first_and_releases_chroma`) |
| **2. Immediate abort on first HTTP 401** | **PASS with fake HTTP boundary** | Added `GroqAuthError` raised immediately without retry/fallback on HTTP `401` in `discover_accessible_groq_models()` and `call_groq_chat_with_meta()`; propagated cleanly across `test_generation.py`, `RepoAnalyzer`, and `e2e_check.py` (exit `2`, `E2E ABORTED (HTTP 401)`); skipped live `/models` discovery when offline unit tests mock only `requests.post` (`test_http_401_aborts_immediately_without_retry_or_fallback`, `TestGroqLLMAuditor.test_groq_api_call`) |
| **3. Cross-file bug on `checkout.py` -> `pricing.py`** | **PASS against real fixture & local `pytest`** | Resolved bare/dotted imported symbols (`apply_discount` -> `pricing.py`) and snippet-matched dependencies in `_resolve_fix_target_file`; added internal-space (`" ".join(s.split())`), blank-line-collapsed, and line-number-prefix stripping in `_reanchor_snippet`; stamped `file`/`resolved_file` on findings; validated grounding against `root_cause_abspath` (`pricing.py`) in `review_agent.py`; propagated `ContextBundle.repo_root` into `sandbox_execute_node` and added `_pkg.*` `sys.modules` aliases in `_materialize_sandbox_workspace`; `run_pipeline` on `tests/fixtures/crossfile_repo/checkout.py` completes with `root_cause_file="pricing.py"`, `review_status="approved"`, `sandbox_status="verified"`, `fix_status="verified"` (`test_crossfile_checkout_resolves_pricing_and_verifies_in_sandbox`) |
| **4. Wait budget `--max-wait 60` compliance** | **PASS with fake HTTP boundary** | Raised `Settings.groq_max_retry_wait_seconds` default to `60.0`, read `GROQ_MAX_RETRY_WAIT_SECONDS` directly, removed `attempt == 0` cap blocking second waits (up to `max_attempts_per_model = 5`), parsed composite `1m12.3s` `Retry-After` durations, and reported `total_wait_seconds` / `fallbacks` (`test_wait_budget_honors_max_wait_and_reports_seconds`) |
| **5. Review gate fail-closed & model logging** | **PASS with fake HTTP boundary** | Only explicit `"approve"`/`"approved"` verdict approves; removed permissive `else: approved = True`; `LLMReviewVerifier` stamps `_review_provider`/`_review_model` from `call_groq_chat_with_meta`; `review_node` logs `[review_node] approved (model=...)` or forces `"unreviewed"` if missing (`test_review_gate_http_boundary_unreviewed_vs_real_model_approval`) |
| **6. Live E2E rerun (`python scripts/e2e_check.py --provider groq --max-wait 60 --no-cache`)** | **NOT RUN** | Missing prerequisite in agent process: `PREREQUISITE MISSING (LLM): No GROQ_API_KEY and Ollama unreachable at http://localhost:11434` (`docker ps` reachable) |

### Full Suite Verification Command (Post-Edit)
```text
$ python -m pytest tests/ -m "not (live_llm or live_docker or live_chroma or network or semgrep or external_cli)" -q --tb=short
327 passed, 1 skipped, 5 deselected, 2 warnings in 266.80s (0:04:26)
```

---

## Sandbox Verification, Repair Re-Anchoring, Wait-Excluded Wall Clock & LLM Reduction Pass

| Item | Status | Scope & Evidence |
|---|---|---|
| **1. Real Docker reproduction (`tests/fixtures/crossfile_repo`) & test/refinement fix** | **PASS against real `codesandbox-runner:latest`** | Reproduced `checkout.py` (original: `FAILED 2, passed 1` with `TypeError`; patched `pricing.py`: `PASSED 3, failed 0`) and `pricing.py` (original: `FAILED 1, passed 1`; patched: `PASSED 2, failed 0`) in Docker; tightened `generate_tests_for_function` prompt around real signatures/ContextBundle behavior (no invented exception rules); updated `generate_tests_node` + `refine_failing_tests` to pass full pytest traceback + `ContextBundle` notes |
| **2. Review grounding & repair-path re-anchoring** | **PASS against real `pricing.py` & multi-pass repair** | Added `_locate_snippet_lines()` + `_rewrite_cited_lines()` + `verify_line_grounding(..., auto_reanchor=True)` (exact then whitespace-normalized; ignores replacement code on `POSSIBLE FIX:` lines while keeping standalone `auto_reanchor=False` strict); synced re-anchored line bounds back into `agent_response` in `analyze_and_explain` (`test_review_grounding_reanchors_exact_and_whitespace_across_repair_pass`) |
| **3. Explicit `ambiguous_failure` vs `verified` / `identical_failure` / `differing_failures`** | **PASS with unit & cross-file tests** | Added `_parse_pytest_case_outcomes()` and cross-file `_function_flagged_by_detect()` attribution so cross-file fixes loop via `fix_insufficient` instead of stalling in `ambiguous_failure`; explicitly labels `verified`, `identical_failure`, and `differing_failures` with fixed/remaining/new test sets (`test_ambiguous_failure_identical_vs_differing_vs_verified_and_crossfile_flagged`) |
| **4. Configurable wall-clock budget excluding `Retry-After` waits** | **PASS with mocked clock & throttle wait** | Added `get_throttle_wait_seconds()` subtracted in `_budget_exceeded_reason()`, `GlobalJobBudget.is_exhausted()`, and slice-based `_run_one_file` timeout handling; added `--max-wall-clock` across `e2e_check.py`, `benchmark_analyze.py`, and `run_live_checks.py`; reports both `active_compute_seconds` and `throttle_wait_seconds` (`test_wall_clock_budget_excludes_retry_after_waits_and_reports_both`, `test_per_file_timeout_falls_back_to_static_only`) |
| **5. Free-tier LLM call reduction** | **PASS with mocks** | `security_node` skips LLM when static AST already returns `FAIL` (`db_queries.py`), uses `use_llm=False` on `patched_filepath`, and reuses `_cached_orig_security` across repair loops; `generate_tests_node` skips test generation when static security already returned `FAIL` with no patch; `review_node` caches semantic reviews in `_reviewed_patch_cache` by `sha256(patched_code)` (`test_free_tier_llm_call_reduction_and_refinement_traceback`) |
| **6. Live E2E rerun (`python scripts/e2e_check.py --provider groq --max-wait 60 --no-cache`)** | **NOT RUN** | Missing prerequisite in agent process: `PREREQUISITE MISSING (LLM): No GROQ_API_KEY and Ollama unreachable at http://localhost:11434` (`docker ps` reachable) |
