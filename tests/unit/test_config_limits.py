"""Times too long to calculate with are refused at start-up, naming the variable."""

import pytest

from assistant.config import Settings
from assistant.ports import PermanentError
from assistant.resilience.retries import activity_retry_budget, activity_retry_policy
from assistant.store.breakers import MemoryBreakerStore
from assistant.wiring import build_breakers
from assistant.worker.settings import load_settings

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


def test_the_window_of_a_full_sync_is_7_days_by_default_and_1_to_30() -> None:
    assert _settings().full_sync_days == 7
    assert [_settings(full_sync_days=days).full_sync_days for days in ("1", "30")] == [1, 30]


@pytest.mark.parametrize("value", ["0", "31", "-1", "2.5", "a week", ""])
def test_a_bad_window_stops_the_worker_at_start_up_naming_the_variable(
    value: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FULL_SYNC_DAYS", value)
    with pytest.raises(PermanentError, match="FULL_SYNC_DAYS"):
        load_settings()
