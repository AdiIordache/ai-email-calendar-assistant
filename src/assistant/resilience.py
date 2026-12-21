"""Resilience for the calls to Gmail, Google Calendar and the model API (docs/resilience.md).

Three layers: Temporal retries each failed activity with exponential backoff
(``activity_retry_policy``); a circuit breaker per dependency, its state in PostgreSQL so
every worker shares it, stops a down service from being hammered; a failover model client
answers when the primary model cannot.
"""

from __future__ import annotations

import math
from datetime import timedelta

from temporalio.common import RetryPolicy

from assistant.config import Settings

# ---------------------------------------------------------------------------- retry policy


def activity_retry_policy(settings: Settings) -> RetryPolicy:
    """Exponential backoff from the settings; a ``PermanentError`` is never retried."""
    _validate_retry_settings(settings)
    return RetryPolicy(
        initial_interval=timedelta(seconds=settings.retry_initial_seconds),
        backoff_coefficient=settings.retry_backoff_coefficient,
        maximum_interval=timedelta(seconds=settings.retry_max_interval_seconds),
        maximum_attempts=settings.retry_max_attempts,
        non_retryable_error_types=["PermanentError"],
    )


def retry_schedule(settings: Settings) -> list[float]:
    """The waits in seconds between consecutive attempts of ``activity_retry_policy``."""
    _validate_retry_settings(settings)
    initial = settings.retry_initial_seconds
    coefficient = settings.retry_backoff_coefficient
    cap = settings.retry_max_interval_seconds
    return [min(initial * coefficient**n, cap) for n in range(settings.retry_max_attempts - 1)]


def _validate_retry_settings(settings: Settings) -> None:
    initial = settings.retry_initial_seconds
    _require(math.isfinite(initial) and initial > 0, "RETRY_INITIAL_SECONDS must be positive")
    coefficient = settings.retry_backoff_coefficient
    _require(
        math.isfinite(coefficient) and coefficient >= 1,
        "RETRY_BACKOFF_COEFFICIENT must be at least 1",
    )
    maximum = settings.retry_max_interval_seconds
    _require(
        math.isfinite(maximum) and maximum >= initial,
        "RETRY_MAX_INTERVAL_SECONDS must be at least RETRY_INITIAL_SECONDS",
    )
    _require(settings.retry_max_attempts >= 1, "RETRY_MAX_ATTEMPTS must be at least 1")


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)
