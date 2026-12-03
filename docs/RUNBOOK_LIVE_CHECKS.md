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
