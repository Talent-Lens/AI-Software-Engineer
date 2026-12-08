"""Pricing module with an unchecked None return bug when pct == 0."""
from __future__ import annotations


def apply_discount(price: float, discount_pct: float) -> float:
    """Return discounted price. Intended: return `price` unchanged when discount_pct <= 0."""
    if discount_pct <= 0:
        # BUG: returns None instead of float(price), causing TypeError in callers
        return None  # type: ignore[return-value]
    return round(price * (1.0 - discount_pct / 100.0), 2)
