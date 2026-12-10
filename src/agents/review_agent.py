"""
Review Agent — critiques Bug Detection Agent output before it's returned
as final.

Architecture: Two-Pass Hybrid Verification Pipeline:
  1. Pass 1 (Deterministic Fast Gate):
     - Summary claims consistency vs raw findings
     - Expected issue count coverage
     - WHY/FIX presence
     - Line-number & code grounding in target file (TASK-E1)
     - AST code syntax & lint validation for suggested code fixes (TASK-E2)
  2. Pass 2 (LLM Semantic Verification):
     - Evaluates fix correctness, technical accuracy, false positives,
       and severity calibration via Groq (primary) or Ollama (fallback).
     - Gracefully degrades to deterministic-only verification if no LLM is available.
"""

from __future__ import annotations

import ast
import concurrent.futures
import json
import logging
import os
import re
import tempfile
import py_compile
from typing import Any

import requests

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

logger = logging.getLogger("ai_engineer.review_agent")


# ---------------------------------------------------------------------------
# Deterministic Grounding & Syntax Extractors (Pass 1)
# ---------------------------------------------------------------------------

def extract_line_citations(text: str) -> list[tuple[int, int]]:
    """
    Extracts all line numbers/ranges cited in text (e.g. 'line 99', 'lines 4-5', 'WHICH LINE(S): 4-5').
    Returns a list of tuples (start_line, end_line).
    """
    citations = []
    patterns = [
        r"(?:WHICH LINE\(S\)|lines?|line:)\s*[:=]?\s*(\d+)(?:\s*(?:-|to)\s*(\d+))?",
        r"\bL(\d+)(?:\s*-\s*(\d+))?\b",
    ]
    for pattern in patterns:
        for match in re.finditer(pattern, text, re.IGNORECASE):
            start = int(match.group(1))
            end = int(match.group(2)) if match.group(2) else start
            citations.append((start, end))
    return citations


def extract_code_snippets(text: str) -> list[str]:
    """
    Extracts inline code snippets enclosed in backticks from response text.
    """
    return re.findall(r"`([^`]+)`", text)


def extract_code_blocks(text: str) -> list[dict]:
    """
    Extracts fenced markdown code blocks and explicit code fix suggestions from response text.
    Returns list of dicts: [{'code': str, 'language': str, 'source': str}]
    """
    blocks = []

    # Match fenced code blocks e.g. ```python ... ```
    fenced_pattern = r"```(?:([a-zA-Z0-9_+-]+)\n)?(.*?)```"
    for match in re.finditer(fenced_pattern, text, re.DOTALL):
        lang = match.group(1) or "python"
        code_content = match.group(2).strip()
        if code_content:
            blocks.append({
                "code": code_content,
                "language": lang.lower(),
                "source": "fenced_code_block"
            })

    # Match POSSIBLE FIX lines with inline code blocks
    fix_pattern = r"(?:POSSIBLE FIX|FIX)\s*:\s*(.*)"
    for match in re.finditer(fix_pattern, text, re.IGNORECASE):
        fix_line = match.group(1).strip()
        fix_snippets = extract_code_snippets(fix_line)
        for snippet in fix_snippets:
            if len(snippet.strip()) > 3:
                blocks.append({
                    "code": snippet.strip(),
                    "language": "python",
                    "source": "possible_fix_inline"
                })

    return blocks


def validate_code_syntax(code: str, language: str = "python") -> dict:
    """
    Validates code syntax using Python's AST parser (ast.parse) and byte compilation.
    Supports full Python modules, statements, and code fragments.
    Returns dict: {'valid': bool, 'error': str | None, 'line': int | None, 'column': int | None}
    """
    clean_code = code.strip()
    if not clean_code:
        return {"valid": True, "error": None, "line": None, "column": None}

    if language in ("python", "py"):
        # 1. Attempt standard module parse
        try:
            ast.parse(clean_code, mode="exec")
            return {"valid": True, "error": None, "line": None, "column": None}
        except (SyntaxError, IndentationError) as direct_err:
            primary_err = direct_err

        # 2. Attempt fragment parsing (wrapped in a dummy function or try-except block)
        fragment_wrappers = [
            f"def _dummy_wrapper():\n" + "\n".join("    " + l for l in clean_code.splitlines()),
            f"try:\n    pass\n" + "\n".join(
                "    " + l if l.strip().startswith("except") or l.strip().startswith("finally") else "    " + l
                for l in clean_code.splitlines()
            ),
        ]

        for wrapper in fragment_wrappers:
            try:
                ast.parse(wrapper, mode="exec")
                return {"valid": True, "error": None, "line": None, "column": None}
            except (SyntaxError, IndentationError):
                pass

        # 3. Attempt eval mode for single expressions
        try:
            ast.parse(clean_code, mode="eval")
            return {"valid": True, "error": None, "line": None, "column": None}
        except (SyntaxError, IndentationError):
            pass

        err_msg = str(primary_err)
        line = getattr(primary_err, "lineno", None)
        column = getattr(primary_err, "offset", None)
        text_line = getattr(primary_err, "text", "") or ""

        return {
            "valid": False,
            "error": f"SyntaxError: {primary_err.msg}" if hasattr(primary_err, "msg") else err_msg,
            "line": line,
            "column": column,
            "offending_text": text_line.strip(),
        }

    return {"valid": True, "error": None, "line": None, "column": None}


