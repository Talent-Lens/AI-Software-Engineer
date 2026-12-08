"""E2B Firecracker microVM sandbox backend ($0 / no-credit-card cloud production execution)."""
from __future__ import annotations

import os
import shlex
import tempfile
import time
from pathlib import Path
from typing import Any, Dict

from src.config.settings import get_settings
from src.sandbox.backends.base import SandboxBackend, SandboxResult, SandboxSpec
from src.sandbox.backends.docker_backend import _materialize_sandbox_workspace

E2B_SECURITY_PROFILE: Dict[str, Any] = {
    "engine": "e2b",
    "isolation": "firecracker-microvm",
    "network": "none",
    "filesystem": "ephemeral-vm",
}


class E2BBackend(SandboxBackend):
    """Runs generated tests and repo integration checks inside ephemeral E2B microVMs."""

    name = "e2b"

    def _resolve_api_key(self) -> str:
        settings = get_settings()
        return (settings.e2b_api_key or os.getenv("E2B_API_KEY", "")).strip()

    def health_check(self) -> Dict[str, Any]:
        settings = get_settings()
        if not settings.enable_sandbox:
            return {"available": False, "backend": self.name, "reason": "ENABLE_SANDBOX=false"}

        if not self._resolve_api_key():
            return {"available": False, "backend": self.name, "reason": "E2B_API_KEY is not set"}

        try:
            from e2b import Sandbox  # noqa: F401
        except ImportError:
            return {"available": False, "backend": self.name, "reason": "e2b Python SDK is not installed"}

        return {"available": True, "backend": self.name, "reason": "E2B microVM backend ready"}

    def run(self, spec: SandboxSpec) -> SandboxResult:
        from src.sandbox import runner

        settings = get_settings()
        if not settings.enable_sandbox:
            return SandboxResult(
                status="SKIPPED",
                exit_code=0,
                stderr="Sandbox execution skipped (ENABLE_SANDBOX=false).",
                executed_in_container=False,
                cleanup_verified=True,
                backend=self.name,
                security_profile=dict(E2B_SECURITY_PROFILE),
            )

        if not os.path.exists(spec.source_filepath):
            return SandboxResult(
                status="ERROR",
                stderr=f"Source file does not exist: {spec.source_filepath}",
                error_traceback=f"Source file does not exist: {spec.source_filepath}",
                executed_in_container=False,
                cleanup_verified=True,
                is_infra_error=False,
                backend=self.name,
                security_profile=dict(E2B_SECURITY_PROFILE),
            )

        api_key = self._resolve_api_key()
        if not api_key:
            return SandboxResult(
                status="ERROR",
                stderr="E2B_API_KEY is not configured.",
                error_traceback="E2B_API_KEY is not configured.",
                executed_in_container=False,
                cleanup_verified=True,
                is_infra_error=True,
                backend=self.name,
                security_profile=dict(E2B_SECURITY_PROFILE),
            )

        try:
            from e2b import Sandbox
            from e2b.exceptions import TimeoutException
            from e2b.sandbox.commands.command_handle import CommandExitException
        except ImportError as err:
            return SandboxResult(
                status="ERROR",
                stderr=f"e2b SDK unavailable: {err}",
                error_traceback=f"e2b SDK unavailable: {err}",
                executed_in_container=False,
                cleanup_verified=True,
                is_infra_error=True,
                backend=self.name,
                security_profile=dict(E2B_SECURITY_PROFILE),
            )

        start = time.perf_counter()
        sbx = None
        cleanup_verified = True
        try:
            with tempfile.TemporaryDirectory(prefix="codeguardian_e2b_") as tmpdir:
                test_filename, _ = _materialize_sandbox_workspace(tmpdir, spec)

                create_kwargs: Dict[str, Any] = {
                    "timeout": max(int(spec.timeout_seconds) + 30, int(settings.e2b_timeout_seconds)),
                    "allow_internet_access": False,
                    "api_key": api_key,
                }
                if settings.e2b_template:
                    create_kwargs["template"] = settings.e2b_template

                try:
                    sbx = Sandbox.create(**create_kwargs)
                    root_path = Path(tmpdir)
                    for item in root_path.rglob("*"):
                        if not item.is_file() or "__pycache__" in item.parts:
                            continue
                        rel_posix = item.relative_to(root_path).as_posix()
                        sbx.files.write(f"/home/user/sandbox/{rel_posix}", item.read_bytes())

                    if test_filename:
                        cmd = f"python -m pytest {shlex.quote(test_filename)} -v --tb=short -p no:cacheprovider"
                    else:
                        cmd = "python -m pytest -q --tb=short -p no:cacheprovider"

                    try:
                        cmd_res = sbx.commands.run(
                            cmd,
                            cwd="/home/user/sandbox",
                            envs={
                                "PYTHONPATH": "/home/user/sandbox",
                                "PYTHONDONTWRITEBYTECODE": "1",
                                "HOME": "/tmp",
                            },
                            timeout=float(spec.timeout_seconds),
                        )
                        exit_code = int(cmd_res.exit_code or 0)
                        stdout = cmd_res.stdout or ""
                        stderr = cmd_res.stderr or ""
                    except CommandExitException as exc:
                        exit_code = int(exc.exit_code)
                        stdout = exc.stdout or ""
                        stderr = exc.stderr or exc.error or ""
                    except TimeoutException as exc:
                        duration = round(time.perf_counter() - start, 3)
                        return SandboxResult(
                            status="TIMEOUT",
                            exit_code=-1,
                            duration=duration,
                            stderr=str(exc),
                            error_traceback=f"E2B microVM timed out after {spec.timeout_seconds}s.",
                            executed_in_container=True,
                            cleanup_verified=cleanup_verified,
                            is_infra_error=False,
                            backend=self.name,
                            security_profile=dict(E2B_SECURITY_PROFILE),
                        )
                finally:
                    if sbx is not None:
                        try:
                            sbx.kill()
                        except Exception:
                            cleanup_verified = False

                duration = round(time.perf_counter() - start, 3)
                passed_count, failed_count, traceback = runner._parse_test_output(stdout, stderr, exit_code)
                if exit_code == 0 and passed_count > 0:
                    status = "PASSED"
                elif exit_code == 0 and passed_count == 0:
                    status = "ERROR"
                    traceback = traceback or "Pytest exited 0 but 0 tests were collected or executed."
                elif failed_count > 0 or exit_code == 1:
                    status = "FAILED"
                else:
                    status = "ERROR"
                    if exit_code == 5 and not traceback:
                        traceback = "No tests collected by pytest (exit code 5)."

                return SandboxResult(
                    status=status,
                    exit_code=exit_code,
                    passed_count=passed_count,
                    failed_count=failed_count,
                    duration=duration,
                    stdout=stdout,
                    stderr=stderr,
                    error_traceback=traceback,
                    executed_in_container=True,
                    cleanup_verified=cleanup_verified,
                    is_infra_error=False,
                    backend=self.name,
                    security_profile=dict(E2B_SECURITY_PROFILE),
                )
        except Exception as err:
            duration = round(time.perf_counter() - start, 3)
            return SandboxResult(
                status="ERROR",
                duration=duration,
                stderr=f"E2B sandbox execution error: {err}",
                error_traceback=f"E2B sandbox infra error: {err}",
                executed_in_container=False,
                cleanup_verified=cleanup_verified,
                is_infra_error=True,
                backend=self.name,
                security_profile=dict(E2B_SECURITY_PROFILE),
            )
