"""
Test Generation Agent — extracts Python functions, generates pytest test cases,
executes them in an isolated Docker sandbox, classifies failures safely, and
refines only fixable test-code issues without masking implementation bugs (TASK-E3).
"""

from __future__ import annotations

import ast
import concurrent.futures
import logging
import os
import re
from typing import Any

try:
    import ollama  # Optional for local dev; production uses HTTP or deterministic fallback
except ImportError:
    ollama = None  # type: ignore[assignment]
import requests

from src.indexing.chunker import chunk_file
from src.sandbox.runner import execute_tests_in_sandbox
from src.schema import Chunk

logger = logging.getLogger("ai_engineer.test_generation")

MODEL_NAME = os.getenv("OLLAMA_MODEL", "qwen2.5:7b")
GROQ_API_URL = "https://api.groq.com/openai/v1/chat/completions"
GROQ_MODEL = os.getenv("GROQ_MODEL", "openai/gpt-oss-120b")
DEFAULT_LLM_TIMEOUT = float(os.getenv("TEST_GEN_LLM_TIMEOUT", "25"))


def get_function_chunks(filepath: str) -> list[Chunk]:
    """
    Reuse chunker to extract callable top-level functions and direct class methods,
    filtering out nested helper functions defined inside another function body.
    """
    chunks = chunk_file(filepath)
    candidates = [c for c in chunks if c.type in ("function", "method")]
    if not candidates:
        return candidates
    try:
        with open(filepath, "r", encoding="utf-8", errors="ignore") as f:
            tree = ast.parse(f.read())
    except Exception:
        return candidates

    nested_defs: set[tuple[str, int]] = set()

    def _mark_nested(node: ast.AST, inside_func: bool) -> None:
        is_fn = isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        if is_fn and inside_func:
            nested_defs.add((node.name, node.lineno))
        next_inside = inside_func or is_fn
        for child in ast.iter_child_nodes(node):
            _mark_nested(child, next_inside)

    _mark_nested(tree, False)
    if not nested_defs:
        return candidates
    return [c for c in candidates if (c.name, c.start_line) not in nested_defs]


def _build_same_file_context(filepath: str, parent_name: str = "") -> str:
    """
    Extract concise same-file imports, module globals, helper signatures, and
    optional enclosing class source so single-function tests have full local context.
    """
    if not filepath or not os.path.isfile(filepath):
        return ""
    try:
        with open(filepath, "r", encoding="utf-8", errors="ignore") as f:
            source = f.read()
        tree = ast.parse(source)
    except Exception:
        return ""

    lines = source.splitlines()
    snippets: list[str] = []
    for node in tree.body:
        if isinstance(node, (ast.Import, ast.ImportFrom, ast.Assign, ast.AnnAssign)):
            end_ln = getattr(node, "end_lineno", node.lineno) or node.lineno
            seg = "\n".join(lines[node.lineno - 1 : end_ln])
            if seg.strip():
                snippets.append(seg)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            sig_line = lines[node.lineno - 1].strip() if node.lineno - 1 < len(lines) else f"def {node.name}(...):"
            snippets.append(sig_line)
        elif isinstance(node, ast.ClassDef):
            if parent_name and node.name == parent_name.split(".")[-1]:
                end_ln = getattr(node, "end_lineno", node.lineno) or node.lineno
                cls_seg = "\n".join(lines[node.lineno - 1 : min(end_ln, node.lineno + 39)])
                snippets.append(cls_seg)
            else:
                cls_line = lines[node.lineno - 1].strip() if node.lineno - 1 < len(lines) else f"class {node.name}:"
                snippets.append(cls_line)

    joined = "\n".join(snippets).strip()
    if not joined:
        return ""
    return joined[:1800]


def _has_top_level_side_effects(filepath: str) -> bool:
    """
    Return True when `filepath` executes external file/data loads or UI framework calls
    at module import time outside functions, classes, and `if __name__ == "__main__":`.
    """
    if not filepath or not os.path.isfile(filepath):
        return False
    try:
        with open(filepath, "r", encoding="utf-8", errors="ignore") as f:
            source = f.read()
        tree = ast.parse(source)
    except Exception:
        return False

    io_callees = {"open", "load", "loads", "read_csv", "read_pickle", "read_json", "read_parquet", "read_excel"}
    ui_roots = {"st", "streamlit", "gr", "gradio"}
    for stmt in tree.body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Import, ast.ImportFrom)):
            continue
        if isinstance(stmt, ast.If):
            test_src = ast.unparse(stmt.test) if hasattr(ast, "unparse") else ""
            if "__name__" in test_src and "__main__" in test_src:
                continue
        for node in ast.walk(stmt):
            if isinstance(node, ast.Call):
                fn = node.func
                if isinstance(fn, ast.Name) and fn.id in io_callees:
                    return True
                if isinstance(fn, ast.Attribute):
                    if fn.attr in io_callees:
                        return True
                    if isinstance(fn.value, ast.Name) and fn.value.id in ui_roots:
                        return True
    return False


def _clean_code_output(text: str) -> str:
    """Extracts raw python code from markdown fenced code blocks if present."""
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL).strip()
    match = re.search(r"```(?:python|py)?\n(.*?)```", text, re.DOTALL)
    if match:
        return match.group(1).strip()
    lines = text.strip().splitlines()
    filtered = [line for line in lines if not line.strip().startswith("```")]
    return "\n".join(filtered).strip()


