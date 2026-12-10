"""
Integration & Unit Tests for Repair-and-Verify LangGraph + Test Generation + Dual Docker Sandbox Pipeline.
"""
from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient

import graph as pipeline_graph
from graph import MAX_REPAIR_ATTEMPTS, MAX_TEST_ATTEMPTS, run_pipeline
from src.agents.bug_detection import apply_structured_fixes
from src.agents.review_agent import validate_materialized_patch
from src.agents.security_auditor import diff_security_scorecards
from src.agents.test_generation import (
    analyze_dual_sandbox_results,
    analyze_test_execution_results,
    classify_sandbox_failure,
)
from src.api.server import app
from src.sandbox.runner import execute_tests_in_sandbox


def _make_completed_proc(returncode=0, stdout="", stderr=""):
    proc = MagicMock()
    proc.returncode = returncode
    proc.stdout = stdout
    proc.stderr = stderr
    return proc


def _sandbox_pass(passed=1, duration=0.2):
    return {
        "status": "PASSED",
        "exit_code": 0,
        "passed_count": passed,
        "failed_count": 0,
        "duration": duration,
        "stdout": f"{passed} passed in {duration}s",
        "stderr": "",
        "error_traceback": None,
        "executed_in_container": True,
        "cleanup_verified": True,
    }


def _sandbox_fail(tb="AssertionError: assert 5 == 6", failed=1, duration=0.2):
    return {
        "status": "FAILED",
        "exit_code": 1,
        "passed_count": 0,
        "failed_count": failed,
        "duration": duration,
        "stdout": tb,
        "stderr": "",
        "error_traceback": tb,
        "executed_in_container": True,
        "cleanup_verified": True,
    }


class TestDockerSandboxSecurityAndCleanup(unittest.TestCase):
    @patch("src.sandbox.runner.ensure_sandbox_image")
    @patch("src.sandbox.runner.check_docker_available")
    @patch("src.sandbox.runner._resolve_docker_binary", return_value="docker")
    @patch("src.sandbox.runner.subprocess.run")
    def test_docker_security_flags_and_sandbox_filename(self, mock_run, mock_bin, mock_avail, mock_img):
        mock_run.return_value = _make_completed_proc(
            returncode=0,
            stdout="test_orig_mod.py::test_add PASSED\n=== 1 passed in 0.04s ===",
        )
        with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False, encoding="utf-8") as f:
            f.write("def add(a, b):\n    return a + b\n")
            src_path = f.name

        try:
            res = execute_tests_in_sandbox(
                src_path,
                "def test_add():\n    assert add(1, 2) == 3\n",
                sandbox_filename="orig_mod.py",
            )
        finally:
            os.unlink(src_path)

        self.assertEqual(res["status"], "PASSED")
        self.assertTrue(res["executed_in_container"])
        self.assertEqual(res["passed_count"], 1)

        docker_cmd = mock_run.call_args[0][0]
        self.assertEqual(docker_cmd[:2], ["docker", "run"])
        for flag in ("--rm", "--read-only"):
            self.assertIn(flag, docker_cmd)
        self.assertEqual(docker_cmd[docker_cmd.index("--network") + 1], "none")
        self.assertEqual(docker_cmd[docker_cmd.index("--memory") + 1], "256m")
        self.assertEqual(docker_cmd[docker_cmd.index("--cpus") + 1], "0.5")
        self.assertEqual(docker_cmd[docker_cmd.index("--pids-limit") + 1], "64")
        self.assertEqual(docker_cmd[docker_cmd.index("--user") + 1], "1000:1000")
        self.assertEqual(docker_cmd[docker_cmd.index("--tmpfs") + 1], "/tmp:rw,noexec,nosuid,size=64m")
        self.assertIn("test_orig_mod.py", docker_cmd)

    @patch("src.sandbox.runner.ensure_sandbox_image")
    @patch("src.sandbox.runner.check_docker_available")
    @patch("src.sandbox.runner._resolve_docker_binary", return_value="docker")
    @patch("src.sandbox.runner.subprocess.run")
    def test_timeout_kills_and_removes_container_and_tempdir(self, mock_run, mock_bin, mock_avail, mock_img):
        created_tmpdirs = []
        orig_tempdir = tempfile.TemporaryDirectory

        class TrackingTempDir(orig_tempdir):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                created_tmpdirs.append(self.name)

        mock_run.side_effect = [
            subprocess.TimeoutExpired(cmd="docker run", timeout=2),
            _make_completed_proc(0),
            _make_completed_proc(0),
        ]
        with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False, encoding="utf-8") as f:
            f.write("def loop():\n    while True: pass\n")
            src_path = f.name

        try:
            with patch("src.sandbox.runner.tempfile.TemporaryDirectory", TrackingTempDir):
                res = execute_tests_in_sandbox(src_path, "def test_loop():\n    loop()\n", timeout_seconds=2)
        finally:
            os.unlink(src_path)

        self.assertEqual(res["status"], "TIMEOUT")
        self.assertTrue(res["cleanup_verified"])
        self.assertEqual(mock_run.call_count, 3)
        self.assertTrue(all(not os.path.exists(d) for d in created_tmpdirs))

    @patch("src.sandbox.runner.ensure_sandbox_image")
    @patch("src.sandbox.runner.check_docker_available")
    @patch("src.sandbox.runner._resolve_docker_binary", return_value="docker")
    @patch("src.sandbox.runner.subprocess.run")
    def test_exception_cleans_up_container_and_tempdir(self, mock_run, mock_bin, mock_avail, mock_img):
        mock_run.side_effect = [
            OSError("unexpected docker failure"),
            _make_completed_proc(0),
            _make_completed_proc(0),
        ]
        with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False, encoding="utf-8") as f:
            f.write("def ok():\n    return 1\n")
            src_path = f.name

        try:
            res = execute_tests_in_sandbox(src_path, "def test_ok():\n    assert ok() == 1\n")
        finally:
            os.unlink(src_path)

        self.assertEqual(res["status"], "ERROR")
        self.assertFalse(res["executed_in_container"])
        self.assertEqual(mock_run.call_args_list[1][0][0][:2], ["docker", "kill"])
        self.assertEqual(mock_run.call_args_list[2][0][0][:3], ["docker", "rm", "-f"])

    @patch("src.sandbox.runner.ensure_sandbox_image")
    @patch("src.sandbox.runner.check_docker_available")
    @patch("src.sandbox.runner._resolve_docker_binary", return_value="docker")
    @patch("src.sandbox.runner.subprocess.run")
    def test_zero_tests_collected_never_reports_passed(self, mock_run, mock_bin, mock_avail, mock_img):
        mock_run.return_value = _make_completed_proc(returncode=0, stdout="collected 0 items")
        with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False, encoding="utf-8") as f:
            f.write("def ok():\n    return 1\n")
            src_path = f.name
        try:
            res = execute_tests_in_sandbox(src_path, "def test_ok():\n    assert ok() == 1\n")
        finally:
            os.unlink(src_path)

        self.assertEqual(res["status"], "ERROR")
        self.assertEqual(res["passed_count"], 0)

    def test_sandbox_disabled_flag(self):
        with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False, encoding="utf-8") as f:
            f.write("def add(a, b):\n    return a + b\n")
            src_path = f.name

        old_val = os.environ.get("ENABLE_SANDBOX")
        os.environ["ENABLE_SANDBOX"] = "false"
        try:
            res = execute_tests_in_sandbox(src_path, "def test_add():\n    assert add(1, 1) == 2\n")
        finally:
            if old_val is not None:
                os.environ["ENABLE_SANDBOX"] = old_val
            else:
                os.environ.pop("ENABLE_SANDBOX", None)
            os.unlink(src_path)

        self.assertEqual(res["status"], "ERROR")
        self.assertFalse(res["executed_in_container"])


