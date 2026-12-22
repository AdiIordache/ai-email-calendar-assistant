"""The one table of Google API errors, checked through both adapters (docs/resilience.md, "Errors
of the Google APIs").

The reasons are the ones Google's public error guides name; none of them was seen from the live
APIs.
"""

from __future__ import annotations

import json
import re
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from typing import Any

import httplib2
import pytest
from google.auth.exceptions import RefreshError
from googleapiclient.errors import HttpError

from assistant.google.calendar import CalendarAdapter
from assistant.google.gmail import GmailAdapter
from assistant.google.transport import RequestNotRepeated
from assistant.ports import EndpointUnavailableError, NotFoundError, PermanentError, TransientError
from tests.unit.google.test_calendar_edge_cases import WINDOW, Service
from tests.unit.google.test_gmail import FakeGmailService, RecordingParser

TRANSIENT = "transient"
ENDPOINT = "endpoint-unavailable"
PERMANENT = "permanent"

type Failing = Callable[[Exception], Awaitable[PermanentError | TransientError]]


async def _gmail_failure(error: Exception) -> PermanentError | TransientError:
    service = FakeGmailService()
    service.respond("getProfile", error)
    with pytest.raises((PermanentError, TransientError)) as caught:
        await GmailAdapter(service, parser=RecordingParser()).get_profile_address()
    return caught.value


async def _calendar_failure(error: Exception) -> PermanentError | TransientError:
    with pytest.raises((PermanentError, TransientError)) as caught:
        await CalendarAdapter(Service(lists=[error])).list_events(*WINDOW)
    return caught.value


@pytest.fixture(params=[_gmail_failure, _calendar_failure], ids=["gmail", "calendar"])
def failure(request: pytest.FixtureRequest) -> Failing:
    """The port error an adapter raises when its Google client raises the given error."""
    adapter: Failing = request.param
    return adapter


def _error(
    status: int,
    *reasons: str,
    details: tuple[str, ...] = (),
    retry_after: str | None = None,
    body: bytes | None = None,
) -> HttpError:
    if body is None:
        error: dict[str, Any] = {"code": status, "message": "error"}
        if reasons:
            error["errors"] = [{"domain": "usageLimits", "reason": r} for r in reasons]
        if details:
            error["details"] = [{"reason": r} for r in details]
        body = json.dumps({"error": error}).encode()
    headers = {} if retry_after is None else {"retry-after": retry_after}
    return HttpError(httplib2.Response({"status": status, **headers}), body)


def _kind(error: BaseException) -> str:
    """The error class the workflow layer tells apart, most specific first."""
    for name, cls in (
        (ENDPOINT, EndpointUnavailableError),
        (TRANSIENT, TransientError),
        ("not-found", NotFoundError),
        (PERMANENT, PermanentError),
    ):
        if isinstance(error, cls):
            return name
    return type(error).__name__


def _id(value: object) -> str:
    if isinstance(value, HttpError):
        found = re.findall(rb'"reason": "(\w+)"', value.content)
        return " ".join([str(value.resp.status), *(reason.decode() for reason in found)])
    return str(value)[:60]


# --------------------------------------------------------------------------- the table


