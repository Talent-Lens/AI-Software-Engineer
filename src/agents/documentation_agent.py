"""
Docstring Generator Agent & Context Formatter — Production Enterprise Edition.
Task: TASK-R6 (Docstring Generator Agent & Context Formatter) & TASK-E5 (Docstring Accuracy Verifier)

Inspects AST code chunks for missing documentation and generates language-specific
docstrings (Google-style for Python, JSDoc for JS/TS, JavaDoc for Java, GoDoc for Go).
Supports Groq Cloud API, Ollama local endpoints, and mock LLM testing clients.
"""
from __future__ import annotations

import json
import logging
import os
import re
from pathlib import Path
from typing import Any, Sequence

import requests
from src.indexing.chunker import chunk_file
from src.schema import AgentResponse, Chunk

try:
    from src.agents.docstring_verifier import verify_file_docstrings, audit_and_fix_docstring
except ImportError:
    verify_file_docstrings = None
    audit_and_fix_docstring = None

logger = logging.getLogger("ai_engineer.agents.documentation")


def detect_docstring_style(file_path: str) -> str:
    """
    Detects docstring convention based on file extension.
    Returns: 'google' | 'jsdoc' | 'javadoc' | 'godoc'
    """
    ext = os.path.splitext(file_path)[1].lower()
    if ext == ".py":
        return "google"
    elif ext in (".js", ".jsx", ".ts", ".tsx"):
        return "jsdoc"
    elif ext == ".java":
        return "javadoc"
    elif ext == ".go":
        return "godoc"
    return "google"


def has_docstring(chunk: Chunk) -> bool:
    """
    Determines if a Chunk (function, method, class) already has a docstring or comment header.
    """
    if not chunk or not chunk.code:
        return False

    code = chunk.code.strip()
    style = detect_docstring_style(chunk.file_path or "file.py")

    if style == "google":
        lines = [line.strip() for line in code.splitlines()]
        if len(lines) > 1:
            body_start = "\n".join(lines[1:])
            if body_start.startswith('"""') or body_start.startswith("'''"):
                return True
            if '"""' in body_start[:100] or "'''" in body_start[:100]:
                return True
        return False

    elif style in ("jsdoc", "javadoc"):
        if code.startswith("/**") or "/**" in code[:150]:
            return True
        return False

    elif style == "godoc":
        func_name = chunk.name
        if code.startswith(f"// {func_name}") or f"// {func_name}" in code[:100]:
            return True
        return False

    return False


def identify_undocumented_chunks(chunks: Sequence[Chunk]) -> list[Chunk]:
    """
    Filters a sequence of Chunks down to functions, methods, and classes missing docstrings.
    Prioritizes functions and methods to avoid container overlap.
    """
    func_method_chunks = [
        c for c in chunks if c.type in ("function", "method") and not has_docstring(c)
    ]
    class_chunks = [
        c for c in chunks if c.type in ("class", "struct", "interface") and not has_docstring(c)
    ]

    undocumented = list(func_method_chunks)
    for cls in class_chunks:
        has_child = any(m.parent_name == cls.name for m in func_method_chunks)
        if not has_child:
            undocumented.append(cls)

    return undocumented


def insert_docstring(code: str, docstring: str, style: str = "google", base_indent: int = 0) -> str:
    """
    Inserts a formatted docstring into a raw code snippet cleanly.
    """
    if not code or not docstring:
        return code

    lines = code.splitlines()
    if not lines:
        return code

    clean_docstr = docstring.strip()

    if style == "google":
        def_idx = -1
        indent = " " * (base_indent + 4)
        for idx, line in enumerate(lines):
            if line.strip().startswith(("def ", "class ", "async def ")):
                def_idx = idx
                leading_ws = base_indent + (len(line) - len(line.lstrip()))
                indent = " " * (leading_ws + 4)
                break

        if def_idx != -1 and def_idx < len(lines):
            doc_lines = clean_docstr.splitlines()
            formatted_doc = []
            if not clean_docstr.startswith('"""'):
                formatted_doc.append(f'{indent}"""')
                for d_line in doc_lines:
                    formatted_doc.append(f"{indent}{d_line}" if d_line else "")
                formatted_doc.append(f'{indent}"""')
            else:
                for d_line in doc_lines:
                    formatted_doc.append(f"{indent}{d_line}" if d_line else "")

            return "\n".join(lines[: def_idx + 1] + formatted_doc + lines[def_idx + 1 :])

    elif style in ("jsdoc", "javadoc"):
        leading_ws = len(lines[0]) - len(lines[0].lstrip())
        indent = " " * leading_ws

        doc_lines = clean_docstr.splitlines()
        formatted_doc = []
        if not clean_docstr.startswith("/**"):
            formatted_doc.append(f"{indent}/**")
            for d_line in doc_lines:
                clean_l = d_line.lstrip("* ").strip()
                formatted_doc.append(f"{indent} * {clean_l}" if clean_l else f"{indent} *")
            formatted_doc.append(f"{indent} */")
        else:
            formatted_doc.extend([f"{indent}{d_line}" for d_line in doc_lines])

        return "\n".join(formatted_doc + lines)

    elif style == "godoc":
        leading_ws = len(lines[0]) - len(lines[0].lstrip())
        indent = " " * leading_ws
        doc_lines = clean_docstr.splitlines()
        formatted_doc = []
        for d_line in doc_lines:
            clean_l = d_line.lstrip("/ ").strip()
            formatted_doc.append(f"{indent}// {clean_l}")

        return "\n".join(formatted_doc + lines)

    return code


