"""Utility helpers for formatting currency."""
from __future__ import annotations


def format_usd(amount: float) -> str:
    return f"${amount:,.2f}"