def validate_generated_test_code(test_code: str) -> tuple[bool, str | None]:
    """
    Validates that generated test code is non-empty, not a failure comment,
    contains at least one pytest/unittest test definition, and parses as valid Python.
    """
    if not test_code or not test_code.strip():
        return False, "Generated test code is empty."
    stripped = test_code.strip()
    if stripped.startswith("# Test generation failed:"):
        return False, stripped.lstrip("# ").strip()
    try:
        tree = ast.parse(stripped)
    except SyntaxError as err:
        return False, f"Generated test code has a syntax error: {err}"

    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test_"):
            if not node.body:
                return False, f"Generated test `{node.name}` has an empty body."
            last_stmt = node.body[-1]
            if isinstance(last_stmt, ast.Expr) and isinstance(last_stmt.value, ast.Name):
                return (
                    False,
                    f"Generated test `{node.name}` appears truncated at bare identifier `{last_stmt.value.id}`.",
                )

    has_test = any(
        (isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test_"))
        or (isinstance(node, ast.ClassDef) and node.name.startswith("Test"))
        for node in ast.walk(tree)
    )
    if not has_test:
        return False, "Generated code contains no pytest test_ functions or Test classes."
    return True, None


def _is_ollama_available_or_mocked() -> bool:
    """Returns True if ollama.chat is mocked in tests or local Ollama daemon is reachable."""
    if ollama is None:
        return False
    if getattr(ollama.chat, "__module__", "").startswith("unittest.mock") or hasattr(
        ollama.chat, "assert_called"
    ):
        return True
    try:
        resp = requests.get("http://localhost:11434/api/tags", timeout=0.5)
        return resp.status_code == 200
    except Exception:
        return False


def _call_ollama_with_timeout(prompt: str, timeout: float = DEFAULT_LLM_TIMEOUT) -> str:
    if ollama is None:
        raise RuntimeError("ollama package is not installed")

    def _invoke() -> Any:
        return ollama.chat(
            model=MODEL_NAME,
            messages=[{"role": "user", "content": prompt}],
        )

    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as executor:
        future = executor.submit(_invoke)
        response = future.result(timeout=timeout)

    if isinstance(response, dict):
        return response.get("message", {}).get("content", "")
    return getattr(getattr(response, "message", None), "content", str(response))


def _call_groq_for_tests(prompt: str, timeout: float = DEFAULT_LLM_TIMEOUT, task_tier: str = "strong") -> str | None:
    from src.agents.llm_client import call_groq_chat
    from src.config import get_settings

    # Cap per-call 429 retry sleep so multi-function files fail over quickly instead of timing out.
    max_wait = (
        None
        if os.getenv("GROQ_MAX_RETRY_WAIT_SECONDS")
        else min(float(get_settings().groq_max_retry_wait_seconds), 10.0)
    )
    res = call_groq_chat(
        messages=[{"role": "user", "content": prompt}],
        requested_max_tokens=3000,
        temperature=0.1,
        json_mode=False,
        timeout=timeout,
        max_wait_seconds=max_wait,
        task_tier=task_tier,
    )
    if res is None:
        raise RuntimeError("Groq API failed or rate-limited across all configured models")
    return res


def _invoke_test_llm(prompt: str, timeout: float = DEFAULT_LLM_TIMEOUT, task_tier: str = "strong") -> str:
    """
    Calls Ollama (when reachable or mocked) with Groq fallback and strict timeouts.
    Raises RuntimeError if no LLM provider succeeds.
    """
    errors: list[str] = []

    if _is_ollama_available_or_mocked():
        try:
            raw = _call_ollama_with_timeout(prompt, timeout=timeout)
            cleaned = _clean_code_output(raw)
            if cleaned:
                return cleaned
        except Exception as err:
            errors.append(f"Ollama error: {err}")
    else:
        errors.append("Local Ollama daemon is not reachable on localhost:11434.")

    groq_key = (os.getenv("GROQ_API_KEY") or "").strip()
    if groq_key:
        try:
            raw = _call_groq_for_tests(prompt, timeout=timeout, task_tier=task_tier)
            if raw:
                cleaned = _clean_code_output(raw)
                if cleaned:
                    return cleaned
        except Exception as err:
            if type(err).__name__ == "GroqAuthError":
                raise
            errors.append(f"Groq fallback error: {err}")

    gemini_key = (os.getenv("GEMINI_API_KEY") or "").strip().strip("'\"")
    if gemini_key:
        try:
            from src.agents.llm_client import call_gemini_chat_with_meta
            from src.llm.gateway import get_llm_gateway

            gw = get_llm_gateway()
            if gw.enabled and gw._can_attempt("gemini"):
                raw_gem, gem_mod = call_gemini_chat_with_meta(
                    messages=[{"role": "user", "content": prompt}],
                    gemini_api_key=gemini_key,
                    requested_max_tokens=3000,
                    temperature=0.1,
                    json_mode=False,
                    timeout=timeout,
                    task_tier=task_tier,
                )
                if raw_gem:
                    gw._record_success("gemini")
                    cleaned = _clean_code_output(raw_gem)
                    if cleaned:
                        logger.info("Test generation succeeded via Gemini fallback model=%s", gem_mod)
                        return cleaned
        except Exception as err:
            errors.append(f"Gemini fallback error: {err}")

    raise RuntimeError("; ".join(errors) if errors else "No LLM provider available for test generation.")


def generate_tests_for_function(
    func_code: str,
    func_name: str,
    context_notes: str = "",
    llm_call_tracker: dict[str, int] | None = None,
    task_tier: str = "strong",
    file_context: str = "",
    parent_name: str = "",
    top_level_side_effects: bool = False,
    module_name: str = "",
) -> str:
    """
    Tool: sends ONE original function's code (including its docstring/comments and name)
    to the LLM and asks for pytest test cases.

    INVARIANT: Test generation MUST inspect ONLY the original function source,
    docstring/comments, and function name — NEVER patched_code or proposed fixes.
    """
    prefix_block = f"{context_notes}\n\n" if context_notes else ""
    same_file_block = (
        f"\nSame-File Imports, Globals & Enclosing Scope:\n```python\n{file_context}\n```\n"
        if file_context
        else ""
    )
    method_note = (
        f"\n- `{func_name}` is a method on class `{parent_name}` shown above; instantiate or mock `{parent_name}` rather than calling bare `{func_name}(...)`."
        if parent_name
        else ""
    )
    if top_level_side_effects and module_name:
        import_constraint = (
            f"- IMPORTANT: `{module_name}.py` executes top-level data loading or UI code on import. "
            f"Do NOT rely on implicit top-level import and NEVER assign `sys.modules['os'] = MagicMock()` or `sys.modules['pickle'] = MagicMock()` directly "
            f"(in `pickle.load(open(...))`, `open(...)` runs BEFORE `pickle.load`). Inside each test function, use `unittest.mock.patch` context managers to patch ALL external I/O "
            f"(`builtins.open` via `unittest.mock.mock_open(read_data=b'{{}}')`, `gzip.open`, `pandas.read_csv`, `pickle.load` returning `MagicMock()`, `pickle.dump`, `joblib.dump`, `requests.get`, `sklearn.feature_extraction.text.CountVectorizer`, `sklearn.metrics.pairwise.cosine_similarity`) "
            f"BEFORE importing `{module_name}` via `sys.modules.pop({module_name!r}, None); mod = importlib.import_module({module_name!r})`. "
            f"CRITICAL: Because top-level loaders are mocked, module globals like `mod.new`, `mod.movies`, `mod.similarity` become `MagicMock`s on import — NEVER rely on mocked `pd.read_csv` to construct real `mod.new`/`mod.similarity`! Always explicitly assign any module globals used by `{func_name}` on `mod` (e.g., `mod.new = pd.DataFrame(...)`, `mod.similarity = np.array(...)` with at least 6 rows if slicing top 5!) AFTER `importlib.import_module(...)` and BEFORE calling `mod.{func_name}(...)`. "
            f"Never leave `pickle.dump` or `builtins.open` unmocked when `pandas.read_csv` returns a `MagicMock` (that raises `PicklingError: Can't pickle MagicMock`)."
        )
    else:
        import_constraint = (
            f"- Do NOT write placeholder imports like `from your_module import ...` or `import target`; "
            f"`{func_name}` and sibling symbols in this file/repo are available automatically in scope."
        )
    prompt = f"""{prefix_block}Write pytest unit test cases for this Python function to verify its intended specification/contract implied by its signature `{func_name}`, parameter types, docstring/comments, and any imported dependencies shown in the Repository Context above — NOT by copying a potentially buggy implementation body.
Important: The existing implementation or a called dependency may contain a bug. Assert what `{func_name}` SHOULD return based strictly on its signature, docstring/comments, and Repository Context definitions.

Cover:
1. A normal/expected input case matching the exact parameter signature and intended behavior of `{func_name}`
2. Edge case inputs clearly covered by the specification (e.g. zero or boundary values)
3. Only assert raised exceptions (`pytest.raises(...)`) if explicitly documented in the docstring/comments or obvious Python runtime errors (never invent unrequested validation ValueError rules)
{same_file_block}
Function `{func_name}`:
```python
{func_code}
```

Important constraints:
- Always include `import pytest` (if using `pytest.raises`/`pytest.approx`/`monkeypatch`) and any stdlib modules you use (e.g. `unittest.mock`, `json`, `pathlib`, `importlib`, `sys`) directly at the top of the test code.
{import_constraint}{method_note}
- The isolated sandbox has no internet access and external dataset files (e.g., `.pkl`, `.csv`) may not exist; use `unittest.mock.patch` / `MagicMock` when testing functions that perform HTTP calls or open external data files, unless testing missing-file/network error handling itself.
- Keep tests SHORT: write at most 3 concise test_* functions (<= 55 lines total, zero docstrings) so output never truncates.
- Assert return values and observable outputs rather than fragile `assert_called_with(...)` exact kwargs on `requests.get`/`open`.
- Return only valid Python test code using pytest conventions (test_ prefixed functions), no explanation text."""

    from src.llm.fallbacks import deterministic_test_generation_fallback
    from src.llm.gateway import LLMUnavailableError, get_llm_gateway

    gateway = get_llm_gateway()
    if not gateway.enabled:
        gateway.record_fallback("test_generation", "LLM disabled via LLM_ENABLED=false", "disabled")
        return deterministic_test_generation_fallback(func_code, func_name)

    try:
        if llm_call_tracker is not None:
            llm_call_tracker["count"] = llm_call_tracker.get("count", 0) + 1
        if task_tier == "strong":
            out = _invoke_test_llm(prompt)
        else:
            out = _invoke_test_llm(prompt, task_tier=task_tier)
        if not out or out.startswith("# Test generation failed:"):
            raise RuntimeError(out or "Empty LLM test output")
        return out
    except LLMUnavailableError as err:
        gateway.record_fallback("test_generation", str(err), err.category)
        return deterministic_test_generation_fallback(func_code, func_name)
    except Exception as e:
        if type(e).__name__ == "GroqAuthError":
            raise
        gateway.record_fallback("test_generation", str(e), "unknown")
        return deterministic_test_generation_fallback(func_code, func_name)


def generate_tests_for_module(
    source_code: str,
    filepath: str,
    context_notes: str = "",
    llm_call_tracker: dict[str, int] | None = None,
    task_tier: str = "fast",
) -> str:
    """
    Generate pytest unit tests for an executable top-level Python script module
    that contains no top-level function/class definitions.
    """
    from src.llm.fallbacks import deterministic_test_generation_fallback
    from src.llm.gateway import LLMUnavailableError, get_llm_gateway

    filename = os.path.basename(filepath)
    module_name = os.path.splitext(filename)[0]
    prefix_block = f"{context_notes}\n\n" if context_notes else ""
    prompt = f"""{prefix_block}Write concise pytest test cases for this top-level Python script module `{filename}` (module `{module_name}`), which has no `def` or `class` definitions.

Script `{filename}`:
```python
{source_code[:4000]}
```

Important constraints:
- The test runs inside an isolated sandbox container where `{filename}` exists next to the test file, but external `.pkl`/`.csv` datasets or third-party GUI frameworks may not exist.
- `{filename}` lives next to the test file (NOT inside `tmp_path`, which is empty!). Read `{filename}` for `ast.parse`/`compile` using `pathlib.Path(__file__).resolve().with_name({filename!r}).read_text(encoding='utf-8')` BEFORE entering `monkeypatch.chdir(tmp_path)` or `patch('builtins.open', ...)`. NEVER read `tmp_path / {filename!r}` and NEVER overwrite `sys.modules['os']`.
- Include `import {module_name}` inside the test functions (not top-level unguarded `import {module_name}`), and ALWAYS call `sys.modules.pop({module_name!r}, None)` right before calling `importlib.import_module({module_name!r})` (passing the literal string {module_name!r}) inside each test that expects top-level statements to run under fresh mocks.
- Verify ONLY `ast.parse(src)` and `compile(src, filename, 'exec')` in syntax checks — NEVER call `exec(code, ...)` directly on unmocked compiled script code (that runs top-level file I/O without mocks and crashes with `FileNotFoundError`).
- Prefer `tmp_path` + `monkeypatch.chdir(tmp_path)` (creating small dummy input files like `(tmp_path / 'input.pkl').write_bytes(b'x')`, then `sys.modules.pop({module_name!r}, None); importlib.import_module({module_name!r})`, and asserting output file existence) OR assert mock calls on `mock_f_out.__enter__.return_value.writelines` — NEVER assert `mock_f_in.__iter__.called` when `f_out` is a `MagicMock`.
- Verify safe sandboxed import and observable module behavior/attributes rather than fragile exact call counts (`assert_called_once`), exact call args (`assert_called_with`), or AST node counts.
- Keep tests SHORT: write at most 3 small test_* functions (<= 45 lines total, zero docstrings) so output never truncates.
- Return only valid Python pytest code (`def test_...` functions), no explanation text."""

    gateway = get_llm_gateway()
    if not gateway.enabled:
        gateway.record_fallback("test_generation_module", "LLM disabled via LLM_ENABLED=false", "disabled")
        return deterministic_test_generation_fallback(source_code, "__module__", filepath=filepath)

    try:
        if llm_call_tracker is not None:
            llm_call_tracker["count"] = llm_call_tracker.get("count", 0) + 1
        out = _invoke_test_llm(prompt, task_tier=task_tier)
        if not out or out.startswith("# Test generation failed:"):
            raise RuntimeError(out or "Empty LLM module test output")
        is_valid, _ = validate_generated_test_code(out)
        if not is_valid and task_tier == "fast" and not os.getenv("PYTEST_CURRENT_TEST"):
            out = _invoke_test_llm(prompt, task_tier="strong")
            is_valid, _ = validate_generated_test_code(out)
        if not is_valid:
            raise RuntimeError("Generated module test code failed validation")
        return out
    except LLMUnavailableError as err:
        gateway.record_fallback("test_generation_module", str(err), err.category)
        return deterministic_test_generation_fallback(source_code, "__module__", filepath=filepath)
    except Exception as e:
        if type(e).__name__ == "GroqAuthError":
            raise
        gateway.record_fallback("test_generation_module", str(e), "unknown")
        return deterministic_test_generation_fallback(source_code, "__module__", filepath=filepath)


_CG_ISOLATED_IMPORT_HELPER = """class _CGSecretsStub(dict):
    def __getitem__(self, key):
        return _CGSecretsStub()
    def get(self, key, default="dummy-secret"):
        return "dummy-secret" if default is None else default
    def __contains__(self, key):
        return True
    def __str__(self):
        return "dummy-secret"
    def __repr__(self):
        return "dummy-secret"
    def __getattr__(self, item):
        if item.startswith("__") and item.endswith("__"):
            raise AttributeError(item)
        return _CGSecretsStub()


def _cg_import_isolated(_mod_name):
    import importlib as _il
    import sys as _sys
    import types as _types
    from contextlib import ExitStack as _ES
    from unittest.mock import MagicMock as _MM, mock_open as _mo, patch as _pt
    _df = _MM()
    _df.merge.return_value = _df
    _df.__getitem__.return_value = _df
    _df.apply.return_value = _df
    _df.drop.return_value = _df
    _df.sample.return_value = _df
    _df.dropna.return_value = _df
    _df.fillna.return_value = _df
    _df.toarray.return_value = _df
    _df.values = []

    class _CGDataFrameStub:
        def __new__(cls, *args, **kwargs):
            return _df

    class _CGUIStub(_types.ModuleType):
        def __init__(self, name="ui_stub"):
            super().__init__(name)
            self.__path__ = []
            self.session_state = {}
            self.secrets = _CGSecretsStub()
        def __bool__(self):
            return False
        def __iter__(self):
            return iter(())
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False
        def __call__(self, *args, **kwargs):
            if len(args) == 1 and callable(args[0]) and not kwargs:
                return args[0]
            if args and isinstance(args[0], int) and 0 < args[0] <= 20:
                return [_CGUIStub(self.__name__) for _ in range(args[0])]
            return _CGUIStub(self.__name__)
        def __getattr__(self, item):
            if item.startswith("__") and item.endswith("__"):
                raise AttributeError(item)
            if item in ("cache_data", "cache_resource", "cache", "experimental_memo", "experimental_singleton"):
                return lambda fn=None, *da, **dk: fn if callable(fn) else (lambda f: f)
            return _CGUIStub(f"{self.__name__}.{item}")

    _req_resp = _MM()
    _req_resp.json.return_value = {}
    with _ES() as _st:
        _st.enter_context(_pt("builtins.open", _mo(read_data=b"{}")))
        _st.enter_context(_pt("pickle.load", return_value=_df))
        _st.enter_context(_pt("pickle.dump", return_value=None))
        _st.enter_context(_pt("gzip.open", _mo(read_data=b"{}")))
        for _ui_pkg in ("streamlit", "gradio", "dash"):
            _st.enter_context(_pt.dict(_sys.modules, {_ui_pkg: _CGUIStub(_ui_pkg)}))
        for _mod_p, _patches in (
            (
                "pandas",
                (
                    ("pandas.read_csv", _df),
                    ("pandas.read_pickle", _df),
                    ("pandas.read_json", _df),
                    ("pandas.DataFrame", _CGDataFrameStub),
                ),
            ),
            ("joblib", (("joblib.load", _df), ("joblib.dump", None))),
            ("requests", (("requests.get", _req_resp), ("requests.post", _req_resp))),
            (
                "sklearn",
                (
                    ("sklearn.feature_extraction.text.CountVectorizer", _MM(return_value=_df)),
                    ("sklearn.feature_extraction.text.TfidfVectorizer", _MM(return_value=_df)),
                    ("sklearn.metrics.pairwise.cosine_similarity", _MM(return_value=_df)),
                ),
            ),
        ):
            try:
                _il.import_module(_mod_p)
                for _target, _val in _patches:
                    _st.enter_context(
                        _pt(_target, return_value=_val)
                        if (_val is _df or _val is None or _val is _req_resp)
                        else _pt(_target, _val)
                    )
            except Exception:
                pass
        _sys.modules.pop(_mod_name, None)
        return _il.import_module(_mod_name)
"""


def _missing_top_level_mocks(test_code: str, source_code: str, mod_stem: str) -> bool:
    """Return True when `test_code` imports `mod_stem` without isolating its top-level side effects."""
    if not mod_stem or not mod_stem.isidentifier() or "_cg_import_isolated" in test_code:
        return False
    references_mod = (
        "import_module" in test_code
        or bool(re.search(rf"\b(?:from|import)\s+{re.escape(mod_stem)}\b", test_code))
    )
    if not references_mod:
        return False
    if "import_module" not in test_code:
        return True
    if "sys.modules['os']" in test_code or 'sys.modules["os"]' in test_code:
        return True
    if "sys.modules['pickle']" in test_code or 'sys.modules["pickle"]' in test_code:
        return True
    if "open(" in source_code and "builtins.open" not in test_code:
        return True
    if "read_csv" in source_code and "read_csv" not in test_code:
        return True
    if "pickle.dump" in source_code and "pickle.dump" not in test_code:
        return True
    if "pickle.load" in source_code and "pickle.load" not in test_code:
        return True
    if any(k in source_code for k in ("CountVectorizer", "TfidfVectorizer", "cosine_similarity")) and not (
        "CountVectorizer" in test_code or "cosine_similarity" in test_code
    ):
        return True
    if ".sample(" in source_code and "read_csv" in test_code and "DataFrame" in test_code:
        return True
    if "st.secrets" in source_code and "secrets" not in test_code:
        return True
    return False


def _needs_top_level_io_wrapper(
    test_code: str, error_traceback: str, filepath: str, func_name: str = ""
) -> bool:
    if func_name == "__module__":
        return False
    if not filepath or not os.path.isfile(filepath) or not _has_top_level_side_effects(filepath):
        return False
    if "_cg_import_isolated" in test_code:
        return False
    source_stem = os.path.splitext(os.path.basename(filepath))[0]
    try:
        with open(filepath, "r", encoding="utf-8", errors="ignore") as f:
            source_code = f.read()
    except Exception:
        source_code = ""
    if source_code and _missing_top_level_mocks(test_code, source_code, source_stem):
        return True
    tb = error_traceback or ""
    tb_lower = tb.lower()
    src_base = os.path.basename(filepath)
    is_mod_import_err = "import_module" in test_code or (f"{src_base}:" in tb and "in <module>" in tb)
    if not is_mod_import_err:
        return False
    is_mock_downstream_err = (
        ("MagicMock" in test_code or "patch" in test_code)
        and f"{src_base}:" in tb
        and "in <module>" in tb
        and any(k in tb for k in ("ValueError:", "TypeError:", "AttributeError:", "KeyError:"))
    )
    is_io_err = (
        ("PicklingError" in tb and "MagicMock" in tb)
        or (("UnpicklingError" in tb or "EOFError" in tb) and f"{src_base}:" in tb)
        or is_mock_downstream_err
        or bool(
            re.search(
                r"FileNotFoundError:.*?\.(?:pkl|pickle|joblib|csv|tsv|parquet|feather|h5|hdf5|pt|pth|onnx|safetensors|npy|npz|db|sqlite|sqlite3|gz)['\"]",
                tb,
                re.IGNORECASE,
            )
        )
    )
    if not is_io_err:
        return False
    return (
        "import_module" not in test_code
        or is_mock_downstream_err
        or "sys.modules['os']" in test_code
        or 'sys.modules["os"]' in test_code
        or "builtins.open" not in test_code
        or ("PicklingError" in tb and "pickle.dump" not in test_code)
        or (".csv" in tb_lower and "read_csv" not in test_code)
        or ((".pkl" in tb_lower or ".pickle" in tb_lower) and "pickle.load" not in test_code)
        or (".gz" in tb_lower and "gzip.open" not in test_code)
        or (".joblib" in tb_lower and "joblib.load" not in test_code)
        or (("UnpicklingError" in tb or "EOFError" in tb) and "pickle.load" not in test_code)
    )


def _wrap_top_level_import_io_mocks(test_code: str, source_stem: str = "") -> str:
    """
    Rewrites fragile importlib.import_module(...), top-level module imports, and unsafe
    sys.modules['os'/'pickle'/'gzip'] assignments into scoped ExitStack patches during import.
    """
    cleaned = re.sub(
        r"^([ \t]*)sys\.modules\[(['\"])(?:os|pickle|gzip)\2\]\s*=.*$",
        r"\1pass  # stdlib module isolated via _cg_import_isolated",
        test_code,
        flags=re.MULTILINE,
    )
    future_lines: list[str] = []
    body_lines: list[str] = []
    for ln in cleaned.splitlines(keepends=True):
        if re.match(r"^[ \t]*from[ \t]+__future__[ \t]+import[ \t]+", ln):
            future_lines.append(ln)
        else:
            body_lines.append(ln)
    future_hdr = "".join(future_lines)
    cleaned_body = "".join(body_lines)

    if "import_module" in cleaned_body:
        cleaned_body = re.sub(r"\bimportlib\.import_module\(", "_cg_import_isolated(", cleaned_body)
        wrapped = f"{future_hdr}{_CG_ISOLATED_IMPORT_HELPER}\n{cleaned_body}"
    elif source_stem and source_stem.isidentifier():
        # Pre-populate sys.modules[source_stem] using _cg_import_isolated before the
        # test's own `import <stem>` / `from <stem> import ...` statements execute,
        # so native Python import bindings, aliases, and indented imports all work safely.
        bind_block = (
            f"_cg_mod = _cg_import_isolated({source_stem!r})\n"
            f"import sys as _cg_sys\n"
            f"_cg_sys.modules[{source_stem!r}] = _cg_mod\n"
            f"globals().update({{k: v for k, v in vars(_cg_mod).items() if not k.startswith('__')}})\n"
            f"globals()[{source_stem!r}] = _cg_mod\n"
        )
        wrapped = f"{future_hdr}{_CG_ISOLATED_IMPORT_HELPER}\n{bind_block}\n{cleaned_body}"
    else:
        return test_code
    ok, _ = validate_generated_test_code(wrapped)
    return wrapped if ok else test_code


def refine_failing_tests(
    func_code: str,
    func_name: str,
    failing_test_code: str,
    error_traceback: str,
    llm_call_tracker: dict[str, int] | None = None,
    context_notes: str = "",
    filepath: str = "",
) -> str:
    """
    Sends failing test code + stack trace back to LLM to fix test-infrastructure
    issues (imports, syntax, fixtures, call signatures) without altering valid assertions
    to hide implementation bugs.
    """
    import inspect
    from src.llm.fallbacks import deterministic_test_generation_fallback

    prefix_block = f"{context_notes}\n\n" if context_notes else ""
    same_file_ctx = _build_same_file_context(filepath) if filepath else ""
    same_file_block = (
        f"\nSame-File Imports, Globals & Scope:\n```python\n{same_file_ctx[:1200]}\n```\n"
        if same_file_ctx
        else ""
    )
    io_extra = ""
    if "FileNotFoundError" in (error_traceback or ""):
        io_extra = (
            " NOTE: `open(...)` runs BEFORE `pickle.load(...)`/`gzip.open(...)`; NEVER set `sys.modules['os']` or `sys.modules['pickle']` directly — "
            "always use `with patch('builtins.open', mock_open(read_data=b'{}')), patch('gzip.open', mock_open(read_data=b'{}')), patch('pickle.load', ...), patch('pickle.dump'), patch('pandas.read_csv', ...):` around `importlib.import_module(...)`."
        )
    elif "PicklingError" in (error_traceback or ""):
        io_extra = " NOTE: A MagicMock reached unmocked `pickle.dump`; patch `pickle.dump` and `builtins.open` alongside `pandas.read_csv`."

    module_hint = (
        f"\n- This target is a top-level script module (`__module__`): pop it from `sys.modules` before `importlib.import_module(...)` inside each test, read `{os.path.basename(filepath)}` using `pathlib.Path(__file__).resolve().with_name({os.path.basename(filepath)!r}).read_text()` (NEVER `tmp_path / {os.path.basename(filepath)!r}` — `tmp_path` is empty!), verify syntax ONLY via `ast.parse` + `compile` (NEVER call `exec(...)` directly on unmocked script code), prefer `tmp_path` + `monkeypatch.chdir(tmp_path)` with tiny dummy input files or assert `.writelines` on `mock_f_out.__enter__.return_value`, NEVER assert `mock_f_in.__iter__.called`, NEVER assign `sys.modules['os']`, and keep <= 45 lines (<= 3 tests, zero docstrings)."
        if func_name == "__module__"
        else (
            f"\n- `{os.path.basename(filepath)}` executes top-level data/UI statements on import: patch ALL of `builtins.open` (`mock_open(read_data=b'{{}}')`), `gzip.open`, `pandas.read_csv`, `pickle.load` (returning `MagicMock()`), `pickle.dump`, `joblib.dump`, `sklearn.feature_extraction.text.CountVectorizer`, `sklearn.metrics.pairwise.cosine_similarity`, `streamlit.secrets`, and `requests.get` BEFORE importing `{os.path.splitext(os.path.basename(filepath))[0]}` via `sys.modules.pop(..., None); mod = importlib.import_module(...)`. CRITICAL: top-level globals (like `mod.new`, `mod.movies`, `mod.similarity`) will be `MagicMock`s after mocked import, so you MUST explicitly assign concrete synthetic fixtures (with >= N+1 rows if testing top-N output) onto `mod.<global>` AFTER import and BEFORE calling `mod.{func_name}(...)`.{io_extra}"
            if filepath and _has_top_level_side_effects(filepath)
            else ""
        )
    )
    prompt = f"""{prefix_block}The generated pytest code for function `{func_name}` failed during Docker sandbox execution due to a test-setup, syntax, import, or call-signature error.
{same_file_block}
Original Function Source:
```python
{func_code[:2000]}
```

Failing Test Code:
```python
{failing_test_code[:2500]}
```

Actual Sandbox Pytest Output / Traceback:
```text
{error_traceback[:1400]}
```

Fix ONLY the test setup, imports, syntax, fixtures, mock wiring, or function call signature so the test executes cleanly against the real source shown above and in the Repository Context.{module_hint}
Always include `import pytest` / stdlib imports if used.
Keep tests SHORT (at most 3 test_* functions, <= 55 lines total, zero docstrings) so output never truncates.
Do NOT weaken or alter expected behavior assertions just to make a buggy implementation pass.
Return ONLY valid Python test code, no explanation text."""

    from src.llm.gateway import LLMUnavailableError, get_llm_gateway

    gateway = get_llm_gateway()
    if not gateway.enabled:
        gateway.record_fallback("test_generation_refine", "LLM disabled via LLM_ENABLED=false", "disabled")
        return failing_test_code

    try:
        if llm_call_tracker is not None:
            llm_call_tracker["count"] = llm_call_tracker.get("count", 0) + 1
        _se = getattr(_invoke_test_llm, "side_effect", None)
        _inspect_fn = _se if callable(_se) else _invoke_test_llm
        sig_params = inspect.signature(_inspect_fn).parameters
        if "task_tier" in sig_params or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig_params.values()):
            refined = _invoke_test_llm(prompt, task_tier="fast")
        else:
            refined = _invoke_test_llm(prompt)
        cleaned = _clean_code_output(refined)
        is_valid, _ = validate_generated_test_code(cleaned)
        if is_valid:
            if func_name == "__module__":
                src_base = os.path.basename(filepath) if filepath else ""
                still_reads_tmp_src = bool(
                    src_base and re.search(rf"\btmp_path\s*/\s*['\"]{re.escape(src_base)}['\"]", cleaned)
                )
                still_repeats_exec = "exec(" in cleaned and "FileNotFoundError" in (error_traceback or "")
                still_repeats_iter_mock = ".__iter__.called" in cleaned and ".__iter__.called" in (error_traceback or "")
                if (
                    cleaned.strip() == failing_test_code.strip()
                    or still_reads_tmp_src
                    or still_repeats_exec
                    or still_repeats_iter_mock
                ) and func_code:
                    return deterministic_test_generation_fallback(func_code, "__module__", filepath=filepath)
                return cleaned
            src_stem = os.path.splitext(os.path.basename(filepath))[0] if filepath else ""
            if _needs_top_level_io_wrapper(cleaned, error_traceback, filepath, func_name=func_name):
                return _wrap_top_level_import_io_mocks(cleaned, source_stem=src_stem)
            return cleaned
    except LLMUnavailableError as err:
        gateway.record_fallback("test_generation_refine", str(err), err.category)
    except Exception as e:
        if type(e).__name__ == "GroqAuthError":
            raise

    if func_name == "__module__" and func_code:
        return deterministic_test_generation_fallback(func_code, "__module__", filepath=filepath)
    if _needs_top_level_io_wrapper(failing_test_code, error_traceback, filepath, func_name=func_name):
        src_stem = os.path.splitext(os.path.basename(filepath))[0] if filepath else ""
        return _wrap_top_level_import_io_mocks(failing_test_code, source_stem=src_stem)
    return failing_test_code


