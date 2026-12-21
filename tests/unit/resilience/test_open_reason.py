"""The short reason for an endpoint error, from the errors the real adapters raise."""

from __future__ import annotations

from typing import Any

import pytest
from google.auth.exceptions import RefreshError

from assistant.google import calendar, gmail
from assistant.llm.errors import BILLING, QUOTA, status_error
from assistant.ports import EndpointUnavailableError
from assistant.resilience import endpoint_problem


@pytest.mark.parametrize(
    ("status", "problem", "expected"),
    [
        (401, None, "endpoint unavailable: authentication"),
        (402, None, "endpoint unavailable: billing"),
        (400, BILLING, "endpoint unavailable: billing"),
        (403, None, "endpoint unavailable: access denied"),
        (404, None, "endpoint unavailable: model or deployment not found"),
        (429, QUOTA, "endpoint unavailable: quota exhausted"),
    ],
)
def test_the_model_adapters_errors(status: int, problem: str | None, expected: str) -> None:
    error = status_error("openai", status, "text of the email", {}, problem=problem)

    assert isinstance(error, EndpointUnavailableError)
    assert endpoint_problem(error) == expected


@pytest.mark.parametrize("map_error", [gmail._map_error, None])
def test_a_refused_google_sign_in(map_error: Any) -> None:
    refused = RefreshError("invalid_grant: revoked", {"error": "invalid_grant"})
    error = map_error(refused, "send") if map_error else calendar._map_error("list", refused)

    assert isinstance(error, EndpointUnavailableError)
    assert endpoint_problem(error) == "endpoint unavailable: authentication"


def test_other_text_is_never_repeated() -> None:
    error = EndpointUnavailableError("whatever the provider wrote")

    assert endpoint_problem(error) == "endpoint unavailable"
