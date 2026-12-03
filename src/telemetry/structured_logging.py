"""Structured JSON logging and rate-limit-aware retry helpers."""
from __future__ import annotations

import json
import logging
import random
import time
from datetime import datetime, timezone
from typing import Any, Callable, TypeVar

T = TypeVar("T")


class JsonLogFormatter(logging.Formatter):
    """Formats log records as single-line JSON with optional run_id, job_id, repo_id, file."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
        }
        for field in ("run_id", "job_id", "repo_id", "file"):
            val = getattr(record, field, None)
            if val is not None:
                payload[field] = val
        if record.exc_info:
            payload["exc"] = self.formatException(record.exc_info)
        return json.dumps(payload, default=str)


def retry_with_backoff(
    fn: Callable[[], T],
    max_retries: int = 3,
    base_delay: float = 0.5,
    max_delay: float = 8.0,
    should_retry: Callable[[Exception], bool] | None = None,
) -> T:
    """Execute `fn` with exponential backoff and jitter on transient/rate-limit errors."""
    attempt = 0
    while True:
        try:
            return fn()
        except Exception as err:
            attempt += 1
            if attempt > max_retries or (should_retry is not None and not should_retry(err)):
                raise
            delay = min(max_delay, base_delay * (2 ** (attempt - 1))) + random.uniform(0.0, 0.25)
            time.sleep(delay)
