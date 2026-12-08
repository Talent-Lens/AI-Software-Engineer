"""Remote HTTP SandboxBackend (gVisor / Firecracker / Cloud Runner compatible)."""
from __future__ import annotations

import logging
import os
import time
from pathlib import Path
from typing import Any, Dict

import httpx

from src.config.settings import get_settings
from src.sandbox.backends.base import SandboxBackend, SandboxResult, SandboxSpec

logger = logging.getLogger("ai_engineer.sandbox.remote")


class RemoteBackend(SandboxBackend):
    """Executes tests via an external HTTP sandbox-runner service (no Docker-in-Docker required)."""

    name = "remote"

    def __init__(
        self,
        base_url: str | None = None,
        token: str | None = None,
        timeout_seconds: float | None = None,
    ) -> None:
        settings = get_settings()
        self.base_url = (base_url if base_url is not None else settings.sandbox_remote_url).rstrip("/")
        self.token = token if token is not None else settings.sandbox_remote_token
        self.allow_insecure = settings.sandbox_remote_allow_insecure
        self.timeout_seconds = (
            timeout_seconds if timeout_seconds is not None else settings.sandbox_remote_timeout_seconds
        )

    def _scrub(self, text: str) -> str:
        if self.token and self.token in text:
            return text.replace(self.token, "[REDACTED]")
        return text

    def _validate_url(self) -> Optional[str]:
        if not self.base_url:
            return "SANDBOX_REMOTE_URL is not configured."
        if not self.base_url.startswith("https://") and not self.allow_insecure:
            return "Remote sandbox URL must use HTTPS (set SANDBOX_REMOTE_ALLOW_INSECURE=true for dev)."
        return None

    def _headers(self) -> Dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        return headers

    def health_check(self) -> Dict[str, Any]:
        err_msg = self._validate_url()
        if err_msg:
            return {"available": False, "backend": self.name, "reason": err_msg}
        try:
            with httpx.Client(timeout=5.0) as client:
                resp = client.get(f"{self.base_url}/health", headers=self._headers())
            if resp.status_code == 200:
                return {"available": True, "backend": self.name, "reason": "Remote sandbox runner healthy."}
            return {
                "available": False,
                "backend": self.name,
                "reason": f"Remote sandbox /health returned HTTP {resp.status_code}",
            }
        except Exception as err:
            return {"available": False, "backend": self.name, "reason": self._scrub(f"Remote sandbox unreachable: {err}")}

    def run(self, spec: SandboxSpec) -> SandboxResult:
        url_err = self._validate_url()
        if url_err:
            return SandboxResult(
                status="ERROR",
                stderr=url_err,
                error_traceback=url_err,
                is_infra_error=True,
                backend=self.name,
            )

        if not os.path.exists(spec.source_filepath):
            return SandboxResult(
                status="ERROR",
                stderr=f"Source file does not exist: {spec.source_filepath}",
                error_traceback=f"Source file does not exist: {spec.source_filepath}",
                is_infra_error=False,
                backend=self.name,
            )

        files_payload: Dict[str, str] = {}
        target_rel = (
            spec.target_relpath
            or (os.path.basename(spec.sandbox_filename) if spec.sandbox_filename else os.path.basename(spec.source_filepath))
        ).replace("\\", "/")

        with open(spec.source_filepath, "r", encoding="utf-8", errors="ignore") as f:
            files_payload[target_rel] = f.read()

        if spec.repo_root and spec.dependency_files:
            root = Path(spec.repo_root).resolve()
            for rel in spec.dependency_files:
                norm_rel = rel.replace("\\", "/")
                dep_path = (root / norm_rel).resolve()
                if dep_path.is_file() and norm_rel not in files_payload:
                    files_payload[norm_rel] = dep_path.read_text(encoding="utf-8", errors="ignore")

        for k, v in spec.file_overrides.items():
            files_payload[k.replace("\\", "/")] = v

        payload = {
            "target_relpath": target_rel,
            "test_code": spec.test_code,
            "sandbox_filename": spec.sandbox_filename,
            "files": files_payload,
            "timeout_seconds": spec.timeout_seconds,
            "network": "none",
        }

        start = time.perf_counter()
        try:
            with httpx.Client(timeout=self.timeout_seconds) as client:
                resp = client.post(f"{self.base_url}/run", json=payload, headers=self._headers())
            duration = round(time.perf_counter() - start, 3)

            if resp.status_code >= 500 or resp.status_code == 429:
                return SandboxResult(
                    status="ERROR",
                    duration=duration,
                    stderr=f"Remote sandbox HTTP {resp.status_code}: {resp.text[:300]}",
                    error_traceback=f"Remote sandbox infra error HTTP {resp.status_code}",
                    is_infra_error=True,
                    backend=self.name,
                )
            if resp.status_code != 200:
                return SandboxResult(
                    status="ERROR",
                    duration=duration,
                    stderr=f"Remote sandbox rejected request ({resp.status_code}): {resp.text[:300]}",
                    error_traceback=f"Remote sandbox HTTP {resp.status_code}",
                    is_infra_error=False,
                    backend=self.name,
                )

            data = resp.json()
            return SandboxResult(
                status=data.get("status", "ERROR"),
                exit_code=int(data.get("exit_code", -1)),
                passed_count=int(data.get("passed_count", 0)),
                failed_count=int(data.get("failed_count", 0)),
                duration=float(data.get("duration", duration)),
                stdout=data.get("stdout", ""),
                stderr=data.get("stderr", ""),
                error_traceback=data.get("error_traceback"),
                executed_in_container=bool(data.get("executed_in_container", True)),
                cleanup_verified=bool(data.get("cleanup_verified", True)),
                is_infra_error=bool(data.get("is_infra_error", False)),
                backend=self.name,
                security_profile=data.get("security_profile", {"engine": "remote", "network": "none"}),
            )
        except (httpx.ConnectError, httpx.TimeoutException, httpx.NetworkError) as err:
            duration = round(time.perf_counter() - start, 3)
            return SandboxResult(
                status="ERROR",
                duration=duration,
                stderr=f"Remote sandbox connection/timeout error: {err}",
                error_traceback=str(err),
                is_infra_error=True,
                backend=self.name,
            )
        except Exception as err:
            duration = round(time.perf_counter() - start, 3)
            return SandboxResult(
                status="ERROR",
                duration=duration,
                stderr=f"Remote sandbox unexpected error: {err}",
                error_traceback=str(err),
                is_infra_error=True,
                backend=self.name,
            )
