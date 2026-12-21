"""Gmail error mapping for retries, failover and the circuit breaker.

Rate limits are TransientError (with the server's Retry-After), an exhausted daily quota
and a sign-in Google no longer accepts are EndpointUnavailableError (the circuit opens at
once and for longer), every other 4xx is PermanentError. The reason strings are the ones
the public Gmail API error guide names; they are not verified against live Gmail.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from typing import Any

import google_auth_httplib2
import httplib2
import pytest
from google.auth.exceptions import RefreshError
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from googleapiclient.http import HttpMockSequence

from assistant.google.gmail import GmailAdapter
from assistant.ports import EndpointUnavailableError, NotFoundError, PermanentError, TransientError
from tests.unit.google.test_gmail import FakeGmailService, RecordingParser

REFRESH_TOKEN = "qa-refresh-token-value"
CLIENT_SECRET = "qa-client-secret-value"
ACCESS_TOKEN = "qa-access-token-value"


def _error(
    status: int, *, reason: str | None = None, headers: dict[str, str] | None = None
) -> HttpError:
    error: dict[str, Any] = {"code": status, "message": "error"}
    if reason is not None:
        error["errors"] = [{"domain": "usageLimits", "reason": reason, "message": "error"}]
    response = httplib2.Response({"status": status, **(headers or {})})
    return HttpError(response, json.dumps({"error": error}).encode())


def _kind(error: BaseException) -> str:
    """The error class the workflow layer tells apart, most specific first."""
    for name, cls in (
        ("endpoint-unavailable", EndpointUnavailableError),
        ("transient", TransientError),
        ("not-found", NotFoundError),
        ("permanent", PermanentError),
    ):
        if isinstance(error, cls):
            return name
    return type(error).__name__


@pytest.fixture
def service() -> FakeGmailService:
    return FakeGmailService()


@pytest.fixture
def adapter(service: FakeGmailService) -> GmailAdapter:
    return GmailAdapter(service, parser=RecordingParser())


async def _profile_error(service: FakeGmailService, adapter: GmailAdapter, error: Exception) -> Any:
    service.respond("getProfile", error)
    with pytest.raises((PermanentError, TransientError)) as caught:
        await adapter.get_profile_address()
    return caught.value


# --------------------------------------------------------------------------- the table


@pytest.mark.parametrize(
    ("error", "kind"),
    [
        (_error(429), "transient"),
        (_error(429, reason="rateLimitExceeded"), "transient"),
        (_error(403, reason="rateLimitExceeded"), "transient"),
        (_error(403, reason="userRateLimitExceeded"), "transient"),
        (_error(403, reason="dailyLimitExceeded"), "endpoint-unavailable"),
        (_error(403, reason="quotaExceeded"), "endpoint-unavailable"),
        (_error(429, reason="dailyLimitExceeded"), "endpoint-unavailable"),
        (_error(403, reason="insufficientPermissions"), "permanent"),
        (_error(403, reason="forbidden"), "permanent"),
        (_error(403, reason="domainPolicy"), "permanent"),
        (_error(403), "permanent"),
        (_error(401), "endpoint-unavailable"),
        (_error(400), "permanent"),
        (_error(404), "permanent"),
        (_error(408), "transient"),
        (_error(500), "transient"),
        (_error(503), "transient"),
        (RefreshError("temporarily_unavailable", retryable=True), "transient"),
        (RefreshError("invalid_grant: Token has been expired or revoked."), "endpoint-unavailable"),
        (RefreshError("invalid_client: The OAuth client was deleted."), "endpoint-unavailable"),
    ],
    ids=lambda value: repr(value)[:70] if isinstance(value, BaseException) else value,
)
async def test_the_gmail_error_mapping_table(
    error: Exception, kind: str, service: FakeGmailService, adapter: GmailAdapter
) -> None:
    mapped = await _profile_error(service, adapter, error)

    assert _kind(mapped) == kind
    assert mapped.__cause__ is error


async def test_a_quota_reason_wins_over_a_rate_limit_reason(
    service: FakeGmailService, adapter: GmailAdapter
) -> None:
    body = {
        "error": {
            "code": 403,
            "errors": [{"reason": "userRateLimitExceeded"}, {"reason": "dailyLimitExceeded"}],
        }
    }
    error = HttpError(httplib2.Response({"status": 403}), json.dumps(body).encode())

    assert _kind(await _profile_error(service, adapter, error)) == "endpoint-unavailable"


@pytest.mark.parametrize(
    "error",
    [_error(401), RefreshError("invalid_grant: Token has been expired or revoked.")],
    ids=["401 after refresh", "invalid_grant"],
)
async def test_a_sign_in_google_no_longer_accepts_says_to_repeat_it(
    error: Exception, service: FakeGmailService, adapter: GmailAdapter
) -> None:
    mapped = await _profile_error(service, adapter, error)

    assert "sign-in must be repeated" in str(mapped)
    assert "make auth" in str(mapped)


# --------------------------------------------------------------------------- Retry-After


@pytest.mark.parametrize(
    ("error", "seconds"),
    [
        (_error(429, headers={"retry-after": "30"}), 30),
        (_error(403, reason="rateLimitExceeded", headers={"retry-after": "120"}), 120),
        (_error(403, reason="userRateLimitExceeded", headers={"retry-after": " 5 "}), 5),
        (_error(503, headers={"retry-after": "0"}), 0),
        (_error(429, headers={"retry-after": "999999"}), 86400),
        (_error(403, reason="dailyLimitExceeded", headers={"retry-after": "3600"}), 3600),
        (_error(429), None),
        (_error(429, headers={"retry-after": "soon"}), None),
        (_error(429, headers={"retry-after": "-5"}), None),
        (_error(429, headers={"retry-after": "1.5"}), None),
        (_error(429, headers={"retry-after": ""}), None),
    ],
    ids=lambda value: repr(value)[:70] if isinstance(value, BaseException) else str(value),
)
async def test_retry_after_in_seconds_is_passed_on_capped_at_a_day(
    error: Exception, seconds: int | None, service: FakeGmailService, adapter: GmailAdapter
) -> None:
    mapped = await _profile_error(service, adapter, error)

    assert isinstance(mapped, TransientError)
    assert mapped.retry_after_seconds == seconds


@pytest.mark.parametrize(
    ("offset", "low", "high"),
    [
        (timedelta(seconds=90), 80, 90),
        (timedelta(days=3), 86400, 86400),
        (timedelta(seconds=-60), 0, 0),
    ],
    ids=["in 90 s", "in 3 days (capped)", "in the past"],
)
async def test_retry_after_as_an_http_date_is_the_time_until_then(
    offset: timedelta, low: float, high: float, service: FakeGmailService, adapter: GmailAdapter
) -> None:
    when = format_datetime(datetime.now(UTC).replace(microsecond=0) + offset, usegmt=True)

    mapped = await _profile_error(service, adapter, _error(503, headers={"retry-after": when}))

    assert isinstance(mapped, TransientError)
    assert mapped.retry_after_seconds is not None
    assert low <= mapped.retry_after_seconds <= high


async def test_a_permanent_error_carries_no_retry_after(
    service: FakeGmailService, adapter: GmailAdapter
) -> None:
    error = _error(400, headers={"retry-after": "30"})

    mapped = await _profile_error(service, adapter, error)

    assert _kind(mapped) == "permanent"
    assert not hasattr(mapped, "retry_after_seconds")


# --------------------------------------------------------------------------- the real client


def _client(responses: list[tuple[dict[str, str], str]]) -> tuple[GmailAdapter, HttpMockSequence]:
    """The real discovery client and google-auth transport over canned HTTP responses."""
    credentials = Credentials(  # type: ignore[no-untyped-call]
        token=ACCESS_TOKEN,
        refresh_token=REFRESH_TOKEN,
        token_uri="https://oauth2.googleapis.com/token",
        client_id="qa-client-id",
        client_secret=CLIENT_SECRET,
    )
    http = HttpMockSequence(responses)
    authorized = google_auth_httplib2.AuthorizedHttp(credentials, http=http)
    service = build("gmail", "v1", http=authorized, cache_discovery=False, static_discovery=True)
    return GmailAdapter(service, parser=RecordingParser()), http


def _secret_free(error: BaseException) -> None:
    chain = f"{error!s} {error!r} {error.__cause__!s} {error.__cause__!r}"
    for secret in (REFRESH_TOKEN, CLIENT_SECRET, ACCESS_TOKEN, "qa-new-access-token"):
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

    assert _kind(caught.value) == "transient"
    assert caught.value.retry_after_seconds == 17


async def test_a_daily_quota_through_the_real_client_makes_the_endpoint_unavailable() -> None:
    adapter, _ = _client([_api_error(403, "dailyLimitExceeded")])

    with pytest.raises(EndpointUnavailableError):
        await adapter.get_profile_address()


async def test_a_401_after_refreshing_makes_the_endpoint_unavailable_without_secrets() -> None:
    token = (
        {"status": "200"},
        json.dumps({"access_token": "qa-new-access-token", "expires_in": 3600}),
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
