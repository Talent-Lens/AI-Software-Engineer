# UI Progress Panel Findings

## Summary
The "How it works" / analysis-progress panel in `UnifiedWorkspace.tsx` renders a **hardcoded 7-node static array** (`VERIFICATION_STEPS`) that does not match the actual 8-node LangGraph pipeline in `graph.py` (`context -> detect -> review -> security -> generate_tests -> sandbox -> analyze_results -> prepare_repair`). While it does not use `setTimeout` to fake node transitions, it has **no real-time progress streaming or polling**: during single-file analysis it freezes on `detect` until the blocking `POST /api/v1/analyze` call returns, and for repository analysis it does not poll `GET /api/v1/jobs/{id}` at all.

## Evidence (`file:line`)

1. **Hardcoded 7-node step array (`UnifiedWorkspace.tsx:84-127`)**
   - `VERIFICATION_STEPS` defines 7 static steps: `retrieval` ("Retrieval Agent"), `detect` ("AST Bug Detector"), `syntax_check` ("Syntax Verifier"), `security_audit` ("SAST Security Auditor"), `line_verifier` ("Line Grounding Verifier"), `test_generator` ("Pytest Test Sandbox"), and `doc_verifier` ("Docstring Auto-Verifier").
   - By contrast, the compiled LangGraph in `graph.py:797-831` has 8 nodes: `context`, `detect`, `review`, `security`, `generate_tests`, `sandbox`, `analyze_results`, `prepare_repair`.

2. **Hardcoded title and static rendering (`UnifiedWorkspace.tsx:1508, 1518, 1532-1588`)**
   - Line 1518 hardcodes `<span>Auditing & Verifying Code (7 Agent Nodes)</span>`.
   - Lines 1532-1588 iterate over `VERIFICATION_STEPS` and only check `status === 'success'` or `status === 'running'` / `activeNodeId`, with no support for `skipped`, `failed`, `retrying`, duration badges, loop iteration counters, or node outcome badges.
   - Lines 1602-1611 render `pipelineState.logs` (plain strings) under "Show detailed execution logs".

3. **Hardcoded initial `pipelineState` with canned logs (`App.tsx:171-247`)**
   - `App.tsx` initializes `pipelineState.nodes` with the same 7 legacy node keys, pre-filled with static `durationMs`, `outputPayload`, and canned `logs` (e.g., `[ChromaDB] Querying code embeddings...`, `[AST Parser] Constructing Python AST syntax tree...`).

4. **No real-time progress during single-file `/analyze` (`App.tsx:291-320, 420-488`)**
   - `handleRunPipeline` (`App.tsx:291-312`) resets `detect` to `'running'` and all other nodes to `'idle'` (`'Pending...'`), then awaits a single blocking `analyzeCode(...)` (`POST /api/v1/analyze`) at line 315.
   - No intermediate node events are streamed or polled. Only after `analyzeCode` resolves at line 420 does `App.tsx` synthesize statuses onto the 7 legacy nodes (splitting `review` into `syntax_check` + `line_verifier`, and leaving `doc_verifier` as `idle` with `"not_part_of_analyze_graph"`).

5. **Repo analysis does not poll jobs (`UnifiedWorkspace.tsx:608`, `api.ts:236-272, 775-781`)**
   - `UnifiedWorkspace.tsx:608` calls `analyzeGithubRepository(cleanUrl, repoToken || undefined, 10)` without `async_mode: true`, even though `fetchJobStatus` (`api.ts:775-781`) and `GET /api/v1/jobs/{job_id}` (`src/api/routers/jobs.py:22-31`) exist.
   - No per-file progress list or node-level event stream is rendered for multi-file repo analysis.

6. **Other places with the stale 7-node list**
   - `frontend/src/components/QuickTourModal.tsx:278-294` ("7-agent verification Directed Acyclic Graph", "7 Active Nodes", same 7 titles).
   - `frontend/src/components/LangGraphCanvas.tsx:42-105` (hardcoded 7-node `NODE_POSITIONS` and `DAG_CONNECTIONS`).

7. **Timers**
   - No `setTimeout` is used to simulate node progress in `UnifiedWorkspace.tsx` or `App.tsx` (existing `setTimeout` calls at `UnifiedWorkspace.tsx:1687, 1865` are only for copy-to-clipboard button feedback).
