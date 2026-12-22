"""Production wiring: configuration errors show at start, before anything is opened."""

from __future__ import annotations

import json
import logging
from typing import Any

import pytest

from assistant.ports import PermanentError
from assistant.resilience.rules import CircuitState, TransitionReason
from assistant.workflows.deps import RETRY_JITTER_SECONDS, _retry_jitter, build_deps, log_transition
from tests.builders import make_settings

UNREACHABLE = "postgresql://nobody@127.0.0.1:1/none"
COMPLETE: dict[str, Any] = {
    "database_url": UNREACHABLE,
    "google_client_id": "test-id",
    "google_client_secret": "test-secret",
    "google_refresh_token": "test-refresh",
    "llm_provider": "openai",
    "llm_model": "test-model",
    "openai_api_key": "test-key",
}


@pytest.mark.parametrize(
    ("override", "message"),
    [
        ({"google_refresh_token": ""}, "GOOGLE_REFRESH_TOKEN"),
        ({"openai_api_key": ""}, "OPENAI_API_KEY"),
        ({"llm_fallback_provider": "openai"}, "LLM_FALLBACK_MODEL"),
        ({"retry_initial_seconds": 0}, "RETRY_INITIAL_SECONDS"),
        ({"gmail_address": ""}, "GMAIL_ADDRESS"),
        ({"approval_expiry_hours": 0}, "APPROVAL_EXPIRY_HOURS"),
    ],
)
async def test_a_configuration_error_names_the_variable_before_the_database_is_opened(
    override: dict[str, Any], message: str
) -> None:
    with pytest.raises((PermanentError, ValueError), match=message):
        async with build_deps(make_settings(**(COMPLETE | override))):
            pytest.fail("the dependencies were built")


def test_a_breaker_transition_is_one_json_log_line(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, logger="assistant.workflows.deps"):
        log_transition("llm", CircuitState.CLOSED, CircuitState.OPEN, TransitionReason.THRESHOLD)

    [record] = caplog.records
    assert record.levelno == logging.WARNING
    assert json.loads(record.getMessage()) == {
        "event": "circuit_changed",
        "old": "closed",
        "new": "open",
        "reason": "threshold",
        "dependency": "llm",
    }


def test_a_circuit_only_a_person_can_close_is_logged_as_an_error(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.WARNING, logger="assistant.workflows.deps"):
        log_transition(
            "llm", CircuitState.CLOSED, CircuitState.OPEN, TransitionReason.ENDPOINT_ERROR
        )

    assert caplog.records[0].levelno == logging.ERROR


def test_the_jitter_stays_within_its_bound() -> None:
    assert all(0 <= _retry_jitter() <= RETRY_JITTER_SECONDS for _ in range(100))
