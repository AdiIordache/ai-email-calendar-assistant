"""How often and how long Temporal repeats a failed activity, from the settings."""

from __future__ import annotations

import math
from datetime import timedelta

from temporalio.common import RetryPolicy

from assistant.config import Settings
from assistant.resilience.rules import is_positive, require


def activity_retry_policy(settings: Settings) -> RetryPolicy:
    """Exponential backoff from the settings; a ``PermanentError`` is never retried.

    ``RETRY_MAX_ATTEMPTS`` is only a safety cap: the real limit is the time budget
    (``activity_retry_budget``), which the workflow sets as the schedule-to-close timeout.
    """
    _validate_retry_settings(settings)
    return RetryPolicy(
        initial_interval=timedelta(seconds=settings.retry_initial_seconds),
        backoff_coefficient=settings.retry_backoff_coefficient,
        maximum_interval=timedelta(seconds=settings.retry_max_interval_seconds),
        maximum_attempts=settings.retry_max_attempts,
        non_retryable_error_types=["PermanentError"],
    )


def activity_retry_budget(settings: Settings) -> timedelta:
    """How long one step may keep retrying before it gives up (schedule-to-close)."""
    _validate_retry_settings(settings)
    return timedelta(seconds=settings.retry_budget_seconds)


def retry_schedule(settings: Settings) -> list[float]:
    """The waits in seconds between attempts, until the budget or the attempt cap is reached.

    Attempts are counted as taking no time, so this is the most retries the policy allows.
    """
    _validate_retry_settings(settings)
    waits: list[float] = []
    wait, used = settings.retry_initial_seconds, 0.0
    for _ in range(settings.retry_max_attempts - 1):
        if used + wait > settings.retry_budget_seconds:
            break
        waits.append(wait)
        used += wait
        wait = min(wait * settings.retry_backoff_coefficient, settings.retry_max_interval_seconds)
    return waits


def _validate_retry_settings(settings: Settings) -> None:
    initial = settings.retry_initial_seconds
    require(is_positive(initial), "RETRY_INITIAL_SECONDS must be positive")
    coefficient = settings.retry_backoff_coefficient
    require(
        math.isfinite(coefficient) and coefficient >= 1,
        "RETRY_BACKOFF_COEFFICIENT must be at least 1",
    )
    maximum = settings.retry_max_interval_seconds
    require(
        math.isfinite(maximum) and maximum >= initial,
        "RETRY_MAX_INTERVAL_SECONDS must be at least RETRY_INITIAL_SECONDS",
    )
    require(settings.retry_max_attempts >= 1, "RETRY_MAX_ATTEMPTS must be at least 1")
    require(is_positive(settings.retry_budget_seconds), "RETRY_BUDGET_SECONDS must be positive")
