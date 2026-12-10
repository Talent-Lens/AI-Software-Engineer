import ast
import unittest
from src.agents.bug_detection import (
    check_mutable_default_args,
    check_assert_validation,
    check_tempfile_mktemp,
    check_open_without_encoding,
    check_yaml_load_unsafe,
    check_redos_patterns,
    check_comparison_to_none,
    check_is_with_literal,
    check_open_without_context_manager,
    check_unreachable_code,
    check_unused_variables,
    check_silent_except_pass,
    check_duplicate_dict_keys,
    check_finally_return_raise,
    check_shelve_open,
    check_path_traversal_open,
    find_ast_bugs,
    run_bug_scan,
)


class TestASTBugPatterns(unittest.TestCase):
    def test_mutable_default_args(self):
        code = "def fn(items=[]): pass"
        issues = check_mutable_default_args(ast.parse(code))
        self.assertEqual(len(issues), 1)
        self.assertEqual(issues[0]["type"], "mutable_default_args")

    def test_assert_validation(self):
        code = "def validate(x): assert x > 0"
        issues = check_assert_validation(ast.parse(code))
        self.assertEqual(len(issues), 1)
        self.assertEqual(issues[0]["type"], "assert_validation")

    def test_tempfile_mktemp(self):
        code = "import tempfile\nf = tempfile.mktemp()"
        issues = check_tempfile_mktemp(ast.parse(code))
        self.assertEqual(len(issues), 1)
        self.assertEqual(issues[0]["type"], "tempfile_mktemp")

    def test_open_without_encoding(self):
        code = "with open('file.txt', 'r') as f: pass"
        issues = check_open_without_encoding(ast.parse(code))
        self.assertEqual(len(issues), 1)
        self.assertEqual(issues[0]["type"], "open_without_encoding")

    def test_yaml_load_unsafe(self):
        code = "import yaml\nyaml.load(stream)"
        issues = check_yaml_load_unsafe(ast.parse(code))
        self.assertEqual(len(issues), 1)
        self.assertEqual(issues[0]["type"], "yaml_load_unsafe")

    def test_redos_pattern(self):
        code = "import re\nre.compile(r'(a+)+$')"
        issues = check_redos_patterns(ast.parse(code))
        self.assertEqual(len(issues), 1)
        self.assertEqual(issues[0]["type"], "redos_pattern")

    def test_comparison_to_none(self):
        code = "if val == None: pass"
        issues = check_comparison_to_none(ast.parse(code))
        self.assertEqual(len(issues), 1)
        self.assertEqual(issues[0]["type"], "comparison_to_none")

    def test_is_with_literal(self):
        code = "if count is 42: pass"
        issues = check_is_with_literal(ast.parse(code))
        self.assertEqual(len(issues), 1)
        self.assertEqual(issues[0]["type"], "is_with_literal")

    def test_open_without_context_manager(self):
        code = "f = open('test.txt', 'r', encoding='utf-8')\nf.read()"
        issues = check_open_without_context_manager(ast.parse(code))
        self.assertEqual(len(issues), 1)
        self.assertEqual(issues[0]["type"], "open_without_context_manager")

    def test_unreachable_code(self):
        code = "def fn():\n    return 1\n    print('dead')"
        issues = check_unreachable_code(ast.parse(code))
        self.assertEqual(len(issues), 1)
        self.assertEqual(issues[0]["type"], "unreachable_code")

    def test_unused_variables(self):
        code = "def fn():\n    unused = 123\n    return 456"
        issues = check_unused_variables(ast.parse(code))
        self.assertEqual(len(issues), 1)
        self.assertEqual(issues[0]["type"], "unused_variable")

    def test_silent_except_pass(self):
        code = "try:\n    x = 1\nexcept Exception:\n    pass"
        issues = check_silent_except_pass(ast.parse(code))
        self.assertEqual(len(issues), 1)
        self.assertEqual(issues[0]["type"], "silent_except_pass")

    def test_duplicate_dict_key(self):
        code = "d = {'key': 1, 'key': 2}"
        issues = check_duplicate_dict_keys(ast.parse(code))
        self.assertEqual(len(issues), 1)
        self.assertEqual(issues[0]["type"], "duplicate_dict_key")

    def test_finally_return_raise(self):
        code = "try:\n    pass\nfinally:\n    return False"
        issues = check_finally_return_raise(ast.parse(code))
        self.assertEqual(len(issues), 1)
        self.assertEqual(issues[0]["type"], "finally_return_raise")

    def test_shelve_open(self):
        code = "import shelve\nshelve.open('data.db')"
        issues = check_shelve_open(ast.parse(code))
        self.assertEqual(len(issues), 1)
        self.assertEqual(issues[0]["type"], "shelve_open")

    def test_path_traversal_open(self):
        code = "open(f'/var/data/{user_path}', 'r', encoding='utf-8')"
        issues = check_path_traversal_open(ast.parse(code))
        self.assertEqual(len(issues), 1)
        self.assertEqual(issues[0]["type"], "path_traversal_open")

    def test_find_ast_bugs_integrated(self):
        code = """
import tempfile, yaml, re, shelve

def bad_function(val=[]):
    unused_var = 123
    assert val != None
    x = 10
    if x is 10:
        pass
    f = open("test.txt", "r")
    tempfile.mktemp()
    yaml.load(data)
    re.compile(r"(a+)+$")
    shelve.open("mydb")
    d = {"a": 1, "a": 2}
    try:
        pass
    except Exception:
        pass
    finally:
        return 1
    return 2
    print("unreachable")
"""
        issues = find_ast_bugs("test.py", code=code)
        found_types = {issue["type"] for issue in issues}
        self.assertIn("mutable_default_args", found_types)
        self.assertIn("unused_variable", found_types)
        self.assertIn("assert_validation", found_types)
        self.assertIn("comparison_to_none", found_types)
        self.assertIn("is_with_literal", found_types)
        self.assertIn("open_without_encoding", found_types)
        self.assertIn("open_without_context_manager", found_types)
        self.assertIn("tempfile_mktemp", found_types)
        self.assertIn("yaml_load_unsafe", found_types)
        self.assertIn("redos_pattern", found_types)
        self.assertIn("shelve_open", found_types)
        self.assertIn("duplicate_dict_key", found_types)
        self.assertIn("silent_except_pass", found_types)
        self.assertIn("finally_return_raise", found_types)
        self.assertIn("unreachable_code", found_types)