@pytest.mark.parametrize(
    ("error", "kind"),
    [
        # The sign-in is not accepted any more.
        (_error(401), ENDPOINT),
        (_error(401, "authError"), ENDPOINT),
        # An exhausted quota. Google documents these reasons with 403 only.
        (_error(403, "dailyLimitExceeded"), ENDPOINT),
        (_error(403, "quotaExceeded"), ENDPOINT),
        (_error(429, "dailyLimitExceeded"), ENDPOINT),
        (_error(429, "quotaExceeded"), ENDPOINT),
        (_error(403, "userRateLimitExceeded", "dailyLimitExceeded"), ENDPOINT),  # quota wins
        (_error(429, "rateLimitExceeded", "quotaExceeded"), ENDPOINT),
        # The API is not enabled in the Google Cloud project.
        (_error(403, "accessNotConfigured"), ENDPOINT),
        (_error(403, details=("SERVICE_DISABLED",)), ENDPOINT),
        (_error(403, "forbidden", details=("SERVICE_DISABLED",)), ENDPOINT),
        # Rate limits.
        (_error(429), TRANSIENT),
        (_error(429, body=b""), TRANSIENT),
        (_error(429, "rateLimitExceeded"), TRANSIENT),
        (_error(429, "userRateLimitExceeded"), TRANSIENT),
        (_error(403, "rateLimitExceeded"), TRANSIENT),
        (_error(403, "userRateLimitExceeded"), TRANSIENT),
        (_error(403, details=("RATE_LIMIT_EXCEEDED",)), TRANSIENT),
        (_error(403, "forbidden", details=("RATE_LIMIT_EXCEEDED",)), TRANSIENT),
        # Trouble at the server. The reason does not matter here.
        (_error(408), TRANSIENT),
        (_error(500, "backendError"), TRANSIENT),
        (_error(500, body=b"<html>oops</html>"), TRANSIENT),
        (_error(501), TRANSIENT),
        (_error(502), TRANSIENT),
        (_error(503), TRANSIENT),
        (_error(504), TRANSIENT),
        # This request is wrong, or not allowed.
        (_error(400, "invalid"), PERMANENT),
        (_error(403), PERMANENT),
        (_error(403, "forbidden"), PERMANENT),
        (_error(403, "insufficientPermissions"), PERMANENT),
        (_error(403, "requiredAccessLevel"), PERMANENT),
        (_error(403, "domainPolicy"), PERMANENT),
        (_error(403, body=b"<html>Forbidden</html>"), PERMANENT),
        (_error(403, body=b'{"error": "rateLimitExceeded"}'), PERMANENT),
        (_error(403, body=b'{"error": {"errors": "rateLimitExceeded"}}'), PERMANENT),
        (_error(404, "notFound"), PERMANENT),
        (_error(409, "duplicate"), PERMANENT),
        (_error(410, "deleted"), PERMANENT),
        (_error(412, "conditionNotMet"), PERMANENT),
        # The access token could not be renewed.
        (RefreshError("temporarily_unavailable", retryable=True), TRANSIENT),
        (RefreshError("invalid_grant: Token has been expired or revoked."), ENDPOINT),
        (RefreshError("invalid_client: The OAuth client was deleted."), ENDPOINT),
        # The network. (Each adapter's own tests list more of these.)
        (TimeoutError("timed out"), TRANSIENT),
        (RequestNotRepeated("the connection dropped"), TRANSIENT),
    ],
    ids=_id,
)
async def test_an_error_has_the_same_class_from_both_adapters(
    error: Exception, kind: str, failure: Failing
) -> None:
    mapped = await failure(error)

    assert _kind(mapped) == kind
    if isinstance(error, HttpError):
        assert f"HTTP {error.resp.status}" in str(mapped)


# --------------------------------------------------------------------------- Retry-After


@pytest.mark.parametrize(
    "error",
    [
        _error(429, retry_after="30"),
        _error(403, "rateLimitExceeded", retry_after="30"),
        _error(408, retry_after="30"),
        _error(500, retry_after="30"),
        _error(502, retry_after="30"),
        _error(503, retry_after="30"),
        _error(504, retry_after="30"),
        _error(401, retry_after="30"),
        _error(403, "quotaExceeded", retry_after="30"),
        _error(429, "dailyLimitExceeded", retry_after="30"),
        _error(403, "accessNotConfigured", retry_after="30"),
    ],
    ids=_id,
)
async def test_a_stated_wait_is_kept_on_every_error_that_is_tried_again(
    error: Exception, failure: Failing
) -> None:
    mapped = await failure(error)

    assert isinstance(mapped, TransientError)
    assert mapped.retry_after_seconds == 30