class TestPatchApplicationReviewAndSecurityDiff(unittest.TestCase):
    def test_apply_structured_fixes_success_and_not_applicable(self):
        src = "def multiply(a, b):\n    return a + b\n"
        ok = apply_structured_fixes(
            src,
            [
                {
                    "function": "multiply",
                    "line_start": 1,
                    "line_end": 2,
                    "original_snippet": "    return a + b",
                    "replacement_snippet": "    return a * b",
                    "rationale": "Multiply instead of add",
                }
            ],
        )
        self.assertEqual(ok["patch_status"], "applied")
        self.assertIn("return a * b", ok["patched_code"])

        bad = apply_structured_fixes(
            src,
            [
                {
                    "function": "multiply",
                    "line_start": 1,
                    "line_end": 2,
                    "original_snippet": "    return a - b",
                    "replacement_snippet": "    return a * b",
                    "rationale": "Wrong snippet",
                }
            ],
        )
        self.assertEqual(bad["patch_status"], "not_applicable")
        self.assertIsNone(bad["patched_code"])

        none_fix = apply_structured_fixes(src, [])
        self.assertEqual(none_fix["patch_status"], "no_fix_proposed")

    def test_validate_materialized_patch_rejects_signature_change_and_syntax_error(self):
        orig = "def multiply(a, b):\n    return a + b\n"
        sig_changed = "def multiply(a, b, c=1):\n    return a * b\n"
        res_sig = validate_materialized_patch(orig, sig_changed, "applied")
        self.assertFalse(res_sig["valid"])
        self.assertTrue(res_sig["signature_changes"])

        bad_syntax = "def multiply(a, b:\n    return a * b\n"
        res_syn = validate_materialized_patch(orig, bad_syntax, "applied")
        self.assertFalse(res_syn["valid"])
        self.assertFalse(res_syn["patched_syntax_valid"])

    def test_security_diff_blocks_verified_when_high_or_critical_introduced(self):
        orig_sec = {"details": {"scorecard": {"vulnerabilities": []}}}
        patch_sec = {
            "details": {
                "scorecard": {
                    "vulnerabilities": [
                        {
                            "id": "AST-001",
                            "owasp_category": "A03:2021-Injection",
                            "title": "OS Command Injection",
                            "severity": "Critical",
                            "line_number": 2,
                            "code_snippet": "os.system(cmd)",
                        }
                    ]
                }
            }
        }
        sec_diff = diff_security_scorecards(orig_sec, patch_sec)
        self.assertTrue(sec_diff["has_new_high_or_critical"])

        analysis = analyze_dual_sandbox_results(
            filepath="x.py",
            test_generation_state={"status": "GENERATED", "per_function": {"f": "def test_f(): assert f() == 1"}, "generation_errors": {}},
            sandbox_results_original={"executed_in_container": True, "per_function": {"f": _sandbox_fail()}},
            sandbox_results_patched={"executed_in_container": True, "passed_count": 1, "per_function": {"f": _sandbox_pass()}},
            patch_status="applied",
            security_diff=sec_diff,
        )
        self.assertEqual(analysis["classification"], "fix_security_regression")
        self.assertEqual(analysis["fix_status"], "rejected")


