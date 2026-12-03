"""
Preflight Check Script (Task 0).
Checks Docker daemon + sandbox image, LLM provider (real minimal completion),
Chroma persist path writability, tree-sitter language packages, and Playwright.
"""
from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.config.settings import get_settings


def check_docker() -> tuple[str, str]:
    try:
        ps = subprocess.run(["docker", "ps"], capture_output=True, text=True, timeout=10)
        if ps.returncode != 0:
            return "FAIL", (ps.stderr or ps.stdout or "docker ps failed").strip().splitlines()[0]
        img = get_settings().sandbox_image
        run = subprocess.run(
            ["docker", "run", "--rm", "--network", "none", img, "python", "-c", "print('ok')"],
            capture_output=True,
            text=True,
            timeout=20,
        )
        if run.returncode != 0:
            return "FAIL", f"docker ps ok, but sandbox image '{img}' run failed: {(run.stderr or run.stdout).strip()[:120]}"
        return "PASS", f"docker ps & trivial container run ok ({img})"
    except Exception as err:
        return "FAIL", str(err)[:160]


def check_llm() -> tuple[str, str]:
    import requests

    settings = get_settings()
    groq_key = (os.getenv("GROQ_API_KEY") or settings.groq_api_key or "").strip()
    if groq_key:
        try:
            r = requests.post(
                settings.groq_api_url,
                headers={"Authorization": f"Bearer {groq_key}", "Content-Type": "application/json"},
                json={"model": settings.groq_model, "messages": [{"role": "user", "content": "Say ok"}], "max_tokens": 5},
                timeout=10,
            )
            if r.status_code == 200:
                return "PASS", f"Groq completion ok ({settings.groq_model})"
            return "FAIL", f"Groq HTTP {r.status_code}: {r.text[:120]}"
        except Exception as err:
            return "FAIL", f"Groq error: {err}"

    try:
        r = requests.post(
            f"{settings.ollama_base_url.rstrip('/')}/api/chat",
            json={"model": settings.ollama_model, "messages": [{"role": "user", "content": "Say ok"}], "stream": False},
            timeout=5,
        )
        if r.status_code == 200:
            return "PASS", f"Ollama completion ok ({settings.ollama_model})"
        return "FAIL", f"Ollama HTTP {r.status_code}: {r.text[:120]}"
    except Exception as err:
        return "FAIL", f"No GROQ_API_KEY and Ollama unreachable ({settings.ollama_base_url}): {type(err).__name__}"


def check_chroma_writable() -> tuple[str, str]:
    p = Path(get_settings().chroma_persist_path)
    try:
        p.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=p, delete=True) as f:
            f.write(b"ok")
        return "PASS", f"Writable: {p.resolve()}"
    except Exception as err:
        return "FAIL", str(err)


def check_tree_sitter() -> tuple[str, str]:
    pkgs = ["tree_sitter_python", "tree_sitter_javascript", "tree_sitter_typescript", "tree_sitter_java", "tree_sitter_go"]
    missing = [p for p in pkgs if importlib.util.find_spec(p) is None]
    if not missing:
        return "PASS", "All 5 tree_sitter language packages importable"
    return "FAIL", f"Missing: {', '.join(missing)}"


def check_playwright() -> tuple[str, str]:
    if importlib.util.find_spec("playwright") is not None:
        return "PASS", "playwright importable"
    return "FAIL", "playwright not installed"


def main() -> int:
    rows = [
        ("Docker daemon + sandbox run", *check_docker()),
        ("LLM provider (real completion)", *check_llm()),
        ("Chroma persist path writable", *check_chroma_writable()),
        ("Tree-sitter language packages", *check_tree_sitter()),
        ("Playwright", *check_playwright()),
    ]
    print(f"{'Check':<34} | {'Status':<6} | Detail")
    print("-" * 95)
    for name, status, detail in rows:
        print(f"{name:<34} | {status:<6} | {detail}")
    return 0 if all(s == "PASS" for _, s, _ in rows) else 1


if __name__ == "__main__":
    raise SystemExit(main())
