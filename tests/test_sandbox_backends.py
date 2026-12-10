"""Phase 2 tests: SandboxBackend selection, health checks, infra retries, status honesty, and cross-file layout."""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

from src.config.settings import get_settings
from src.sandbox.backends import (
    DockerBackend,
    RemoteBackend,
    SandboxBackend,
    SandboxResult,
    SandboxSpec,
    get_sandbox_health,
    select_sandbox_backend,
)
from src.sandbox.backends.docker_backend import _materialize_sandbox_workspace
from src.sandbox.runner import execute_tests_in_sandbox


def test_backend_selection_modes(monkeypatch):
    get_settings.cache_clear()
    monkeypatch.setenv("SANDBOX_BACKEND", "docker")
    assert isinstance(select_sandbox_backend(), DockerBackend)

    get_settings.cache_clear()
    monkeypatch.setenv("SANDBOX_BACKEND", "remote")
    monkeypatch.setenv("SANDBOX_REMOTE_URL", "http://sandbox.local:9000")
    assert isinstance(select_sandbox_backend(), RemoteBackend)

    get_settings.cache_clear()
    monkeypatch.setenv("SANDBOX_BACKEND", "auto")
    monkeypatch.setenv("SANDBOX_REMOTE_URL", "http://sandbox.local:9000")
    monkeypatch.setenv("E2B_API_KEY", "")
    with patch.object(RemoteBackend, "health_check", return_value={"available": True, "backend": "remote", "reason": "ok"}):
        assert isinstance(select_sandbox_backend(), RemoteBackend)

    with (
        patch.object(RemoteBackend, "health_check", return_value={"available": False, "backend": "remote", "reason": "down"}),
        patch.object(DockerBackend, "health_check", return_value={"available": True, "backend": "docker", "reason": "ok"}),
    ):
        assert isinstance(select_sandbox_backend(), DockerBackend)
    get_settings.cache_clear()


def test_health_check_fallback_when_docker_missing(monkeypatch):
    get_settings.cache_clear()
    monkeypatch.setenv("SANDBOX_BACKEND", "docker")
    monkeypatch.setenv("ENABLE_SANDBOX", "true")
    with patch("src.sandbox.runner._resolve_docker_binary", side_effect=RuntimeError("Docker CLI not found")):
        hc = get_sandbox_health()
    assert hc["available"] is False
    assert "Docker CLI not found" in hc["reason"]
    get_settings.cache_clear()


def test_infra_error_retries_and_does_not_consume_test_attempts(tmp_path: Path, monkeypatch):
    get_settings.cache_clear()
    monkeypatch.setenv("SANDBOX_INFRA_MAX_RETRIES", "2")
    src = tmp_path / "mod.py"
    src.write_text("def f(x):\n    return x + 1\n", encoding="utf-8")

    class FlakyInfraBackend(SandboxBackend):
        name = "flaky"

        def __init__(self):
            self.calls = 0

        def health_check(self):
            return {"available": False, "backend": "flaky", "reason": "down"}

        def run(self, spec: SandboxSpec) -> SandboxResult:
            self.calls += 1
            return SandboxResult(
                status="ERROR",
                stderr="Runner unreachable",
                error_traceback="Runner unreachable",
                is_infra_error=True,
                executed_in_container=False,
                backend="flaky",
            )

    backend = FlakyInfraBackend()
    with patch("time.sleep", return_value=None):
        res = execute_tests_in_sandbox(str(src), "def test_f(): assert f(1) == 2", backend=backend)

    assert backend.calls == 3  # 1 initial + 2 infra retries
    assert res["is_infra_error"] is True
    assert res["executed_in_container"] is False

    # Verify in full pipeline that infra error does not consume MAX_TEST_ATTEMPTS
    from graph import run_pipeline

    fake_detect = {
        "agent_name": "bug_detection",
        "summary": "Issue 1: bad.\nWHY: bug.\nFIX: fix it.",
        "details": {
            "raw_findings": "",
            "filepath": str(src),
            "proposed_fixes": [{"line_start": 2, "line_end": 2, "replacement": "    return x + 2"}],
            "patched_code": "def f(x):\n    return x + 2\n",
            "patch_status": "applied",
            "patch_error": None,
            "bug_detected": True,
        },
        "confidence": 0.9,
    }
    fake_review = {
        "agent_name": "review_agent",
        "approved": True,
        "issues": [],
        "reviewed_summary": fake_detect["summary"],
        "llm_available": False,
    }

    with (
        patch("graph.analyze_and_explain", return_value=fake_detect),
        patch("graph.review_bug_detection_output", return_value=fake_review),
        patch("graph.audit_file", return_value={"agent_name": "security_auditor", "summary": "ok", "details": {"scorecard": {"status": "PASS", "score": 100}}}),
        patch("src.agents.test_generation.generate_test_suite_for_file", return_value={
            "status": "GENERATED",
            "per_function": {"f": "def test_f(): assert f(1) == 2"},
            "function_code": {"f": "def f(x): return x + 1"},
            "generation_errors": {},
            "summary": "1 test",
        }),
        patch("src.sandbox.backends.select_sandbox_backend", return_value=backend),
        patch("time.sleep", return_value=None),
    ):
        final = run_pipeline(str(src))

    assert final["test_attempts"] == 1  # Never retried test generation on infra error!
    assert final["sandbox_status"] == "unavailable"
    assert final["fix_status"] == "unverified"
    assert final["patched_code"] is not None  # Patch still returned!
    assert final["agent_response"]["confidence"] <= 0.5
    get_settings.cache_clear()