class TestClassificationTableAndRepairLoops(unittest.TestCase):
    def _dual(self, orig_fn_res, patch_fn_res, bug_context=None, sec_diff=None, test_code="def test_f():\n    assert f(2, 3) == 6\n"):
        return analyze_dual_sandbox_results(
            filepath="mod.py",
            test_generation_state={"status": "GENERATED", "per_function": {"f": test_code}, "generation_errors": {}},
            sandbox_results_original={"executed_in_container": orig_fn_res.get("executed_in_container", True), "passed_count": orig_fn_res.get("passed_count", 0), "per_function": {"f": orig_fn_res}},
            sandbox_results_patched={"executed_in_container": patch_fn_res.get("executed_in_container", True), "passed_count": patch_fn_res.get("passed_count", 0), "per_function": {"f": patch_fn_res}},
            patch_status="applied",
            bug_context=bug_context,
            security_diff=sec_diff or {"has_new_high_or_critical": False},
        )

    def test_classification_table_all_rows(self):
        # 1. broken_test -> refine
        broken = self._dual(
            {"status": "ERROR", "exit_code": 2, "passed_count": 0, "failed_count": 0, "error_traceback": "NameError: name 'x' is not defined", "executed_in_container": True},
            _sandbox_pass(),
        )
        self.assertEqual(broken["classification"], "broken_test")
        self.assertEqual(broken["loop_target"], "generate_tests")

        # 2. dependency_unavailable -> no retry
        dep = self._dual(
            {"status": "ERROR", "exit_code": 2, "passed_count": 0, "failed_count": 0, "stderr": "ModuleNotFoundError: No module named 'pandas'", "executed_in_container": True},
            _sandbox_pass(),
        )
        self.assertEqual(dep["classification"], "dependency_unavailable")
        self.assertEqual(dep["missing_modules"], ["pandas"])
        self.assertIsNone(dep["loop_target"])

        dep_asset = self._dual(
            {"status": "ERROR", "exit_code": 1, "passed_count": 0, "failed_count": 1, "error_traceback": "FileNotFoundError: [Errno 2] No such file or directory: 'movie_list.pkl'", "executed_in_container": True},
            _sandbox_pass(),
        )
        self.assertEqual(dep_asset["classification"], "dependency_unavailable")
        self.assertEqual(dep_asset["missing_modules"], ["movie_list.pkl"])
        self.assertIsNone(dep_asset["loop_target"])

        # 3. original FAIL, patched PASS -> fix_verified
        verified = self._dual(_sandbox_fail(), _sandbox_pass())
        self.assertEqual(verified["classification"], "fix_verified")
        self.assertEqual(verified["fix_status"], "verified")

        # 4. original PASS, patched PASS -> fix_no_regression
        noreg = self._dual(_sandbox_pass(), _sandbox_pass())
        self.assertEqual(noreg["classification"], "fix_no_regression")
        self.assertEqual(noreg["fix_status"], "no_regression")

        # 5. original PASS, patched FAIL -> fix_regression -> loop to detect
        reg = self._dual(_sandbox_pass(), _sandbox_fail("AssertionError in test_f_reg"))
        self.assertEqual(reg["classification"], "fix_regression")
        self.assertEqual(reg["fix_status"], "rejected")
        self.assertEqual(reg["loop_target"], "detect")
        self.assertIn("test_f", reg["repair_feedback"])

        # 6. original FAIL, patched FAIL (flagged by detect) -> fix_insufficient -> loop to detect
        insuff = self._dual(
            _sandbox_fail(),
            _sandbox_fail(),
            bug_context={"details": {"proposed_fixes": [{"function": "f"}], "raw_findings": ""}},
        )
        self.assertEqual(insuff["classification"], "fix_insufficient")
        self.assertEqual(insuff["loop_target"], "detect")

        # 7. original FAIL, patched FAIL (not flagged by detect) -> ambiguous_failure -> stop
        ambig = self._dual(_sandbox_fail(), _sandbox_fail(), bug_context={"details": {"proposed_fixes": [], "raw_findings": ""}})
        self.assertEqual(ambig["classification"], "ambiguous_failure")
        self.assertIsNone(ambig["loop_target"])

        # 8. timeout -> stop
        to = self._dual({"status": "TIMEOUT", "exit_code": -1, "executed_in_container": True, "error_traceback": "Timed out"}, _sandbox_pass())
        self.assertEqual(to["classification"], "timeout")
        self.assertIsNone(to["loop_target"])

    def test_pickling_error_magicmock_and_unmocked_csv_classify_as_test_code_error(self):
        import tempfile
        from src.agents.test_generation import classify_sandbox_failure

        # 1. _pickle.PicklingError caused by MagicMock reaching unmocked pickle.dump
        res_pickle = classify_sandbox_failure(
            "convert",
            "movie.py",
            "from unittest import mock\ndef test_c(): pass\n",
            {
                "status": "FAILED",
                "exit_code": 1,
                "passed_count": 0,
                "failed_count": 1,
                "executed_in_container": True,
                "error_traceback": (
                    "movie.py:167: in <module>\n"
                    "    pickle.dump(new, open('movie_list.pkl', 'wb'))\n"
                    "E   _pickle.PicklingError: Can't pickle <class 'unittest.mock.MagicMock'>"
                ),
            },
        )
        self.assertEqual(res_pickle["classification"], "test_code_error")
        self.assertTrue(res_pickle["refinable"])

        # 2. Top-level pd.read_csv side effect unmocked in test calling import_module -> refinable test_code_error
        with tempfile.TemporaryDirectory() as tmpdir:
            movie_path = os.path.join(tmpdir, "movie.py")
            with open(movie_path, "w", encoding="utf-8") as fh:
                fh.write("import pandas as pd\nmovies = pd.read_csv('tmdb_5000_movies.csv')\ndef recommend(m): return []\n")

            csv_err = {
                "status": "ERROR",
                "exit_code": 2,
                "passed_count": 0,
                "failed_count": 0,
                "executed_in_container": True,
                "error_traceback": "FileNotFoundError: [Errno 2] No such file or directory: 'tmdb_5000_movies.csv'",
            }
            unmocked = classify_sandbox_failure(
                "recommend",
                movie_path,
                "import importlib\ndef test_r(): importlib.import_module('movie')\n",
                csv_err,
            )
            self.assertEqual(unmocked["classification"], "test_code_error")
            self.assertTrue(unmocked["refinable"])

            # Once test patches read_csv, a remaining external asset miss stays dependency_unavailable
            mocked = classify_sandbox_failure(
                "recommend",
                movie_path,
                "import importlib\nfrom unittest import mock\ndef test_r():\n    with mock.patch('pandas.read_csv'):\n        importlib.import_module('movie')\n",
                csv_err,
            )
            self.assertEqual(mocked["classification"], "dependency_unavailable")
            self.assertFalse(mocked["refinable"])

    def test_validate_rejects_truncated_identifier_and_refine_isolates_pickle_open(self):
        import subprocess
        import sys
        import tempfile
        from src.agents.test_generation import (
            classify_sandbox_failure,
            refine_failing_tests,
            validate_generated_test_code,
        )

        # 1. Truncated trailing bare identifier (e.g. `tree`) is rejected
        truncated = (
            "def test_ok():\n    assert 1 == 1\n\n"
            "def test_truncated():\n    with open('compress.py', 'r') as f:\n        source = f.read()\n    tree\n"
        )
        ok, err = validate_generated_test_code(truncated)
        self.assertFalse(ok)
        self.assertIn("truncated", (err or "").lower())

        # 2. refine_failing_tests wraps importlib.import_module when sys.modules['os'/'pickle'] + unmocked open fails
        with tempfile.TemporaryDirectory() as tmpdir:
            app_path = os.path.join(tmpdir, "app_sample.py")
            with open(app_path, "w", encoding="utf-8") as fh:
                fh.write(
                    "import gzip, os, pickle, requests\n"
                    "movies_dict = pickle.load(open('movie_list.pkl', 'rb'))\n"
                    "similarity = pickle.load(gzip.open('similarity.pkl.gz', 'rb'))\n"
                    "def fetch_poster_and_url(movie_id):\n"
                    "    return [f'p/{movie_id}'], f'u/{movie_id}'\n"
                )

            failing_test = (
                "import importlib, sys\n"
                "from unittest.mock import MagicMock, patch\n"
                "def _import_module():\n"
                "    sys.modules.pop('app_sample', None)\n"
                "    sys.modules['pickle'] = MagicMock()\n"
                "    sys.modules['gzip'] = MagicMock()\n"
                "    sys.modules['os'] = MagicMock()\n"
                "    return importlib.import_module('app_sample')\n"
                "def test_fetch():\n"
                "    mod = _import_module()\n"
                "    assert mod.fetch_poster_and_url(7) == (['p/7'], 'u/7')\n"
            )
            pkl_tb = (
                "app_sample.py:2: in <module>\n"
                "    movies_dict = pickle.load(open('movie_list.pkl', 'rb'))\n"
                "FileNotFoundError: [Errno 2] No such file or directory: 'movie_list.pkl'"
            )
            cls = classify_sandbox_failure(
                "fetch_poster_and_url",
                app_path,
                failing_test,
                {"status": "FAILED", "exit_code": 1, "passed_count": 0, "failed_count": 1, "executed_in_container": True, "error_traceback": pkl_tb},
            )
            self.assertEqual(cls["classification"], "test_code_error")
            self.assertTrue(cls["refinable"])

            # Simulate LLM failure/timeout during refinement -> safety wrapper isolates import and passes pytest
            with patch("src.agents.test_generation._invoke_test_llm", side_effect=RuntimeError("rate limit")):
                refined = refine_failing_tests(
                    "def fetch_poster_and_url(movie_id): ...",
                    "fetch_poster_and_url",
                    failing_test,
                    pkl_tb,
                    filepath=app_path,
                )
            test_path = os.path.join(tmpdir, "test_app_sample.py")
            with open(test_path, "w", encoding="utf-8") as fh:
                fh.write(refined)
            proc = subprocess.run(
                [sys.executable, "-m", "pytest", test_path, "-v"],
                cwd=tmpdir,
                capture_output=True,
                text=True,
                timeout=20,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + "\n" + proc.stderr)
            self.assertIn("1 passed", proc.stdout)

            # 3. __module__ failure falls back deterministically rather than keeping broken test when LLM fails
            with patch("src.agents.test_generation._invoke_test_llm", side_effect=RuntimeError("rate limit")):
                mod_refined = refine_failing_tests(
                    "with open('similarity.pkl', 'rb') as f: pass\n",
                    "__module__",
                    failing_test,
                    "NameError: name 'tree' is not defined",
                    filepath=app_path,
                )
            self.assertIn("Deterministic fallback test", mod_refined)

            # 4. FileNotFoundError on .gz when builtins.open WAS mocked still refines & isolates gzip.open
            gz_test = (
                "import importlib, sys\n"
                "from unittest.mock import MagicMock, patch\n"
                "def test_gz():\n"
                "    with patch('builtins.open', MagicMock()), patch('pickle.load', return_value={}):\n"
                "        sys.modules.pop('app_sample', None)\n"
                "        mod = importlib.import_module('app_sample')\n"
                "        assert mod.fetch_poster_and_url(3) == (['p/3'], 'u/3')\n"
            )
            gz_tb = "app_sample.py:3: in <module>\nFileNotFoundError: [Errno 2] No such file or directory: 'similarity.pkl.gz'"
            cls_gz = classify_sandbox_failure(
                "fetch_poster_and_url",
                app_path,
                gz_test,
                {"status": "FAILED", "exit_code": 1, "passed_count": 0, "failed_count": 1, "executed_in_container": True, "error_traceback": gz_tb},
            )
            self.assertEqual(cls_gz["classification"], "test_code_error")
            with patch("src.agents.test_generation._invoke_test_llm", side_effect=RuntimeError("rate limit")):
                refined_gz = refine_failing_tests("def fetch_poster_and_url(movie_id): ...", "fetch_poster_and_url", gz_test, gz_tb, filepath=app_path)
            gz_path = os.path.join(tmpdir, "test_gz_sample.py")
            with open(gz_path, "w", encoding="utf-8") as fh:
                fh.write(refined_gz)
            proc_gz = subprocess.run([sys.executable, "-m", "pytest", gz_path, "-v"], cwd=tmpdir, capture_output=True, text=True, timeout=20)
            self.assertEqual(proc_gz.returncode, 0, proc_gz.stdout + "\n" + proc_gz.stderr)
            self.assertIn("1 passed", proc_gz.stdout)

            # 5. Bare test without importlib.import_module crashing at `<module>` load rescues cleanly too
            bare_test = "def test_bare():\n    assert fetch_poster_and_url(5) == (['p/5'], 'u/5')\n"
            cls_bare = classify_sandbox_failure(
                "fetch_poster_and_url",
                app_path,
                bare_test,
                {"status": "ERROR", "exit_code": 2, "passed_count": 0, "failed_count": 0, "executed_in_container": True, "error_traceback": pkl_tb},
            )
            self.assertEqual(cls_bare["classification"], "test_code_error")
            with patch("src.agents.test_generation._invoke_test_llm", side_effect=RuntimeError("rate limit")):
                refined_bare = refine_failing_tests("def fetch_poster_and_url(movie_id): ...", "fetch_poster_and_url", bare_test, pkl_tb, filepath=app_path)
            bare_path = os.path.join(tmpdir, "test_bare_sample.py")
            with open(bare_path, "w", encoding="utf-8") as fh:
                fh.write(refined_bare)
            proc_bare = subprocess.run([sys.executable, "-m", "pytest", bare_path, "-v"], cwd=tmpdir, capture_output=True, text=True, timeout=20)
            self.assertEqual(proc_bare.returncode, 0, proc_bare.stdout + "\n" + proc_bare.stderr)
            self.assertIn("1 passed", proc_bare.stdout)

            # 6. __module__ script tests preserve explicit mocks without _cg_import_isolated hijacking
            compress_path = os.path.join(tmpdir, "compress_sample.py")
            with open(compress_path, "w", encoding="utf-8") as fh:
                fh.write("import gzip\nwith open('similarity.pkl', 'rb') as f_in:\n    with gzip.open('similarity.pkl.gz', 'wb') as f_out:\n        f_out.writelines(f_in)\n")
            good_mod_test = (
                "import ast, importlib, sys\n"
                "def test_comp(tmp_path, monkeypatch):\n"
                "    (tmp_path / 'similarity.pkl').write_bytes(b'abc')\n"
                "    monkeypatch.chdir(tmp_path)\n"
                "    sys.modules.pop('compress_sample', None)\n"
                "    importlib.import_module('compress_sample')\n"
                "    assert (tmp_path / 'similarity.pkl.gz').exists()\n"
            )
            with patch("src.agents.test_generation._invoke_test_llm", return_value=good_mod_test):
                kept = refine_failing_tests(
                    open(compress_path, encoding="utf-8").read(),
                    "__module__",
                    "def test_old(): assert False\n",
                    "FileNotFoundError: 'similarity.pkl'\nAssertionError: mock_f_in.__iter__.called",
                    filepath=compress_path,
                )
            self.assertNotIn("_cg_import_isolated", kept)
            comp_test_path = os.path.join(tmpdir, "test_compress_sample.py")
            with open(comp_test_path, "w", encoding="utf-8") as fh:
                fh.write(kept)
            proc_comp = subprocess.run([sys.executable, "-m", "pytest", comp_test_path, "-v"], cwd=tmpdir, capture_output=True, text=True, timeout=20)
            self.assertEqual(proc_comp.returncode, 0, proc_comp.stdout + "\n" + proc_comp.stderr)
            self.assertIn("1 passed", proc_comp.stdout)

            # 7. __module__ refinement still repeating unmocked exec() / .__iter__.called falls back cleanly
            repeated_bad = "def test_bad():\n    exec(compile('pass', 'compress_sample.py', 'exec'), {})\n    assert mock_f_in.__iter__.called\n"
            with patch("src.agents.test_generation._invoke_test_llm", return_value=repeated_bad):
                fb = refine_failing_tests(
                    open(compress_path, encoding="utf-8").read(),
                    "__module__",
                    "def test_prev(): assert False\n",
                    "FileNotFoundError: 'similarity.pkl'\nAssertionError: assert False\n + where False = mock.__iter__.called",
                    filepath=compress_path,
                )
            self.assertIn("Deterministic fallback test", fb)

            # 8. Test-file FileNotFoundError reading tmp_path/<source.py> is test_code_error, not impl bug
            tmp_src_tb = (
                "test_compress_sample.py:14: in test_syntax\n"
                "    src = (tmp_path / 'compress_sample.py').read_text()\n"
                "E   FileNotFoundError: [Errno 2] No such file or directory: '/tmp/pytest-0/compress_sample.py'"
            )
            cls_tmp = classify_sandbox_failure(
                "__module__",
                compress_path,
                "def test_syntax(tmp_path): src = (tmp_path / 'compress_sample.py').read_text()\n",
                {"status": "FAILED", "exit_code": 1, "passed_count": 2, "failed_count": 1, "executed_in_container": True, "error_traceback": tmp_src_tb},
                security_context={"details": {"scorecard": {"vulnerabilities": [{"id": "V1"}]}}},
            )
            self.assertEqual(cls_tmp["classification"], "test_code_error")
            self.assertTrue(cls_tmp["refinable"])

            still_tmp = "def test_syntax(tmp_path):\n    assert (tmp_path / 'compress_sample.py').read_text()\n"
            with patch("src.agents.test_generation._invoke_test_llm", return_value=still_tmp):
                fb_tmp = refine_failing_tests(
                    open(compress_path, encoding="utf-8").read(),
                    "__module__",
                    still_tmp,
                    tmp_src_tb,
                    filepath=compress_path,
                )
            self.assertIn("Deterministic fallback test", fb_tmp)

            # 9. Mocked top-level import leaving mod.new/similarity unset -> test_code_error, not impl bug
            rec_test = (
                "def _cg_import_isolated(_m): pass\n"
                "def test_rec():\n"
                "    mod = _cg_import_isolated('app_sample')\n"
                "    assert len(['']) == 5\n"
            )
            rec_tb = (
                "test_app_sample.py:10: in test_rec\n"
                "E   AssertionError: assert 1 == 5\n"
                "E    +  where 1 = len([''])\n"
                "E   Failed: DID NOT RAISE <class 'IndexError'>"
            )
            cls_rec = classify_sandbox_failure(
                "recommend",
                app_path,
                rec_test,
                {"status": "FAILED", "exit_code": 1, "passed_count": 1, "failed_count": 2, "executed_in_container": True, "error_traceback": rec_tb},
                security_context={"details": {"scorecard": {"vulnerabilities": [{"id": "V1"}]}}},
            )
            self.assertEqual(cls_rec["classification"], "test_code_error")
            self.assertTrue(cls_rec["refinable"])

    @patch("graph.analyze_and_explain")
    @patch("src.agents.test_generation.execute_tests_in_sandbox")
    @patch("src.agents.test_generation.generate_tests_for_function")
    def test_test_generation_never_receives_patched_code_and_runs_once_across_repairs(
        self, mock_gen, mock_sandbox, mock_detect
    ):
        original_src = "def multiply(a, b):\n    return a + b\n"
        bad_patch = "def multiply(a, b):\n    return a - b\n"
        good_patch = "def multiply(a, b):\n    return a * b\n"

        mock_detect.side_effect = [
            {
                "agent_name": "bug_detection",
                "summary": "Issue 1: multiply\n- WHY it matters: wrong op\n- WHICH LINE(S): 2\n- POSSIBLE FIX: use -",
                "details": {
                    "raw_findings": "",
                    "proposed_fixes": [{"function": "multiply", "line_start": 1, "line_end": 2, "original_snippet": "    return a + b", "replacement_snippet": "    return a - b", "rationale": "bad try"}],
                    "patched_code": bad_patch,
                    "patch_status": "applied",
                    "patch_error": None,
                    "bug_detected": True,
                },
                "confidence": None,
            },
            {
                "agent_name": "bug_detection",
                "summary": "Issue 1: multiply\n- WHY it matters: wrong op\n- WHICH LINE(S): 2\n- POSSIBLE FIX: use *",
                "details": {
                    "raw_findings": "",
                    "proposed_fixes": [{"function": "multiply", "line_start": 1, "line_end": 2, "original_snippet": "    return a + b", "replacement_snippet": "    return a * b", "rationale": "correct fix"}],
                    "patched_code": good_patch,
                    "patch_status": "applied",
                    "patch_error": None,
                    "bug_detected": True,
                },
                "confidence": None,
            },
        ]
        mock_gen.return_value = "def test_multiply():\n    assert multiply(2, 3) == 6\n"
        mock_sandbox.side_effect = [
            _sandbox_fail("AssertionError: assert 5 == 6"),  # pass 0 original
            _sandbox_fail("AssertionError: assert -1 == 6"),  # pass 0 bad patch -> fix_insufficient -> repair!
            _sandbox_fail("AssertionError: assert 5 == 6"),  # pass 1 original
            _sandbox_pass(),  # pass 1 good patch -> fix_verified!
        ]

        with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False, encoding="utf-8") as f:
            f.write(original_src)
            src_path = f.name

        try:
            with patch("src.agents.review_agent.LLMReviewVerifier.verify", return_value={"overall_verdict": "approve", "comments": "ok"}):
                res = run_pipeline(src_path)
            with open(src_path, "r", encoding="utf-8") as orig_f:
                after_src = orig_f.read()
        finally:
            os.unlink(src_path)

        # User's original file untouched
        self.assertEqual(after_src, original_src)
        # Test generation called ONCE only, with original source (not patched code)
        mock_gen.assert_called_once()
        passed_func_code = mock_gen.call_args[0][0]
        self.assertIn("return a + b", passed_func_code)
        self.assertNotIn("return a - b", passed_func_code)
        self.assertNotIn("return a * b", passed_func_code)

        self.assertEqual(res["repair_attempts"], 1)
        self.assertEqual(res["fix_status"], "verified")
        self.assertEqual(res["test_analysis"]["classification"], "fix_verified")
        self.assertIsNone(res.get("_temp_patch_dir"))

    @patch("graph.analyze_and_explain")
    @patch("src.agents.test_generation.execute_tests_in_sandbox")
    @patch("src.agents.test_generation.generate_tests_for_function")
    def test_repair_loop_stops_at_max_repair_attempts(self, mock_gen, mock_sandbox, mock_detect):
        mock_detect.return_value = {
            "agent_name": "bug_detection",
            "summary": "Issue 1: add\n- WHY it matters: x\n- WHICH LINE(S): 2\n- POSSIBLE FIX: x",
            "details": {
                "raw_findings": "",
                "proposed_fixes": [{"function": "add", "line_start": 1, "line_end": 2, "original_snippet": "    return a + b", "replacement_snippet": "    return a - b", "rationale": "bad"}],
                "patched_code": "def add(a, b):\n    return a - b\n",
                "patch_status": "applied",
                "patch_error": None,
                "bug_detected": True,
            },
            "confidence": None,
        }
        mock_gen.return_value = "def test_add():\n    assert add(2, 3) == 5\n"
        # Alternate original PASS and patched FAIL on every repair pass -> fix_regression
        mock_sandbox.side_effect = [
            _sandbox_pass(), _sandbox_fail("AssertionError in test_add"),
            _sandbox_pass(), _sandbox_fail("AssertionError in test_add"),
            _sandbox_pass(), _sandbox_fail("AssertionError in test_add"),
        ]

        with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False, encoding="utf-8") as f:
            f.write("def add(a, b):\n    return a + b\n")
            src_path = f.name
        try:
            with patch("src.agents.review_agent.LLMReviewVerifier.verify", return_value=None):
                res = run_pipeline(src_path)
        finally:
            os.unlink(src_path)

        self.assertEqual(res["repair_attempts"], MAX_REPAIR_ATTEMPTS)
        self.assertEqual(res["exit_reason"], "repair_cap_reached")
        self.assertEqual(res["fix_status"], "rejected")
        self.assertEqual(mock_gen.call_count, 1)

    @patch("graph.MAX_LLM_CALLS", 1)
    @patch("graph.analyze_and_explain")
    @patch("src.agents.test_generation.execute_tests_in_sandbox")
    @patch("src.agents.test_generation.generate_tests_for_function")
    def test_global_llm_budget_stops_loops(self, mock_gen, mock_sandbox, mock_detect):
        def fake_detect(fp, feedback=None, llm_call_tracker=None):
            if llm_call_tracker is not None:
                llm_call_tracker["count"] += 1
            return {
                "agent_name": "bug_detection",
                "summary": "Issue 1: add\n- WHY it matters: x\n- WHICH LINE(S): 2\n- POSSIBLE FIX: x",
                "details": {
                    "raw_findings": "",
                    "proposed_fixes": [{"function": "add", "line_start": 1, "line_end": 2, "original_snippet": "    return a + b", "replacement_snippet": "    return a - b", "rationale": "bad"}],
                    "patched_code": "def add(a, b):\n    return a - b\n",
                    "patch_status": "applied",
                    "patch_error": None,
                    "bug_detected": True,
                },
                "confidence": None,
            }

        mock_detect.side_effect = fake_detect
        mock_gen.return_value = "def test_add():\n    assert add(2, 3) == 5\n"
        mock_sandbox.side_effect = [_sandbox_pass(), _sandbox_fail("AssertionError in test_add")]

        with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False, encoding="utf-8") as f:
            f.write("def add(a, b):\n    return a + b\n")
            src_path = f.name
        try:
            with patch("src.agents.review_agent.LLMReviewVerifier.verify", return_value=None):
                res = run_pipeline(src_path)
        finally:
            os.unlink(src_path)

        self.assertEqual(res["repair_attempts"], 0)
        self.assertEqual(res["exit_reason"], "llm_budget_exceeded")

    @patch("src.agents.test_generation.execute_tests_in_sandbox")
    @patch("src.agents.test_generation.generate_tests_for_function")
    def test_patched_run_skipped_when_no_fix_proposed(self, mock_gen, mock_sandbox):
        mock_gen.return_value = "def test_add():\n    assert add(2, 3) == 5\n"
        mock_sandbox.return_value = _sandbox_pass()

        with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False, encoding="utf-8") as f:
            f.write("def add(a, b):\n    return a + b\n")
            src_path = f.name
        try:
            with patch("graph.analyze_and_explain", return_value={
                "agent_name": "bug_detection",
                "summary": "No real issues found.",
                "details": {"raw_findings": f"No real issues found in {src_path}.", "proposed_fixes": [], "patched_code": None, "patch_status": "no_fix_proposed", "patch_error": None},
                "confidence": 1.0,
            }), patch("src.agents.review_agent.LLMReviewVerifier.verify", return_value=None):
                res = run_pipeline(src_path)
        finally:
            os.unlink(src_path)

        mock_sandbox.assert_called_once()
        self.assertEqual(res["sandbox_results_patched"]["status"], "SKIPPED")
        self.assertEqual(res["fix_status"], "no_fix_proposed")

    @patch("src.agents.test_generation.execute_tests_in_sandbox")
    @patch("src.agents.test_generation.generate_tests_for_function")
    def test_static_security_fail_with_no_fix_proposed_still_runs_generate_tests_and_sandbox(
        self, mock_gen, mock_sandbox
    ):
        mock_gen.return_value = "def test_unsafe_eval():\n    assert unsafe_eval('1 + 1') == 2\n"
        mock_sandbox.return_value = _sandbox_pass()
        events = []

        with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False, encoding="utf-8") as f:
            f.write("def unsafe_eval(expr):\n    return eval(expr)\n")
            src_path = f.name
        try:
            with patch("graph.analyze_and_explain", return_value={
                "agent_name": "bug_detection",
                "summary": "No functional bugs proposed.",
                "details": {
                    "raw_findings": "",
                    "proposed_fixes": [],
                    "patched_code": None,
                    "patch_status": "no_fix_proposed",
                    "patch_error": None,
                },
                "confidence": 1.0,
            }), patch("src.agents.review_agent.LLMReviewVerifier.verify", return_value=None):
                res = run_pipeline(src_path, event_callback=events.append)
        finally:
            os.unlink(src_path)

        sec_status = ((res.get("security_response") or {}).get("details") or {}).get("scorecard", {}).get("status")
        self.assertEqual(sec_status, "FAIL")
        mock_gen.assert_called_once()
        mock_sandbox.assert_called_once()
        self.assertEqual(res["test_generation"]["status"], "GENERATED")
        self.assertEqual(res["sandbox_results_original"]["status"], "PASSED")
        self.assertEqual(res["sandbox_results_patched"]["status"], "SKIPPED")
        self.assertEqual(res["sandbox_status"], "verified")
        skipped_nodes = [e["node"] for e in events if e.get("event_type") == "node_skipped"]
        self.assertNotIn("generate_tests", skipped_nodes)
        self.assertNotIn("sandbox", skipped_nodes)

    def test_mock_and_module_harness_failures_refine_while_function_oracle_stays_ambiguous(self):
        from src.agents.test_generation import analyze_dual_sandbox_results

        mock_err = classify_sandbox_failure(
            func_name="fetch_data",
            source_filepath="app.py",
            test_code="def test_fetch():\n    assert True\n",
            sandbox_res={
                "status": "FAILED",
                "exit_code": 1,
                "passed_count": 1,
                "failed_count": 1,
                "executed_in_container": True,
                "error_traceback": "AssertionError: Expected 'open' to have been called once. Called 0 times.",
            },
        )
        self.assertEqual(mock_err["classification"], "test_code_error")
        self.assertTrue(mock_err["refinable"])

        mod_analysis = analyze_dual_sandbox_results(
            filepath="compress.py",
            test_generation_state={
                "status": "GENERATED",
                "per_function": {"__module__": "def test_mod():\n    assert True\n"},
                "generation_errors": {},
            },
            sandbox_results_original={
                "status": "FAILED",
                "exit_code": 1,
                "passed_count": 0,
                "failed_count": 1,
                "executed_in_container": True,
                "error_traceback": "E   AssertionError: expected compressed file",
                "per_function": {
                    "__module__": {
                        "status": "FAILED",
                        "exit_code": 1,
                        "passed_count": 0,
                        "failed_count": 1,
                        "executed_in_container": True,
                        "error_traceback": "E   AssertionError: expected compressed file",
                    }
                },
            },
            patch_status="no_fix_proposed",
        )
        self.assertEqual(mod_analysis["classification"], "test_code_error")
        self.assertEqual(mod_analysis["loop_target"], "generate_tests")

        func_ambig = analyze_dual_sandbox_results(
            filepath="calc.py",
            test_generation_state={
                "status": "GENERATED",
                "per_function": {"add": "def test_add():\n    assert add(1, 2) == 4\n"},
                "generation_errors": {},
            },
            sandbox_results_original={
                "status": "FAILED",
                "exit_code": 1,
                "passed_count": 0,
                "failed_count": 1,
                "executed_in_container": True,
                "error_traceback": "E   AssertionError: assert 3 == 4",
                "per_function": {
                    "add": {
                        "status": "FAILED",
                        "exit_code": 1,
                        "passed_count": 0,
                        "failed_count": 1,
                        "executed_in_container": True,
                        "error_traceback": "E   AssertionError: assert 3 == 4",
                    }
                },
            },
            patch_status="no_fix_proposed",
        )
        self.assertEqual(func_ambig["classification"], "ambiguous_assertion_failure")
        self.assertIsNone(func_ambig["loop_target"])
        self.assertIn("AssertionError: assert 3 == 4", func_ambig["summary"])

    def test_sandbox_status_is_passed_on_no_regression_and_failed_on_security_rejection(self):
        import time
        import graph as g_mod

        pass_payload = {**_sandbox_pass(), "per_function": {"f": _sandbox_pass()}}
        base_state = {
            "filepath": "movie.py",
            "test_generation": {"status": "GENERATED", "per_function": {"f": "def test_f(): assert True\n"}, "generation_errors": {}},
            "sandbox_results_original": pass_payload,
            "sandbox_results_patched": pass_payload,
            "patch_status": "applied",
            "review": {"approved": False},
            "attempts": 3,
            "test_attempts": 1,
            "repair_attempts": 0,
            "pipeline_start_time": time.time(),
            "throttle_wait_base": 0.0,
        }
        res_pass = g_mod.analyze_test_results_node({**base_state, "security_diff": {"has_new_high_or_critical": False}})
        self.assertEqual(res_pass["fix_status"], "no_regression")
        self.assertEqual(res_pass["sandbox_status"], "passed")

        res_rej = g_mod.analyze_test_results_node({**base_state, "security_diff": {"has_new_high_or_critical": True}})
        self.assertEqual(res_rej["fix_status"], "rejected")
        self.assertEqual(res_rej["sandbox_status"], "failed")

    @patch("src.agents.test_generation.execute_tests_in_sandbox")
    @patch("src.agents.test_generation.refine_failing_tests")
    @patch("src.agents.test_generation.generate_tests_for_function")
    def test_broken_test_refines_within_max_test_attempts(self, mock_gen, mock_refine, mock_sandbox):
        mock_gen.return_value = "def test_add():\n    assert undefined_fn(2, 3) == 5\n"
        mock_refine.return_value = "def test_add():\n    assert add(2, 3) == 5\n"
        mock_sandbox.side_effect = [
            {"status": "FAILED", "exit_code": 1, "passed_count": 0, "failed_count": 1, "duration": 0.1, "stdout": "NameError: name 'undefined_fn' is not defined", "stderr": "", "error_traceback": "NameError: name 'undefined_fn' is not defined", "executed_in_container": True, "cleanup_verified": True},
            _sandbox_pass(),
        ]
        with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False, encoding="utf-8") as f:
            f.write("def add(a, b):\n    return a + b\n")
            src_path = f.name
        try:
            with patch("graph.analyze_and_explain", return_value={
                "agent_name": "bug_detection",
                "summary": "No real issues found.",
                "details": {"raw_findings": f"No real issues found in {src_path}.", "proposed_fixes": [], "patched_code": None, "patch_status": "no_fix_proposed", "patch_error": None},
                "confidence": 1.0,
            }), patch("src.agents.review_agent.LLMReviewVerifier.verify", return_value=None):
                res = run_pipeline(src_path)
        finally:
            os.unlink(src_path)

        mock_refine.assert_called_once()
        self.assertEqual(res["test_attempts"], MAX_TEST_ATTEMPTS)
        self.assertEqual(res["sandbox_results_original"]["status"], "PASSED")

    def test_nested_functions_filtered_and_same_file_context_passed(self):
        from src.agents.test_generation import get_function_chunks, generate_test_suite_for_file

        sample = (
            "import math\n"
            "SCALE = 2\n"
            "class Calc:\n"
            "    def compute(self, x):\n"
            "        def inner(y):\n"
            "            return y * SCALE\n"
            "        return math.floor(inner(x))\n"
            "def outer(n):\n"
            "    def helper(v):\n"
            "        return v + 1\n"
            "    return helper(n)\n"
        )
        with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False, encoding="utf-8") as f:
            f.write(sample)
            src_path = f.name
        try:
            chunks = get_function_chunks(src_path)
            names = [c.name for c in chunks]
            self.assertIn("compute", names)
            self.assertIn("outer", names)
            self.assertNotIn("inner", names)
            self.assertNotIn("helper", names)

            captured = {}

            def _fake_gen(func_code, func_name, context_notes="", llm_call_tracker=None, task_tier="strong", file_context="", parent_name=""):
                captured[func_name] = {
                    "file_context": file_context,
                    "parent_name": parent_name,
                }
                return "def test_ok():\n    assert True\n"

            with patch("src.agents.test_generation.generate_tests_for_function", side_effect=_fake_gen):
                gen = generate_test_suite_for_file(src_path)
            self.assertEqual(gen["status"], "GENERATED")
            self.assertIn("import math", captured["compute"]["file_context"])
            self.assertIn("class Calc:", captured["compute"]["file_context"])
            self.assertEqual(captured["compute"]["parent_name"], "Calc")
        finally:
            os.unlink(src_path)

    def test_top_level_side_effects_pass_module_isolation_flags(self):
        from src.agents.test_generation import generate_test_suite_for_file

        sample = (
            "import pickle\n"
            "import streamlit as st\n"
            "def fetch_poster_and_url(movie_id):\n"
            "    return f'p/{movie_id}'\n"
            "movies = pickle.load(open('movie_list.pkl', 'rb'))\n"
        )
        with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False, encoding="utf-8") as f:
            f.write(sample)
            src_path = f.name
        try:
            captured = {}

            def _fake_gen(func_code, func_name, **kwargs):
                captured[func_name] = kwargs
                return "def test_ok():\n    assert True\n"

            with patch("src.agents.test_generation.generate_tests_for_function", side_effect=_fake_gen):
                gen = generate_test_suite_for_file(src_path)
            self.assertEqual(gen["status"], "GENERATED")
            self.assertTrue(captured["fetch_poster_and_url"]["top_level_side_effects"])
            self.assertEqual(
                captured["fetch_poster_and_url"]["module_name"],
                os.path.splitext(os.path.basename(src_path))[0],
            )
        finally:
            os.unlink(src_path)


