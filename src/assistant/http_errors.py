"""What an HTTP error response says about waiting, read the same way for every API that shares
these rules: the model providers, Gmail and Google Calendar."""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime

MAX_RETRY_AFTER_SECONDS = 86400.0  # one day


def retry_after_seconds(
    headers: Mapping[str, str], *, now: Callable[[], datetime] = lambda: datetime.now(UTC)
) -> float | None:
    """The wait the server asked for: ``retry-after-ms`` first, then ``retry-after`` in
    seconds or as an HTTP date. Unparsable, negative or non-finite values are ignored; the
    result is capped at one day."""
    millis = _number(headers.get("retry-after-ms"))
    if millis is not None:
        return min(millis / 1000, MAX_RETRY_AFTER_SECONDS)
    raw = headers.get("retry-after")
    if raw is None:
        return None
    seconds = _number(raw)
    if seconds is None:
        when = _http_date(raw)
        if when is None:
            return None
        seconds = max((when - now()).total_seconds(), 0.0)
    return min(seconds, MAX_RETRY_AFTER_SECONDS)


def _number(raw: str | None) -> float | None:
    if raw is None:
        return None
    try:
        value = float(raw.strip())
    except ValueError:
        return None
    return value if math.isfinite(value) and value >= 0 else None


def _http_date(raw: str) -> datetime | None:
    try:
        when = parsedate_to_datetime(raw.strip())
    except (TypeError, ValueError, IndexError, OverflowError):
        return None
    return when if when.tzinfo else when.replace(tzinfo=UTC)
