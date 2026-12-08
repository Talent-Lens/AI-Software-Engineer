# Start CodeGuardian backend + frontend dev server on localhost
$ErrorActionPreference = "Stop"

Write-Host "Starting CodeGuardian Backend on http://127.0.0.1:8000 ..." -ForegroundColor Cyan
$backend = Start-Process -FilePath "python" -ArgumentList "-m", "uvicorn", "src.api.server:app", "--host", "127.0.0.1", "--port", "8000" -PassThru

Write-Host "Starting CodeGuardian Frontend on http://localhost:5173 ..." -ForegroundColor Cyan
$frontend = Start-Process -FilePath "npm" -ArgumentList "run", "dev" -WorkingDirectory "frontend" -PassThru

Write-Host "Backend PID: $($backend.Id) -> http://127.0.0.1:8000/docs" -ForegroundColor Green
Write-Host "Frontend PID: $($frontend.Id) -> http://localhost:5173" -ForegroundColor Green
Write-Host "Press Ctrl+C or stop those PIDs when done."
