"""Docker SandboxBackend preserving strict isolation and multi-file package layout."""
from __future__ import annotations

import logging
import os
import shutil
import subprocess
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any, Dict

from src.config.settings import get_settings
from src.sandbox.backends.base import SandboxBackend, SandboxResult, SandboxSpec

logger = logging.getLogger("ai_engineer.sandbox.docker")


def _materialize_sandbox_workspace(tmpdir: str, spec: SandboxSpec) -> tuple[str, str]:
    """
    Materialize target file, dependency_files (preserving package layout), minimal conftest.py,
    and generated test file inside `tmpdir`. Returns (test_filename, import_module).
    """
    root_dir = Path(tmpdir)
    target_rel = (
        spec.target_relpath
        or (os.path.basename(spec.sandbox_filename) if spec.sandbox_filename else os.path.basename(spec.source_filepath))
    ).replace("\\", "/").lstrip("/")

    # If target_rel is at root (no '/') and uses relative imports (`from .`),
    # wrap files under `_pkg/` so Python recognizes a parent package during pytest.
    wrap_pkg = False
    if "/" not in target_rel and target_rel.endswith(".py"):
        try:
            src_txt = Path(spec.source_filepath).read_text(encoding="utf-8", errors="ignore")
            if "from ." in src_txt:
                wrap_pkg = True
        except Exception:
            pass

    def _layout_path(rel: str) -> str:
        clean = rel.replace("\\", "/").lstrip("/")
        return f"_pkg/{clean}" if wrap_pkg else clean

    pkg_modules: list[str] = []

    # Copy dependency files preserving package layout
    if spec.repo_root and spec.dependency_files:
        repo_root = Path(spec.repo_root).resolve()
        for rel in spec.dependency_files:
            norm_rel = rel.replace("\\", "/").lstrip("/")
            src_dep = (repo_root / norm_rel).resolve()
            if src_dep.is_file():
                dst_dep = root_dir / _layout_path(norm_rel)
                dst_dep.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src_dep, dst_dep)
                if wrap_pkg and "/" not in norm_rel and norm_rel.endswith(".py") and norm_rel != "__init__.py":
                    stem = os.path.splitext(norm_rel)[0]
                    if stem.isidentifier() and stem not in pkg_modules:
                        pkg_modules.append(stem)

    # Copy target file at target_rel
    eff_target_rel = _layout_path(target_rel)
    dst_target = root_dir / eff_target_rel
    dst_target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(spec.source_filepath, dst_target)

    # Apply any explicit file overrides
    for rel, content in spec.file_overrides.items():
        norm_rel = rel.replace("\\", "/").lstrip("/")
        dst = root_dir / _layout_path(norm_rel)
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_text(content, encoding="utf-8")
        if wrap_pkg and "/" not in norm_rel and norm_rel.endswith(".py") and norm_rel != "__init__.py":
            stem = os.path.splitext(norm_rel)[0]
            if stem.isidentifier() and stem not in pkg_modules:
                pkg_modules.append(stem)

    if wrap_pkg:
        pkg_init = root_dir / "_pkg" / "__init__.py"
        pkg_init.parent.mkdir(parents=True, exist_ok=True)
        if not pkg_init.exists():
            pkg_init.write_text("# Sandbox package wrapper\n", encoding="utf-8")

    # Ensure root __init__.py and minimal conftest.py + pyproject.toml
    init_file = root_dir / "__init__.py"
    if not init_file.exists():
        init_file.write_text("# Sandbox root\n", encoding="utf-8")

    conftest_file = root_dir / "conftest.py"
    if not conftest_file.exists():
        conftest_file.write_text(
            "import os, sys\n"
            "ROOT = os.path.dirname(os.path.abspath(__file__))\n"
            "if ROOT not in sys.path:\n"
            "    sys.path.insert(0, ROOT)\n",
            encoding="utf-8",
        )

    pyproject_file = root_dir / "pyproject.toml"
    if not pyproject_file.exists():
        pyproject_file.write_text("[tool.pytest.ini_options]\npythonpath = [\".\"]\n", encoding="utf-8")

    module_dotted = eff_target_rel[:-3].replace("/", ".") if eff_target_rel.endswith(".py") else os.path.splitext(os.path.basename(eff_target_rel))[0]
    if spec.sandbox_filename == "__REPO_PYTEST__" and not (spec.test_code or "").strip():
        return "", module_dotted

    base_mod = os.path.splitext(os.path.basename(eff_target_rel))[0]
    if wrap_pkg and base_mod.isidentifier() and base_mod not in pkg_modules:
        pkg_modules.append(base_mod)
    test_filename = f"test_{base_mod}.py"
    sandbox_test_path = root_dir / test_filename

    header = (
        "import sys\nimport os\nimport importlib\n"
        "sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))\n"
        "sys.path.insert(0, '/sandbox')\n"
    )
    if (
        "pytest." in spec.test_code
        and "import pytest" not in spec.test_code
        and "from pytest" not in spec.test_code
    ):
        header += (
            "try:\n"
            "    import pytest\n"
            "except ImportError:\n"
            "    pass\n"
        )
    if wrap_pkg and pkg_modules:
        # Expose wrapped package siblings/target under bare names (e.g. `from checkout import ...`)
        for mod in pkg_modules:
            header += f"sys.modules.setdefault({mod!r}, importlib.import_module('_pkg.{mod}'))\n"
    elif "." in module_dotted and base_mod.isidentifier():
        # Expose nested module under its bare stem so relative imports (`from .pricing`) keep parent package
        header += (
            "try:\n"
            f"    sys.modules.setdefault({base_mod!r}, importlib.import_module({module_dotted!r}))\n"
            "except Exception:\n"
            "    pass\n"
        )
    _dynamic_import_markers = (
        "import_module",
        "spec_from_file_location",
        "runpy.run_path",
        "runpy.run_module",
    )
    already_imports_mod = (
        f"import {base_mod}" in spec.test_code
        or f"from {base_mod}" in spec.test_code
        or f"from {module_dotted}" in spec.test_code
        or (
            (base_mod in spec.test_code or module_dotted in spec.test_code)
            and any(marker in spec.test_code for marker in _dynamic_import_markers)
        )
    )
    if base_mod.isidentifier() and not already_imports_mod:
        header += f"from {module_dotted} import *\n"

    footer = (
        "\n\nif __name__ == '__main__':\n"
        "    import unittest, types, sys\n"
        "    suite = unittest.TestSuite()\n"
        "    for name, obj in list(globals().items()):\n"
        "        if name.startswith('test_') and isinstance(obj, types.FunctionType):\n"
        "            suite.addTest(unittest.FunctionTestCase(obj))\n"
        "        elif isinstance(obj, type) and issubclass(obj, unittest.TestCase):\n"
        "            suite.addTest(unittest.makeSuite(obj))\n"
        "    runner = unittest.TextTestRunner(verbosity=2)\n"
        "    result = runner.run(suite)\n"
        "    sys.exit(0 if result.wasSuccessful() else 1)\n"
    )
    sandbox_test_path.write_text(header + "\n" + spec.test_code + footer, encoding="utf-8")
    return test_filename, module_dotted


