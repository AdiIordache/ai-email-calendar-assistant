"""Gmail errors through the real discovery client and google-auth, over canned HTTP responses:
the headers and the error body reach the mapping (test_errors.py), and no secret reaches the error.
"""

from __future__ import annotations

import json

import google_auth_httplib2
import pytest
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.http import HttpMockSequence

from assistant.google.gmail import GmailAdapter
from assistant.ports import EndpointUnavailableError, TransientError
from tests.unit.google.test_gmail import RecordingParser

REFRESH_TOKEN = "test-refresh-token-value"
CLIENT_SECRET = "test-client-secret-value"
ACCESS_TOKEN = "test-access-token-value"


def _client(responses: list[tuple[dict[str, str], str]]) -> tuple[GmailAdapter, HttpMockSequence]:
    """The real discovery client and google-auth transport over canned HTTP responses."""
    credentials = Credentials(  # type: ignore[no-untyped-call]
        token=ACCESS_TOKEN,
        refresh_token=REFRESH_TOKEN,
        token_uri="https://oauth2.googleapis.com/token",
        client_id="test-client-id",
        client_secret=CLIENT_SECRET,
    )
    http = HttpMockSequence(responses)
    authorized = google_auth_httplib2.AuthorizedHttp(credentials, http=http)
    service = build("gmail", "v1", http=authorized, cache_discovery=False, static_discovery=True)
    return GmailAdapter(service, parser=RecordingParser()), http


def _secret_free(error: BaseException) -> None:
    chain = f"{error!s} {error!r} {error.__cause__!s} {error.__cause__!r}"
    for secret in (REFRESH_TOKEN, CLIENT_SECRET, ACCESS_TOKEN, "test-new-access-token"):
        assert secret not in chain


def _api_error(
    status: int, reason: str, headers: dict[str, str] | None = None
) -> tuple[dict[str, str], str]:
    body = {"error": {"code": status, "errors": [{"reason": reason}], "message": reason}}
    return ({"status": str(status), **(headers or {})}, json.dumps(body))


async def test_the_retry_after_header_reaches_the_error_through_the_real_client() -> None:
    adapter, _ = _client([_api_error(429, "rateLimitExceeded", {"retry-after": "17"})])

    with pytest.raises(TransientError) as caught:
        await adapter.get_profile_address()

    assert not isinstance(caught.value, EndpointUnavailableError)
    assert caught.value.retry_after_seconds == 17


async def test_a_daily_quota_through_the_real_client_makes_the_endpoint_unavailable() -> None:
    adapter, _ = _client([_api_error(403, "dailyLimitExceeded")])

    with pytest.raises(EndpointUnavailableError):
        await adapter.get_profile_address()


async def test_a_401_after_refreshing_makes_the_endpoint_unavailable_without_secrets() -> None:
    token = (
        {"status": "200"},
        json.dumps({"access_token": "test-new-access-token", "expires_in": 3600}),
    )
    unauthorized = _api_error(401, "authError")
    adapter, http = _client([unauthorized, token, unauthorized, token, unauthorized])

    with pytest.raises(EndpointUnavailableError) as caught:
        await adapter.get_profile_address()

    assert "make auth" in str(caught.value)
    _secret_free(caught.value)
    token_posts = [uri for uri, method, _, _ in http.request_sequence if method == "POST"]
    assert token_posts == ["https://oauth2.googleapis.com/token"] * 2  # refreshed, still refused


async def test_a_revoked_refresh_token_makes_the_endpoint_unavailable_without_secrets() -> None:
    revoked = {"error": "invalid_grant", "error_description": "Token has been expired or revoked."}
    unauthorized = _api_error(401, "authError")
    adapter, _ = _client([unauthorized, ({"status": "400"}, json.dumps(revoked))])

    with pytest.raises(EndpointUnavailableError) as caught:
        await adapter.get_profile_address()

    assert "sign-in must be repeated" in str(caught.value)
    assert "invalid_grant" in str(caught.value)
    _secret_free(caught.value)