class MockLLMClient:
    """Mock LLM client for rapid offline unit testing."""

    def generate(self, prompt: str) -> str:
        if "google" in prompt.lower() or "python" in prompt.lower():
            return '"""Auto-generated docstring.\n\nArgs:\n    param: Input description.\nReturns:\n    Result value.\n"""'
        elif "jsdoc" in prompt.lower():
            return "/**\n * Auto-generated JSDoc description.\n * @param {any} param\n * @returns {any}\n */"
        return "Auto-generated documentation summary."


class DocstringAgent:
    """
    Docstring Generator Agent supporting Groq Cloud API, Ollama local server, and Mock clients.
    """

    def __init__(
        self,
        model: str | None = None,
        provider: str = "auto",
        llm_client: Any | None = None,
        timeout: int = 60,
    ) -> None:
        from src.config.settings import get_settings

        settings = get_settings()
        self.model = model or settings.effective_fast_model
        self.provider = provider
        self.llm_client = llm_client
        self.timeout = timeout
        self.groq_api_key = os.environ.get("GROQ_API_KEY", "")

    def _call_llm(self, prompt: str) -> str:
        """Invokes configured LLM backend (Groq fast tier, Ollama, or Mock) via LLMGateway."""
        if self.llm_client is not None:
            if hasattr(self.llm_client, "generate"):
                return self.llm_client.generate(prompt)
            elif callable(self.llm_client):
                return self.llm_client(prompt)

        from src.llm.gateway import LLMErrorCategory, LLMUnavailableError, get_llm_gateway

        gateway = get_llm_gateway()
        if not gateway.enabled:
            raise LLMUnavailableError("LLM disabled via LLM_ENABLED=false", LLMErrorCategory.DISABLED, "none")

        if (self.provider in ("groq", "auto")) and self.groq_api_key and gateway._can_attempt("groq"):
            try:
                from src.agents.llm_client import call_groq_chat, get_default_groq_retry_wait_budget

                content = call_groq_chat(
                    messages=[{"role": "user", "content": prompt}],
                    groq_api_key=self.groq_api_key,
                    requested_max_tokens=700,
                    temperature=0.2,
                    timeout=min(float(self.timeout), gateway.timeout_seconds),
                    max_wait_seconds=get_default_groq_retry_wait_budget(10.0),
                    task_tier="fast",
                )
                if content:
                    gateway._record_success("groq")
                    return content
            except Exception as err:
                gateway._record_failure("groq", LLMErrorCategory.PROVIDER_OUTAGE, type(err).__name__)
                logger.warning("Groq API call failed: %s. Falling back to Gemini/Ollama.", err)

        gemini_key = (os.getenv("GEMINI_API_KEY") or "").strip().strip("'\"")
        if (self.provider in ("gemini", "auto")) and gemini_key and gateway._can_attempt("gemini"):
            try:
                from src.agents.llm_client import call_gemini_chat_with_meta

                gem_content, _ = call_gemini_chat_with_meta(
                    messages=[{"role": "user", "content": prompt}],
                    gemini_api_key=gemini_key,
                    requested_max_tokens=1200,
                    temperature=0.2,
                    timeout=max(float(self.timeout), gateway.timeout_seconds),
                    task_tier="fast",
                )
                if gem_content:
                    gateway._record_success("gemini")
                    return gem_content
            except Exception as err:
                gateway._record_failure("gemini", LLMErrorCategory.PROVIDER_OUTAGE, type(err).__name__)
                logger.warning("Gemini API call failed: %s. Falling back to Ollama.", err)

        if self.provider == "groq" or not gateway._can_attempt("ollama"):
            raise LLMUnavailableError("Configured LLM provider unavailable", LLMErrorCategory.PROVIDER_OUTAGE, "groq")

        try:
            from src.config.settings import get_settings

            ollama_model = get_settings().ollama_model
            resp = requests.post(
                f"{get_settings().ollama_base_url.rstrip('/')}/api/chat",
                json={
                    "model": ollama_model,
                    "messages": [{"role": "user", "content": prompt}],
                    "stream": False,
                },
                timeout=min(float(self.timeout), gateway.timeout_seconds),
            )
            resp.raise_for_status()
            gateway._record_success("ollama")
            return resp.json()["message"]["content"]
        except Exception as err:
            gateway._record_failure("ollama", LLMErrorCategory.PROVIDER_OUTAGE, type(err).__name__)
            logger.error("Ollama API call failed: %s", err)
            raise RuntimeError(f"Failed to query LLM provider: {err}")

    def generate_docstring_for_chunk(self, chunk: Chunk, style: str | None = None) -> str:
        """
        Generates a clean docstring for a single code Chunk.
        """
        target_style = style or detect_docstring_style(chunk.file_path or "code.py")
        prompt = f"""You are an expert AI software engineer. Generate a clear, concise docstring for the following {chunk.type}.

Style Requirement: {target_style.upper()}
Function/Class Name: {chunk.name}
Language File: {chunk.file_path}

Code:
```
{chunk.code}
```

Instructions:
1. Respond ONLY with the docstring text itself.
2. Do not wrap in markdown code blocks.
3. Include parameter types, return descriptions, and any raised exceptions.
"""
        try:
            raw_response = self._call_llm(prompt)
            clean_resp = re.sub(r"^```[a-zA-Z]*\n", "", raw_response.strip())
            clean_resp = re.sub(r"\n```$", "", clean_resp).strip()
            return clean_resp
        except Exception as err:
            from src.llm.fallbacks import deterministic_docstring_fallback
            from src.llm.gateway import LLMUnavailableError, get_llm_gateway

            cat = err.category if isinstance(err, LLMUnavailableError) else "unknown"
            get_llm_gateway().record_fallback("documentation_agent", str(err), cat)
            self._last_degraded_reason = str(err)
            return deterministic_docstring_fallback(chunk, style=target_style)

    def generate_docs_for_file(
        self,
        file_path: str,
        only_missing: bool = True,
        style: str | None = None,
    ) -> AgentResponse:
        """
        Generates docstring explanations for all functions/classes in a file.
        Returns a structured AgentResponse object.
        """
        try:
            chunks = chunk_file(file_path)
            target_chunks = (
                identify_undocumented_chunks(chunks) if only_missing else chunks
            )
            target_chunks = [c for c in target_chunks if c.type in ("function", "method", "class")]

            if not target_chunks:
                return AgentResponse(
                    agent_name="documentation_agent",
                    summary=f"All {len(chunks)} code units in '{file_path}' are already documented.",
                    details={"file_path": file_path, "function_docs": {}, "status": "no_action_needed"},
                    confidence=1.0,
                )

            target_style = style or detect_docstring_style(file_path)
            doc_map: dict[str, str] = {}
            self._last_degraded_reason = None

            for c in target_chunks:
                docstr = self.generate_docstring_for_chunk(c, style=target_style)
                doc_map[c.name] = docstr

            mode = "deterministic_fallback" if self._last_degraded_reason else "llm"
            details = {
                "file_path": file_path,
                "style": target_style,
                "function_docs": doc_map,
                "undocumented_count": len(target_chunks),
                "mode": mode,
                "degraded_reason": self._last_degraded_reason,
            }

            if verify_file_docstrings is not None:
                try:
                    v_res = verify_file_docstrings(file_path)
                    details["accuracy_verification"] = v_res.get("details", {})
                except Exception as ve:
                    logger.debug("Docstring accuracy verification skipped: %s", ve)

            return AgentResponse(
                agent_name="documentation_agent",
                summary=f"Generated {len(doc_map)} {target_style.upper()} docstrings for '{file_path}'.",
                details=details,
                confidence=0.95,
            )

        except Exception as err:
            logger.error("Docstring generation failed for '%s': %s", file_path, err)
            return AgentResponse(
                agent_name="documentation_agent",
                summary=f"Failed to generate documentation for '{file_path}': {err}",
                details={"error": str(err)},
                confidence=0.0,
            )

    def auto_document_file(
        self,
        file_path: str,
        output_path: str | None = None,
        only_missing: bool = True,
    ) -> str:
        """
        Reads source file, generates docstrings for missing chunks, and inserts them cleanly into the source code.
        """
        path_obj = Path(file_path)
        if not path_obj.exists():
            raise FileNotFoundError(f"File not found: {file_path}")

        source_code = path_obj.read_text(encoding="utf-8")
        chunks = chunk_file(file_path)
        target_chunks = identify_undocumented_chunks(chunks) if only_missing else chunks
        target_chunks = [c for c in target_chunks if c.type in ("function", "method", "class")]

        if not target_chunks:
            return source_code

        target_style = detect_docstring_style(file_path)
        updated_code = source_code

        sorted_target = sorted(target_chunks, key=lambda c: c.start_line, reverse=True)

        for c in sorted_target:
            docstr = self.generate_docstring_for_chunk(c, style=target_style)
            base_indent = 4 if (c.parent_name or c.type == "method") else 0
            updated_chunk_code = insert_docstring(c.code, docstr, style=target_style, base_indent=base_indent)
            updated_code = updated_code.replace(c.code, updated_chunk_code, 1)

        if output_path:
            Path(output_path).write_text(updated_code, encoding="utf-8")
            logger.info("Saved auto-documented file to '%s'.", output_path)

        return updated_code


def generate_docs(file_path: str, model: str | None = None) -> AgentResponse:
    """
    Backward-compatible entry point for documentation agent.
    """
    agent = DocstringAgent(model=model)
    return agent.generate_docs_for_file(file_path)


__all__ = [
    "DocstringAgent",
    "generate_docs",
    "has_docstring",
    "identify_undocumented_chunks",
    "detect_docstring_style",
    "insert_docstring",
    "MockLLMClient",
]