def _extract_context_notes(
    func_name: str,
    bug_context: dict[str, Any] | None = None,
    security_context: dict[str, Any] | None = None,
) -> str:
    notes: list[str] = []
    if bug_context:
        raw = str((bug_context.get("details") or {}).get("raw_findings") or "")
        summary = str(bug_context.get("summary") or "")
        if func_name in raw or func_name in summary:
            notes.append(f"Bug detector flagged potential issues near `{func_name}`.")
    if security_context:
        scorecard = (security_context.get("details") or {}).get("scorecard") or {}
        vulns = scorecard.get("vulnerabilities") or []
        if vulns:
            notes.append(f"Security auditor reported {len(vulns)} vulnerability finding(s) in this file.")
    return " ".join(notes)


def classify_sandbox_failure(
    func_name: str,
    source_filepath: str,
    test_code: str,
    sandbox_res: dict[str, Any],
    bug_context: dict[str, Any] | None = None,
    security_context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """
    Deterministically classifies sandbox test outcomes into:
      - passed: tests actually ran in Docker container and passed (exit_code == 0, passed_count > 0)
      - generation_error: invalid/unparseable or missing test code before execution
      - timeout: container execution timed out
      - sandbox_error: Docker unavailable, image failure, or container not executed
      - test_code_error: syntax/import/collection/signature error in the generated test itself (refinable)
      - possible_implementation_bug: runtime crash in source file or assertion failure corroborated by findings
      - ambiguous_assertion_failure: assertion failure without an external ground-truth oracle
    """
    status = str(sandbox_res.get("status", "ERROR")).upper()
    exit_code = int(sandbox_res.get("exit_code", -1))
    passed_count = int(sandbox_res.get("passed_count", 0) or 0)
    failed_count = int(sandbox_res.get("failed_count", 0) or 0)
    executed_in_container = bool(sandbox_res.get("executed_in_container", False))
    combined = "\n".join(
        str(x)
        for x in (
            sandbox_res.get("error_traceback") or "",
            sandbox_res.get("stdout") or "",
            sandbox_res.get("stderr") or "",
        )
    )

    is_valid, valid_err = validate_generated_test_code(test_code)
    if not is_valid:
        return {
            "classification": "generation_error",
            "refinable": False,
            "reason": valid_err or "Invalid generated test code.",
        }

    if status == "PASSED" and executed_in_container and exit_code == 0 and passed_count > 0:
        return {
            "classification": "passed",
            "refinable": False,
            "reason": f"{passed_count} test(s) passed inside the Docker sandbox.",
        }

    if status == "TIMEOUT":
        return {
            "classification": "timeout",
            "refinable": False,
            "reason": sandbox_res.get("error_traceback") or "Docker sandbox execution timed out.",
        }

    if not executed_in_container or exit_code < 0:
        return {
            "classification": "sandbox_error",
            "refinable": False,
            "reason": sandbox_res.get("stderr") or sandbox_res.get("error_traceback") or "Container did not execute.",
        }

    source_basename = os.path.basename(source_filepath)
    source_stem = os.path.splitext(source_basename)[0]
    test_filename = f"test_{source_stem}.py"

    # Detect missing third-party or sibling project dependencies before classifying as test_code_error
    missing_mod_match = re.search(r"No module named ['\"]([^'\"]+)['\"]", combined)
    if not missing_mod_match:
        missing_mod_match = re.search(
            r"cannot import name ['\"][^'\"]+['\"] from ['\"]([^'\"]+)['\"]",
            combined,
        )
    if missing_mod_match and ("ModuleNotFoundError" in combined or "ImportError" in combined):
        missing_module = missing_mod_match.group(1)
        root_module = missing_module.split(".")[0]
        if root_module not in (source_stem, f"test_{source_stem}"):
            return {
                "classification": "dependency_unavailable",
                "refinable": False,
                "missing_module": missing_module,
                "reason": (
                    f"Dependency not available in sandbox: missing module '{missing_module}'. "
                    "Not retrying test refinement to preserve sandbox isolation."
                ),
            }

    # Missing external dataset/model asset files (skipped during isolated sandbox copy)
    missing_asset_match = re.search(
        r"FileNotFoundError:.*?['\"]([^'\"]+\.(?:pkl|pickle|joblib|csv|tsv|parquet|feather|h5|hdf5|pt|pth|onnx|safetensors|npy|npz|db|sqlite|sqlite3|gz))['\"]",
        combined,
        re.IGNORECASE,
    )
    if missing_asset_match:
        missing_asset = os.path.basename(missing_asset_match.group(1))
        has_side_effects_source = os.path.isfile(source_filepath) and _has_top_level_side_effects(source_filepath)
        asset_lower = missing_asset.lower()
        test_lacks_io_mock = (
            "patch" not in test_code
            or "sys.modules['os']" in test_code
            or 'sys.modules["os"]' in test_code
            or (".csv" in asset_lower and "read_csv" not in test_code)
            or (
                (".pkl" in asset_lower or ".pickle" in asset_lower)
                and ("builtins.open" not in test_code or "pickle.load" not in test_code)
            )
            or (".gz" in asset_lower and "gzip.open" not in test_code)
            or (".joblib" in asset_lower and ("builtins.open" not in test_code or "joblib.load" not in test_code))
        )
        mod_import_trigger = (
            "import_module" in test_code
            or f"import {source_stem}" in test_code
            or (f"{source_basename}:" in combined and "in <module>" in combined)
        )
        if has_side_effects_source and test_lacks_io_mock and mod_import_trigger:
            return {
                "classification": "test_code_error",
                "refinable": True,
                "missing_module": missing_asset,
                "reason": (
                    f"Generated test imported `{source_stem}` without mocking top-level load of '{missing_asset}' "
                    "(patch pandas.read_csv / gzip.open / pickle.load / pickle.dump / builtins.open before importlib.import_module)."
                ),
            }
        return {
            "classification": "dependency_unavailable",
            "refinable": False,
            "missing_module": missing_asset,
            "reason": (
                f"External data file not available in isolated sandbox: '{missing_asset}'. "
                "Binary datasets are excluded from sandbox execution."
            ),
        }

    # Unmocked pickle.dump receiving a MagicMock or unmocked pickle.load on mock stream during import
    if ("PicklingError" in combined and "MagicMock" in combined) or (
        ("UnpicklingError" in combined or "EOFError" in combined)
        and f"{source_basename}:" in combined
        and "in <module>" in combined
        and os.path.isfile(source_filepath)
        and _has_top_level_side_effects(source_filepath)
        and "pickle.load" not in test_code
    ):
        return {
            "classification": "test_code_error",
            "refinable": True,
            "reason": (
                "Generated test injected a MagicMock or unmocked stream into top-level pickle serialization/deserialization; "
                "patch `pickle.load` / `pickle.dump` / `builtins.open` alongside `pandas.read_csv` before importing the module."
            ),
        }

    # Mocked data loaders feeding unmocked downstream constructors/vectorizers during module import
    if (
        ("MagicMock" in test_code or "patch" in test_code)
        and f"{source_basename}:" in combined
        and "in <module>" in combined
        and os.path.isfile(source_filepath)
        and _has_top_level_side_effects(source_filepath)
        and any(k in combined for k in ("ValueError:", "TypeError:", "AttributeError:", "KeyError:"))
    ):
        return {
            "classification": "test_code_error",
            "refinable": True,
            "reason": (
                "Generated test partially mocked top-level module imports causing downstream constructor/vectorizer error; "
                "isolate top-level script import mocks cleanly."
            ),
        }

    # Pytest collection / usage / syntax / import / missing-tests errors -> test code problem
    test_infra_markers = (
        "SyntaxError",
        "IndentationError",
        "TabError",
        "ModuleNotFoundError",
        "ImportError",
        "NameError",
        "FixtureLookupError",
        "collected 0 items",
        "ERROR collecting",
    )
    signature_error_markers = (
        "missing 1 required positional argument",
        "missing ",
        "positional argument",
        "unexpected keyword argument",
        "takes 0 positional arguments",
    )

    if exit_code in (2, 3, 4, 5) or any(m in combined for m in test_infra_markers):
        return {
            "classification": "test_code_error",
            "refinable": True,
            "reason": "Generated test failed to compile, import, collect, or reference valid symbols.",
        }

    if "TypeError:" in combined and any(m in combined for m in signature_error_markers):
        return {
            "classification": "test_code_error",
            "refinable": True,
            "reason": "Generated test called the target function with an incompatible signature.",
        }

    # Mock expectation / sys.modules-caching assertion failures are test harness bugs, not source oracle mismatches
    if re.search(
        r"(?:Expected\s+['\"].+?['\"]\s+to\s+(?:be|have been)\s+called|Expected\s+mock\s+to\b|Called\s+0\s+times\b|AssertionError:\s*expected call\b)",
        combined,
        re.IGNORECASE,
    ):
        return {
            "classification": "test_code_error",
            "refinable": True,
            "reason": "Generated test failed on a unittest.mock expectation or cached module import setup.",
        }

    # Distinguish whether an exception originated in the source file vs an AssertionError in test file
    is_assertion_failure = "AssertionError" in combined or bool(
        re.search(r"^\s*E\s+assert\b", combined, re.MULTILINE)
    )
    source_exception = (
        bool(re.search(rf"(?:^|[\s/\\]){re.escape(source_basename)}:\d+:", combined, re.MULTILINE))
        and not is_assertion_failure
    )
    has_test_file_exception = (
        bool(re.search(rf"(?:^|[\s/\\]){re.escape(test_filename)}:\d+:", combined, re.MULTILINE))
        and not is_assertion_failure
        and not source_exception
    )
    if has_test_file_exception:
        return {
            "classification": "test_code_error",
            "refinable": True,
            "reason": "Generated test raised a setup/IO error inside the test file before exercising target source code.",
        }
    if (
        os.path.isfile(source_filepath)
        and _has_top_level_side_effects(source_filepath)
        and (
            "_cg_import_isolated" in test_code
            or ("MagicMock" in test_code and ("read_csv" in test_code or "pickle.load" in test_code))
        )
        and ("DID NOT RAISE" in combined or "len([''])" in combined or "MagicMock" in combined)
    ):
        return {
            "classification": "test_code_error",
            "refinable": True,
            "reason": (
                "Generated test left module-level globals as MagicMock after mocking top-level import; "
                "assign concrete synthetic module globals (e.g. `mod.new`, `mod.similarity`) after importing `mod`."
            ),
        }
    has_static_bug_evidence = False
    if bug_context:
        raw_findings = str((bug_context.get("details") or {}).get("raw_findings") or "")
        if "ISSUE " in raw_findings and (func_name in raw_findings or not func_name):
            has_static_bug_evidence = True
    if security_context:
        sec_scorecard = (security_context.get("details") or {}).get("scorecard") or {}
        if sec_scorecard.get("vulnerabilities"):
            has_static_bug_evidence = True

    if source_exception or (failed_count > 0 and has_static_bug_evidence):
        return {
            "classification": "possible_implementation_bug",
            "refinable": False,
            "reason": (
                f"Possible implementation bug in `{func_name}`: test executed in Docker and failed "
                f"with {'a runtime exception in source code' if source_exception else 'an assertion failure corroborated by static findings'}. "
                "Preserving test without rewriting assertions."
            ),
        }

    if test_filename in combined or "AssertionError" in combined or status == "FAILED":
        if func_name == "__module__":
            return {
                "classification": "test_code_error",
                "refinable": True,
                "reason": "Generated script-level (`__module__`) test harness assertion failed; refining mock/import setup.",
            }
        return {
            "classification": "ambiguous_assertion_failure",
            "refinable": False,
            "reason": (
                f"Test for `{func_name}` failed on an assertion without an external behavioral oracle. "
                "Cannot reliably verify whether the generated expectation or the source implementation is wrong; "
                "not rewriting assertions to force a pass."
            ),
        }

    return {
        "classification": "sandbox_error",
        "refinable": False,
        "reason": sandbox_res.get("error_traceback") or "Unexpected sandbox execution error.",
    }


def generate_test_suite_for_file(
    filepath: str,
    bug_context: dict[str, Any] | None = None,
    security_context: dict[str, Any] | None = None,
    llm_call_tracker: dict[str, int] | None = None,
    context_prefix: str = "",
) -> dict[str, Any]:
    """
    Single-pass test generation for all Python functions in the ORIGINAL `filepath`.
    INVARIANT: Never reads or receives patched_code; generates tests from original
    function source, docstring/comments, and function name only.
    """
    if not os.path.exists(filepath):
        return {
            "status": "ERROR",
            "filepath": filepath,
            "language": "unknown",
            "function_count": 0,
            "per_function": {},
            "function_code": {},
            "generation_errors": {"_file": f"File non-existent: {filepath}"},
            "summary": f"File non-existent: {filepath}",
        }

    ext = os.path.splitext(filepath)[1].lower()
    if ext != ".py":
        return {
            "status": "SKIPPED",
            "filepath": filepath,
            "language": ext.lstrip(".") or "unknown",
            "function_count": 0,
            "per_function": {},
            "function_code": {},
            "generation_errors": {},
            "summary": f"Test generation skipped: only Python (.py) files are supported for pytest execution (got '{ext or 'none'}').",
        }

    try:
        functions = get_function_chunks(filepath)
    except Exception as e:
        return {
            "status": "ERROR",
            "filepath": filepath,
            "language": "python",
            "function_count": 0,
            "per_function": {},
            "function_code": {},
            "generation_errors": {"_chunker": f"Failed to extract functions: {e}"},
            "summary": f"Failed to extract functions: {e}",
        }

    if not functions:
        try:
            with open(filepath, "r", encoding="utf-8", errors="ignore") as f:
                source_code = f.read()
            parsed_mod = ast.parse(source_code)
        except Exception:
            source_code = ""
            parsed_mod = None

        if not parsed_mod or not parsed_mod.body:
            return {
                "status": "SKIPPED",
                "filepath": filepath,
                "language": "python",
                "function_count": 0,
                "per_function": {},
                "function_code": {},
                "generation_errors": {},
                "summary": f"No functions or executable statements found in {filepath}; skipping test generation.",
            }

        target_key = "__module__"
        excerpt = source_code[:6000]
        generated = generate_tests_for_module(
            source_code=excerpt,
            filepath=filepath,
            context_notes=context_prefix,
            llm_call_tracker=llm_call_tracker,
        )
        is_valid, err_msg = validate_generated_test_code(generated)
        per_function = {target_key: generated}
        function_code = {target_key: excerpt}
        generation_errors = {} if is_valid else {target_key: err_msg or "Invalid test code generated."}
        return {
            "status": "ERROR" if generation_errors else "GENERATED",
            "filepath": filepath,
            "language": "python",
            "function_count": 1,
            "per_function": per_function,
            "function_code": function_code,
            "generation_errors": generation_errors,
            "summary": _format_test_summary(per_function, {}, generation_errors),
        }

    per_function: dict[str, str] = {}
    function_code: dict[str, str] = {}
    generation_errors: dict[str, str] = {}

    from src.llm.gateway import get_llm_gateway

    gateway = get_llm_gateway()
    llm_available = gateway.enabled and gateway.get_status()["status"] in ("available", "degraded")

    import inspect

    _se = getattr(generate_tests_for_function, "side_effect", None)
    _inspect_fn = _se if callable(_se) else generate_tests_for_function
    try:
        _gen_params = inspect.signature(_inspect_fn).parameters
        _has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in _gen_params.values())
        _accepts_file_ctx = "file_context" in _gen_params or _has_varkw
        _accepts_side_effects = "top_level_side_effects" in _gen_params or _has_varkw
    except Exception:
        _accepts_file_ctx = False
        _accepts_side_effects = False

    has_side_effects = _has_top_level_side_effects(filepath)
    mod_stem = os.path.splitext(os.path.basename(filepath))[0]
    try:
        with open(filepath, "r", encoding="utf-8", errors="ignore") as f:
            _src_text = f.read()
    except Exception:
        _src_text = ""

    for func in functions:
        function_code[func.name] = func.code
        gen_kwargs: dict[str, Any] = {
            "context_notes": context_prefix,
            "llm_call_tracker": llm_call_tracker,
        }
        if _accepts_file_ctx:
            file_ctx = _build_same_file_context(filepath, parent_name=func.parent_name or "")
            if file_ctx:
                gen_kwargs["file_context"] = file_ctx
            if func.parent_name:
                gen_kwargs["parent_name"] = func.parent_name
        if _accepts_side_effects and has_side_effects and mod_stem.isidentifier():
            gen_kwargs["top_level_side_effects"] = True
            gen_kwargs["module_name"] = mod_stem
        # Generate strictly from original func.code (including docstrings/comments) & func.name
        generated = generate_tests_for_function(
            func.code,
            func.name,
            **gen_kwargs,
        )
        is_valid, err_msg = validate_generated_test_code(generated)
        if not is_valid and err_msg and "syntax error" in err_msg.lower() and not os.getenv("PYTEST_CURRENT_TEST"):
            # Retry once via fast non-truncated tier if the primary reasoning output hit a syntax truncation
            retry_generated = generate_tests_for_function(
                func.code,
                func.name,
                task_tier="fast",
                **gen_kwargs,
            )
            retry_valid, _ = validate_generated_test_code(retry_generated)
            if retry_valid:
                generated = retry_generated
                is_valid = True
                err_msg = None
        if is_valid and has_side_effects and _missing_top_level_mocks(generated, _src_text, mod_stem):
            generated = _wrap_top_level_import_io_mocks(generated, source_stem=mod_stem)
        per_function[func.name] = generated
        if not is_valid:
            generation_errors[func.name] = err_msg or "Invalid test code generated."

    if len(generation_errors) == len(functions):
        gen_status = "ERROR"
    elif generation_errors:
        gen_status = "PARTIAL_ERROR"
    else:
        gen_status = "GENERATED"

    return {
        "status": gen_status,
        "filepath": filepath,
        "language": "python",
        "function_count": len(functions),
        "per_function": per_function,
        "function_code": function_code,
        "generation_errors": generation_errors,
        "summary": _format_test_summary(per_function, {}, generation_errors),
    }


