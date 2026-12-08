# Codebase Verification Findings (Step 0)

Verified against the repository on branch `fixess` before any code modifications.

---

## Claim 1
> `graph.py` defines a sequential `StateGraph` over `PipelineState`: `detect -> review -> security -> generate_tests -> sandbox -> analyze_results -> (prepare_repair | END)`, with retry bounds (`MAX_ATTEMPTS=3` review, `MAX_TEST_ATTEMPTS=2`, `MAX_REPAIR_ATTEMPTS=2`) and global `MAX_LLM_CALLS` / `MAX_WALL_CLOCK_SECONDS`. `run_pipeline(filepath)` handles one file.

**Verdict: TRUE**

Evidence:
- `graph.py:28-32`: `MAX_ATTEMPTS = 3`, `MAX_TEST_ATTEMPTS = 2`, `MAX_REPAIR_ATTEMPTS = 2`, `MAX_LLM_CALLS = int(os.getenv("MAX_PIPELINE_LLM_CALLS", "20"))`, `MAX_WALL_CLOCK_SECONDS = float(os.getenv("MAX_PIPELINE_WALL_CLOCK_SECONDS", "150"))`.
- `graph.py:35-61`: `PipelineState(TypedDict)` defines single-file `filepath: str` and pipeline fields.
- `graph.py:497-529`: `StateGraph` wires `detect -> review -> (retry: detect | security) -> generate_tests -> (sandbox | analyze_results) -> analyze_results -> (refine_tests: generate_tests | repair: prepare_repair | end: END)` and `prepare_repair -> detect`.
- `graph.py:539`: `run_pipeline(filepath: str, progress_state: dict[str, Any] | None = None)` runs the compiled graph for a single `filepath`.
- Note: `src/agents/graph.py:1-37` is a separate, older 2-node graph (`chat` / `docs`) not used by `/analyze` or `run_pipeline`.

---

## Claim 2
> `graph.py` and the agents (`bug_detection`, `review_agent`, `security_auditor`, `test_generation`) never use `HybridRetriever`, `get_collection`, MCP tools or `graph_rag.py`. `generate_tests_node` calls `chunk_file()` on the single target file.

**Verdict: PARTIAL**

Evidence:
- `graph.py:1-566`: Never imports or calls `HybridRetriever`, `get_collection`, `src.mcp`, or `graph_rag.py`.
- `src/agents/bug_detection.py`, `src/agents/review_agent.py`, `src/agents/test_generation.py`: Never import or use `HybridRetriever`, `get_collection`, `src.mcp`, or `graph_rag.py`.
- `src/agents/security_auditor.py:1630-1653`: `audit_retrieved_chunks(...)` **does** import `CodebaseGraph` from `src.retrieval.graph_rag` (`src/agents/security_auditor.py:1649`). However, `graph.py:191-196` calls `audit_file(filepath)` (not `audit_retrieved_chunks`), and `audit_file` passes `codebase_graph=None` by default (`src/agents/security_auditor.py:1590-1627`), so `graph_rag.py` is **not** used in the LangGraph pipeline.
- `graph.py:233` -> `src/agents/test_generation.py:19,31-34`: `generate_tests_node` calls `test_generation.generate_test_suite_for_file(filepath=...)`, which calls `get_function_chunks(filepath)` -> `chunk_file(filepath)` on the single target file only.

---

## Claim 3
> The sandbox runner mounts only the target file plus the generated test file, and runs two ephemeral containers (original vs patched; `--network none`, `256m`, `0.5 cpu`, `30s`).

**Verdict: TRUE**

