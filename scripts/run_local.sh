#!/usr/bin/env bash
set -euo pipefail

echo "Starting CodeGuardian Backend on http://127.0.0.1:8000 ..."
python -m uvicorn src.api.server:app --host 127.0.0.1 --port 8000 &
BACKEND_PID=$!

echo "Starting CodeGuardian Frontend on http://localhost:5173 ..."
(cd frontend && npm run dev) &
FRONTEND_PID=$!

echo "Backend PID: $BACKEND_PID -> http://127.0.0.1:8000/docs"
echo "Frontend PID: $FRONTEND_PID -> http://localhost:5173"
trap "kill $BACKEND_PID $FRONTEND_PID 2>/dev/null || true" EXIT
wait
