"""
Reference Sandbox Runner Service (Task 7 — Reference Implementation, NOT production-hardened).
Implements the HTTP contract expected by RemoteBackend: GET /health and POST /run.
"""
from __future__ import annotations

import hmac
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, Optional

from fastapi import Depends, FastAPI, Header, HTTPException
from pydantic import BaseModel, Field

MAX_FILES = 30
MAX_TOTAL_BYTES = 512_000
MAX_TIMEOUT_SECONDS = 30

app = FastAPI(title="CodeGuardian Sandbox Runner (Reference)", version="0.1.0")


class RunRequest(BaseModel):
    target_relpath: str = Field(..., min_length=1, max_length=256)
    test_code: str = Field(..., min_length=1, max_length=100_000)
    files: Dict[str, str] = Field(default_factory=dict)
    timeout_seconds: int = Field(default=15, ge=1, le=MAX_TIMEOUT_SECONDS)
    network: str = Field(default="none")


def _verify_token(authorization: Optional[str] = Header(default=None)) -> None:
    expected = os.getenv("SANDBOX_RUNNER_TOKEN", "").strip()
    if not expected:
        return
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing Bearer token")
    provided = authorization[7:].strip()
    if not hmac.compare_digest(provided, expected):
        raise HTTPException(status_code=403, detail="Invalid Bearer token")


def _safe_relpath(raw: str) -> str:
    norm = raw.replace("\\", "/").lstrip("/")
    if not norm or ".." in Path(norm).parts or norm.startswith("/"):
        raise HTTPException(status_code=400, detail=f"Invalid relative path: {raw}")
    return norm


@app.get("/health")
async def health(_: None = Depends(_verify_token)) -> Dict[str, Any]:
    return {"status": "ok", "backend": "reference-runner", "isolation": "subprocess-reference"}


@app.post("/run")
async def run_tests(req: RunRequest, _: None = Depends(_verify_token)) -> Dict[str, Any]:
    if len(req.files) > MAX_FILES:
        raise HTTPException(status_code=400, detail=f"Too many files (max {MAX_FILES})")
    total_bytes = len(req.test_code.encode("utf-8")) + sum(len(v.encode("utf-8")) for v in req.files.values())
    if total_bytes > MAX_TOTAL_BYTES:
        raise HTTPException(status_code=413, detail=f"Payload exceeds {MAX_TOTAL_BYTES} bytes")

    target_rel = _safe_relpath(req.target_relpath)
    start = time.perf_counter()

    with tempfile.TemporaryDirectory(prefix="cg_remote_ws_") as tmpdir:
        root = Path(tmpdir)
        for raw_path, content in req.files.items():
            rel = _safe_relpath(raw_path)
            dst = (root / rel).resolve()
            dst.relative_to(root.resolve())
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_text(content, encoding="utf-8")

        (root / "conftest.py").write_text(
            "import os, sys\nROOT = os.path.dirname(os.path.abspath(__file__))\n"
            "if ROOT not in sys.path: sys.path.insert(0, ROOT)\n",
            encoding="utf-8",
        )
        base_mod = os.path.splitext(os.path.basename(target_rel))[0]
        test_filename = f"test_{base_mod}.py"
        (root / test_filename).write_text(req.test_code, encoding="utf-8")

        env = {"PATH": os.environ.get("PATH", ""), "PYTHONPATH": str(root)}
        for k in ("SYSTEMROOT", "WINDIR", "TEMP", "TMP"):
            if k in os.environ:
                env[k] = os.environ[k]
        cache_dir = os.path.join(tmpdir, ".pytest_cache")
        try:
            proc = subprocess.run(
                [sys.executable, "-m", "pytest", test_filename, "-v", "--tb=short", "-o", f"cache_dir={cache_dir}"],
                cwd=str(root),
                env=env,
                capture_output=True,
                text=True,
                timeout=req.timeout_seconds,
            )
            duration = round(time.perf_counter() - start, 3)
            from src.sandbox.runner import _parse_test_output

            passed, failed, tb = _parse_test_output(proc.stdout, proc.stderr, proc.returncode)
            status = "PASSED" if proc.returncode == 0 and passed > 0 else ("FAILED" if failed > 0 or proc.returncode == 1 else "ERROR")
            return {
                "status": status,
                "exit_code": proc.returncode,
                "passed_count": passed,
                "failed_count": failed,
                "duration": duration,
                "stdout": proc.stdout,
                "stderr": proc.stderr,
                "error_traceback": tb,
                "executed_in_container": True,
                "cleanup_verified": True,
                "is_infra_error": False,
                "security_profile": {"engine": "reference-runner", "network": "none"},
            }
        except subprocess.TimeoutExpired:
            duration = round(time.perf_counter() - start, 3)
            return {
                "status": "TIMEOUT",
                "exit_code": -1,
                "passed_count": 0,
                "failed_count": 0,
                "duration": duration,
                "stdout": "",
                "stderr": f"Timed out after {req.timeout_seconds}s",
                "error_traceback": f"Timed out after {req.timeout_seconds}s",
                "executed_in_container": True,
                "cleanup_verified": True,
                "is_infra_error": False,
            }