def test_verified_impossible_without_both_container_runs(tmp_path: Path):
    src = tmp_path / "calc.py"
    src.write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")

    from graph import run_pipeline

    fake_detect = {
        "agent_name": "bug_detection",
        "summary": "Issue 1: wrong op.\nWHY: bug.\nFIX: use +.",
        "details": {
            "raw_findings": "",
            "filepath": str(src),
            "proposed_fixes": [{"line_start": 2, "line_end": 2, "replacement": "    return a + b"}],
            "patched_code": "def add(a, b):\n    return a + b\n",
            "patch_status": "applied",
            "patch_error": None,
            "bug_detected": True,
        },
        "confidence": 0.9,
    }
    fake_review = {"agent_name": "review_agent", "approved": True, "issues": [], "llm_available": False}

    # Simulate original executed=False even though patched claims PASSED
    orig_fake = {
        "status": "FAILED",
        "exit_code": 1,
        "passed_count": 0,
        "failed_count": 1,
        "executed_in_container": False,
        "cleanup_verified": True,
        "per_function": {"add": {"status": "FAILED", "executed_in_container": False}},
    }
    patch_fake = {
        "status": "PASSED",
        "exit_code": 0,
        "passed_count": 1,
        "failed_count": 0,
        "executed_in_container": True,
        "cleanup_verified": True,
        "per_function": {"add": {"status": "PASSED", "executed_in_container": True}},
    }

    with (
        patch("graph.analyze_and_explain", return_value=fake_detect),
        patch("graph.review_bug_detection_output", return_value=fake_review),
        patch("graph.audit_file", return_value={"agent_name": "security_auditor", "summary": "ok", "details": {"scorecard": {"status": "PASS", "score": 100}}}),
        patch("src.agents.test_generation.generate_test_suite_for_file", return_value={
            "status": "GENERATED",
            "per_function": {"add": "def test_add(): assert add(2, 3) == 5"},
            "function_code": {"add": "def add(a, b): return a - b"},
            "generation_errors": {},
            "summary": "1 test",
        }),
        patch("src.agents.test_generation.execute_generated_suites_in_sandbox", side_effect=[orig_fake, patch_fake]),
    ):
        final = run_pipeline(str(src))

    assert final["fix_status"] != "verified"
    assert final["sandbox_status"] != "verified"


