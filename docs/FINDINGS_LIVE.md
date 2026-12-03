# Live Run Findings (`docs/FINDINGS_LIVE.md`)

Verified against `docs/LIVE_RESULTS.md`, `docs/live_results/*.json`, and codebase on branch `fixess`.

---

## 1. Silent E2E step in `scripts/run_live_checks.py`
**Verdict: CONFIRMED**
- `scripts/run_live_checks.py:62-84` calls `subprocess.run(..., capture_output=True, text=True)` for `e2e_check.py`, discards `stdout`/`stderr` from the console, writes no per-run `.log` file, and never checks `returncode != 0` — continuing to benchmarks and writing `LIVE_RESULTS.md` with no E2E assertion table.
- All 3 trials in `docs/LIVE_RESULTS.md:6-10` exited with code `1` (`66.39s`, `18.11s`, `12.09s`), yet `run_live_checks.py` exited `0`.
- Note also: `scripts/benchmark_analyze.py:21` sets `ROOT = Path(__file__).resolve().parents[1]`, which pointed back to the main repo even when `run_live_checks.py` ran with `cwd=wt_bench` (`427f474`), causing the baseline benchmark to execute HEAD's `graph.py` instead of `427f474`.

## 2. Review gate fails open on LLM unavailability
**Verdict: CONFIRMED**
- `src/agents/review_agent.py:740-755`: When `llm_critique is None` (e.g., all providers returned 429/timeout/5xx/invalid JSON), `review_bug_detection_output` returns `"approved": True` (`review_mode: "deterministic"`, `llm_available: False`).
- `graph.py:272`: Logs `[review_node] approved` even though no LLM reviewed the patch.

## 3. Groq rate limits, token caps, and `json_validate_failed` break the provider chain
**Verdict: CONFIRMED**
- `src/agents/bug_detection.py:561,768-810`, `src/agents/review_agent.py:443,491`, `src/agents/security_auditor.py:28,1279`, `src/agents/test_generation.py:27,121` each implement ad-hoc `requests.post(GROQ_API_URL, ...)` loops with:
  - No per-model `max_tokens` / TPM / OTPM / context-window limits (`qwen/qwen3.8-27b` 1000 OTPM, `gpt-oss-120b`/`20b` 8000 TPM).
  - No input-token estimation to skip models that cannot fit `ContextBundle` + prompt.
  - No `Retry-After` or `"try again in Ns"` parsing/waiting (immediately falls through on 429).
  - No retry/fallback on HTTP 400 `json_validate_failed` (strict JSON mode off + local JSON extraction).

## 4. Cross-file snippet/file attribution & validation
**Verdict: CONFIRMED**
- `src/agents/bug_detection.py:675-720`: `apply_structured_fixes(source_code, proposed_fixes)` validates `line_start`, `line_end`, and `original_snippet` exclusively against the target file's `source_code` (`checkout.py`), rejecting valid findings/fixes whose root cause is in an imported file (`pricing.py` or `pricing.apply_discount`) with `"Original snippet did not match lines ..."` and never re-anchoring slightly shifted line numbers.
- `src/agents/review_agent.py:650-677`: `verify_line_grounding` and `validate_materialized_patch` validate only against `target_path`.

## 5. Generated tests & missing patched sandbox run
**Verdict: CONFIRMED**
- `graph.py:432-442`: Sandbox 2 (`patched`) only runs if `patch_status == "applied"`. Because cross-file patches failed snippet validation (Finding 4), `patch_status` stayed `"no_fix_proposed"` / `"not_applicable"`, so sandbox 2 never ran.
- `src/agents/test_generation.py:413,799-800`: `ambiguous_assertion_failure` terminates the pipeline even when a reviewed patch exists, and `refine_failing_tests` does not always receive full pytest stdout+stderr or real imported signatures from `ContextBundle`.

## 6. Security audit `PASS 100/100` on `db_queries.py`
**Verdict: CONFIRMED**
- `src/agents/security_auditor.py:349,428`: `SecurityASTScanner` checks `ast.JoinedStr` (f-strings) in `visit_Assign` and `execute(...)` calls, **not** in `visit_Return` (`return f"SELECT * FROM orders WHERE user_id = '{user_id}'"` in `tests/fixtures/crossfile_repo/db_queries.py`).
- Meanwhile `benchmark_analyze.py` only benchmarked `checkout.py` and `utils.py`, while `e2e_check.py` ran all 5 files and failed on `assert files_by_name["db_queries.py"]["has_security_risk"]`.

## 7. Pydantic warning & Python 3.9 compatibility
**Verdict: CONFIRMED**
- `src/config/settings.py:41`: `model_cache_dir` triggers `UserWarning: Field "model_cache_dir" in Settings has conflict with protected namespace "model_"`.
- `pyproject.toml`: Does not declare `requires-python = ">=3.9"`.
