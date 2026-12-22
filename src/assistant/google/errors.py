"""Which error of the port a failed call to a Google API becomes: one table for Gmail and Calendar.

The table, with the source of each row, is in docs/resilience.md ("Errors of the Google APIs").
"""

from __future__ import annotations

import http.client
import json
import re
from typing import Any, Final

from google.auth.exceptions import RefreshError, TransportError
from googleapiclient.errors import HttpError
from httplib2.error import ServerNotFoundError  # type: ignore[import-untyped]  # no type hints

from assistant.google.transport import RequestNotRepeated
from assistant.http_errors import retry_after_seconds
from assistant.ports import (
    EndpointProblem,
    EndpointUnavailableError,
    PermanentError,
    TransientError,
)

# Reasons (error.errors[].reason or error.details[].reason) as Google's public error guides name
# them; not verified against the live APIs. A rate limit passes within seconds or minutes.
_RATE_LIMIT_REASONS: Final = frozenset(
    {"rateLimitExceeded", "userRateLimitExceeded", "RATE_LIMIT_EXCEEDED"}
)
# These two fail every request, until the quota resets or a person acts.
_QUOTA_REASONS: Final = frozenset({"dailyLimitExceeded", "quotaExceeded"})
_API_DISABLED_REASONS: Final = frozenset({"accessNotConfigured", "SERVICE_DISABLED"})

# OSError covers TimeoutError, ConnectionError and ssl.SSLError, and also the errors
# googleapiclient re-raises unchanged (ENETUNREACH, EHOSTUNREACH); http.client errors
# (IncompleteRead, BadStatusLine) also reach the caller when httplib2 gives up.
_NETWORK_ERRORS: Final = (
    OSError,
    http.client.HTTPException,
    ServerNotFoundError,
    TransportError,
    RequestNotRepeated,
)
_SIGN_IN_AGAIN: Final = (
    "the Google sign-in must be repeated: run `make auth` and update GOOGLE_REFRESH_TOKEN"
)
_REASON_CODE: Final = re.compile(r"[A-Za-z_]{1,64}")  # anything else is text, not a code
_OAUTH_ERROR_CODE: Final = re.compile(r"[a-z_]{1,40}")
# Retry-After as RFC 9110 defines it: whole seconds, or a date, which starts with a weekday.
_RETRY_AFTER: Final = re.compile(r"[0-9]+|[A-Za-z].*")


class GoogleClientError(PermanentError):
    """A response that retrying cannot fix. Keeps the status for the callers that expect one
    (404 on an expired history cursor, 409 on creating a label that exists)."""

    def __init__(self, message: str, status: int) -> None:
        super().__init__(message)
        self.status = status


def port_error(exc: Exception, call: str, *, quote: bool) -> PermanentError | TransientError | None:
    """The port error for a failed ``call`` ("Gmail messages.send"), or None when ``exc`` is not
    a failure of the API, the sign-in or the network.

    ``quote`` adds Google's or the library's own words to the message, except to that of an
    ``EndpointUnavailableError``. Without it the message holds only the status, the reason codes
    and the class of the exception.
    """
    if isinstance(exc, HttpError):
        return _http_error(exc, call, quote=quote)
    if isinstance(exc, RefreshError):
        if exc.retryable:
            detail = f": {exc}" if quote else ""
            return TransientError(f"{call} failed: could not refresh the access token{detail}")
        # invalid_grant: the refresh token was revoked or has expired; anything else, such as
        # invalid_client, points at the OAuth client. Every request fails until a person acts.
        code = _oauth_error_code(exc)
        hint = (
            "" if code == "invalid_grant" else "check GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET; "
        )
        return EndpointUnavailableError(
            f"{call} failed: Google refused the stored sign-in (OAuth error {code}); "
            f"{hint}{_SIGN_IN_AGAIN}",
            problem=EndpointProblem.AUTHENTICATION,
        )
    if isinstance(exc, _NETWORK_ERRORS):
        detail = repr(exc) if quote else type(exc).__name__
        return TransientError(f"{call} failed: network error: {detail}")
    return None


def _http_error(exc: Any, call: str, *, quote: bool) -> PermanentError | TransientError:
    """The table. A reason that stops every request wins over a rate limit."""
    status = int(exc.resp.status)
    reasons = _error_reasons(exc.content)
    message = f"{call} failed: HTTP {status}"
    if reasons:
        message += f" ({', '.join(sorted(reasons))})"
    wait = _retry_after(exc.resp)

    unavailable = _endpoint_problem(status, reasons)
    if unavailable is not None:
        problem, advice = unavailable
        return EndpointUnavailableError(
            f"{message}; {advice}", problem=problem, retry_after_seconds=wait
        )
    if quote and exc.reason:
        message += f": {exc.reason}"
    rate_limited = status == 429 or (status == 403 and bool(reasons & _RATE_LIMIT_REASONS))
    if rate_limited or status == 408 or status >= 500:
        return TransientError(message, retry_after_seconds=wait)
    return GoogleClientError(message, status)


def _endpoint_problem(status: int, reasons: set[str]) -> tuple[EndpointProblem, str] | None:
    """Why every request to this API fails for now, with the words for the message, or None when
    only this one did."""
    if status == 401:  # google-auth has already refreshed the token and repeated the request
        return EndpointProblem.AUTHENTICATION, _SIGN_IN_AGAIN
    if status in (403, 429) and reasons & _QUOTA_REASONS:
        return EndpointProblem.QUOTA_EXHAUSTED, "the quota is exhausted"
    if status == 403 and reasons & _API_DISABLED_REASONS:
        advice = "enable the API in the Google Cloud project"
        return EndpointProblem.API_NOT_ENABLED, advice
    return None


def _error_reasons(content: bytes) -> set[str]:
    """The ``reason`` values in a Google JSON error body (old ``errors`` and new ``details``)."""
    try:
        body: Any = json.loads(content)
    except ValueError:
        return set()
    error = body.get("error") if isinstance(body, dict) else None
    if not isinstance(error, dict):
        return set()
    reasons: set[str] = set()
    for key in ("errors", "details"):
        entries = error.get(key)
        if isinstance(entries, list):
            reasons.update(
                entry["reason"]
                for entry in entries
                if isinstance(entry, dict)
                and isinstance(entry.get("reason"), str)
                and _REASON_CODE.fullmatch(entry["reason"])
            )
    return reasons


def _retry_after(response: Any) -> float | None:
    """The wait the server asked for, whatever the status."""
    value = str(response.get("retry-after", "")).strip()  # httplib2 lower-cases header names
    return retry_after_seconds({"retry-after": value}) if _RETRY_AFTER.fullmatch(value) else None


def _oauth_error_code(exc: RefreshError) -> str:
    """The OAuth error code of a refused refresh (``invalid_grant``...), and nothing else of
    the response: no description, no token."""
    data = exc.args[1] if len(exc.args) > 1 else None
    code = data.get("error") if isinstance(data, dict) else None
    if not isinstance(code, str) and exc.args and isinstance(exc.args[0], str):
        code = exc.args[0].partition(":")[0].strip()
    if isinstance(code, str) and _OAUTH_ERROR_CODE.fullmatch(code):
        return code
    return "unknown"
