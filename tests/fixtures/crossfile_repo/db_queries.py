"""Database query module with planted SQL injection f-string."""
from __future__ import annotations


def get_user_orders_query(user_id: str) -> str:
    """Build SQL query for user orders (planted SQLi for security audit)."""
    return f"SELECT * FROM orders WHERE user_id = '{user_id}'"