class TestSecurityResourceFixesAndDiff(unittest.TestCase):
    def test_nested_open_inside_pickle_flagged(self):
        from src.agents.bug_detection import check_open_without_context_manager

        code = (
            "import pickle\n"
            "data = pickle.load(open('movie_list.pkl', 'rb'))\n"
            "pickle.dump(data, open('out.pkl', 'wb'))\n"
            "with open('safe.pkl', 'rb') as f:\n"
            "    ok = pickle.load(f)\n"
        )
        tree = ast.parse(code)
        bugs = check_open_without_context_manager(tree, "app.py")
        lines = sorted(b["start_line"] for b in bugs)
        self.assertEqual(lines, [2, 3])

    def test_requests_without_timeout_flagged(self):
        from src.agents.bug_detection import check_requests_without_timeout

        code = (
            "import requests\n"
            "r1 = requests.get('https://example.com')\n"
            "r2 = requests.post('https://example.com', json={'a': 1})\n"
            "r3 = requests.get('https://example.com', timeout=5)\n"
        )
        tree = ast.parse(code)
        bugs = check_requests_without_timeout(tree, "app.py")
        lines = sorted(b["start_line"] for b in bugs)
        self.assertEqual(lines, [2, 3])

    def test_analyze_and_explain_backstops_llm_empty_fixes(self):
        import json
        import os
        import tempfile
        from unittest.mock import patch
        from src.agents.bug_detection import analyze_and_explain

        src = (
            "import pickle\n"
            "import requests\n"
            "movies = pickle.load(open('movie_list.pkl', 'rb'))\n"
            "def fetch(movie_id):\n"
            "    return requests.get(f'https://api.example.com/{movie_id}').json()\n"
        )
        with tempfile.TemporaryDirectory() as td:
            fpath = os.path.join(td, "app.py")
            with open(fpath, "w", encoding="utf-8") as fh:
                fh.write(src)
            empty_llm = (json.dumps({"summary": "Clean file.", "proposed_fixes": []}), "gemini-flash-lite-latest")
            with patch.dict(os.environ, {"GEMINI_API_KEY": "dummy", "GROQ_API_KEY": ""}, clear=False), \
                 patch("src.agents.bug_detection._is_ollama_available_or_mocked", return_value=False), \
                 patch("src.agents.bug_detection._call_groq_structured", return_value=(None, None)), \
                 patch("src.agents.bug_detection._call_gemini_structured", return_value=empty_llm):
                res = analyze_and_explain(fpath)

        det = res["details"]
        self.assertEqual(det["mode"], "llm")
        self.assertEqual(det["llm_provider"], "gemini")
        self.assertEqual(det["patch_status"], "applied")
        self.assertGreaterEqual(len(det["proposed_fixes"]), 2)
        patched = det["patched_code"]
        ast.parse(patched)
        self.assertIn("with open(", patched)
        self.assertIn("_cg_f", patched)
        self.assertIn("timeout=10", patched)

    def test_security_diff_ignores_refactored_snippet_when_same_vuln_remains(self):
        from src.agents.security_auditor import diff_security_scorecards

        orig = {
            "details": {
                "scorecard": {
                    "vulnerabilities": [
                        {
                            "id": "AST-001",
                            "owasp_category": "A08:2021 - Software and Data Integrity Failures",
                            "title": "Insecure Pickle Deserialization",
                            "severity": "CRITICAL",
                            "line_number": 10,
                            "code_snippet": "movies = pickle.load(open('movie_list.pkl', 'rb'))",
                        }
                    ]
                }
            }
        }
        patched_same = {
            "details": {
                "scorecard": {
                    "vulnerabilities": [
                        {
                            "id": "AST-001",
                            "owasp_category": "A08:2021 - Software and Data Integrity Failures",
                            "title": "Insecure Pickle Deserialization",
                            "severity": "CRITICAL",
                            "line_number": 11,
                            "code_snippet": "movies = pickle.load(_cg_f)",
                        }
                    ]
                }
            }
        }
        diff_same = diff_security_scorecards(orig, patched_same)
        self.assertFalse(diff_same["has_new_high_or_critical"])
        self.assertEqual(diff_same["new_findings_introduced_by_patch"], [])

        patched_new = {
            "details": {
                "scorecard": {
                    "vulnerabilities": patched_same["details"]["scorecard"]["vulnerabilities"] + [
                        {
                            "id": "AST-002",
                            "owasp_category": "A03:2021 - Injection",
                            "title": "OS Command Injection",
                            "severity": "HIGH",
                            "line_number": 15,
                            "code_snippet": "os.system(cmd)",
                        }
                    ]
                }
            }
        }
        diff_new = diff_security_scorecards(orig, patched_new)
        self.assertTrue(diff_new["has_new_high_or_critical"])
        self.assertEqual(len(diff_new["new_findings_introduced_by_patch"]), 1)

    def test_analyze_and_explain_backstops_unapplicable_llm_fixes(self):
        import json
        import os
        import tempfile
        from unittest.mock import patch
        from src.agents.bug_detection import analyze_and_explain

        src = (
            "import requests\n"
            "def fetch(movie_id):\n"
            "    return requests.get(f'https://api.example.com/{movie_id}').json()\n"
        )
        bad_fix_payload = (
            json.dumps({
                "summary": "Issue 1: missing timeout.\nWHY: hangs.\nFIX: add timeout.",
                "proposed_fixes": [{
                    "function": "fetch",
                    "line_start": 3,
                    "line_end": 3,
                    "original_snippet": "non_existent_code_that_will_not_match()",
                    "replacement_snippet": "requests.get('https://api.example.com', timeout=5)",
                    "rationale": "mismatched snippet",
                }],
            }),
            "gemini-flash-lite-latest",
        )
        with tempfile.TemporaryDirectory() as td:
            fpath = os.path.join(td, "app.py")
            with open(fpath, "w", encoding="utf-8") as fh:
                fh.write(src)
            with patch.dict(os.environ, {"GEMINI_API_KEY": "dummy", "GROQ_API_KEY": ""}, clear=False), \
                 patch("src.agents.bug_detection._is_ollama_available_or_mocked", return_value=False), \
                 patch("src.agents.bug_detection._call_groq_structured", return_value=(None, None)), \
                 patch("src.agents.bug_detection._call_gemini_structured", return_value=bad_fix_payload):
                res = analyze_and_explain(fpath)

        det = res["details"]
        self.assertEqual(det["patch_status"], "applied")
        self.assertIn("timeout=10", det["patched_code"])
        ast.parse(det["patched_code"])


if __name__ == "__main__":
    unittest.main()
