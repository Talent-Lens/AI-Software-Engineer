"""Shared pytest fixtures to isolate LLM gateway circuit breaker and cache state across tests."""
from __future__ import annotations

import pytest

from src.llm.gateway import reset_llm_gateway


@pytest.fixture(autouse=True)
def _reset_llm_gateway_between_tests():
    reset_llm_gateway()
    yield
    reset_llm_gateway()
