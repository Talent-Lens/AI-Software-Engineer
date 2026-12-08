"""
Subprocess Execution Sandbox — runs generated unit test suites inside an
isolated, ephemeral Docker container sandbox with strict resource limits,
network isolation, read-only root filesystem, and zero host secret leakage.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import time
import uuid

SANDBOX_IMAGE = "codesandbox-runner:latest"
DOCKERFILE_NAME = "sandbox.Dockerfile"

SANDBOX_SECURITY_PROFILE = {
    "engine": "docker",
    "image": SANDBOX_IMAGE,
    "network": "none",
    "memory": "256m",
    "cpus": "0.5",
    "pids_limit": "64",
    "user": "1000:1000",
    "read_only": True,
    "sandbox_mount": "ro",
    "cap_drop": ["ALL"],
    "security_opt": ["no-new-privileges"],
    "tmpfs": "/tmp:rw,noexec,nosuid,size=64m",
}


def _resolve_docker_binary() -> str:
    """
    Locates the Docker CLI executable, searching system PATH and standard
    installation paths on Windows, Linux, and macOS.
    """
    path = shutil.which("docker")
    if path:
        return path

    candidates = [
        os.path.expandvars(r"%LOCALAPPDATA%\Programs\DockerDesktop\resources\bin\docker.exe"),
        r"C:\Program Files\Docker\Docker\resources\bin\docker.exe",
        "/usr/local/bin/docker",
        "/usr/bin/docker",
    ]
    for c in candidates:
        if os.path.isfile(c):
            d = os.path.dirname(c)
            if d not in os.environ.get("PATH", ""):
                os.environ["PATH"] = d + os.pathsep + os.environ.get("PATH", "")
            return c

    raise RuntimeError(
        "Docker CLI not found. Docker must be installed and running to securely execute tests in isolation."
    )


def check_docker_available(docker_bin: str | None = None) -> None:
    """
    Verifies that the Docker daemon is active and responsive.
    Raises RuntimeError if Docker is not available.
    """
    if docker_bin is None:
        docker_bin = _resolve_docker_binary()

    try:
        res = subprocess.run(
            [docker_bin, "info"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if res.returncode != 0:
            err = res.stderr.strip() or "Docker daemon is not running or accessible."
            raise RuntimeError(f"Docker daemon is not accessible: {err}")
    except subprocess.TimeoutExpired:
        raise RuntimeError("Docker daemon check timed out after 10 seconds.")
    except Exception as e:
        if isinstance(e, RuntimeError):
            raise
        raise RuntimeError(f"Failed to communicate with Docker daemon: {e}")


def ensure_sandbox_image(
    docker_bin: str | None = None,
    image_name: str = SANDBOX_IMAGE,
) -> None:
    """
    Checks if the sandbox Docker image exists locally.
    If not, builds it automatically from sandbox.Dockerfile.
    """
    if docker_bin is None:
        docker_bin = _resolve_docker_binary()

    inspect_res = subprocess.run(
        [docker_bin, "image", "inspect", image_name],
        capture_output=True,
        text=True,
        timeout=15,
    )
    if inspect_res.returncode == 0:
        return

    # Find sandbox.Dockerfile in repository root
    repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
    dockerfile_path = os.path.join(repo_root, DOCKERFILE_NAME)
    if not os.path.exists(dockerfile_path):
        dockerfile_path = os.path.abspath(DOCKERFILE_NAME)
        if not os.path.exists(dockerfile_path):
            raise RuntimeError(
                f"Cannot build sandbox image: {DOCKERFILE_NAME} not found at {dockerfile_path}"
            )
        repo_root = os.path.dirname(dockerfile_path)

    build_res = subprocess.run(
        [docker_bin, "build", "-f", dockerfile_path, "-t", image_name, repo_root],
        capture_output=True,
        text=True,
        timeout=180,
    )
    if build_res.returncode != 0:
        raise RuntimeError(
            f"Failed to build sandbox image {image_name}: {build_res.stderr.strip()}"
        )


def _cleanup_container(docker_bin: str, container_name: str) -> bool:
    """Force-stops and removes a sandbox container, returning True if cleanup calls completed cleanly."""
    ok = True
    for action in ("kill", "rm"):
        cmd = [docker_bin, action] + (["-f"] if action == "rm" else []) + [container_name]
        try:
            subprocess.run(cmd, capture_output=True, text=True, timeout=10)
        except Exception:
            ok = False
    return ok


def _parse_test_output(stdout: str, stderr: str, exit_code: int) -> tuple[int, int, str | None]:
    """
    Parses pytest or unittest stdout/stderr to extract passed count, failed count,
    and failure traceback snippet.
    """
    combined = stdout + "\n" + stderr

    passed = 0
    failed = 0

    pytest_passed = re.search(r"(\d+)\s+passed", combined)
    pytest_failed = re.search(r"(\d+)\s+(?:failed|error|errors)", combined)

    if pytest_passed:
        passed = int(pytest_passed.group(1))
    if pytest_failed:
        failed = int(pytest_failed.group(1))

    if not pytest_passed and not pytest_failed:
        unittest_ran = re.search(r"Ran (\d+) test", combined)
        if unittest_ran:
            total_ran = int(unittest_ran.group(1))
            failures_match = re.search(r"failures=(\d+)", combined)
            errors_match = re.search(r"errors=(\d+)", combined)
            failures = int(failures_match.group(1)) if failures_match else 0
            errors = int(errors_match.group(1)) if errors_match else 0

            failed = failures + errors
            passed = max(0, total_ran - failed)

    traceback = None
    if exit_code != 0:
        tb_lines = []
        capture = False
        for line in combined.splitlines():
            if any(k in line for k in ("FAIL", "ERROR", "Traceback", "AssertionError", "E   ", "File ")):
                capture = True
            if capture:
                tb_lines.append(line)
                if len(tb_lines) >= 40:
                    break
        traceback = "\n".join(tb_lines) if tb_lines else combined.strip()

    return passed, failed, traceback


def _error_result(message: str, duration: float = 0.0, cleanup_verified: bool = True) -> dict:
    """Builds a uniform ERROR result without falsely claiming container execution or passing tests."""
    return {
        "status": "ERROR",
        "exit_code": -1,
        "passed_count": 0,
        "failed_count": 0,
        "duration": duration,
        "stdout": "",
        "stderr": message,
        "error_traceback": message,
        "executed_in_container": False,
        "cleanup_verified": cleanup_verified,
        "security_profile": dict(SANDBOX_SECURITY_PROFILE),
    }


def execute_tests_in_sandbox(
    source_filepath: str,
    test_code: str,
    timeout_seconds: int = 30,
    sandbox_filename: str | None = None,
    repo_root: str | None = None,
    target_relpath: str | None = None,
    dependency_files: list[str] | None = None,
    backend: Any | None = None,
    file_overrides: dict[str, str] | None = None,
) -> dict:
    """
    Executes `test_code` against `source_filepath` (plus optional `dependency_files`
    preserving package layout) using the configured SandboxBackend (docker | remote | auto).
    Retries infra errors with backoff without consuming MAX_TEST_ATTEMPTS.
    """
    from src.config.settings import get_settings
    from src.sandbox.backends import (
        SandboxSpec,
        record_sandbox_metric,
        select_sandbox_backend,
    )

    settings = get_settings()
    enable_sandbox_env = os.environ.get("ENABLE_SANDBOX", str(settings.enable_sandbox)).strip().lower()
    if enable_sandbox_env in ("false", "0", "no"):
        return {**_error_result("Sandbox execution is disabled"), "is_infra_error": True, "backend": "disabled"}

    if not os.path.exists(source_filepath):
        return {**_error_result(f"Source file does not exist: {source_filepath}"), "is_infra_error": False, "backend": "none"}

    if not test_code or not test_code.strip():
        return {**_error_result("No test code provided for sandbox execution"), "is_infra_error": False, "backend": "none"}

    active_backend = backend or select_sandbox_backend()
    spec = SandboxSpec(
        source_filepath=source_filepath,
        test_code=test_code,
        sandbox_filename=sandbox_filename,
        repo_root=repo_root,
        target_relpath=target_relpath,
        dependency_files=list(dependency_files or []),
        timeout_seconds=timeout_seconds,
        file_overrides=dict(file_overrides or {}),
    )

    max_retries = max(0, int(settings.sandbox_infra_max_retries))
    retries_used = 0
    result = active_backend.run(spec)
    while result.is_infra_error and retries_used < max_retries:
        retries_used += 1
        backoff = min(2.0 ** (retries_used - 1) * 0.5, 4.0)
        time.sleep(backoff)
        result = active_backend.run(spec)

    record_sandbox_metric(result, retries=retries_used)
    return result.to_legacy_dict()
