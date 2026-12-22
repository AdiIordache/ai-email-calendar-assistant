"""Times too long to calculate with are refused at start-up, naming the variable."""

import pytest

from assistant.config import Settings
from assistant.resilience import (
    MemoryBreakerStore,
    activity_retry_budget,
    activity_retry_policy,
    build_breakers,
)

MONTH = 30 * 24 * 3600
TIMES = [
    "retry_initial_seconds",
    "retry_max_interval_seconds",
    "retry_budget_seconds",
    "circuit_failure_window_seconds",
    "circuit_reset_seconds",
    "circuit_reset_max_seconds",
    "circuit_endpoint_error_reset_seconds",
    "llm_timeout_seconds",
]


def _settings(**values: object) -> Settings:
    return Settings(_env_file=None, **values)  # type: ignore[call-arg]


@pytest.mark.parametrize("name", TIMES)
@pytest.mark.parametrize("value", [10**15, MONTH + 1])
def test_a_time_over_thirty_days_is_refused_naming_the_variable(name: str, value: int) -> None:
    with pytest.raises(ValueError, match=f"{name.upper()} must be at most 2592000"):
        _settings(**{name: value})


def test_too_many_attempts_for_the_workflow_engine_are_refused() -> None:
    with pytest.raises(ValueError, match="RETRY_MAX_ATTEMPTS must be at most 1000000"):
        _settings(retry_max_attempts=2**31)


def test_the_largest_times_still_work() -> None:
    settings = _settings(**dict.fromkeys(TIMES, MONTH), retry_max_attempts=1_000_000)

    assert activity_retry_policy(settings).maximum_attempts == 1_000_000
    assert activity_retry_budget(settings).days == 30
    assert len(build_breakers(settings, MemoryBreakerStore())) == 4


def test_at_least_one_automatic_reply_a_day_is_allowed() -> None:
    assert _settings().auto_reply_daily_limit == 10
    with pytest.raises(ValueError, match="auto_reply_daily_limit"):
        _settings(auto_reply_daily_limit=0)


def test_the_notification_limit_has_a_default_and_a_floor() -> None:
    assert _settings().notify_daily_limit == 10
    with pytest.raises(ValueError, match="notify_daily_limit"):
        _settings(notify_daily_limit=0)
