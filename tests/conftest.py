"""Shared pytest fixtures to isolate DB and LLM gateway state across unit tests."""
from __future__ import annotations

import os
import tempfile
from pathlib import Path

import pytest

# Keep local unit test runs isolated from live production Supabase unless opted in
if os.getenv("USE_LIVE_SUPABASE_TESTS", "").strip() != "1":
    _TEST_DB_DIR = Path(tempfile.gettempdir()) / "codeguardian_pytest"
    _TEST_DB_DIR.mkdir(parents=True, exist_ok=True)
    _TEST_SQLITE_URL = f"sqlite:///{(_TEST_DB_DIR / 'pytest_suite.db').as_posix()}"
    os.environ["SUPABASE_DB_URL"] = _TEST_SQLITE_URL
    os.environ["DATABASE_URL"] = _TEST_SQLITE_URL
    os.environ["BENCHMARK_READONLY_DATABASE_URL"] = _TEST_SQLITE_URL

from src.llm.gateway import reset_llm_gateway


@pytest.fixture(autouse=True)
def _reset_llm_gateway_between_tests():
    reset_llm_gateway()
    yield
    reset_llm_gateway()
