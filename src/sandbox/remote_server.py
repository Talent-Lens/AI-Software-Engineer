"""Standalone HTTP sandbox runner service for remote Docker execution.

Matches `RemoteBackend` (`POST /run`, `GET /health`) with fail-closed
Bearer token authentication (`SANDBOX_REMOTE_TOKEN`).
"""
from __future__ import annotations

import hmac
import os
import tempfile
from pathlib import Path, PurePosixPath
from typing import Any, Dict, Optional

from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, Field

from src.sandbox.backends.base import SandboxSpec
from src.sandbox.backends.docker_backend import DockerBackend

app = FastAPI(title="CodeGuardian Remote Sandbox Runner", version="1.0.0")


class RemoteRunRequest(BaseModel):
    target_relpath: str
    test_code: str = ""
    sandbox_filename: Optional[str] = None
    files: Dict[str, str] = Field(default_factory=dict)
    timeout_seconds: int = Field(default=30, ge=1, le=120)
    network: str = "none"


def _require_remote_token(authorization: Optional[str] = Header(default=None)) -> None:
    expected = os.getenv("SANDBOX_REMOTE_TOKEN", "").strip()
    if not expected:
        raise HTTPException(
            status_code=503,
            detail="SANDBOX_REMOTE_TOKEN is not configured; remote runner refuses unauthenticated execution.",
        )
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing Bearer token.")
    provided = authorization[len("Bearer "):].strip()
    if not hmac.compare_digest(provided, expected):
        raise HTTPException(status_code=401, detail="Invalid Bearer token.")


def _validate_relpath(raw: str) -> str:
    norm = (raw or "").replace("\\", "/").strip()
    if not norm or norm.startswith("/") or ":" in norm:
        raise HTTPException(status_code=400, detail=f"Unsafe relative path: {raw!r}")
    parts = PurePosixPath(norm).parts
    if any(p in ("..", "") or p == ".git" or p.startswith(".env") for p in parts):
        raise HTTPException(status_code=400, detail=f"Disallowed path segment in: {raw!r}")
    return "/".join(parts)


@app.get("/health")
def health(_: None = Depends(_require_remote_token)) -> Dict[str, Any]:
    backend = DockerBackend()
    hc = backend.health_check()
    if not hc.get("available"):
        raise HTTPException(status_code=503, detail=hc.get("reason", "Docker sandbox unavailable"))
    return {"status": "ok", **hc}


@app.post("/run")
async def run_sandbox(
    req: RemoteRunRequest,
    _: None = Depends(_require_remote_token),
) -> Dict[str, Any]:
    target_rel = _validate_relpath(req.target_relpath)
    validated_files: Dict[str, str] = {}
    for rel, content in req.files.items():
        clean_rel = _validate_relpath(rel)
        validated_files[clean_rel] = content

    if target_rel not in validated_files:
        raise HTTPException(status_code=400, detail="target_relpath missing from files payload.")

    def _execute() -> Dict[str, Any]:
        with tempfile.TemporaryDirectory(prefix="cg_remote_runner_") as tmpdir:
            root = Path(tmpdir).resolve()
            for rel, content in validated_files.items():
                dest = (root / rel).resolve()
                if dest != root and root not in dest.parents:
                    raise HTTPException(status_code=400, detail=f"Escaped workspace path: {rel!r}")
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_text(content, encoding="utf-8")

            spec = SandboxSpec(
                source_filepath=str((root / target_rel).resolve()),
                test_code=req.test_code,
                sandbox_filename=req.sandbox_filename,
                repo_root=str(root),
                target_relpath=target_rel,
                dependency_files=[r for r in validated_files if r != target_rel],
                timeout_seconds=req.timeout_seconds,
            )
            result = DockerBackend().run(spec)
            return result.model_dump()

    return await run_in_threadpool(_execute)