Evidence:
- `graph.py:326-340`: `sandbox_execute_node` invokes `test_generation.execute_generated_suites_in_sandbox` once for `filepath` (original) and, when `patch_status == "applied"`, a second time for `patched_filepath`.
- `src/sandbox/runner.py:244-281`: Creates a `tempfile.TemporaryDirectory(prefix="test_sandbox_")`, copies only `source_filepath` as `source_filename`, writes an empty `__init__.py` and `test_<module>.py`, and mounts `-v {mount_path}:/sandbox:rw`. No dependency files or repository package layout are mounted.
- `src/sandbox/runner.py:286-301`: Runs `docker run --name ... --rm --network none --memory 256m --cpus 0.5 --pids-limit 64 --user 1000:1000 --read-only --tmpfs /tmp:rw,noexec,nosuid,size=64m` with `timeout_seconds: int = 30`.

---

## Claim 4
> `POST /github/analyze-repo` (`fetch_and_analyze_repository`) loops sequentially over at most `max_files` files, runs `_scan_security`/`_scan_bugs` and 5 hardcoded regex fixes, and never calls `run_pipeline`.

**Verdict: PARTIAL (minor naming detail)**

Evidence:
- `src/api/routers/github.py:122-149`: `AnalyzeRepoRequest.max_files` defaults to `10`; `POST /github/analyze-repo` calls `fetch_and_analyze_repository(..., max_files=request.max_files or 10)`.
- `src/api/services/github_service.py:409-413`: Slices `selected_blobs = blobs[:max_files]` and loops sequentially (`for idx, blob in enumerate(selected_blobs):`).
- `src/api/services/github_service.py:307-317, 463-489`: Runs `SecurityASTScanner` directly (not a function named `_scan_security`) and local helper `_scan_bugs` (which only checks for bare `except:` lines).
- `src/api/services/github_service.py:491-598`: Applies 5 hardcoded `if/elif` regex/string replacement fixes (`pickle.loads`, `pickle.load`, `SELECT`/`INSERT` SQL f-strings, `sk_live_`/secret variable assignments, and bare `except:`).
- `src/api/services/github_service.py:294-625`: Never calls `run_pipeline`, any LLM agent, or the sandbox.

---

## Claim 5
> `process_pull_request_event` loops sequentially over changed files calling `run_pipeline`.

**Verdict: TRUE**

Evidence:
- `src/api/services/github_service.py:176-223`: `process_pull_request_event` fetches PR files via `fetch_pr_files(...)` and loops sequentially (`for f in files:`) calling `run_pipeline(filename)` for `.py`, `.js`, `.ts`, `.go`, `.java` files. (If `files` is empty, it falls back to `run_pipeline("graph.py")` at line 226.)

---

## Claim 6
> ChromaDB uses `./chroma_db` and `collection_name="repo_index"` hardcoded; BM25 index is not scoped per repo.

**Verdict: TRUE (with `CHROMA_PERSIST_PATH` env override in `vector_store.py`)**

Evidence:
- `src/indexing/vector_store.py:10`: `DEFAULT_PERSIST_PATH = os.getenv("CHROMA_PERSIST_PATH", "./chroma_db")`.
- `src/indexing/indexer.py:26,72`, `src/indexing/git_indexer.py:43`, `src/api/routers/retrieval.py:30,68,77`, `scripts/run_rag.py:4`: All hardcode `collection_name="repo_index"`.
- `src/mcp/server.py:65-66,97-98,134-135` and `src/mcp/tools.py:31-32,139-140,204-205`: All default to `collection_name="repo_index"` and `persist_path="./chroma_db"`.
- `src/retrieval/bm25.py:42-55` & `src/retrieval/retriever.py:142-162`: `BM25Indexer` and `HybridRetriever` have no `repo_id` or `tenant_id` concept; `HybridRetriever` indexes whatever single `collection` it is given (currently always `"repo_index"`).

---

## Claim 7 (Additional architectural checks)

