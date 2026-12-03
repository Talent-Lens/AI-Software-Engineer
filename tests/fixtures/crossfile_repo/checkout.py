"""Checkout module importing apply_discount from pricing."""
from __future__ import annotations

from .pricing import apply_discount


def calculate_total(subtotal: float, discount_pct: float, tax_rate: float = 0.1) -> float:
    """Calculate final order total after discount and tax."""
    discounted = apply_discount(subtotal, discount_pct)
    return round(discounted * (1.0 + tax_rate), 2)
