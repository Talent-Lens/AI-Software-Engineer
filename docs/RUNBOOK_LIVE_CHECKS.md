# Live Checks Runbook

Run these commands in a terminal where `GROQ_API_KEY` (or local `ollama serve`) and Docker are active.

## 1. Windows (PowerShell)
```powershell
$env:GROQ_API_KEY = "gsk_..."
python scripts/preflight.py
python scripts/run_live_checks.py --provider groq --max-wait 60 --n 5 --baseline 427f474
```

## 2. Mac / Linux (bash/zsh)
```bash
export GROQ_API_KEY="gsk_..."
python scripts/preflight.py
python scripts/run_live_checks.py --provider groq --max-wait 60 --n 5 --baseline 427f474
```

## Expected Runtime
- Preflight: ~5–15 seconds
- Sandbox image build (first time only): ~60–120 seconds
- 3x E2E runs (`tests/fixtures/crossfile_repo/`): ~2–5 minutes
- Benchmarks (`N=5` on HEAD + baseline): ~3–6 minutes

## Expected Output
- `docs/LIVE_RESULTS.md`: Summary table of 3 E2E trials + HEAD vs baseline benchmark JSON.
- `docs/live_results/*.json`: Raw per-trial E2E and benchmark JSON including `throttled_calls` and `throttle_wait_seconds`.

## 3. Running the Localhost UI Against `tests/fixtures/crossfile_repo/`

1. Start both servers:
   - Windows: `./scripts/run_local.ps1`
   - Mac/Linux: `bash scripts/run_local.sh`
2. Open `http://localhost:5173` in your browser.
3. Manual UI Checklist:
   - [ ] Submit repo / fixture files and observe job progress updates (`GET /api/v1/jobs/{job_id}`).
   - [ ] Confirm `ctx: ok|partial|unavailable` and `sandbox: verified|unverified|failed|skipped` badges render in the workspace breadcrumb bar.
   - [ ] Confirm `verified` patches (green badge) vs `unverified` patches (amber badge) look clearly distinct.
   - [ ] Confirm skipped files and `static-only` reasons (when budget exhausted) are displayed cleanly.
   - [ ] Stop Docker Desktop and re-run analysis: verify nothing crashes and every patch is labeled `unverified` (`sandbox: unavailable`).