def _format_test_summary(
    per_function: dict[str, str],
    sandbox_results: dict[str, dict[str, Any]],
    generation_errors: dict[str, str] | None = None,
) -> str:
    generation_errors = generation_errors or {}
    blocks: list[str] = []
    for func_name, code in per_function.items():
        if func_name in generation_errors:
            blocks.append(f"# Test generation error for {func_name}: {generation_errors[func_name]}\n{code}")
        else:
            sres = sandbox_results.get(func_name)
            if sres and sres.get("status") == "PASSED" and sres.get("executed_in_container"):
                blocks.append(f"# Verified pytest suite for {func_name}\n{code}")
            elif sres:
                blocks.append(f"# Unverified test suite for {func_name} (Status: {sres.get('status')})\n{code}")
            else:
                blocks.append(f"# Generated pytest suite for {func_name} (Pending sandbox)\n{code}")
    return "\n\n".join(blocks) if blocks else "No tests generated."


def execute_generated_suites_in_sandbox(
    filepath: str,
    per_function_tests: dict[str, str],
    generation_errors: dict[str, str] | None = None,
    timeout_seconds: int = 30,
    sandbox_filename: str | None = None,
    repo_root: str | None = None,
    target_relpath: str | None = None,
    dependency_files: list[str] | None = None,
    file_overrides: dict[str, str] | None = None,
) -> dict[str, Any]:
    """
    Executes valid generated test suites in Docker sandbox once per function and
    returns an aggregated execution report.
    """
    generation_errors = generation_errors or {}

    if not per_function_tests:
        return {
            "status": "SKIPPED",
            "exit_code": 0,
            "passed_count": 0,
            "failed_count": 0,
            "duration": 0.0,
            "stdout": "",
            "stderr": "",
            "error_traceback": None,
            "executed_in_container": False,
            "cleanup_verified": True,
            "per_function": {},
        }

    per_func_sandbox: dict[str, dict[str, Any]] = {}
    total_passed = 0
    total_failed = 0
    total_duration = 0.0
    stdout_parts: list[str] = []
    stderr_parts: list[str] = []
    tracebacks: list[str] = []
    any_executed_in_container = False
    all_cleanups_verified = True
    any_infra_error = False
    statuses: list[str] = []
    last_exit_code = 0

    sb_base_kwargs: dict[str, Any] = {
        "timeout_seconds": timeout_seconds,
        "sandbox_filename": sandbox_filename,
    }
    if repo_root:
        sb_base_kwargs["repo_root"] = repo_root
    if target_relpath:
        sb_base_kwargs["target_relpath"] = target_relpath
    if dependency_files:
        sb_base_kwargs["dependency_files"] = dependency_files
    if file_overrides:
        sb_base_kwargs["file_overrides"] = file_overrides

    runnable_items = [
        (fn, tc) for fn, tc in per_function_tests.items() if fn not in generation_errors
    ]
    sandbox_mocked = (
        getattr(execute_tests_in_sandbox, "__module__", "").startswith("unittest.mock")
        or hasattr(execute_tests_in_sandbox, "assert_called")
    )
    if len(runnable_items) > 1 and not sandbox_mocked:
        max_workers = min(4, len(runnable_items))
        with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
            futs = {
                fn: pool.submit(execute_tests_in_sandbox, filepath, tc, **sb_base_kwargs)
                for fn, tc in runnable_items
            }
            raw_results = {fn: fut.result() for fn, fut in futs.items()}
    else:
        raw_results = {
            fn: execute_tests_in_sandbox(filepath, tc, **sb_base_kwargs)
            for fn, tc in runnable_items
        }

    for func_name in per_function_tests:
        if func_name in generation_errors:
            err = generation_errors[func_name]
            sres = {
                "status": "ERROR",
                "exit_code": -1,
                "passed_count": 0,
                "failed_count": 0,
                "duration": 0.0,
                "stdout": "",
                "stderr": err,
                "error_traceback": err,
                "executed_in_container": False,
                "cleanup_verified": True,
            }
        else:
            sres = raw_results[func_name]

        per_func_sandbox[func_name] = sres
        if sres.get("is_infra_error"):
            any_infra_error = True
        statuses.append(str(sres.get("status", "ERROR")))
        total_passed += int(sres.get("passed_count", 0) or 0)
        total_failed += int(sres.get("failed_count", 0) or 0)
        total_duration += float(sres.get("duration", 0.0) or 0.0)
        if sres.get("executed_in_container"):
            any_executed_in_container = True
        if sres.get("cleanup_verified") is False:
            all_cleanups_verified = False
        if sres.get("exit_code", 0) != 0:
            last_exit_code = int(sres.get("exit_code", -1))
        if sres.get("stdout"):
            stdout_parts.append(f"[{func_name}]\n{sres['stdout'].strip()}")
        if sres.get("stderr"):
            stderr_parts.append(f"[{func_name}] {sres['stderr'].strip()}")
        if sres.get("error_traceback"):
            tracebacks.append(f"[{func_name}]\n{sres['error_traceback'].strip()}")

    if "TIMEOUT" in statuses:
        agg_status = "TIMEOUT"
    elif "ERROR" in statuses and not any_executed_in_container:
        agg_status = "ERROR"
    elif "FAILED" in statuses:
        agg_status = "FAILED"
    elif "ERROR" in statuses:
        agg_status = "ERROR"
    elif statuses and all(s == "PASSED" for s in statuses) and any_executed_in_container and total_passed > 0:
        agg_status = "PASSED"
    else:
        agg_status = "ERROR"

    return {
        "status": agg_status,
        "exit_code": 0 if agg_status == "PASSED" else last_exit_code,
        "passed_count": total_passed,
        "failed_count": total_failed,
        "duration": round(total_duration, 3),
        "stdout": "\n\n".join(stdout_parts),
        "stderr": "\n".join(stderr_parts),
        "error_traceback": "\n\n".join(tracebacks) if tracebacks else None,
        "executed_in_container": any_executed_in_container,
        "cleanup_verified": all_cleanups_verified,
        "is_infra_error": any_infra_error,
        "per_function": per_func_sandbox,
    }