### 7a. Which node outputs each node actually reads (Parallelization check)
- `detect_node` (`graph.py:121-165`): Reads `filepath`, `attempts`, `repair_attempts`, `repair_feedback`, `review` (on retry), `_temp_patch_dir`, `llm_calls_used`. Writes `agent_response`, `attempts`, `proposed_fix`, `patched_code`, `patched_filepath`, `_temp_patch_dir`, `patch_status`, `patch_error`, `llm_calls_used`.
- `review_node` (`graph.py:168-184`): Reads `filepath`, `agent_response`, `patched_code`, `patch_status`, `patch_error`, `llm_calls_used`. Writes `review`, `llm_calls_used`.
- `security_node` (`graph.py:187-210`): Reads `filepath`, **`patch_status`**, and **`patched_filepath`** (both produced by `detect_node`!) to run `audit_file(filepath)` AND `audit_file(state["patched_filepath"])` and compute `diff_security_scorecards(orig_sec, patched_sec)`.
  - **Plan Adaptation**: Because `security_node` reads `patch_status` and `patched_filepath` from `detect_node` to audit the materialized patch and compute `security_diff`, **`security_node` CANNOT be run in parallel with `detect -> review`** without breaking patch security diffing. We will keep `security` sequential after the `detect -> review` loop (or only parallelize the *original-file* scan if split, which is unnecessary complexity). Keeping `context -> detect <-> review -> security -> generate_tests -> sandbox -> analyze_results` sequential avoids a last-write-wins race on `llm_calls_used` and preserves `security_diff` accuracy.
- `generate_tests_node` (`graph.py:213-296`): Reads `filepath`, `errors`, `test_generation`, `test_analysis`, `test_attempts`, `sandbox_results_original`, `sandbox_results_patched`, `llm_calls_used`. Writes `test_generation`, `test_attempts`, `llm_calls_used`, `errors`.
- `sandbox_execute_node` (`graph.py:315-355`): Reads `filepath`, `test_generation`, `errors`, `patch_status`, `patched_filepath`, `test_attempts`. Writes `sandbox_results_original`, `sandbox_results_patched`, `sandbox_results`, `errors`.
- `analyze_test_results_node` (`graph.py:358-452`): Reads `filepath`, `test_generation`, `sandbox_results_original`, `sandbox_results_patched`, `patch_status`, `agent_response`, `security_response`, `security_diff`, `review`, `llm_calls_used`, `pipeline_start_time`, `test_attempts`, `repair_attempts`, `attempts`.

### 7b. Module-level mutable state & shared temp dirs
- `src/agents/bug_detection.py:29-30`: Module-level `parser = Parser(PY_LANGUAGE)` (Tree-sitter `Parser` instances are not thread-safe for concurrent `parser.parse()` calls).
- `src/indexing/chunker.py:18-19,53-59`: Module-level `_PARSERS` cache dict mutated lazily on first use per language, sharing `Parser` instances across threads.
- `graph.py:113`: `_materialize_patched_file` uses `tempfile.mkdtemp(prefix="cg_patch_")` (per-run isolated temp dir, cleaned up in `finally` at `graph.py:555`).
- `src/sandbox/runner.py:244`: Uses `tempfile.TemporaryDirectory(prefix="test_sandbox_")` (per-run isolated temp dir).

### 7c. Sandbox behavior when Docker is missing
- `src/sandbox/runner.py:237-242`: Calls `_resolve_docker_binary()`, `check_docker_available()`, `ensure_sandbox_image()`. If any raises `RuntimeError`, it catches and returns `_error_result(str(e))` with `status="ERROR"`, `executed_in_container=False`.
- `graph.py:409-413`: `analyze_test_results_node` preserves `fix_status="unverified"` if Docker didn't execute, though `sandbox_status` does not yet exist as an explicit top-level state/API field distinguishing `"verified" | "failed" | "unavailable" | "skipped"`, and infra errors currently consume `test_attempts` when `analyze_dual_sandbox_results` classifies them.

### 7d. Line-citation validation in existing detect/review prompts
- `src/agents/review_agent.py:45-60, 192-266`: `extract_line_citations` and `verify_line_citations` **already exist** for single-file line numbers and inline snippets in `review_agent.py`!
- However, they only validate line numbers against the single `filepath` (`total_lines`), and do **not** validate cross-file `(path, start_line..end_line)` citations against a `ContextBundle`.