def test_cross_file_layout_resolves_local_imports_without_import_error(tmp_path: Path):
    repo = tmp_path / "repo"
    pkg = repo / "app"
    sub = pkg / "sub"
    sub.mkdir(parents=True)
    (pkg / "__init__.py").write_text("from .helpers import mul\n", encoding="utf-8")
    (pkg / "helpers.py").write_text("def mul(a, b):\n    return a * b\n", encoding="utf-8")
    target = sub / "service.py"
    target.write_text("from app.helpers import mul\n\ndef compute(x):\n    return mul(x, 2)\n", encoding="utf-8")

    spec = SandboxSpec(
        source_filepath=str(target),
        test_code="from app.sub.service import compute\n\ndef test_compute():\n    assert compute(3) == 6\n",
        repo_root=str(repo),
        target_relpath="app/sub/service.py",
        dependency_files=["app/__init__.py", "app/helpers.py"],
    )
    ws = tmp_path / "ws"
    ws.mkdir()
    test_filename, _ = _materialize_sandbox_workspace(str(ws), spec)

    proc = subprocess.run(
        [sys.executable, "-m", "pytest", test_filename, "-v"],
        cwd=str(ws),
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert proc.returncode == 0, proc.stdout + "\n" + proc.stderr
    assert "1 passed" in proc.stdout


def test_materialize_workspace_skips_star_import_for_importlib_module(tmp_path: Path):
    script = tmp_path / "compress.py"
    # Side effect on import fails if not mocked before importing!
    script.write_text("with open('nonexistent_model.pkl', 'rb') as f:\n    data = f.read()\n", encoding="utf-8")

    spec = SandboxSpec(
        source_filepath=str(script),
        test_code=(
            "import importlib, io\n"
            "from unittest import mock\n\n"
            "def test_compress_with_mock():\n"
            "    with mock.patch('builtins.open', return_value=io.BytesIO(b'ok')):\n"
            "        mod = importlib.import_module('compress')\n"
            "        assert mod.data == b'ok'\n"
        ),
    )
    ws = tmp_path / "ws_script"
    ws.mkdir()
    test_filename, _ = _materialize_sandbox_workspace(str(ws), spec)
    content = (ws / test_filename).read_text(encoding="utf-8")
    assert "from compress import *" not in content

    proc = subprocess.run(
        [sys.executable, "-m", "pytest", test_filename, "-v"],
        cwd=str(ws),
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert proc.returncode == 0, proc.stdout + "\n" + proc.stderr
    assert "1 passed" in proc.stdout


def test_materialize_workspace_skips_star_import_for_indirect_module_name_variable(tmp_path: Path):
    script = tmp_path / "cg_target_509214f1a6ef.py"
    script.write_text(
        "import gzip\n"
        "with open('similarity.pkl', 'rb') as f_in:\n"
        "    with gzip.open('similarity.pkl.gz', 'wb') as f_out:\n"
        "        f_out.writelines(f_in)\n",
        encoding="utf-8",
    )

    spec = SandboxSpec(
        source_filepath=str(script),
        test_code=(
            "import ast\n"
            "import importlib\n"
            "import sys\n"
            "from pathlib import Path\n"
            "from unittest import mock\n\n"
            "MODULE_NAME = 'cg_target_509214f1a6ef'\n"
            "MODULE_PATH = Path(__file__).with_name(f'{MODULE_NAME}.py')\n\n"
            "def _reload_target_module():\n"
            "    sys.modules.pop(MODULE_NAME, None)\n"
            "    return importlib.import_module(MODULE_NAME)\n\n"
            "def test_script_is_valid_python():\n"
            "    source = MODULE_PATH.read_text(encoding='utf-8')\n"
            "    tree = ast.parse(source, filename=str(MODULE_PATH))\n"
            "    compile(tree, str(MODULE_PATH), 'exec')\n\n"
            "def test_script_runs_under_mocked_io():\n"
            "    mock_in = mock.MagicMock()\n"
            "    mock_in.__iter__.return_value = [b'row1\\n']\n"
            "    mock_out = mock.MagicMock()\n"
            "    cm_in = mock.MagicMock()\n"
            "    cm_in.__enter__.return_value = mock_in\n"
            "    cm_out = mock.MagicMock()\n"
            "    cm_out.__enter__.return_value = mock_out\n"
            "    with mock.patch('builtins.open', return_value=cm_in), mock.patch('gzip.open', return_value=cm_out):\n"
            "        _reload_target_module()\n"
            "    assert mock_out.writelines.called\n"
        ),
    )
    ws = tmp_path / "ws_indirect"
    ws.mkdir()
    test_filename, _ = _materialize_sandbox_workspace(str(ws), spec)
    content = (ws / test_filename).read_text(encoding="utf-8")
    assert "from cg_target_509214f1a6ef import *" not in content

    proc = subprocess.run(
        [sys.executable, "-m", "pytest", test_filename, "-v"],
        cwd=str(ws),
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert proc.returncode == 0, proc.stdout + "\n" + proc.stderr
    assert "2 passed" in proc.stdout


def test_materialize_workspace_auto_imports_pytest_when_missing(tmp_path: Path):
    src = tmp_path / "div_mod.py"
    src.write_text("def divide(a, b):\n    return a / b\n", encoding="utf-8")

    spec = SandboxSpec(
        source_filepath=str(src),
        test_code=(
            "def test_divide_by_zero():\n"
            "    with pytest.raises(ZeroDivisionError):\n"
            "        divide(1, 0)\n"
        ),
    )
    ws = tmp_path / "ws_pytest_auto"
    ws.mkdir()
    test_filename, _ = _materialize_sandbox_workspace(str(ws), spec)

    proc = subprocess.run(
        [sys.executable, "-m", "pytest", test_filename, "-v"],
        cwd=str(ws),
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert proc.returncode == 0, proc.stdout + "\n" + proc.stderr
    assert "1 passed" in proc.stdout


def test_materialize_workspace_shims_missing_streamlit_but_not_data_packages(tmp_path: Path):
    app_file = tmp_path / "streamlit_movie_app.py"
    app_file.write_text(
        "import pickle\n"
        "import streamlit as st\n\n"
        "@st.cache_data\n"
        "def fetch_poster_and_url(movie_id):\n"
        "    return f'https://poster/{movie_id}', f'https://movie/{movie_id}'\n\n"
        "def recommend(title):\n"
        "    return [t for t in movies if t != title]\n\n"
        "st.header('Movie Recommender')\n"
        "movies = pickle.load(open('movie_list.pkl', 'rb'))\n"
        "if st.button('Show Recommendation'):\n"
        "    c1, c2 = st.columns(2)\n",
        encoding="utf-8",
    )

    spec = SandboxSpec(
        source_filepath=str(app_file),
        test_code=(
            "import importlib, sys\n"
            "from unittest import mock\n\n"
            "def test_fetch_poster_and_recommend_with_mocked_pkl():\n"
            "    with mock.patch('builtins.open', mock.mock_open(read_data=b'data')), "
            "mock.patch('pickle.load', return_value=['Avatar', 'Inception']):\n"
            "        sys.modules.pop('streamlit_movie_app', None)\n"
            "        mod = importlib.import_module('streamlit_movie_app')\n"
            "    poster, url = mod.fetch_poster_and_url(42)\n"
            "    assert poster == 'https://poster/42'\n"
            "    assert url == 'https://movie/42'\n"
            "    assert mod.recommend('Avatar') == ['Inception']\n"
        ),
    )
    ws = tmp_path / "ws_streamlit"
    ws.mkdir()
    test_filename, _ = _materialize_sandbox_workspace(str(ws), spec)

    proc = subprocess.run(
        [sys.executable, "-m", "pytest", test_filename, "-v"],
        cwd=str(ws),
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert proc.returncode == 0, proc.stdout + "\n" + proc.stderr
    assert "1 passed" in proc.stdout

    # Non-UI missing packages must STILL fail loudly as ModuleNotFoundError (no silent stubbing)
    data_mod = tmp_path / "needs_data_pkg.py"
    data_mod.write_text("import _cg_nonexistent_data_pkg\ndef fn(): return 1\n", encoding="utf-8")
    ws2 = tmp_path / "ws_data_pkg"
    ws2.mkdir()
    test_filename2, _ = _materialize_sandbox_workspace(
        str(ws2),
        SandboxSpec(source_filepath=str(data_mod), test_code="def test_fn():\n    assert fn() == 1\n"),
    )
    proc2 = subprocess.run(
        [sys.executable, "-m", "pytest", test_filename2, "-v"],
        cwd=str(ws2),
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert proc2.returncode != 0
    assert "_cg_nonexistent_data_pkg" in (proc2.stdout + proc2.stderr)


def test_materialize_workspace_resolves_nested_space_dir_imports(tmp_path: Path):
    repo = tmp_path / "repo"
    sub = repo / "100 days of ml"
    sub.mkdir(parents=True)
    target = sub / "day25.py"
    target.write_text("def clean(v):\n    return v.strip().lower()\n", encoding="utf-8")

    spec = SandboxSpec(
        source_filepath=str(target),
        test_code="def test_clean():\n    assert clean(' HI ') == 'hi'\n",
        repo_root=str(repo),
        target_relpath="100 days of ml/day25.py",
    )
    ws = tmp_path / "ws_space"
    ws.mkdir()
    test_filename, _ = _materialize_sandbox_workspace(str(ws), spec)

    proc = subprocess.run(
        [sys.executable, "-m", "pytest", test_filename, "-v"],
        cwd=str(ws),
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert proc.returncode == 0, proc.stdout + "\n" + proc.stderr
    assert "1 passed" in proc.stdout


def test_deterministic_fallback_does_not_import_target_module_with_side_effects(tmp_path: Path):
    from src.llm.fallbacks import deterministic_test_generation_fallback

    movie = tmp_path / "movie.py"
    movie.write_text(
        "with open('tmdb_5000_movies.csv', 'rb') as f:\n"
        "    data = f.read()\n\n"
        "def convert(text):\n"
        "    return []\n",
        encoding="utf-8",
    )

    fallback_code = deterministic_test_generation_fallback("def convert(text):\n    return []\n", "convert")
    ws = tmp_path / "ws_fallback"
    ws.mkdir()
    test_filename, _ = _materialize_sandbox_workspace(
        str(ws),
        SandboxSpec(source_filepath=str(movie), test_code=fallback_code),
    )

    materialized = (ws / test_filename).read_text(encoding="utf-8")
    assert "from movie import *" not in materialized

    proc = subprocess.run(
        [sys.executable, "-m", "pytest", test_filename, "-v"],
        cwd=str(ws),
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert proc.returncode == 0, proc.stdout + "\n" + proc.stderr
    assert "2 passed" in proc.stdout


def test_materialize_workspace_shims_missing_dotenv_loader(tmp_path: Path):
    src = tmp_path / "env_app.py"
    src.write_text(
        "from dotenv import load_dotenv, find_dotenv\n"
        "loaded = load_dotenv(find_dotenv())\n"
        "def ping(x):\n"
        "    return f'ok:{x}'\n",
        encoding="utf-8",
    )

    ws = tmp_path / "ws_dotenv"
    ws.mkdir()
    test_filename, _ = _materialize_sandbox_workspace(
        str(ws),
        SandboxSpec(source_filepath=str(src), test_code="def test_ping():\n    assert ping(1) == 'ok:1'\n"),
    )
    materialized = (ws / test_filename).read_text(encoding="utf-8")
    assert "_cg_dotenv" in materialized
    assert "sys.modules['dotenv'] = _cg_dotenv" in materialized

    # Append find_spec override to conftest.py so pytest simulates dotenv being absent from container
    conftest = ws / "conftest.py"
    conftest.write_text(
        conftest.read_text(encoding="utf-8")
        + "\nimport importlib.util\n"
        + "sys.modules.pop('dotenv', None)\n"
        + "_orig_find_spec = importlib.util.find_spec\n"
        + "importlib.util.find_spec = lambda name, *a, **kw: None if name == 'dotenv' else _orig_find_spec(name, *a, **kw)\n",
        encoding="utf-8",
    )
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", test_filename, "-v"],
        cwd=str(ws),
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert proc.returncode == 0, proc.stdout + "\n" + proc.stderr
    assert "1 passed" in proc.stdout
