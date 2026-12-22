"""Why a circuit is open after an endpoint error, as it is stored and shown: from the answer of the
provider, through the real adapters, to the text."""

from __future__ import annotations

import json
from typing import Any

import httplib2
import pytest
from google.auth.exceptions import RefreshError
from googleapiclient.errors import HttpError

from assistant.google.errors import port_error
from assistant.llm.errors import status_error
from assistant.ports import EndpointProblem, EndpointUnavailableError
from assistant.resilience.circuit import endpoint_problem

SECRET = "words of the provider"


@pytest.mark.parametrize(
    ("status", "problem", "expected"),
    [
        (401, None, "endpoint unavailable: authentication"),
        (402, None, "endpoint unavailable: billing"),
        (400, EndpointProblem.BILLING, "endpoint unavailable: billing"),
        (403, None, "endpoint unavailable: access denied"),
        (404, None, "endpoint unavailable: model or deployment not found"),
        (400, EndpointProblem.QUOTA_EXHAUSTED, "endpoint unavailable: quota exhausted"),
        (429, EndpointProblem.QUOTA_EXHAUSTED, "endpoint unavailable: quota exhausted"),
    ],
)
def test_a_model_provider_that_needs_a_person(
    status: int, problem: EndpointProblem | None, expected: str
) -> None:
    error = status_error("openai", status, SECRET, {}, problem=problem)

    assert isinstance(error, EndpointUnavailableError)
    assert endpoint_problem(error) == expected


def _answer(status: int, reason: str | None = None) -> HttpError:
    error: dict[str, Any] = {"code": status, "message": SECRET}
    if reason:
        error["errors"] = [{"reason": reason}]
    return HttpError(httplib2.Response({"status": status}), json.dumps({"error": error}).encode())


@pytest.mark.parametrize("quote", [True, False], ids=["gmail", "calendar"])
@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        (_answer(401), "endpoint unavailable: authentication"),
        (_answer(401, "authError"), "endpoint unavailable: authentication"),
        (_answer(403, "dailyLimitExceeded"), "endpoint unavailable: quota exhausted"),
        (_answer(403, "quotaExceeded"), "endpoint unavailable: quota exhausted"),
        (_answer(429, "quotaExceeded"), "endpoint unavailable: quota exhausted"),
        (_answer(403, "accessNotConfigured"), "endpoint unavailable: API not enabled"),
        (_answer(403, "SERVICE_DISABLED"), "endpoint unavailable: API not enabled"),
        (
            RefreshError("invalid_grant: revoked", {"error": "invalid_grant"}),
            "endpoint unavailable: authentication",
        ),
        (
            RefreshError("invalid_client: " + SECRET, {"error": "invalid_client"}),
            "endpoint unavailable: authentication",
        ),
        (RefreshError(SECRET), "endpoint unavailable: authentication"),
    ],
)
def test_a_google_api_that_needs_a_person(answer: Exception, expected: str, quote: bool) -> None:
    error = port_error(answer, "Gmail messages.send", quote=quote)

    assert isinstance(error, EndpointUnavailableError)
    assert endpoint_problem(error) == expected


def test_the_text_of_the_error_is_neither_read_nor_repeated() -> None:
    error = EndpointUnavailableError("HTTP 401: quota, billing, access denied")

    assert endpoint_problem(error) == "endpoint unavailable"
