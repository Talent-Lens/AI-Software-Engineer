"""Sandbox backend selection, health checks, and metrics."""
from __future__ import annotations

import logging
import threading
from typing import Any, Dict

from src.config.settings import get_settings
from src.sandbox.backends.base import SandboxBackend, SandboxResult, SandboxSpec
from src.sandbox.backends.docker_backend import DockerBackend
from src.sandbox.backends.remote_backend import RemoteBackend

logger = logging.getLogger("ai_engineer.sandbox.backends")

_METRICS_LOCK = threading.Lock()
_SANDBOX_METRICS: Dict[str, Any] = {
    "runs_total": 0,
    "passed": 0,
    "failed": 0,
    "infra_errors": 0,
    "infra_retries": 0,
    "timeouts": 0,
    "total_duration_seconds": 0.0,
}


def record_sandbox_metric(result: SandboxResult, retries: int = 0) -> None:
    with _METRICS_LOCK:
        _SANDBOX_METRICS["runs_total"] += 1
        _SANDBOX_METRICS["infra_retries"] += retries
        _SANDBOX_METRICS["total_duration_seconds"] += float(result.duration or 0.0)
        if result.is_infra_error:
            _SANDBOX_METRICS["infra_errors"] += 1
        elif result.status == "PASSED":
            _SANDBOX_METRICS["passed"] += 1
        elif result.status == "FAILED":
            _SANDBOX_METRICS["failed"] += 1
        elif result.status == "TIMEOUT":
            _SANDBOX_METRICS["timeouts"] += 1


def get_sandbox_metrics() -> Dict[str, Any]:
    with _METRICS_LOCK:
        return dict(_SANDBOX_METRICS)


def select_sandbox_backend(backend_override: str | None = None) -> SandboxBackend:
    """
    Select SandboxBackend according to SANDBOX_BACKEND (docker | remote | auto).
    In 'auto' mode: uses RemoteBackend if SANDBOX_REMOTE_URL is set and healthy,
    otherwise falls back to DockerBackend.
    """
    settings = get_settings()
    mode = (backend_override or settings.sandbox_backend or "auto").strip().lower()

    if mode == "remote":
        return RemoteBackend()
    if mode == "docker":
        return DockerBackend()

    # auto mode
    if settings.sandbox_remote_url:
        remote = RemoteBackend()
        if remote.health_check().get("available"):
            return remote
    return DockerBackend()


def get_sandbox_health() -> Dict[str, Any]:
    """Return health report for the configured sandbox backend."""
    settings = get_settings()
    if not settings.enable_sandbox:
        return {
            "available": False,
            "mode": settings.sandbox_backend,
            "backend": "disabled",
            "reason": "ENABLE_SANDBOX=false",
        }
    backend = select_sandbox_backend()
    hc = backend.health_check()
    return {
        "available": bool(hc.get("available")),
        "mode": settings.sandbox_backend,
        "backend": hc.get("backend", backend.name),
        "reason": hc.get("reason", ""),
    }


__all__ = [
    "SandboxBackend",
    "SandboxResult",
    "SandboxSpec",
    "DockerBackend",
    "RemoteBackend",
    "select_sandbox_backend",
    "get_sandbox_health",
    "record_sandbox_metric",
    "get_sandbox_metrics",
]
