"""Docker SandboxBackend preserving strict isolation and multi-file package layout."""
from __future__ import annotations

import logging
import os
import re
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

_HEADLESS_UI_PACKAGES: tuple[str, ...] = (
    "streamlit",
    "gradio",
    "dash",
    "nicegui",
    "panel",
    "customtkinter",
    "tkinter",
    "PyQt5",
    "PyQt6",
    "PySide2",
    "PySide6",
)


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
        "import sys\nimport os\nimport importlib\nimport importlib.util\nimport types\n"
        "sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))\n"
        "sys.path.insert(0, '/sandbox')\n"
    )
    if spec.sandbox_filename != "__REPO_PYTEST__":
        try:
            _ui_src_txt = Path(spec.source_filepath).read_text(encoding="utf-8", errors="ignore")
        except Exception:
            _ui_src_txt = ""
        _ui_roots: list[str] = []
        _ui_submods: list[str] = []
        for _pkg in _HEADLESS_UI_PACKAGES:
            if re.search(rf"(?:^|\n)\s*(?:import|from)\s+{re.escape(_pkg)}\b", _ui_src_txt):
                _ui_roots.append(_pkg)
                for _sub in re.findall(rf"\b{re.escape(_pkg)}(?:\.[A-Za-z_][A-Za-z0-9_]*)+\b", _ui_src_txt):
                    if _sub not in _ui_submods:
                        _ui_submods.append(_sub)
        if _ui_roots:
            header += (
                "class _CGDummySecrets(dict):\n"
                "    def __getitem__(self, key):\n"
                "        return _CGDummySecrets()\n"
                "    def get(self, key, default='dummy-secret'):\n"
                "        return 'dummy-secret' if default is None else default\n"
                "    def __contains__(self, key):\n"
                "        return True\n"
                "    def __str__(self):\n"
                "        return 'dummy-secret'\n"
                "    def __repr__(self):\n"
                "        return 'dummy-secret'\n"
                "    def __getattr__(self, item):\n"
                "        if item.startswith('__') and item.endswith('__'):\n"
                "            raise AttributeError(item)\n"
                "        return _CGDummySecrets()\n"
                "class _CGDummyUI(types.ModuleType):\n"
                "    def __init__(self, name='ui_stub'):\n"
                "        super().__init__(name)\n"
                "        self.__path__ = []\n"
                "        self.__file__ = '<sandbox-ui-stub>'\n"
                "        self.session_state = {}\n"
                "        self.secrets = _CGDummySecrets()\n"
                "    def __getitem__(self, key):\n"
                "        return _CGDummyUI(f'{self.__name__}[{key!r}]')\n"
                "    def __bool__(self):\n"
                "        return False\n"
                "    def __len__(self):\n"
                "        return 0\n"
                "    def __iter__(self):\n"
                "        return iter(())\n"
                "    def __enter__(self):\n"
                "        return self\n"
                "    def __exit__(self, *args):\n"
                "        return False\n"
                "    def __call__(self, *args, **kwargs):\n"
                "        if len(args) == 1 and callable(args[0]) and not kwargs:\n"
                "            return args[0]\n"
                "        if args and isinstance(args[0], int) and 0 < args[0] <= 20:\n"
                "            return [_CGDummyUI(self.__name__) for _ in range(args[0])]\n"
                "        if args and isinstance(args[0], (list, tuple)) and args[0] and all(isinstance(x, (int, float)) for x in args[0]):\n"
                "            return [_CGDummyUI(self.__name__) for _ in range(len(args[0]))]\n"
                "        return _CGDummyUI(self.__name__)\n"
                "    def __getattr__(self, item):\n"
                "        if item.startswith('__') and item.endswith('__'):\n"
                "            raise AttributeError(item)\n"
                "        if item in ('cache_data', 'cache_resource', 'cache', 'experimental_memo', 'experimental_singleton'):\n"
                "            def _dec(fn=None, *d_args, **d_kwargs):\n"
                "                return fn if callable(fn) else (lambda f: f)\n"
                "            return _dec\n"
                "        return _CGDummyUI(f'{self.__name__}.{item}')\n"
            )
            for _pkg in _ui_roots:
                header += (
                    f"if {_pkg!r} not in sys.modules and importlib.util.find_spec({_pkg!r}) is None:\n"
                    f"    sys.modules[{_pkg!r}] = _CGDummyUI({_pkg!r})\n"
                )
            for _sub in _ui_submods:
                _root = _sub.split(".")[0]
                header += (
                    f"if {_sub!r} not in sys.modules and importlib.util.find_spec({_root!r}) is None:\n"
                    f"    sys.modules[{_sub!r}] = _CGDummyUI({_sub!r})\n"
                )
        if re.search(r"(?:^|\n)\s*(?:import|from)\s+dotenv\b", _ui_src_txt):
            header += (
                "if 'dotenv' not in sys.modules and importlib.util.find_spec('dotenv') is None:\n"
                "    _cg_dotenv = types.ModuleType('dotenv')\n"
                "    _cg_dotenv.load_dotenv = lambda *a, **kw: False\n"
                "    _cg_dotenv.find_dotenv = lambda *a, **kw: ''\n"
                "    _cg_dotenv.dotenv_values = lambda *a, **kw: {}\n"
                "    _cg_dotenv.set_key = lambda *a, **kw: (True, '', '')\n"
                "    _cg_dotenv.get_key = lambda *a, **kw: None\n"
                "    _cg_dotenv.unset_key = lambda *a, **kw: (True, '')\n"
                "    sys.modules['dotenv'] = _cg_dotenv\n"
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
    _target_parent = os.path.dirname(eff_target_rel)
    _pkg_dotted_valid = bool(module_dotted) and all(p.isidentifier() for p in module_dotted.split("."))
    if _target_parent and not wrap_pkg:
        header += (
            f"_target_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), {_target_parent!r})\n"
            "if _target_dir not in sys.path:\n"
            "    sys.path.append(_target_dir)\n"
        )
    _dynamic_import_markers = (
        "import_module",
        "spec_from_file_location",
        "runpy.run_path",
        "runpy.run_module",
    )
    _has_dynamic_import = any(marker in spec.test_code for marker in _dynamic_import_markers)
    if wrap_pkg and pkg_modules:
        # Expose wrapped package siblings/target under bare names (e.g. `from checkout import ...`)
        for mod in pkg_modules:
            header += f"sys.modules.setdefault({mod!r}, importlib.import_module('_pkg.{mod}'))\n"
    elif "." in module_dotted and base_mod.isidentifier() and _pkg_dotted_valid and not _has_dynamic_import:
        # Expose nested module under its bare stem so relative imports (`from .pricing`) keep parent package
        header += (
            "try:\n"
            f"    sys.modules.setdefault({base_mod!r}, importlib.import_module({module_dotted!r}))\n"
            "except Exception:\n"
            "    pass\n"
        )
    is_deterministic_fallback = (
        "Deterministic fallback test verifying" in spec.test_code
        or "Safe AST/compile verification" in spec.test_code
    )
    already_imports_mod = (
        f"import {base_mod}" in spec.test_code
        or f"from {base_mod}" in spec.test_code
        or f"from {module_dotted}" in spec.test_code
        or (
            (base_mod in spec.test_code or module_dotted in spec.test_code)
            and _has_dynamic_import
        )
    )
    if base_mod.isidentifier() and not already_imports_mod and not is_deterministic_fallback:
        target_mod = module_dotted if (_pkg_dotted_valid or not _target_parent or wrap_pkg) else base_mod
        header += f"from {target_mod} import *\n"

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
