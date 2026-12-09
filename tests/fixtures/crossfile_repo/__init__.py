"""Cross-file E2E fixture package."""
from .pricing import apply_discount
from .checkout import calculate_total

__all__ = ["apply_discount", "calculate_total"]