def analyze_test_execution_results(
    filepath: str,
    test_generation_state: dict[str, Any],
    sandbox_results: dict[str, Any],
    bug_context: dict[str, Any] | None = None,
    security_context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """
    Analyzes sandbox execution results and classifies failures safely.
    Distinguishes test-code errors from possible implementation bugs and ambiguous
    assertion failures without falsifying pass counts.
    """
    gen_status = test_generation_state.get("status", "ERROR")
    per_function = test_generation_state.get("per_function") or {}
    gen_errors = test_generation_state.get("generation_errors") or {}
    per_func_sandbox = sandbox_results.get("per_function") or {}

    if gen_status == "SKIPPED":
        return {
            "verdict": "skipped",
            "failure_classification": "skipped",
            "per_function": {},
            "refinable_functions": [],
            "possible_bug_functions": [],
            "ambiguous_functions": [],
            "requires_manual_review": False,
            "summary": test_generation_state.get("summary", "Test execution skipped."),
        }

    if gen_status == "ERROR" and not per_function:
        return {
            "verdict": "generation_error",
            "failure_classification": "generation_error",
            "per_function": {},
            "refinable_functions": [],
            "possible_bug_functions": [],
            "ambiguous_functions": [],
            "requires_manual_review": True,
            "summary": test_generation_state.get("summary", "Test generation failed."),
        }

    per_func_analysis: dict[str, dict[str, Any]] = {}
    refinable_functions: list[str] = []
    possible_bug_functions: list[str] = []
    ambiguous_functions: list[str] = []
    dependency_unavailable_functions: list[str] = []
    missing_modules: list[str] = []
    has_timeout = False
    has_sandbox_error = False
    has_gen_error = False
    passed_funcs = 0

    for func_name, test_code in per_function.items():
        if func_name in gen_errors:
            info = {
                "classification": "generation_error",
                "refinable": False,
                "reason": gen_errors[func_name],
            }
            has_gen_error = True
        else:
            sres = per_func_sandbox.get(func_name, {})
            info = classify_sandbox_failure(
                func_name=func_name,
                source_filepath=filepath,
                test_code=test_code,
                sandbox_res=sres,
                bug_context=bug_context,
                security_context=security_context,
            )
            cls = info["classification"]
            if cls == "passed":
                passed_funcs += 1
            elif cls == "test_code_error":
                refinable_functions.append(func_name)
            elif cls == "dependency_unavailable":
                dependency_unavailable_functions.append(func_name)
                mod = info.get("missing_module")
                if mod and mod not in missing_modules:
                    missing_modules.append(mod)
            elif cls == "possible_implementation_bug":
                possible_bug_functions.append(func_name)
            elif cls == "ambiguous_assertion_failure":
                ambiguous_functions.append(func_name)
            elif cls == "timeout":
                has_timeout = True
            elif cls in ("sandbox_error",):
                has_sandbox_error = True
            elif cls == "generation_error":
                has_gen_error = True

        per_func_analysis[func_name] = info

    total_funcs = len(per_function)
    executed_in_container = bool(sandbox_results.get("executed_in_container", False))

    def _short_failure_detail(sres: dict[str, Any]) -> str:
        raw_text = "\n".join(
            str(x)
            for x in (
                sres.get("error_traceback") or "",
                sres.get("stdout") or "",
                sres.get("stderr") or "",
            )
        )
        for line in raw_text.splitlines():
            stripped = line.strip()
            if stripped.startswith("E   ") or "AssertionError:" in stripped or stripped.startswith("FAILED "):
                return re.sub(r"\s+", " ", stripped)[:140]
        return ""

    failure_detail = _short_failure_detail(sandbox_results)
    detail_suffix = f" ({failure_detail})" if failure_detail else ""

    if has_timeout:
        verdict = "timeout"
        top_class = "timeout"
        summary = "Docker sandbox execution timed out; container was terminated and cleaned up."
    elif has_sandbox_error and not executed_in_container:
        verdict = "sandbox_error"
        top_class = "sandbox_error"
        summary = sandbox_results.get("stderr") or "Docker sandbox execution could not run."
    elif possible_bug_functions:
        verdict = "possible_implementation_bug"
        top_class = "possible_implementation_bug"
        summary = (
            f"Possible implementation bug detected in {', '.join(possible_bug_functions)}{detail_suffix}; "
            "failing tests were preserved without rewriting assertions."
        )
    elif dependency_unavailable_functions:
        verdict = "dependency_unavailable"
        top_class = "dependency_unavailable"
        mods_text = ", ".join(missing_modules) if missing_modules else "external dependency"
        summary = (
            f"Dependency not available in sandbox ({mods_text}) for "
            f"{', '.join(dependency_unavailable_functions)}."
        )
    elif refinable_functions:
        verdict = "test_code_error"
        top_class = "test_code_error"
        summary = f"Test syntax/import/signature issue in {', '.join(refinable_functions)}{detail_suffix}."
    elif ambiguous_functions:
        verdict = "ambiguous_assertion_failure"
        top_class = "ambiguous_assertion_failure"
        summary = (
            f"Assertion failure in {', '.join(ambiguous_functions)} without an external oracle{detail_suffix}; "
            "requires manual review."
        )
    elif has_gen_error or has_sandbox_error:
        verdict = "generation_error" if (has_gen_error and not has_sandbox_error) else "sandbox_error"
        top_class = verdict
        summary = (
            "Test generation failed before container execution."
            if verdict == "generation_error"
            else "Docker sandbox execution encountered errors."
        )
    elif total_funcs > 0 and passed_funcs == total_funcs and executed_in_container:
        verdict = "passed"
        top_class = "passed"
        summary = (
            f"All {sandbox_results.get('passed_count', 0)} generated test(s) across "
            f"{passed_funcs}/{total_funcs} function(s) passed inside the Docker sandbox."
        )
    else:
        verdict = "error"
        top_class = "sandbox_error"
        summary = "Tests did not execute cleanly in Docker."

    return {
        "verdict": verdict,
        "failure_classification": top_class,
        "per_function": per_func_analysis,
        "refinable_functions": refinable_functions,
        "dependency_unavailable_functions": dependency_unavailable_functions,
        "missing_modules": missing_modules,
        "possible_bug_functions": possible_bug_functions,
        "ambiguous_functions": ambiguous_functions,
        "passed_functions": passed_funcs,
        "total_functions": total_funcs,
        "requires_manual_review": bool(
            refinable_functions
            or dependency_unavailable_functions
            or possible_bug_functions
            or ambiguous_functions
            or has_timeout
            or has_sandbox_error
            or has_gen_error
        ),
        "summary": summary,
    }


def _function_flagged_by_detect(func_name: str, bug_context: dict[str, Any] | None) -> bool:
    if not bug_context:
        return False
    details = bug_context.get("details") or {}
    fixes = [f for f in (details.get("proposed_fixes") or []) if isinstance(f, dict)]
    for fix in fixes:
        fn = str(fix.get("function", "")).strip()
        if fn == func_name or fn.endswith(f".{func_name}"):
            return True
    # Cross-file repair attribution: when detect applied a fix to an imported dependency
    # (e.g. `pricing.apply_discount` while testing `checkout.py::calculate_total`), treat
    # functions in the analyzed file as flagged so failing runs loop to detect/repair
    # rather than stalling as unflagged `ambiguous_failure`.
    target_fp = str(details.get("filepath") or "").replace("\\", "/")
    root_fp = str(details.get("root_cause_abspath") or details.get("root_cause_file") or "").replace("\\", "/")
    if fixes and details.get("patch_status") == "applied":
        if root_fp and target_fp and os.path.basename(root_fp) != os.path.basename(target_fp):
            return True
        if root_fp and not target_fp:
            return True
    raw_findings = str(details.get("raw_findings") or "")
    return "ISSUE " in raw_findings and func_name in raw_findings


def _extract_failing_test_names(traceback_text: str) -> list[str]:
    names = re.findall(r"(test_[A-Za-z0-9_]+)", traceback_text or "")
    seen: list[str] = []
    for n in names:
        if n not in seen:
            seen.append(n)
    return seen


def _parse_pytest_case_outcomes(sres: dict[str, Any]) -> tuple[set[str], set[str], str]:
    """
    Extract `(passed_cases, failed_cases, failure_signature)` from pytest -v stdout/traceback
    so dual sandbox comparisons can distinguish identical failures, differing failing tests,
    and verified fixes across the exact same tests.
    """
    stdout = str(sres.get("stdout") or "")
    tb = str(sres.get("error_traceback") or "")
    stderr = str(sres.get("stderr") or "")
    combined = f"{stdout}\n{tb}\n{stderr}"

    passed: set[str] = set()
    failed: set[str] = set()

    for m in re.finditer(r"[\w./\\-]*::(test_[A-Za-z0-9_]+)\s+(PASSED|FAILED|ERROR)\b", combined):
        tc, status = m.group(1), m.group(2)
        if status == "PASSED":
            passed.add(tc)
        else:
            failed.add(tc)
    for m in re.finditer(r"^(?:FAILED|ERROR)\s+[\w./\\-]*::(test_[A-Za-z0-9_]+)\b", combined, re.MULTILINE):
        failed.add(m.group(1))
    if not failed:
        for name in _extract_failing_test_names(tb or stdout):
            if name not in passed:
                failed.add(name)

    # Normalized error signature (strips line numbers/memory addresses so identical exceptions match)
    err_lines = [
        ln.strip()
        for ln in combined.splitlines()
        if ln.strip().startswith("E   ") or any(k in ln for k in ("AssertionError", "TypeError", "ValueError", "KeyError", "IndexError", "ZeroDivisionError", "AttributeError", "RuntimeError"))
    ]
    sig_raw = " | ".join(err_lines[:4]) if err_lines else combined.strip().splitlines()[-1] if combined.strip() else ""
    sig_norm = re.sub(r"0x[0-9a-fA-F]+", "0x...", re.sub(r"\s+", " ", sig_raw)).strip()
    return passed, failed, sig_norm[:200]


def analyze_dual_sandbox_results(
    filepath: str,
    test_generation_state: dict[str, Any],
    sandbox_results_original: dict[str, Any],
    sandbox_results_patched: dict[str, Any] | None = None,
    patch_status: str = "no_fix_proposed",
    bug_context: dict[str, Any] | None = None,
    security_context: dict[str, Any] | None = None,
    security_diff: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """
    Deterministic combined-evidence classifier comparing original vs patched Docker runs.
    Never uses an LLM to assign test-vs-code blame and never rewrites assertions.
    """
    if sandbox_results_original.get("is_infra_error") or (
        sandbox_results_patched and sandbox_results_patched.get("is_infra_error")
    ):
        return {
            "verdict": "error",
            "classification": "infra_error",
            "failure_classification": "infra_error",
            "fix_status": "unverified",
            "loop_target": None,
            "repair_feedback": None,
            "per_function": {},
            "refinable_functions": [],
            "dependency_unavailable_functions": [],
            "missing_modules": [],
            "possible_bug_functions": [],
            "ambiguous_functions": [],
            "passed_functions": 0,
            "total_functions": len(test_generation_state.get("per_function") or {}),
            "requires_manual_review": True,
            "summary": sandbox_results_original.get("stderr")
            or (sandbox_results_patched or {}).get("stderr")
            or "Sandbox backend unavailable (infra error).",
        }

    if patch_status != "applied" or not sandbox_results_patched:
        single = analyze_test_execution_results(
            filepath=filepath,
            test_generation_state=test_generation_state,
            sandbox_results=sandbox_results_original,
            bug_context=bug_context,
            security_context=security_context,
        )
        verdict = single["verdict"]
        if patch_status == "not_applicable":
            fix_status = "not_applicable"
        elif patch_status == "no_fix_proposed":
            fix_status = "no_fix_proposed"
        else:
            fix_status = "unverified"

        return {
            **single,
            "classification": verdict,
            "fix_status": fix_status,
            "loop_target": "generate_tests" if single.get("refinable_functions") else None,
            "repair_feedback": None,
        }

    gen_status = test_generation_state.get("status", "ERROR")
    per_function = test_generation_state.get("per_function") or {}
    gen_errors = test_generation_state.get("generation_errors") or {}

    if gen_status == "SKIPPED":
        return {
            "verdict": "skipped",
            "classification": "skipped",
            "failure_classification": "skipped",
            "fix_status": "unverified",
            "loop_target": None,
            "repair_feedback": None,
            "per_function": {},
            "refinable_functions": [],
            "dependency_unavailable_functions": [],
            "missing_modules": [],
            "possible_bug_functions": [],
            "ambiguous_functions": [],
            "passed_functions": 0,
            "total_functions": 0,
            "requires_manual_review": False,
            "summary": test_generation_state.get("summary", "Test execution skipped."),
        }

    if gen_status == "ERROR" and not per_function:
        return {
            "verdict": "generation_error",
            "classification": "generation_error",
            "failure_classification": "generation_error",
            "fix_status": "unverified",
            "loop_target": None,
            "repair_feedback": None,
            "per_function": {},
            "refinable_functions": [],
            "dependency_unavailable_functions": [],
            "missing_modules": [],
            "possible_bug_functions": [],
            "ambiguous_functions": [],
            "passed_functions": 0,
            "total_functions": 0,
            "requires_manual_review": True,
            "summary": test_generation_state.get("summary", "Test generation failed."),
        }

    orig_per_func = sandbox_results_original.get("per_function") or {}
    patch_per_func = sandbox_results_patched.get("per_function") or {}
    has_new_high_crit = bool((security_diff or {}).get("has_new_high_or_critical", False))

    per_func_analysis: dict[str, dict[str, Any]] = {}
    refinable_functions: list[str] = []
    dep_unavail_functions: list[str] = []
    missing_modules: list[str] = []
    regression_functions: list[str] = []
    insufficient_functions: list[str] = []
    ambiguous_functions: list[str] = []
    verified_functions: list[str] = []
    no_regression_functions: list[str] = []
    feedback_lines: list[str] = []

    has_timeout = False
    has_sandbox_error = False
    has_gen_error = False

    for func_name, test_code in per_function.items():
        if func_name in gen_errors:
            has_gen_error = True
            per_func_analysis[func_name] = {
                "classification": "generation_error",
                "refinable": False,
                "reason": gen_errors[func_name],
            }
            continue

        orig_res = orig_per_func.get(func_name, {})
        patch_res = patch_per_func.get(func_name, {})

        orig_cls = classify_sandbox_failure(
            func_name, filepath, test_code, orig_res, bug_context, security_context
        )
        patch_cls = classify_sandbox_failure(
            func_name, filepath, test_code, patch_res, bug_context, security_context
        )

        # 1. Timeout / Sandbox infra errors in either run
        if orig_cls["classification"] == "timeout" or patch_cls["classification"] == "timeout":
            has_timeout = True
            per_func_analysis[func_name] = {
                "classification": "timeout",
                "refinable": False,
                "reason": "Sandbox execution timed out.",
            }
            continue
        if orig_cls["classification"] == "sandbox_error" or patch_cls["classification"] == "sandbox_error":
            has_sandbox_error = True
            per_func_analysis[func_name] = {
                "classification": "sandbox_error",
                "refinable": False,
                "reason": orig_cls["reason"] if orig_cls["classification"] == "sandbox_error" else patch_cls["reason"],
            }
            continue

        # 2. Dependency unavailable in either run
        for c in (orig_cls, patch_cls):
            if c["classification"] == "dependency_unavailable":
                dep_unavail_functions.append(func_name)
                mod = c.get("missing_module")
                if mod and mod not in missing_modules:
                    missing_modules.append(mod)
                per_func_analysis[func_name] = c
                break
        if func_name in per_func_analysis:
            continue

        # 3. Collection/syntax/import/signature error in test (either run) -> broken_test
        if orig_cls["classification"] == "test_code_error" or patch_cls["classification"] == "test_code_error":
            refinable_functions.append(func_name)
            per_func_analysis[func_name] = {
                "classification": "broken_test",
                "refinable": True,
                "reason": orig_cls["reason"] if orig_cls["classification"] == "test_code_error" else patch_cls["reason"],
            }
            continue

        orig_passed = orig_res.get("status") == "PASSED" and orig_res.get("executed_in_container") and (orig_res.get("passed_count", 0) or 0) > 0
        patch_passed = patch_res.get("status") == "PASSED" and patch_res.get("executed_in_container") and (patch_res.get("passed_count", 0) or 0) > 0
        orig_failed = orig_res.get("status") == "FAILED" and orig_res.get("executed_in_container")
        patch_failed = patch_res.get("status") == "FAILED" and patch_res.get("executed_in_container")

        orig_passed_cases, orig_failed_cases, orig_sig = _parse_pytest_case_outcomes(orig_res)
        patch_passed_cases, patch_failed_cases, patch_sig = _parse_pytest_case_outcomes(patch_res)

        # 4. Dual-run behavioral matrix
        same_tests_now_pass = (
            orig_failed
            and patch_passed
            and (
                not orig_failed_cases
                or orig_failed_cases.issubset(patch_passed_cases)
                or patch_passed_cases == (orig_passed_cases | orig_failed_cases)
                or not patch_passed_cases
            )
        )
        if same_tests_now_pass:
            verified_functions.append(func_name)
            per_func_analysis[func_name] = {
                "classification": "fix_verified",
                "refinable": False,
                "failure_comparison": "verified",
                "fixed_tests": sorted(orig_failed_cases) if orig_failed_cases else [],
                "reason": (
                    f"Original failed ({', '.join(sorted(orig_failed_cases)) or 'tests'}) and patched passed "
                    f"the same tests ({patch_res.get('passed_count', 0)} passed) inside Docker."
                ),
            }
        elif orig_passed and patch_passed:
            no_regression_functions.append(func_name)
            per_func_analysis[func_name] = {
                "classification": "fix_no_regression",
                "refinable": False,
                "failure_comparison": "no_regression",
                "reason": "Both original and patched code passed generated tests (no regression, bug not demonstrated by tests).",
            }
        elif orig_passed and patch_failed:
            regression_functions.append(func_name)
            tb = patch_res.get("error_traceback") or patch_res.get("stdout") or patch_res.get("stderr") or "Patched test failed"
            failing_tests = sorted(patch_failed_cases) or _extract_failing_test_names(tb)
            feedback_lines.append(
                f"Regression in `{func_name}` (failing test(s): {', '.join(failing_tests) or 'unknown'}):\n{tb}"
            )
            per_func_analysis[func_name] = {
                "classification": "fix_regression",
                "refinable": False,
                "failure_comparison": "regression",
                "failing_tests": failing_tests,
                "reason": f"Original passed but patched failed ({', '.join(failing_tests) or 'assertion/runtime failure'}).",
            }
        elif orig_failed and patch_failed:
            orig_tb = orig_res.get("error_traceback") or orig_res.get("stdout") or orig_res.get("stderr") or ""
            patch_tb = patch_res.get("error_traceback") or patch_res.get("stdout") or patch_res.get("stderr") or "Both failed"
            fixed_tests = sorted(orig_failed_cases - patch_failed_cases)
            new_failing = sorted(patch_failed_cases - orig_failed_cases)
            still_failing = sorted(patch_failed_cases & orig_failed_cases)
            failing_tests = sorted(patch_failed_cases) or _extract_failing_test_names(patch_tb)

            same_fail_set = (orig_failed_cases == patch_failed_cases)
            same_sig = (orig_sig == patch_sig)
            if same_fail_set and same_sig:
                failure_cmp = "identical_failure"
                cmp_reason = (
                    f"Both original and patched failed identically on "
                    f"{', '.join(failing_tests) or 'generated test(s)'} ({patch_sig or 'identical failure'})."
                )
            else:
                failure_cmp = "differing_failures"
                parts: list[str] = []
                if fixed_tests:
                    parts.append(f"fixed={fixed_tests}")
                if still_failing:
                    parts.append(f"still_failing={still_failing}")
                if new_failing:
                    parts.append(f"new_failing={new_failing}")
                if orig_sig != patch_sig:
                    parts.append(f"orig_error='{orig_sig}' vs patch_error='{patch_sig}'")
                cmp_reason = "Patched run differs in failing tests: " + "; ".join(parts) + "."

            if _function_flagged_by_detect(func_name, bug_context):
                insufficient_functions.append(func_name)
                feedback_lines.append(
                    f"Fix insufficient for `{func_name}` ({cmp_reason}):\nOriginal failure:\n{orig_tb}\n\nPatched failure:\n{patch_tb}"
                )
                per_func_analysis[func_name] = {
                    "classification": "fix_insufficient",
                    "refinable": False,
                    "failure_comparison": failure_cmp,
                    "failing_tests": failing_tests,
                    "fixed_tests": fixed_tests,
                    "remaining_failing_tests": still_failing,
                    "new_failing_tests": new_failing,
                    "diff_reason": cmp_reason,
                    "reason": cmp_reason,
                }
            else:
                ambiguous_functions.append(func_name)
                per_func_analysis[func_name] = {
                    "classification": "ambiguous_failure",
                    "refinable": False,
                    "failure_comparison": failure_cmp,
                    "failing_tests": failing_tests,
                    "fixed_tests": fixed_tests,
                    "remaining_failing_tests": still_failing,
                    "new_failing_tests": new_failing,
                    "diff_reason": cmp_reason,
                    "reason": f"{cmp_reason} `{func_name}` was not flagged by detect; no external oracle.",
                }
        else:
            has_sandbox_error = True
            per_func_analysis[func_name] = {
                "classification": "sandbox_error",
                "refinable": False,
                "reason": "Incomplete container execution across original/patched runs.",
            }

    total_funcs = len(per_function)
    both_ran = bool(
        sandbox_results_original.get("executed_in_container")
        and sandbox_results_patched.get("executed_in_container")
    )

    if has_timeout:
        classification = "timeout"
        fix_status = "unverified"
        loop_target = None
        summary = "Docker sandbox execution timed out; container was terminated and cleaned up."
    elif has_sandbox_error and not both_ran:
        classification = "sandbox_error"
        fix_status = "unverified"
        loop_target = None
        summary = "Docker sandbox execution failed before completing original and patched runs."
    elif dep_unavail_functions:
        classification = "dependency_unavailable"
        fix_status = "unverified"
        loop_target = None
        mods_text = ", ".join(missing_modules) if missing_modules else "external dependency"
        summary = f"Dependency not available in sandbox ({mods_text}) for {', '.join(dep_unavail_functions)}."
    elif refinable_functions:
        classification = "broken_test"
        fix_status = "unverified"
        loop_target = "generate_tests"
        summary = f"Generated test has syntax/import/signature error for {', '.join(refinable_functions)}."
    elif regression_functions:
        classification = "fix_regression"
        fix_status = "rejected"
        loop_target = "detect"
        summary = f"Patched code introduced a test regression in {', '.join(regression_functions)}."
    elif insufficient_functions:
        classification = "fix_insufficient"
        fix_status = "unverified"
        loop_target = "detect"
        detail_msgs = " ".join(
            str(per_func_analysis[fn].get("diff_reason") or per_func_analysis[fn].get("reason") or "")
            for fn in insufficient_functions
        ).strip()
        summary = f"Patch did not resolve failing tests for {', '.join(insufficient_functions)}. {detail_msgs}".strip()
    elif ambiguous_functions:
        classification = "ambiguous_failure"
        fix_status = "unverified"
        loop_target = None
        detail_msgs = " ".join(
            str(per_func_analysis[fn].get("reason") or "")
            for fn in ambiguous_functions
        ).strip()
        summary = detail_msgs or f"Original and patched both failed for {', '.join(ambiguous_functions)} without detect evidence; manual review required."
    elif has_new_high_crit:
        classification = "fix_security_regression"
        fix_status = "rejected"
        loop_target = None
        summary = "Patch introduced new HIGH/CRITICAL security finding(s) and cannot be marked verified."
    elif has_gen_error or has_sandbox_error:
        classification = "generation_error" if has_gen_error else "sandbox_error"
        fix_status = "unverified"
        loop_target = None
        summary = "Test generation or sandbox execution encountered errors."
    elif verified_functions and both_ran and (sandbox_results_patched.get("passed_count", 0) or 0) > 0:
        classification = "fix_verified"
        fix_status = "verified"
        loop_target = None
        summary = (
            f"Fix verified: original failed and patched passed ({sandbox_results_patched.get('passed_count', 0)} test(s)) "
            "inside Docker with no new high/critical security findings."
        )
    elif no_regression_functions and both_ran and (sandbox_results_patched.get("passed_count", 0) or 0) > 0:
        classification = "fix_no_regression"
        fix_status = "no_regression"
        loop_target = None
        summary = "Both original and patched code passed tests (no regression detected; bug was not reproduced by tests)."
    else:
        classification = "sandbox_error"
        fix_status = "unverified"
        loop_target = None
        summary = "Unable to verify fix across Docker container runs."

    return {
        "verdict": classification,
        "classification": classification,
        "failure_classification": classification,
        "fix_status": fix_status,
        "loop_target": loop_target,
        "repair_feedback": "\n\n".join(feedback_lines) if feedback_lines else None,
        "per_function": per_func_analysis,
        "refinable_functions": refinable_functions,
        "dependency_unavailable_functions": dep_unavail_functions,
        "missing_modules": missing_modules,
        "possible_bug_functions": insufficient_functions or regression_functions,
        "ambiguous_functions": ambiguous_functions,
        "passed_functions": len(verified_functions) + len(no_regression_functions),
        "total_functions": total_funcs,
        "requires_manual_review": fix_status not in ("verified", "no_regression"),
        "summary": summary,
    }


def analyze_and_generate(filepath: str, max_attempts: int = 3) -> dict:
    """
    Standalone entry point used by `/api/v1/tests/generate`.
    Extracts functions from file, generates pytest tests, executes them in the
    Docker sandbox, and refines failing tests up to `max_attempts` (stopping
    immediately on sandbox/Docker errors, generation failures, or timeouts).
    """
    from src.llm.gateway import get_llm_gateway

    gateway = get_llm_gateway()
    gen_state = generate_test_suite_for_file(filepath)
    if gen_state["status"] in ("ERROR", "SKIPPED") and not gen_state["per_function"]:
        return {
            "agent_name": "test_generation",
            "summary": gen_state["summary"],
            "details": {
                "filepath": filepath,
                "status": gen_state["status"],
                "function_count": 0,
                "passed_functions": 0,
                "per_function": {},
                "sandbox_results": {},
                "executed_in_container": False,
            },
            "confidence": 1.0 if gen_state["status"] == "SKIPPED" else 0.0,
        }

    per_function_results: dict[str, str] = {}
    sandbox_results: dict[str, dict[str, Any]] = {}
    generation_errors = dict(gen_state.get("generation_errors") or {})
    function_code = gen_state.get("function_code") or {}
    passed_funcs = 0

    for func_name, initial_tests in gen_state["per_function"].items():
        if func_name in generation_errors:
            err = generation_errors[func_name]
            per_function_results[func_name] = initial_tests
            sandbox_results[func_name] = {
                "status": "ERROR",
                "exit_code": -1,
                "passed_count": 0,
                "failed_count": 0,
                "duration": 0.0,
                "stdout": "",
                "stderr": err,
                "error_traceback": err,
                "executed_in_container": False,
                "attempts": 1,
            }
            continue

        attempt = 1
        current_tests = initial_tests
        sandbox_res = execute_tests_in_sandbox(filepath, current_tests)

        while (
            gateway.enabled
            and sandbox_res.get("status") == "FAILED"
            and sandbox_res.get("executed_in_container")
            and attempt < max_attempts
        ):
            attempt += 1
            traceback_info = (
                sandbox_res.get("error_traceback")
                or sandbox_res.get("stderr")
                or "Test failure"
            )
            current_tests = refine_failing_tests(
                func_code=function_code.get(func_name, ""),
                func_name=func_name,
                failing_test_code=current_tests,
                error_traceback=traceback_info,
            )
            is_valid, err_msg = validate_generated_test_code(current_tests)
            if not is_valid:
                generation_errors[func_name] = err_msg or "Refinement produced invalid test code."
                break
            sandbox_res = execute_tests_in_sandbox(filepath, current_tests)

        sandbox_res["attempts"] = attempt
        sandbox_results[func_name] = sandbox_res
        per_function_results[func_name] = current_tests

        if sandbox_res.get("status") == "PASSED" and sandbox_res.get("executed_in_container"):
            passed_funcs += 1

    total_funcs = len(gen_state["per_function"])
    summary = _format_test_summary(per_function_results, sandbox_results, generation_errors)
    confidence = round(passed_funcs / total_funcs, 2) if total_funcs else 0.0
    gw_status = get_llm_gateway().get_status()
    mode = "llm" if gw_status["status"] == "available" else "deterministic_fallback"
    degraded_reason = gw_status["metrics"].get("last_degraded_reason") if mode != "llm" else None

    return {
        "agent_name": "test_generation",
        "summary": summary,
        "details": {
            "per_function": per_function_results,
            "sandbox_results": sandbox_results,
            "function_count": total_funcs,
            "passed_functions": passed_funcs,
            "filepath": filepath,
            "mode": mode,
            "degraded_reason": degraded_reason,
            "executed_in_container": any(
                bool(r.get("executed_in_container")) for r in sandbox_results.values()
            ),
        },
        "confidence": confidence,
    }


if __name__ == "__main__":
    sample_file = __file__
    result = analyze_and_generate(sample_file)
    print(result["summary"])
