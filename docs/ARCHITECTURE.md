# CodeGuardian Architecture

## System Architecture

```mermaid
flowchart LR
    RepoMgr["Repository Management\n(src/indexing/repo_manager.py)"] --> Indexer["Tree-sitter + GitIncrementalIndexer\n(per-repo Chroma collection + BM25)"]
    Indexer --> Retriever["HybridRetriever\n(Dense + BM25 + RRF + CrossEncoder)"]
    Retriever --> CtxSvc["RepositoryContextService\n(Imports + Neighbors + Budget + Provenance)"]
    RepoMgr --> Orch["RepoAnalyzer Orchestrator\n(Risk ranking, bounded workers, semaphores, JobStore)"]
    Orch --> Graph["Per-File LangGraph Pipeline (graph.py)"]
    CtxSvc --> Graph
    Graph --> Report["Aggregated Final Analysis Report\n(Deduped findings, coverage, budget, integration check)"]
```

## Per-File LangGraph Pipeline

```mermaid
flowchart TD
    ctx["context_node\n(ContextBundle + dependency_files)"] --> det["detect_node\n(AST + LLM structured fix)"]
    det --> rev["review_node\n(grounding + cross-file citation check)"]
    rev -- "retry (< MAX_ATTEMPTS)" --> det
    rev -- "approved / cap" --> sec["security_node\n(original + patched SAST + diff)"]
    sec --> gen["generate_tests_node\n(original-only pytest suite)"]
    gen -- "SKIPPED / ERROR" --> ana["analyze_results_node"]
    gen -- "GENERATED" --> sb["sandbox_execute_node\n(DockerBackend | RemoteBackend)"]
    sb --> ana
    ana -- "refine_tests (< MAX_TEST_ATTEMPTS)" --> gen
    ana -- "repair (< MAX_REPAIR_ATTEMPTS)" --> prep["prepare_repair_node"] --> det
    ana -- "end" --> END((END))
```

> **Note on sequential `security_node`**: As verified in `docs/FINDINGS.md`, `security_node` reads `patch_status` and `patched_filepath` from `detect_node` to audit the materialized patch and compute `security_diff`. Therefore `security_node` runs sequentially after the `detect <-> review` loop.

---

## Degradation Matrix

| Component / Failure Mode | System Behavior | `context_status` | `sandbox_status` | `fix_status` / Mode | Visibility |
|---|---|---|---|---|---|
| **ChromaDB / Index down or empty** | Falls back to deterministic import resolution (if local files exist) or single-file mode; never crashes | `unavailable` (or `partial`) | normal | normal | Logged, returned in `PipelineState` & API, shown in UI badge |
| **Docker missing & no RemoteBackend** | Retries infra errors with backoff without consuming `MAX_TEST_ATTEMPTS`; returns proposed patch with reduced confidence (`<= 0.5`) | normal | `unavailable` | `unverified` | `sandbox_reason` in API & UI badge; `/health` reports `sandbox.available=false` |
| **LLM / Wall-Clock Budget Exhausted** | Remaining prioritized files fall back to `SecurityASTScanner` + bare-except AST scan | `unavailable` | `skipped` | `analysis_mode="static-only"` | `coverage.static_only` count, `static_only_reason`, UI `static-only` badge |
| **GitHub API Rate Limit / Partial Fetch** | Returns explicit 403/422 or partial file coverage with skipped reasons | normal | normal | partial coverage | `skipped_files` list with explicit reasons in report |
| **Unverified Cross-File Citation** | `review_bug_detection_output` rejects fabricated `(path, line_range)` not present in `ContextBundle` | normal | normal | review rejected / flagged | Recorded in `review.issues` and `unverified_citations` |

---

## Configuration (Environment Variables)

All paths, URLs, credentials, model names, and budgets are configured via `src/config/settings.py` (`pydantic-settings`):

- **LLM**: `OLLAMA_BASE_URL`, `OLLAMA_MODEL`, `OLLAMA_CODER_MODEL`, `GROQ_API_URL`, `GROQ_MODEL`, `GROQ_API_KEY`, `LLM_TIMEOUT_SECONDS`, `LLM_MAX_RETRIES`
- **Vector Store**: `CHROMA_PERSIST_PATH` (`./chroma_db`), `CHROMA_HOST`, `CHROMA_PORT` (`8000`), `EMBEDDING_MODEL` (`all-MiniLM-L6-v2`), `RERANKER_MODEL`
- **Context**: `CONTEXT_TOKEN_BUDGET` (`4000`), `CONTEXT_MAX_NEIGHBORS` (`6`), `CONTEXT_DEP_MAX_DEPTH` (`3`), `CONTEXT_DEP_MAX_FILES` (`20`), `CONTEXT_CACHE_SIZE` (`256`)
- **Sandbox**: `ENABLE_SANDBOX` (`true`), `SANDBOX_BACKEND` (`auto`), `SANDBOX_IMAGE` (`codesandbox-runner:latest`), `SANDBOX_TIMEOUT_SECONDS` (`30`), `SANDBOX_REMOTE_URL`, `SANDBOX_REMOTE_TOKEN`, `SANDBOX_INFRA_MAX_RETRIES` (`2`)
- **Orchestrator & Jobs**: `MAX_PARALLEL_FILES` (`4`), `MAX_REPO_FILES` (`50`), `MAX_FILE_BYTES` (`250000`), `PER_FILE_TIMEOUT_SECONDS` (`180`), `GLOBAL_LLM_CONCURRENCY` (`4`), `GLOBAL_SANDBOX_CONCURRENCY` (`2`), `JOB_LLM_BUDGET` (`200`), `JOB_WALL_CLOCK_SECONDS` (`600`), `JOB_STORE_PATH` (`./data/jobs.db`)
- **Indexing**: `INDEX_WAIT_POLICY` (`proceed`), `INDEX_WAIT_TIMEOUT_SECONDS` (`30`)
