"""
FastAPI Router Package (lazy submodule resolution to minimize startup memory).
"""
from __future__ import annotations

import importlib
from typing import Any

__all__ = [
    "health",
    "analyze",
    "retrieval",
    "eval",
    "agents",
    "feedback",
    "analytics",
    "github",
    "telemetry",
    "chat",
    "benchmark",
    "auth",
]


def __getattr__(name: str) -> Any:
    if name in __all__:
        return importlib.import_module(f"src.api.routers.{name}")
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