class TestAnalyzeEndpointIntegration(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(app)

    @patch("src.agents.test_generation.execute_tests_in_sandbox")
    @patch("src.agents.test_generation.generate_tests_for_function")
    def test_inline_code_uses_server_temp_name_cleans_up_and_returns_backward_compat_fields(
        self, mock_gen, mock_sandbox
    ):
        observed_paths = []

        def fake_sandbox(src_path, test_code, timeout_seconds=30, sandbox_filename=None):
            observed_paths.append(src_path)
            return _sandbox_pass()

        mock_gen.return_value = "def test_mul():\n    assert mul(2, 4) == 8\n"
        mock_sandbox.side_effect = fake_sandbox

        with patch("graph.analyze_and_explain", return_value={
            "agent_name": "bug_detection",
            "summary": "No real issues found.",
            "details": {"raw_findings": "No real issues found.", "proposed_fixes": [], "patched_code": None, "patch_status": "no_fix_proposed", "patch_error": None},
            "confidence": 1.0,
        }), patch("src.agents.review_agent.LLMReviewVerifier.verify", return_value=None):
            resp = self.client.post(
                "/api/v1/analyze",
                json={
                    "filepath": "../../../../evil_traversal.py",
                    "code": "def mul(a, b):\n    return a * b\n",
                    "language": "python",
                },
            )
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        for legacy_key in ("filepath", "status", "agent_response", "review", "security_response", "attempts"):
            self.assertIn(legacy_key, data)
        for new_key in (
            "proposed_fix",
            "patched_code",
            "patch_status",
            "fix_status",
            "sandbox_results_original",
            "sandbox_results_patched",
            "security_diff",
            "repair_attempts",
            "exit_reason",
        ):
            self.assertIn(new_key, data)
        self.assertEqual(len(observed_paths), 1)
        self.assertTrue(os.path.basename(observed_paths[0]).startswith("cg_target_"))
        self.assertFalse(os.path.exists(observed_paths[0]))
        self.assertFalse(os.path.exists(os.path.dirname(observed_paths[0])))

    @patch("src.api.routers.analyze.ANALYZE_TIMEOUT_SECONDS", 0.05)
    @patch("graph.run_pipeline")
    def test_per_route_analyze_timeout_returns_504_partial_results_and_cleans_up(self, mock_pipeline):
        import time

        def slow_pipeline(path, progress_state=None):
            if progress_state is not None:
                progress_state["attempts"] = 1
                progress_state["patch_status"] = "no_fix_proposed"
            time.sleep(0.25)
            return {}

        mock_pipeline.side_effect = slow_pipeline
        resp = self.client.post(
            "/api/v1/analyze",
            json={"filepath": "slow.py", "code": "def f(): return 1\n"},
        )
        self.assertEqual(resp.status_code, 504)
        body = resp.json()
        self.assertEqual(body["pipeline_status"], "timed_out")
        self.assertEqual(body["exit_reason"], "route_timeout_exceeded")


class TestTopLevelIsolationOrderingAndCleanSummary(unittest.TestCase):
    def test_proactive_isolation_on_streamlit_sklearn_module_and_pytest_execution(self):
        import sys
        from src.agents.test_generation import generate_test_suite_for_file
        from src.sandbox.backends.base import SandboxSpec
        from src.sandbox.backends.docker_backend import _materialize_sandbox_workspace

        src_code = (
            "import pickle\n"
            "import pandas as pd\n"
            "import streamlit as st\n"
            "from sklearn.feature_extraction.text import CountVectorizer\n"
            "from sklearn.metrics.pairwise import cosine_similarity\n\n"
            "API_KEY = st.secrets['TMDB']['API_KEY']\n"
            "movies = pickle.load(open('movie_list.pkl', 'rb'))\n"
            "st.selectbox('Select', movies['title'].values)\n"
            "cv = CountVectorizer(max_features=100)\n"
            "vec = cv.fit_transform(movies['tags']).toarray()\n"
            "sim = cosine_similarity(vec)\n\n"
            "def recommend(title: str) -> list:\n"
            "    return ['Inception']\n"
        )
        unmocked_test = (
            "import movie_app\n\n"
            "def test_recommend_returns_list():\n"
            "    assert movie_app.recommend('Matrix') == ['Inception']\n"
        )
        with tempfile.TemporaryDirectory() as td:
            fpath = os.path.join(td, "movie_app.py")
            with open(fpath, "w", encoding="utf-8") as fh:
                fh.write(src_code)
            with patch("src.agents.test_generation.generate_tests_for_function", return_value=unmocked_test), \
                 patch("src.agents.test_generation.generate_tests_for_module", return_value=""):
                suite = generate_test_suite_for_file(fpath)

            self.assertEqual(suite["status"], "GENERATED")
            generated = suite["per_function"]["recommend"]
            self.assertIn("_cg_import_isolated", generated)

            with tempfile.TemporaryDirectory() as ws:
                spec = SandboxSpec(
                    source_filepath=fpath,
                    sandbox_filename="movie_app.py",
                    test_code=generated,
                    timeout_seconds=30,
                )
                test_file, _ = _materialize_sandbox_workspace(ws, spec)
                env = dict(os.environ)
                env["PYTHONPATH"] = ws + os.pathsep + env.get("PYTHONPATH", "")
                proc = subprocess.run(
                    [sys.executable, "-m", "pytest", test_file, "-q"],
                    cwd=ws,
                    env=env,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(proc.returncode, 0, msg=proc.stdout + "\n" + proc.stderr)

    def test_repo_analyzer_sorts_patched_vulnerable_files_ahead_of_clean_files(self):
        import time
        from src.orchestrator.job_store import JobStore
        from src.orchestrator.repo_analyzer import RepoAnalyzer

        with tempfile.TemporaryDirectory() as td:
            repo = os.path.join(td, "repo")
            os.makedirs(repo, exist_ok=True)
            with open(os.path.join(repo, "compress.py"), "w", encoding="utf-8") as fh:
                fh.write("def noop():\n    return 1\n")
            with open(os.path.join(repo, "app.py"), "w", encoding="utf-8") as fh:
                fh.write("import pickle\n" + "def load_m(p):\n    return pickle.load(open(p, 'rb'))\n")

            def fake_runner(path, *args, **kwargs):
                name = os.path.basename(path)
                if name == "app.py":
                    time.sleep(0.05)  # Finish slower than clean file to prove sort is not as_completed order
                    return {
                        "filepath": path,
                        "patch_status": "applied",
                        "fix_status": "verified",
                        "sandbox_status": "verified",
                        "agent_response": {"details": {"patch_status": "applied", "bug_detected": True}},
                        "security_response": {"details": {"scorecard": {"status": "FAIL", "score": 44, "vulnerabilities": []}}},
                        "sandbox_results": {"status": "PASSED", "passed_count": 1},
                        "sandbox_results_original": {"status": "PASSED", "passed_count": 1},
                        "sandbox_results_patched": {"status": "PASSED", "passed_count": 1},
                    }
                return {
                    "filepath": path,
                    "patch_status": "no_fix_proposed",
                    "fix_status": "no_fix_proposed",
                    "sandbox_status": "executed",
                    "agent_response": {"details": {"patch_status": "no_fix_proposed", "bug_detected": False}},
                    "security_response": {"details": {"scorecard": {"status": "PASS", "score": 100, "vulnerabilities": []}}},
                    "sandbox_results": {"status": "PASSED", "passed_count": 1},
                    "sandbox_results_original": {"status": "PASSED", "passed_count": 1},
                    "sandbox_results_patched": {"status": "SKIPPED"},
                }

            store = JobStore(db_path=os.path.join(td, "jobs.db"))
            try:
                orch = RepoAnalyzer(job_store=store, pipeline_runner=fake_runner)
                report = orch.analyze_directory(repo, repo_id="sort_test", use_cache=False)
            finally:
                if getattr(store, "_local_engine", None) is not None:
                    store._local_engine.dispose()

        paths = [f["path"] for f in report["files"]]
        self.assertEqual(paths, ["app.py", "compress.py"])

    def test_sandbox_event_emits_not_needed_clean_metadata_for_clean_file(self):
        events: list[dict] = []
        state = {
            "patch_status": "no_fix_proposed",
            "agent_response": {"details": {"bug_detected": False}},
            "security_response": {"details": {"scorecard": {"vulnerabilities": []}}},
        }
        out = {
            "sandbox_results_original": {"status": "PASSED", "executed_in_container": True},
            "sandbox_results_patched": {"status": "SKIPPED", "executed_in_container": False},
        }
        pipeline_graph._emit_node_completion(
            events.append,
            "sandbox",
            state,
            out,
            12.5,
            run_id="r1",
            job_id="j1",
            tenant_id="t1",
            file="compress.py",
        )
        self.assertEqual(len(events), 1)
        ev = events[0]
        self.assertEqual(ev["metadata"]["patch_status"], "no_fix_proposed")
        self.assertFalse(ev["metadata"]["has_issues"])
        self.assertIn("patched=not needed (clean)", ev["summary"])


if __name__ == "__main__":
    unittest.main()
