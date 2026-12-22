"""The breaker policy: built from the settings, validated naming the variables."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import pytest

from assistant.config import Settings
from assistant.resilience.rules import BreakerPolicy
from tests.unit.resilience.support import POLICY


def _settings(**values: Any) -> Settings:
    return Settings(_env_file=None, **values)  # type: ignore[call-arg]


def test_the_policy_takes_its_values_from_the_settings() -> None:
    policy = BreakerPolicy.from_settings(_settings(), call_timeout_seconds=60)

    assert policy == BreakerPolicy(
        failure_threshold=5,
        failure_window_seconds=600.0,
        reset_seconds=60.0,
        reset_max_seconds=900.0,
        endpoint_error_reset_seconds=900.0,
        trial_timeout_seconds=135.0,
    )


def test_10_the_default_trial_lease_is_75_s_plus_the_call_timeout() -> None:
    settings = _settings()

    assert (
        BreakerPolicy.from_settings(settings, call_timeout_seconds=30).trial_timeout_seconds == 105
    )
    assert BreakerPolicy.from_settings(settings, call_timeout_seconds=0).trial_timeout_seconds == 75


@pytest.mark.parametrize(
    ("values", "variable"),
    [
        ({"circuit_failure_threshold": 0}, "CIRCUIT_FAILURE_THRESHOLD"),
        ({"circuit_failure_window_seconds": 0.0}, "CIRCUIT_FAILURE_WINDOW_SECONDS"),
        ({"circuit_failure_window_seconds": float("inf")}, "CIRCUIT_FAILURE_WINDOW_SECONDS"),
        ({"circuit_reset_seconds": -1.0}, "CIRCUIT_RESET_SECONDS"),
        ({"circuit_reset_seconds": float("nan")}, "CIRCUIT_RESET_SECONDS"),
        ({"circuit_reset_max_seconds": 30.0}, "CIRCUIT_RESET_MAX_SECONDS"),
        ({"circuit_reset_max_seconds": float("inf")}, "CIRCUIT_RESET_MAX_SECONDS"),
        ({"circuit_endpoint_error_reset_seconds": 0.0}, "CIRCUIT_ENDPOINT_ERROR_RESET_SECONDS"),
    ],
)
def test_invalid_settings_are_rejected_naming_the_variable(
    values: dict[str, Any], variable: str
) -> None:
    with pytest.raises(ValueError, match=variable):
        BreakerPolicy.from_settings(_settings(**values), call_timeout_seconds=60)


@pytest.mark.parametrize("call_timeout", [-75.0, float("inf"), float("nan")])
def test_an_invalid_call_timeout_is_rejected(call_timeout: float) -> None:
    with pytest.raises(ValueError, match="trial"):
        BreakerPolicy.from_settings(_settings(), call_timeout_seconds=call_timeout)


def test_a_policy_built_by_hand_is_validated_too() -> None:
    with pytest.raises(ValueError, match="CIRCUIT_FAILURE_THRESHOLD"):
        replace(POLICY, failure_threshold=0)
    with pytest.raises(ValueError, match="trial"):
        replace(POLICY, trial_timeout_seconds=0)
