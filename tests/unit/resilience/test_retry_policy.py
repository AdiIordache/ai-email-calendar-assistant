"""The activity retry policy, its time budget and its schedule come from the settings."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest

from assistant.config import Settings
from assistant.resilience.retries import (
    activity_retry_budget,
    activity_retry_policy,
    retry_schedule,
)


def _settings(**values: Any) -> Settings:
    return Settings(_env_file=None, **values)  # type: ignore[call-arg]


def test_policy_takes_every_value_from_the_settings() -> None:
    policy = activity_retry_policy(
        _settings(
            retry_initial_seconds=1.5,
            retry_backoff_coefficient=3.0,
            retry_max_interval_seconds=90.0,
            retry_max_attempts=4,
        )
    )

    assert policy.initial_interval == timedelta(seconds=1.5)
    assert policy.backoff_coefficient == 3.0
    assert policy.maximum_interval == timedelta(seconds=90)
    assert policy.maximum_attempts == 4


def test_policy_never_retries_a_permanent_error() -> None:
    policy = activity_retry_policy(_settings())

    assert policy.non_retryable_error_types == ["PermanentError"]


def test_default_policy_caps_attempts_at_thirty() -> None:
    policy = activity_retry_policy(_settings())

    assert policy.initial_interval == timedelta(seconds=2)
    assert policy.backoff_coefficient == 2.0
    assert policy.maximum_interval == timedelta(seconds=300)
    assert policy.maximum_attempts == 30


def test_the_retry_budget_is_one_hour_by_default() -> None:
    assert activity_retry_budget(_settings()) == timedelta(hours=1)
    assert activity_retry_budget(_settings(retry_budget_seconds=90.5)) == timedelta(seconds=90.5)


def test_default_schedule_doubles_to_the_cap_then_repeats_until_the_hour_is_used() -> None:
    waits = retry_schedule(_settings())

    assert waits == [2.0, 4.0, 8.0, 16.0, 32.0, 64.0, 128.0, 256.0] + [300.0] * 10
    assert sum(waits) == 3510.0  # one more 300 s wait would pass the 3600 s budget


def test_schedule_stops_at_the_attempt_cap_when_it_comes_first() -> None:
    settings = _settings(retry_max_attempts=4)

    assert retry_schedule(settings) == [2.0, 4.0, 8.0]


def test_schedule_waits_are_capped_at_the_maximum_interval() -> None:
    settings = _settings(
        retry_initial_seconds=10.0,
        retry_backoff_coefficient=3.0,
        retry_max_interval_seconds=100.0,
        retry_max_attempts=5,
    )

    assert retry_schedule(settings) == [10.0, 30.0, 90.0, 100.0]


def test_a_wait_that_ends_exactly_at_the_budget_is_kept() -> None:
    settings = _settings(retry_budget_seconds=14.0)

    assert retry_schedule(settings) == [2.0, 4.0, 8.0]


def test_a_coefficient_of_one_gives_equal_waits() -> None:
    settings = _settings(retry_backoff_coefficient=1.0, retry_max_attempts=4)

    assert retry_schedule(settings) == [2.0, 2.0, 2.0]


def test_a_huge_coefficient_does_not_overflow() -> None:
    settings = _settings(retry_backoff_coefficient=1e300, retry_max_attempts=5)

    assert retry_schedule(settings) == [2.0, 300.0, 300.0, 300.0]


def test_a_single_attempt_has_no_waits() -> None:
    settings = _settings(retry_max_attempts=1)

    assert retry_schedule(settings) == []
    assert activity_retry_policy(settings).maximum_attempts == 1


@pytest.mark.parametrize(
    ("values", "variable"),
    [
        ({"retry_initial_seconds": 0.0}, "RETRY_INITIAL_SECONDS"),
        ({"retry_initial_seconds": -1.0}, "RETRY_INITIAL_SECONDS"),
        ({"retry_initial_seconds": float("nan")}, "RETRY_INITIAL_SECONDS"),
        ({"retry_initial_seconds": float("inf")}, "RETRY_INITIAL_SECONDS"),
        ({"retry_backoff_coefficient": 0.5}, "RETRY_BACKOFF_COEFFICIENT"),
        ({"retry_backoff_coefficient": float("inf")}, "RETRY_BACKOFF_COEFFICIENT"),
        ({"retry_max_interval_seconds": 0.0}, "RETRY_MAX_INTERVAL_SECONDS"),
        ({"retry_max_interval_seconds": float("nan")}, "RETRY_MAX_INTERVAL_SECONDS"),
        (
            {"retry_initial_seconds": 10.0, "retry_max_interval_seconds": 5.0},
            "RETRY_MAX_INTERVAL_SECONDS",
        ),
        ({"retry_max_attempts": 0}, "RETRY_MAX_ATTEMPTS"),
        ({"retry_max_attempts": -3}, "RETRY_MAX_ATTEMPTS"),
        ({"retry_budget_seconds": 0.0}, "RETRY_BUDGET_SECONDS"),
        ({"retry_budget_seconds": float("inf")}, "RETRY_BUDGET_SECONDS"),
    ],
)
def test_invalid_values_are_rejected_naming_the_variable(
    values: dict[str, Any], variable: str
) -> None:
    settings = _settings(**values)

    with pytest.raises(ValueError, match=variable):
        activity_retry_policy(settings)
    with pytest.raises(ValueError, match=variable):
        retry_schedule(settings)
    with pytest.raises(ValueError, match=variable):
        activity_retry_budget(settings)