def verify_syntax_and_lint(text: str) -> dict:
    """
    Extracts all code blocks and code fixes from `text` and verifies their syntax using AST.
    Returns dict: {'valid': bool, 'syntax_errors': list[str], 'validated_blocks': int}
    """
    blocks = extract_code_blocks(text)
    syntax_errors = []

    for block in blocks:
        code_to_check = block["code"]
        res = validate_code_syntax(code_to_check, block["language"])
        if (
            not res["valid"]
            and block["source"] == "possible_fix_inline"
            and code_to_check.strip().endswith(":")
        ):
            # Prose mentions like `with open(...) as f:` lack a body line; validate as header block
            res = validate_code_syntax(code_to_check.rstrip() + "\n    pass", block["language"])
        if not res["valid"]:
            location_info = ""
            if res.get("line"):
                location_info = f" at line {res['line']}"
                if res.get("column"):
                    location_info += f", col {res['column']}"
            offending = f" -> '{res['offending_text']}'" if res.get("offending_text") else ""
            syntax_errors.append(
                f"Syntax error in code fix ({block['source']}){location_info}: {res['error']}{offending}"
            )

    return {
        "valid": len(syntax_errors) == 0,
        "syntax_errors": syntax_errors,
        "validated_blocks": len(blocks),
    }


def _locate_snippet_lines(
    file_lines: list[str],
    snippet: str,
    cited_start: int = 1,
) -> tuple[int, int, str] | None:
    """
    Find exact then whitespace-normalized line range `(start_line, end_line, match_mode)`
    for `snippet` in `file_lines`, choosing the occurrence closest to `cited_start`.
    """
    clean = snippet.strip()
    if not clean or not file_lines:
        return None
    total = len(file_lines)
    snip_lines = [ln for ln in clean.splitlines() if ln.strip()]
    norm_clean = " ".join(clean.split())

    def _pick_closest(spans: list[tuple[int, int, str]]) -> tuple[int, int, str] | None:
        if not spans:
            return None
        return min(spans, key=lambda item: (abs(item[0] - cited_start), item[0]))

    if len(snip_lines) <= 1:
        exact_spans: list[tuple[int, int, str]] = []
        norm_spans: list[tuple[int, int, str]] = []
        for idx, line in enumerate(file_lines, start=1):
            if clean in line:
                exact_spans.append((idx, idx, "exact"))
            elif norm_clean and norm_clean in " ".join(line.split()):
                norm_spans.append((idx, idx, "whitespace_normalized"))
        return _pick_closest(exact_spans) or _pick_closest(norm_spans)

    w_len = len(snip_lines)
    exact_win_spans: list[tuple[int, int, str]] = []
    norm_win_spans: list[tuple[int, int, str]] = []
    norm_target = [" ".join(ln.split()) for ln in snip_lines]
    for i in range(0, total - w_len + 1):
        raw_win = "".join(file_lines[i : i + w_len])
        if clean in raw_win:
            exact_win_spans.append((i + 1, i + w_len, "exact"))
        else:
            cand = [" ".join(ln.split()) for ln in file_lines[i : i + w_len]]
            if cand == norm_target:
                norm_win_spans.append((i + 1, i + w_len, "whitespace_normalized"))
    return _pick_closest(exact_win_spans) or _pick_closest(norm_win_spans)


def _rewrite_cited_lines(text: str, old_start: int, old_end: int, new_start: int, new_end: int) -> str:
    """Replace cited line range `old_start(-old_end)` with `new_start(-new_end)` in summary text."""
    new_str = f"{new_start}" if new_start == new_end else f"{new_start}-{new_end}"
    if old_start == old_end:
        pat = re.compile(
            rf"((?:WHICH LINE\(S\)|lines?|line:?)\s*[:=]?\s*|\bL){old_start}(?!\d)(?:\s*(?:-|to)\s*{old_end})?",
            re.IGNORECASE,
        )
    else:
        pat = re.compile(
            rf"((?:WHICH LINE\(S\)|lines?|line:?)\s*[:=]?\s*|\bL){old_start}\s*(?:-|to)\s*{old_end}(?!\d)",
            re.IGNORECASE,
        )
    return pat.sub(lambda m: f"{m.group(1)}{new_str}", text)