class DockerBackend(SandboxBackend):
    """Runs tests in an ephemeral, network-isolated Docker container."""

    name = "docker"

    def health_check(self) -> Dict[str, Any]:
        from src.sandbox import runner

        settings = get_settings()
        if not settings.enable_sandbox:
            return {"available": False, "backend": self.name, "reason": "ENABLE_SANDBOX=false"}
        try:
            docker_bin = runner._resolve_docker_binary()
            runner.check_docker_available(docker_bin)
            return {"available": True, "backend": self.name, "reason": "Docker daemon available."}
        except Exception as err:
            return {"available": False, "backend": self.name, "reason": str(err)}

    def run(self, spec: SandboxSpec) -> SandboxResult:
        from src.sandbox import runner

        settings = get_settings()
        if not settings.enable_sandbox:
            return SandboxResult(
                status="ERROR",
                stderr="Sandbox execution is disabled",
                error_traceback="Sandbox execution is disabled",
                is_infra_error=True,
                backend=self.name,
                security_profile=dict(runner.SANDBOX_SECURITY_PROFILE),
            )

        if not os.path.exists(spec.source_filepath):
            return SandboxResult(
                status="ERROR",
                stderr=f"Source file does not exist: {spec.source_filepath}",
                error_traceback=f"Source file does not exist: {spec.source_filepath}",
                is_infra_error=False,
                backend=self.name,
                security_profile=dict(runner.SANDBOX_SECURITY_PROFILE),
            )

        if spec.sandbox_filename != "__REPO_PYTEST__" and (not spec.test_code or not spec.test_code.strip()):
            return SandboxResult(
                status="ERROR",
                stderr="No test code provided for sandbox execution",
                error_traceback="No test code provided for sandbox execution",
                is_infra_error=False,
                backend=self.name,
                security_profile=dict(runner.SANDBOX_SECURITY_PROFILE),
            )

        try:
            docker_bin = runner._resolve_docker_binary()
            runner.check_docker_available(docker_bin)
            runner.ensure_sandbox_image(docker_bin, runner.SANDBOX_IMAGE)
        except Exception as err:
            return SandboxResult(
                status="ERROR",
                stderr=str(err),
                error_traceback=str(err),
                is_infra_error=True,
                backend=self.name,
                security_profile=dict(runner.SANDBOX_SECURITY_PROFILE),
            )

        with tempfile.TemporaryDirectory(prefix="test_sandbox_") as tmpdir:
            test_filename, _ = _materialize_sandbox_workspace(tmpdir, spec)
            start_time = time.time()
            container_name = f"sandbox_{uuid.uuid4().hex[:12]}"
            mount_path = os.path.abspath(tmpdir)

            cmd = [
                docker_bin, "run",
                "--name", container_name,
                "--rm",
                "--network", "none",
                "--memory", settings.sandbox_memory_limit,
                "--cpus", settings.sandbox_cpu_limit,
                "--pids-limit", "64",
                "--user", "1000:1000",
                "--cap-drop=ALL",
                "--security-opt=no-new-privileges",
                "--read-only",
                "--tmpfs", "/tmp:rw,noexec,nosuid,size=64m",
                "-e", "PYTHONPATH=/sandbox",
                "-e", "PYTHONDONTWRITEBYTECODE=1",
                "-e", "HOME=/tmp",
                "-v", f"{mount_path}:/sandbox:ro",
                "-w", "/sandbox",
                runner.SANDBOX_IMAGE,
                *(
                    ["pytest", test_filename, "-v", "--tb=short", "-p", "no:cacheprovider"]
                    if test_filename
                    else ["pytest", "-q", "--tb=short", "-p", "no:cacheprovider"]
                ),
            ]

            container_started = False
            cleanup_verified = True
            try:
                container_started = True
                process = subprocess.run(
                    cmd,
                    capture_output=True,
                    text=True,
                    timeout=spec.timeout_seconds,
                )
                stdout, stderr, exit_code = process.stdout, process.stderr, process.returncode
            except subprocess.TimeoutExpired:
                cleanup_verified = runner._cleanup_container(docker_bin, container_name)
                duration = round(time.time() - start_time, 3)
                return SandboxResult(
                    status="TIMEOUT",
                    exit_code=-1,
                    duration=duration,
                    stderr=f"Execution timed out after {spec.timeout_seconds} seconds.",
                    error_traceback=f"Test sandbox execution timed out after {spec.timeout_seconds} seconds.",
                    executed_in_container=True,
                    cleanup_verified=cleanup_verified,
                    is_infra_error=False,
                    backend=self.name,
                    security_profile=dict(runner.SANDBOX_SECURITY_PROFILE),
                )
            except Exception as err:
                cleanup_verified = runner._cleanup_container(docker_bin, container_name)
                duration = round(time.time() - start_time, 3)
                return SandboxResult(
                    status="ERROR",
                    duration=duration,
                    stderr=str(err),
                    error_traceback=str(err),
                    executed_in_container=False,
                    cleanup_verified=cleanup_verified,
                    is_infra_error=True,
                    backend=self.name,
                    security_profile=dict(runner.SANDBOX_SECURITY_PROFILE),
                )
            finally:
                if container_started and not cleanup_verified:
                    runner._cleanup_container(docker_bin, container_name)

            duration = round(time.time() - start_time, 3)
            # Docker daemon / OCI runtime failure (125/126/127) is an infra error
            if exit_code in (125, 126, 127) and "pytest" not in stdout.lower():
                return SandboxResult(
                    status="ERROR",
                    exit_code=exit_code,
                    duration=duration,
                    stdout=stdout,
                    stderr=stderr,
                    error_traceback=stderr or f"Docker runtime error (exit {exit_code})",
                    executed_in_container=False,
                    cleanup_verified=cleanup_verified,
                    is_infra_error=True,
                    backend=self.name,
                    security_profile=dict(runner.SANDBOX_SECURITY_PROFILE),
                )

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
                security_profile=dict(runner.SANDBOX_SECURITY_PROFILE),
            )
