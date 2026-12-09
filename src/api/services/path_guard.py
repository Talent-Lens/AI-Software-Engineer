"""Path traversal and sensitive-file guard for workspace & file endpoints."""
from __future__ import annotations

import os
import tempfile
from pathlib import Path
from typing import List

from fastapi import HTTPException

from src.config.settings import get_settings

_SENSITIVE_NAMES = {".env", ".env.local", ".env.production", "id_rsa", "id_ed25519"}
_SENSITIVE_SUFFIXES = (".pem", ".key", ".p12", ".pfx", ".sqlite", ".sqlite3", ".db")


def _allowed_roots() -> List[Path]:
    settings = get_settings()
    roots: List[Path] = []
    if settings.allowed_workspace_roots.strip():
        for raw in settings.allowed_workspace_roots.split(","):
            entry = raw.strip()
            if entry:
                roots.append(Path(entry).expanduser().resolve())
    else:
        roots.append(Path.cwd().resolve())
        roots.append(Path(tempfile.gettempdir()).resolve())
    return roots


def _check_sensitive_parts(path: Path) -> None:
    for part in path.parts:
        low = part.lower()
        if low in _SENSITIVE_NAMES or low.startswith(".env."):
            raise HTTPException(status_code=403, detail=f"Access to sensitive file {part!r} is forbidden.")
        if low == ".git":
            raise HTTPException(status_code=403, detail="Access inside .git metadata is forbidden.")
    name_low = path.name.lower()
    if any(name_low.endswith(sfx) for sfx in _SENSITIVE_SUFFIXES):
        raise HTTPException(status_code=403, detail=f"Access to restricted artifact {path.name!r} is forbidden.")


def resolve_safe_workspace_path(raw_path: str, *, allow_virtual_name: bool = False) -> Path:
    """
    Validate and resolve a client-supplied file or workspace directory path.
    Blocks `..` traversal segments, sensitive secret/key files, and paths outside
    ALLOWED_WORKSPACE_ROOTS (or repo root / system temp directory in default mode).
    """
    raw = (raw_path or "").strip()
    if not raw:
        raise HTTPException(status_code=400, detail="Empty path is not allowed.")

    norm = raw.replace("\\", "/")
    parts = [p for p in norm.split("/") if p]
    if ".." in parts:
        raise HTTPException(status_code=400, detail="Path traversal ('..') is forbidden.")

    # Virtual filename only (e.g., "snippet.py" passed alongside inline code)
    if allow_virtual_name and "/" not in norm and not Path(raw).is_absolute():
        candidate = (Path.cwd() / raw).resolve()
        _check_sensitive_parts(candidate)
        return candidate

    p = Path(raw).expanduser()
    resolved = p.resolve() if p.is_absolute() else (Path.cwd() / p).resolve()
    _check_sensitive_parts(resolved)

    for root in _allowed_roots():
        if resolved == root or root in resolved.parents:
            return resolved

    raise HTTPException(
        status_code=403,
        detail="Requested path is outside allowed workspace roots.",
    )