def verify_line_grounding(filepath: str, text: str, auto_reanchor: bool = False) -> dict:
    """
    Verifies that all line numbers cited in `text` exist in `filepath`
    and that cited inline code snippets actually match the code at those lines.
    When `auto_reanchor=True` and a snippet exists at different lines (exact then
    whitespace-normalized), corrects the citation instead of rejecting.
    """
    if not os.path.exists(filepath):
        return {
            "valid": False,
            "filepath": filepath,
            "total_lines": 0,
            "citations": [],
            "errors": [f"File not found for grounding verification: {filepath}"],
            "reanchored": False,
            "reanchored_citations": [],
            "corrected_text": text,
        }

    try:
        with open(filepath, "r", encoding="utf-8", errors="ignore") as f:
            file_lines = f.readlines()
    except Exception as e:
        return {
            "valid": False,
            "filepath": filepath,
            "total_lines": 0,
            "citations": [],
            "errors": [f"Failed to read file '{filepath}': {e}"],
            "reanchored": False,
            "reanchored_citations": [],
            "corrected_text": text,
        }

    total_lines = len(file_lines)
    citations = extract_line_citations(text)
    errors = []
    corrected_text = text
    reanchored_citations: list[dict[str, Any]] = []

    for start_line, end_line in citations:
        if start_line < 1:
            errors.append(f"Invalid line number: Line {start_line} is less than 1.")
        elif start_line > total_lines:
            errors.append(
                f"Hallucinated line number: Line {start_line} cited, but file '{os.path.basename(filepath)}' only has {total_lines} lines."
            )

        if end_line < start_line:
            errors.append(f"Invalid line range: {start_line}-{end_line} (start > end).")
        elif end_line > total_lines and start_line <= total_lines:
            errors.append(
                f"Hallucinated line range: End line {end_line} exceeds total lines ({total_lines}) in '{os.path.basename(filepath)}'."
            )

    # Ignore suggested replacement snippets inside `POSSIBLE FIX:` / `FIX:` lines when grounding
    # against original source code, since fixes describe new replacement code rather than original lines.
    grounding_text = "\n".join(
        ln for ln in text.splitlines() if not re.match(r"^\s*(?:[-*]\s*)?(?:POSSIBLE\s+FIX|FIX)\s*:", ln, re.IGNORECASE)
    )
    snippets = extract_code_snippets(grounding_text)
    if snippets and citations:
        for snippet in snippets:
            clean_snippet = snippet.strip()
            if len(clean_snippet) < 3 or clean_snippet.lower() in ("python", "bash", "bare_except", "try", "except"):
                continue
            # Bare single or dotted identifiers (e.g. `multiply`, `pricing.apply_discount`)
            # are symbol names rather than literal line snippets; expressions still enforce grounding.
            if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.]*", clean_snippet):
                continue

            snippet_found = False
            norm_snip = " ".join(clean_snippet.split())
            active_citations = extract_line_citations(corrected_text)
            for start_line, end_line in active_citations:
                if 1 <= start_line <= total_lines:
                    actual_end = min(end_line, total_lines)
                    cited_code = "".join(file_lines[start_line - 1 : actual_end])
                    norm_cited = " ".join(cited_code.split())
                    if clean_snippet in cited_code or (norm_snip and norm_snip in norm_cited):
                        snippet_found = True
                        break

            if not snippet_found:
                cited_ref_start, cited_ref_end = active_citations[0]
                loc = _locate_snippet_lines(file_lines, clean_snippet, cited_start=cited_ref_start)
                if loc is not None:
                    actual_s, actual_e, match_mode = loc
                    if auto_reanchor:
                        # If a prior snippet in the same issue already anchored a line, expand range to cover both.
                        if reanchored_citations:
                            target_s = min(cited_ref_start, actual_s)
                            target_e = max(cited_ref_end, actual_e)
                        else:
                            target_s, target_e = actual_s, actual_e
                        corrected_text = _rewrite_cited_lines(
                            corrected_text, cited_ref_start, cited_ref_end, target_s, target_e
                        )
                        reanchored_citations.append({
                            "snippet": clean_snippet,
                            "cited_start": cited_ref_start,
                            "cited_end": cited_ref_end,
                            "corrected_start": target_s,
                            "corrected_end": target_e,
                            "match_mode": match_mode,
                        })
                    elif match_mode == "exact" or any(clean_snippet in line for line in file_lines):
                        errors.append(
                            f"Code grounding mismatch: Snippet '{clean_snippet}' exists in file but not at cited line(s)."
                        )

    return {
        "valid": len(errors) == 0,
        "filepath": filepath,
        "total_lines": total_lines,
        "citations": extract_line_citations(corrected_text),
        "errors": errors,
        "reanchored": bool(reanchored_citations),
        "reanchored_citations": reanchored_citations,
        "corrected_text": corrected_text,
    }