@pytest.mark.parametrize(
    ("header", "seconds"),
    [
        (None, None),
        ("0", 0),
        (" 5 ", 5),
        ("86401", 86400),  # at most a day
        ("9" * 20, 86400),
        ("", None),
        ("soon", None),
        ("-5", None),
        # Not in RFC 9110: only whole seconds or a date are.
        ("1.5", None),
        ("+5", None),
        ("1e3", None),
        ("Wed, 21 Oct 2015 07:28:00 GMT", 0),  # long past
        ("Wednesday, 21-Oct-15 07:28:00 GMT", 0),
        ("Wed Oct 21 07:28:00 2015", 0),
    ],
)
async def test_retry_after_is_read_as_rfc_9110_defines_it(
    header: str | None, seconds: float | None, failure: Failing
) -> None:
    mapped = await failure(_error(429, retry_after=header))

    assert isinstance(mapped, TransientError)
    assert mapped.retry_after_seconds == seconds


@pytest.mark.parametrize(
    ("offset", "low", "high"),
    [(timedelta(seconds=90), 60, 90), (timedelta(days=3), 86400, 86400)],
    ids=["in 90 s", "in 3 days (capped)"],
)
async def test_retry_after_as_a_date_is_the_time_until_then(
    offset: timedelta, low: float, high: float, failure: Failing
) -> None:
    when = format_datetime(datetime.now(UTC).replace(microsecond=0) + offset, usegmt=True)

    mapped = await failure(_error(503, retry_after=when))

    assert isinstance(mapped, TransientError)
    assert mapped.retry_after_seconds is not None
    assert low <= mapped.retry_after_seconds <= high


async def test_the_nonstandard_header_in_milliseconds_is_not_read(failure: Failing) -> None:
    error = HttpError(httplib2.Response({"status": 429, "retry-after-ms": "1500"}), b"")

    mapped = await failure(error)

    assert isinstance(mapped, TransientError)
    assert mapped.retry_after_seconds is None


async def test_a_permanent_error_carries_no_wait(failure: Failing) -> None:
    mapped = await failure(_error(400, retry_after="30"))

    assert _kind(mapped) == PERMANENT
    assert not hasattr(mapped, "retry_after_seconds")


# --------------------------------------------------------------------------- what a person must do


@pytest.mark.parametrize(
    ("error", "words"),
    [
        (_error(401), ("HTTP 401", "sign-in must be repeated", "make auth")),
        (
            RefreshError("invalid_grant: Token has been expired or revoked."),
            ("invalid_grant", "sign-in must be repeated", "make auth"),
        ),
        (
            RefreshError("invalid_client: gone", {"error": "invalid_client"}),
            ("invalid_client", "GOOGLE_CLIENT_ID", "make auth"),
        ),
        (_error(403, "dailyLimitExceeded"), ("dailyLimitExceeded", "quota")),
        (_error(403, "accessNotConfigured"), ("accessNotConfigured", "enable the API")),
    ],
    ids=_id,
)
async def test_an_endpoint_error_says_what_is_wrong(
    error: Exception, words: tuple[str, ...], failure: Failing
) -> None:
    message = str(await failure(error))

    assert [word for word in words if word not in message] == []


@pytest.mark.parametrize(
    ("status", "reason"),
    [
        (401, "authError"),
        (403, "dailyLimitExceeded"),
        (429, "quotaExceeded"),
        (403, "accessNotConfigured"),
    ],
)
async def test_an_endpoint_error_repeats_nothing_that_google_wrote(
    status: int, reason: str, failure: Failing
) -> None:
    """Its message goes into the log, the workflow history and the audit entry."""
    planted = "planted words of sophie@fernhill.example"
    error = {
        "message": planted,
        "errors": [{"reason": reason}, {"reason": planted}, {"reason": "r" * 5000}],
        "details": [{"reason": "planted\nline"}],
    }

    mapped = await failure(_error(status, body=json.dumps({"error": error}).encode()))

    assert _kind(mapped) == ENDPOINT
    assert f"HTTP {status} ({reason})" in str(mapped)
    assert "planted" not in str(mapped)
    assert len(str(mapped)) < 300