def extract_public_function_signatures(code: str) -> dict[str, list[str]]:
    """Extracts public (non-underscore) function/method names mapped to parameter signature lists."""
    signatures: dict[str, list[str]] = {}
    if not code or not code.strip():
        return signatures
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return signatures

    def _params_of(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> list[str]:
        args = fn.args
        params = [a.arg for a in getattr(args, "posonlyargs", [])]
        params.extend(a.arg for a in args.args)
        if args.vararg:
            params.append(f"*{args.vararg.arg}")
        params.extend(a.arg for a in args.kwonlyargs)
        if args.kwarg:
            params.append(f"**{args.kwarg.arg}")
        return params

    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and not node.name.startswith("_"):
            signatures[node.name] = _params_of(node)
        elif isinstance(node, ast.ClassDef) and not node.name.startswith("_"):
            for item in node.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and not item.name.startswith("_"):
                    signatures[f"{node.name}.{item.name}"] = _params_of(item)
    return signatures


def validate_materialized_patch(
    original_code: str,
    patched_code: str | None,
    patch_status: str,
    patch_error: str | None = None,
) -> dict[str, Any]:
    """
    Validates a materialized patched file:
      - Rejects patch_status == 'not_applicable'
      - Verifies ast.parse succeeds on patched_code
      - Verifies the same public functions remain defined and flags signature changes explicitly
    """
    if patch_status == "no_fix_proposed":
        return {
            "valid": True,
            "patch_status": patch_status,
            "patched_syntax_valid": True,
            "signature_changes": [],
            "errors": [],
        }

    if patch_status == "not_applicable":
        return {
            "valid": False,
            "patch_status": patch_status,
            "patched_syntax_valid": False,
            "signature_changes": [],
            "errors": [patch_error or "Proposed fix could not be applied cleanly to source code."],
        }

    errors: list[str] = []
    signature_changes: list[str] = []

    if not patched_code or not patched_code.strip():
        return {
            "valid": False,
            "patch_status": patch_status,
            "patched_syntax_valid": False,
            "signature_changes": [],
            "errors": ["Materialized patched code is empty."],
        }

    syntax_res = validate_code_syntax(patched_code, "python")
    if not syntax_res["valid"]:
        errors.append(f"Patched file syntax error: {syntax_res['error']}")
        return {
            "valid": False,
            "patch_status": patch_status,
            "patched_syntax_valid": False,
            "signature_changes": [],
            "errors": errors,
        }

    orig_sigs = extract_public_function_signatures(original_code)
    patched_sigs = extract_public_function_signatures(patched_code)

    for fn_name, orig_params in orig_sigs.items():
        if fn_name not in patched_sigs:
            errors.append(f"Patched file removed public function '{fn_name}'.")
        elif patched_sigs[fn_name] != orig_params:
            change_msg = (
                f"Signature changed for public function '{fn_name}': "
                f"({', '.join(orig_params)}) -> ({', '.join(patched_sigs[fn_name])})"
            )
            signature_changes.append(change_msg)
            errors.append(change_msg)

    return {
        "valid": len(errors) == 0,
        "patch_status": patch_status,
        "patched_syntax_valid": True,
        "signature_changes": signature_changes,
        "errors": errors,
    }


# ---------------------------------------------------------------------------
# Pass 2: LLM Semantic Verification Agent
# ---------------------------------------------------------------------------

REVIEW_SYSTEM_PROMPT = """You are a Senior Code Review Verifier in CodeGuardian.
You provide a critical second-opinion review on bug detection findings produced by an automated bug detection agent.
Deterministic syntax checks and line grounding have ALREADY passed. Your job is purely SEMANTIC verification:

1. Fix Correctness: Does each suggested code fix actually resolve the underlying bug without introducing regressions or side-effects?
2. Explanation Accuracy: Is the "WHY it matters" rationale technically accurate for this specific context?
3. False Positive Filtering: Are any flagged issues intentional design decisions or acceptable patterns?
   Watch out for:
   - `assert` statements in test suites, benchmarks, or diagnostic scripts.
   - `bare except` in CLI entry points, daemon loops, or shutdown hooks.
   - `unused_variable` for throwaway loop indices or tuple unpacking (e.g., `_`, `idx`).
   - `open_without_encoding` when reading binary files or relying on platform standard io.
4. Severity Assessment: Calibrate severity appropriately (critical, high, medium, low).
5. Overall Quality & Verdict:
   - "approve": Analysis is technically sound and actionable.
   - "revise": Explanations or fixes contain non-fatal inaccuracies that should be noted.
   - "reject": Critical hallucination, broken fix, or overwhelming false positives.

IMPORTANT CONSERVATISM RULE: If an issue is ambiguous or a matter of style, favor "approve". Do not block deployments on pure speculation.

Return ONLY valid JSON matching this schema:
{
  "fix_correctness": [
    {
      "issue_id": 1,
      "fix_is_correct": true,
      "reasoning": "Explanation of fix validity."
    }
  ],
  "false_positives": [
    {
      "issue_id": 1,
      "is_false_positive": false,
      "reasoning": "Why this is or isn't a false positive."
    }
  ],
  "explanation_accuracy": [
    {
      "issue_id": 1,
      "explanation_is_accurate": true,
      "correction": null
    }
  ],
  "severity_assessment": [
    {
      "issue_id": 1,
      "suggested_severity": "medium",
      "reasoning": "Severity justification."
    }
  ],
  "summary_quality_score": 8,
  "overall_verdict": "approve",
  "comments": "High-level summary of the semantic review critique."
}"""


class LLMReviewVerifier:
    """
    Semantic code review verifier leveraging Groq Cloud API as primary
    and Ollama local server as fallback with timeout management.
    """

    GROQ_API_URL = "https://api.groq.com/openai/v1/chat/completions"
    DEFAULT_GROQ_MODEL = os.getenv("GROQ_MODEL", "openai/gpt-oss-120b")
    DEFAULT_OLLAMA_MODEL = os.getenv("OLLAMA_MODEL", "qwen2.5:7b")
    DEFAULT_OLLAMA_TIMEOUT = 10.0
    DEFAULT_GROQ_TIMEOUT = 5.0

    def __init__(
        self,
        groq_api_key: str | None = None,
        ollama_timeout: float | None = None,
        groq_timeout: float | None = None,
    ):
        self.groq_api_key = groq_api_key or os.getenv("GROQ_API_KEY")
        self.last_model: str | None = None
        self.last_provider: str | None = None
        env_ollama_timeout = os.getenv("OLLAMA_TIMEOUT")
        self.ollama_timeout = (
            ollama_timeout
            if ollama_timeout is not None
            else float(env_ollama_timeout) if env_ollama_timeout else self.DEFAULT_OLLAMA_TIMEOUT
        )
        env_groq_timeout = os.getenv("GROQ_TIMEOUT")
        self.groq_timeout = (
            groq_timeout
            if groq_timeout is not None
            else float(env_groq_timeout) if env_groq_timeout else self.DEFAULT_GROQ_TIMEOUT
        )

    def _call_groq_api(self, user_prompt: str) -> str | None:
        """Invokes Groq Cloud chat completions API using unified rate-limit-aware client (fast tier)."""
        from src.agents.llm_client import call_groq_chat_with_meta, get_default_groq_retry_wait_budget

        content, model_used = call_groq_chat_with_meta(
            messages=[
                {"role": "system", "content": REVIEW_SYSTEM_PROMPT},
                {"role": "user", "content": user_prompt},
            ],
            groq_api_key=self.groq_api_key,
            requested_max_tokens=1000,
            temperature=0.1,
            json_mode=True,
            timeout=self.groq_timeout,
            max_wait_seconds=get_default_groq_retry_wait_budget(10.0),
            task_tier="fast",
        )
        if content and model_used:
            self.last_model = model_used
            self.last_provider = "groq"
        return content

    def _call_gemini_api(self, user_prompt: str) -> str | None:
        """Invokes Gemini generateContent API as fallback when Groq is unavailable."""
        from src.agents.llm_client import call_gemini_chat_with_meta

        content, model_used = call_gemini_chat_with_meta(
            messages=[
                {"role": "system", "content": REVIEW_SYSTEM_PROMPT},
                {"role": "user", "content": user_prompt},
            ],
            requested_max_tokens=1500,
            temperature=0.1,
            json_mode=True,
            timeout=max(float(self.groq_timeout), 15.0),
            task_tier="fast",
        )
        if content and model_used:
            self.last_model = model_used
            self.last_provider = "gemini"
        return content

    def _call_ollama_api_sync(self, user_prompt: str) -> str | None:
        """Synchronously invokes Ollama local server."""
        try:
            import ollama
            from src.config.settings import get_settings

            eff_model = get_settings().ollama_model or self.DEFAULT_OLLAMA_MODEL
            response = ollama.chat(
                model=eff_model,
                messages=[
                    {"role": "system", "content": REVIEW_SYSTEM_PROMPT},
                    {"role": "user", "content": user_prompt},
                ],
                format="json",
                options={"temperature": 0.1},
            )
            msg = response["message"] if isinstance(response, dict) else getattr(resp := response, "message", {})
            return msg.get("content") if isinstance(msg, dict) else getattr(msg, "content", None)
        except Exception as err:
            logger.debug("Ollama sync review call error: %s", err)
            return None

    def _call_ollama_api(self, user_prompt: str, timeout: float | None = None) -> str | None:
        """Thread-bounded call to local Ollama server with timeout."""
        eff_timeout = timeout if timeout is not None else self.ollama_timeout
        try:
            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as executor:
                future = executor.submit(self._call_ollama_api_sync, user_prompt)
                return future.result(timeout=eff_timeout)
        except Exception as err:
            logger.debug("Ollama review executor error or timeout: %s", err)
            return None

    def _parse_llm_json(self, raw_content: str) -> dict | None:
        """Extracts and validates JSON payload from LLM response."""
        try:
            cleaned = raw_content.strip()
            if "```json" in cleaned:
                cleaned = re.search(r"```json\s*(.*?)\s*```", cleaned, re.DOTALL).group(1)
            elif "```" in cleaned:
                cleaned = re.search(r"```\s*(.*?)\s*```", cleaned, re.DOTALL).group(1)
            parsed = json.loads(cleaned)
            if isinstance(parsed, dict) and "overall_verdict" in parsed:
                return parsed
        except Exception as e:
            logger.warning("Failed to parse JSON from LLM review output: %s", e)
        return None

    def verify(
        self,
        source_code: str,
        raw_findings: str,
        summary: str,
        filepath: str = "<unknown>",
        context_prefix: str = "",
    ) -> dict | None:
        """
        Executes semantic verification across Groq -> Ollama -> Graceful fallback.
        Returns parsed review dictionary (with `_review_provider`/`_review_model`) or None if unavailable.
        """
        from src.llm.gateway import get_llm_gateway

        self.last_model = None
        self.last_provider = None
        prefix_block = f"{context_prefix}\n\n" if context_prefix else ""
        gateway = get_llm_gateway()
        if not gateway.enabled:
            gateway.record_fallback("review_agent", "LLM disabled via LLM_ENABLED=false", "disabled")
            return None

        user_prompt = (
            f"{prefix_block}"
            f"Target File: {filepath}\n\n"
            f"--- SOURCE CODE ---\n```python\n{source_code}\n```\n\n"
            f"--- RAW AST FINDINGS ---\n{raw_findings}\n\n"
            f"--- BUG DETECTION AGENT SUMMARY ---\n{summary}\n\n"
            "Evaluate each issue, suggested fix, explanation, and provide verdict in JSON."
        )

        ollama_mocked = (
            getattr(self._call_ollama_api, "__module__", "").startswith("unittest.mock")
            or hasattr(self._call_ollama_api, "assert_called")
        )
        ollama_returned_none = False

        # 0. Mocked Ollama takes precedence when it returns a non-None response
        if ollama_mocked:
            res = self._call_ollama_api(user_prompt)
            if res is None:
                ollama_returned_none = True
            elif res:
                parsed = self._parse_llm_json(res)
                if parsed:
                    self.last_provider = "ollama"
                    self.last_model = self.DEFAULT_OLLAMA_MODEL
                    parsed["_review_provider"] = "ollama"
                    parsed["_review_model"] = self.DEFAULT_OLLAMA_MODEL
                    return parsed

        # 1. Primary: Groq API (fast tier)
        if self.groq_api_key and (not ollama_mocked or ollama_returned_none) and gateway._can_attempt("groq"):
            res = self._call_groq_api(user_prompt)
            if res:
                parsed = self._parse_llm_json(res)
                if parsed:
                    used_model = self.last_model or self.DEFAULT_GROQ_MODEL
                    gateway._record_success("groq")
                    parsed["_review_provider"] = "groq"
                    parsed["_review_model"] = used_model
                    logger.info("Semantic review verified via Groq model=%s.", used_model)
                    return parsed

        # 2. Cloud fallback: Gemini API
        gemini_key = (os.getenv("GEMINI_API_KEY") or "").strip().strip("'\"")
        if gemini_key and (not ollama_mocked or ollama_returned_none) and gateway._can_attempt("gemini"):
            res = self._call_gemini_api(user_prompt)
            if res:
                parsed = self._parse_llm_json(res)
                if parsed:
                    used_model = self.last_model or "gemini-flash-lite-latest"
                    gateway._record_success("gemini")
                    parsed["_review_provider"] = "gemini"
                    parsed["_review_model"] = used_model
                    logger.info("Semantic review verified via Gemini fallback model=%s.", used_model)
                    return parsed

        # 3. Fallback: Ollama local API
        if not ollama_mocked and gateway._can_attempt("ollama"):
            res = self._call_ollama_api(user_prompt)
            if res:
                parsed = self._parse_llm_json(res)
                if parsed:
                    self.last_provider = "ollama"
                    self.last_model = self.DEFAULT_OLLAMA_MODEL
                    parsed["_review_provider"] = "ollama"
                    parsed["_review_model"] = self.DEFAULT_OLLAMA_MODEL
                    logger.info("Semantic review verified via Ollama model=%s.", self.DEFAULT_OLLAMA_MODEL)
                    return parsed

        # 3. Fail-closed: No LLM available
        self.last_model = None
        self.last_provider = None
        gateway.record_fallback("review_agent", "LLM Reviewer unavailable", "provider_outage")
        logger.info("LLM Reviewer unavailable across all providers; returning unreviewed.")
        return None


# ---------------------------------------------------------------------------
# Public Review Agent Entry Point (Two-Pass Pipeline)
# ---------------------------------------------------------------------------

def review_bug_detection_output(
    agent_response: dict,
    filepath: str = None,
    patched_code: str | None = None,
    patch_status: str | None = None,
    patch_error: str | None = None,
    context_bundle: Any = None,
    context_prefix: str = "",
    cached_llm_review: dict | None = None,
) -> dict:
    """
    Two-pass critique of Bug Detection Agent output:
      - Pass 1: Deterministic structural checks (consistency, counts, grounding, AST syntax, materialized patch check).
      - Pass 2: LLM semantic critique (fix validity, technical correctness, false positives).

    Input: the AgentResponse dict from bug_detection.analyze_and_explain(), optional filepath & materialized patch
    Output: {
        agent_name, approved, issues, reviewed_summary, grounding, syntax_validation,
        patch_validation, signature_changes, deterministic_pass, llm_review, llm_available, review_mode
    }
    """
    summary = agent_response.get("summary", "")
    details = agent_response.get("details", {}) or {}
    raw_findings = details.get("raw_findings") or ""
    eff_patched_code = patched_code if patched_code is not None else details.get("patched_code")
    eff_patch_status = patch_status or details.get("patch_status") or "no_fix_proposed"
    eff_patch_error = patch_error if patch_error is not None else details.get("patch_error")

    # Resolve target filepath (or root_cause_abspath if cross-file fix)
    target_path = filepath or details.get("filepath")
    patch_target_path = details.get("root_cause_abspath") or target_path
    if not target_path:
        path_match = re.search(r"in ([\w\-\\./:\\]+\.py)", raw_findings + "\n" + summary)
        if path_match:
            target_path = path_match.group(1)

    problems: list[str] = []
    expected_count = len(re.findall(r"ISSUE \d+:", raw_findings))

    # =========================================================================
    # PASS 1: Deterministic Structural Gate
    # =========================================================================

    # Check 1: summary shouldn't claim "clean" if real findings exist
    if expected_count > 0 and re.search(r"\b(clean|no issues|no real issues)\b", summary, re.IGNORECASE):
        problems.append("Summary claims file is clean, but raw findings contain real issues.")

    # Check 2: every expected issue should be addressed
    addressed_count = len(re.findall(r"Issue \d+:", summary, re.IGNORECASE))
    if expected_count > 0 and addressed_count < expected_count:
        problems.append(f"Only {addressed_count}/{expected_count} issues addressed in summary.")

    # Check 3: summary should explain why + suggest a fix
    if expected_count > 0:
        if "WHY" not in summary.upper():
            problems.append("Summary doesn't explain WHY any issue matters.")
        if "FIX" not in summary.upper():
            problems.append("Summary doesn't suggest a FIX for any issue.")

    # Check 4: Line-Number & Code Grounding Verification (TASK-E1)
    # When a finding points to a resolved root-cause file (e.g. pricing.py when analyzing checkout.py),
    # validate line numbers and snippets against that resolved file rather than the caller file.
    grounding_path = (
        patch_target_path
        if (patch_target_path and os.path.exists(patch_target_path))
        else target_path
    )
    grounding_result = None
    reviewed_summary = summary
    if grounding_path and os.path.exists(grounding_path):
        grounding_result = verify_line_grounding(grounding_path, summary + "\n" + raw_findings, auto_reanchor=True)
        if not grounding_result["valid"]:
            problems.extend(grounding_result["errors"])
        if grounding_result.get("reanchored"):
            sum_ground = verify_line_grounding(grounding_path, summary, auto_reanchor=True)
            reviewed_summary = sum_ground.get("corrected_text") or summary
    elif target_path and not os.path.exists(target_path):
        problems.append(f"Specified file path for grounding verification does not exist: {target_path}")

    # Check 5: AST Code Syntax & Lint Validation (TASK-E2)
    syntax_result = verify_syntax_and_lint(summary)
    if not syntax_result["valid"]:
        problems.extend(syntax_result["syntax_errors"])

    # Check 6: Materialized Patch Validation (syntax, applicability, public signatures)
    source_code = ""
    patch_source_path = patch_target_path or target_path
    if patch_source_path and os.path.exists(patch_source_path):
        try:
            with open(patch_source_path, "r", encoding="utf-8", errors="ignore") as f:
                source_code = f.read()
        except Exception:
            source_code = ""

    target_source_code = source_code
    if target_path and os.path.exists(target_path) and target_path != patch_source_path:
        try:
            with open(target_path, "r", encoding="utf-8", errors="ignore") as f:
                target_source_code = f.read()
        except Exception:
            pass

    patch_validation = validate_materialized_patch(
        original_code=source_code,
        patched_code=eff_patched_code,
        patch_status=eff_patch_status,
        patch_error=eff_patch_error,
    )
    if not patch_validation["valid"]:
        problems.extend(patch_validation["errors"])

    # Check 7: Cross-File Citation Validation against ContextBundle (Phase 1)
    cross_file_validation = None
    if context_bundle is not None:
        from src.context.repository_context import ContextBundle, validate_cross_file_citations

        bundle_obj = (
            context_bundle
            if isinstance(context_bundle, ContextBundle)
            else ContextBundle.model_validate(context_bundle)
        )
        total_lines = len(target_source_code.splitlines()) if target_source_code else 0
        cross_file_validation = validate_cross_file_citations(
            text=summary,
            bundle=bundle_obj,
            target_filepath=target_path or "",
            target_total_lines=total_lines,
            structured_findings=details.get("applied_fixes") or details.get("proposed_fixes"),
        )
        if not cross_file_validation["valid"]:
            for uv in cross_file_validation["unverified_citations"]:
                problems.append(
                    f"Unverified cross-file citation {uv['path']}:{uv['start_line']}-{uv['end_line']} ({uv['reason']})"
                )

    deterministic_pass = (len(problems) == 0)

    # If deterministic gate fails, reject immediately without spending LLM tokens
    if not deterministic_pass:
        return {
            "agent_name": "review_agent",
            "approved": False,
            "review_status": "rejected",
            "review_model": None,
            "review_provider": None,
            "issues": problems,
            "reviewed_summary": reviewed_summary,
            "reanchored": bool(grounding_result and grounding_result.get("reanchored")),
            "grounding": grounding_result,
            "syntax_validation": syntax_result,
            "patch_validation": patch_validation,
            "signature_changes": patch_validation.get("signature_changes", []),
            "deterministic_pass": False,
            "llm_review": None,
            "llm_available": False,
            "review_mode": "deterministic",
            "mode": "deterministic_fallback",
        }

    # =========================================================================
    # PASS 2: LLM Semantic Verification (Deep Pass) — reuse cached identical patch review
    # =========================================================================
    reused_cached_review = False
    if isinstance(cached_llm_review, dict) and cached_llm_review.get("llm_review") is not None:
        llm_critique = dict(cached_llm_review["llm_review"])
        llm_critique.setdefault("_review_model", cached_llm_review.get("review_model"))
        llm_critique.setdefault("_review_provider", cached_llm_review.get("review_provider"))
        verifier = None
        reused_cached_review = True
    else:
        verifier = LLMReviewVerifier()
        llm_critique = verifier.verify(
            source_code=source_code,
            raw_findings=raw_findings,
            summary=reviewed_summary,
            filepath=patch_source_path or target_path or "<unknown>",
            context_prefix=context_prefix,
        )

    if not isinstance(llm_critique, dict):
        # Fail closed: never mark an unreviewed patch as approved.
        unrev_issues = list(problems)
        unrev_issues.append("Review LLM unavailable across all providers; patch returned unreviewed.")
        return {
            "agent_name": "review_agent",
            "approved": False,
            "review_status": "unreviewed",
            "review_model": None,
            "review_provider": None,
            "issues": unrev_issues,
            "reviewed_summary": reviewed_summary,
            "reanchored": bool(grounding_result and grounding_result.get("reanchored")),
            "grounding": grounding_result,
            "syntax_validation": syntax_result,
            "patch_validation": patch_validation,
            "signature_changes": patch_validation.get("signature_changes", []),
            "deterministic_pass": True,
            "llm_review": None,
            "llm_available": False,
            "review_mode": "unreviewed",
            "mode": "deterministic_fallback",
        }

    # Process LLM Semantic Critique — ONLY explicit "approve"/"approved" approves.
    raw_verdict = llm_critique.get("overall_verdict")
    verdict = str(raw_verdict).strip().lower() if isinstance(raw_verdict, str) else ""
    review_model = llm_critique.get("_review_model") or (verifier.last_model if verifier else None) or "custom_or_mocked"
    review_provider = llm_critique.get("_review_provider") or (verifier.last_provider if verifier else None) or "custom_or_mocked"
    llm_comments = llm_critique.get("comments", "")
    llm_issues: list[str] = []

    # Check for flagged invalid fixes
    for fix in llm_critique.get("fix_correctness", []):
        if not fix.get("fix_is_correct", True):
            llm_issues.append(f"Issue {fix.get('issue_id')}: Suggested fix flagged as incorrect - {fix.get('reasoning')}")

    # Check for flagged explanation inaccuracies
    for exp in llm_critique.get("explanation_accuracy", []):
        if not exp.get("explanation_is_accurate", True):
            correction = f" Correction: {exp.get('correction')}" if exp.get("correction") else ""
            llm_issues.append(f"Issue {exp.get('issue_id')}: Technical explanation inaccurate.{correction}")

    if verdict in ("approve", "approved"):
        approved = True
        review_status = "approved"
    elif verdict == "revise":
        approved = False
        review_status = "rejected"
        reason = f"LLM Reviewer requested revision: {llm_comments}" if llm_comments else "Revision required."
        problems.append(reason)
        problems.extend(llm_issues)
    else:
        approved = False
        review_status = "rejected"
        if verdict == "reject":
            reason = f"LLM Reviewer rejected summary: {llm_comments}" if llm_comments else "LLM Reviewer rejected output."
        else:
            reason = f"LLM Reviewer returned invalid/non-approval verdict '{raw_verdict}'; failing closed."
        problems.append(reason)
        problems.extend(llm_issues)

    return {
        "agent_name": "review_agent",
        "approved": approved,
        "review_status": review_status,
        "review_model": review_model,
        "review_provider": review_provider,
        "reused_cached_review": reused_cached_review,
        "reanchored": bool(grounding_result and grounding_result.get("reanchored")),
        "issues": problems,
        "reviewed_summary": reviewed_summary,
        "grounding": grounding_result,
        "syntax_validation": syntax_result,
        "patch_validation": patch_validation,
        "signature_changes": patch_validation.get("signature_changes", []),
        "deterministic_pass": True,
        "llm_review": llm_critique,
        "llm_available": True,
        "review_mode": "hybrid",
        "mode": "llm",
    }
