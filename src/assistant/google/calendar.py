"""Google Calendar adapter (Calendar API v3, events resource) behind ``CalendarPort``.

The googleapiclient resource is synchronous and not thread-safe, so each operation runs
whole in one worker thread while holding one lock: two calls never use it at once, even
when the caller of one of them is cancelled. Google errors are mapped to
``TransientError`` (worth retrying) or ``PermanentError``; messages carry the status and
reason only, never the calendar id or the request URL.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import ssl
from collections.abc import Callable
from datetime import UTC, date, datetime, time, tzinfo
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httplib2  # type: ignore[import-untyped]
from google.auth import exceptions as auth_exceptions
from googleapiclient.errors import HttpError

from assistant.domain.models import BusyEvent, CalendarEvent
from assistant.ports import CalendarPort, PermanentError, TransientError

logger = logging.getLogger(__name__)

SEND_UPDATES_VALUES = ("all", "externalOnly", "none")
_EVENT_ID = re.compile(r"[a-v0-9]{5,1024}")
_RETRYABLE_STATUSES = frozenset({408, 429})
_RATE_LIMIT_REASONS = frozenset(
    {"rateLimitExceeded", "userRateLimitExceeded", "RATE_LIMIT_EXCEEDED"}
)
_TRANSIENT_ERRORS: tuple[type[BaseException], ...] = (
    TimeoutError,
    ConnectionError,
    ssl.SSLError,
    httplib2.error.ServerNotFoundError,
    auth_exceptions.TransportError,
)


def validate_event_id(event_id: str) -> None:
    """Google accepts 5 to 1024 characters from a-v and 0-9 (base32hex) as an event id."""
    if not _EVENT_ID.fullmatch(event_id):
        raise PermanentError(
            f"invalid calendar event id {event_id[:40]!r}: "
            "use 5 to 1024 characters from a-v and 0-9"
        )


class CalendarAdapter(CalendarPort):
    """``CalendarPort`` on a googleapiclient Calendar v3 resource."""

    def __init__(
        self, service: Any, *, calendar_id: str = "primary", send_updates: str = "all"
    ) -> None:
        if send_updates not in SEND_UPDATES_VALUES:
            raise ValueError(f"send_updates must be one of {', '.join(SEND_UPDATES_VALUES)}")
        self._service = service
        self._calendar_id = calendar_id
        self._send_updates = send_updates
        self._lock = asyncio.Lock()

    async def list_events(self, start: datetime, end: datetime) -> list[BusyEvent]:
        """Events overlapping the window, recurring ones expanded; cancelled and declined
        events left out."""
        _require_aware(start, "start")
        _require_aware(end, "end")
        return await self._run("list events", lambda: self._list_events(start, end))

    async def create_event(self, event: CalendarEvent) -> str:
        """Insert the event under its own id; an event that already has the id is success."""
        validate_event_id(event.event_id)
        _require_aware(event.start, "event start")
        _require_aware(event.end, "event end")
        return await self._run("create event", lambda: self._create_event(event))

    async def _run[T](self, operation: str, work: Callable[[], T]) -> T:
        async with self._lock:
            call = asyncio.ensure_future(asyncio.to_thread(work))
            try:
                return await asyncio.shield(call)
            except asyncio.CancelledError:
                await _wait_for_thread(call)
                raise
            except Exception as exc:
                mapped = _map_error(operation, exc)
                if mapped is None:
                    raise
                raise mapped from exc

    # ----------------------------------------------------------------- in the worker thread

    def _list_events(self, start: datetime, end: datetime) -> list[BusyEvent]:
        query: dict[str, Any] = {
            "calendarId": self._calendar_id,
            "timeMin": _rfc3339_utc(start),
            "timeMax": _rfc3339_utc(end),
            "singleEvents": True,
            "orderBy": "startTime",
        }
        events: list[BusyEvent] = []
        while True:
            response = self._service.events().list(**query).execute()
            zone = _calendar_zone(response.get("timeZone"))
            for item in response.get("items", []):
                event = _busy_event(item, zone)
                if event is not None:
                    events.append(event)
            token = response.get("nextPageToken")
            if not token:
                return events
            query["pageToken"] = token

    def _create_event(self, event: CalendarEvent) -> str:
        body: dict[str, Any] = {
            "id": event.event_id,
            "summary": event.summary,
            "start": {
                "dateTime": event.start.isoformat(timespec="seconds"),
                "timeZone": event.timezone,
            },
            "end": {
                "dateTime": event.end.isoformat(timespec="seconds"),
                "timeZone": event.timezone,
            },
            "attendees": [{"email": address} for address in event.attendees],
        }
        if event.description is not None:
            body["description"] = event.description
        if event.location is not None:
            body["location"] = event.location
        request = self._service.events().insert(
            calendarId=self._calendar_id, body=body, sendUpdates=self._send_updates
        )
        try:
            request.execute()
        except HttpError as exc:
            if _status(exc) != 409:
                raise
            logger.info("calendar event %s already exists", event.event_id)
        return event.event_id


async def _wait_for_thread(call: asyncio.Future[Any]) -> None:
    """Hold on until a cancelled call's thread is done, so the service is never shared."""
    while not call.done():
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.wait([call])
    if not call.cancelled():
        call.exception()  # retrieved here: the caller was cancelled and will not see it


# --------------------------------------------------------------------------- mapping events


def _busy_event(item: Any, zone: tzinfo) -> BusyEvent | None:
    """The event as busy time; None for cancelled, declined or malformed events."""
    try:
        if item.get("status") == "cancelled" or _declined_by_owner(item):
            return None
        start, end, all_day = _event_times(item["start"], item["end"], zone)
        if end.astimezone(UTC) < start.astimezone(UTC):
            raise ValueError("end before start")
        return BusyEvent(
            start=start,
            end=end,
            summary=item.get("summary"),
            transparent=item.get("transparency") == "transparent",
            all_day=all_day,
        )
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        event_id = item.get("id") if isinstance(item, dict) else None
        logger.warning("skipping malformed calendar event %s: %s", event_id, exc)
        return None


def _declined_by_owner(item: dict[str, Any]) -> bool:
    return any(
        attendee.get("self") is True and attendee.get("responseStatus") == "declined"
        for attendee in item.get("attendees", [])
    )


def _event_times(
    start: dict[str, Any], end: dict[str, Any], zone: tzinfo
) -> tuple[datetime, datetime, bool]:
    if "dateTime" in start and "dateTime" in end:
        return _aware(start["dateTime"]), _aware(end["dateTime"]), False
    if "date" in start and "date" in end:
        return _midnight(start["date"], zone), _midnight(end["date"], zone), True
    raise ValueError("start and end are not both timed or both all-day")


def _aware(text: str) -> datetime:
    value = datetime.fromisoformat(text)
    if value.utcoffset() is None:
        raise ValueError("date-time without a UTC offset")
    return value


def _midnight(text: str, zone: tzinfo) -> datetime:
    return datetime.combine(date.fromisoformat(text), time(0), tzinfo=zone)


def _calendar_zone(name: Any) -> tzinfo:
    """The calendar's own zone, which all-day events are read in; UTC when unknown."""
    if isinstance(name, str) and name:
        try:
            return ZoneInfo(name)
        except (ZoneInfoNotFoundError, ValueError):
            logger.warning("unknown calendar time zone %r, reading all-day events in UTC", name)
    return UTC


# --------------------------------------------------------------------------- errors


def _map_error(operation: str, exc: Exception) -> Exception | None:
    """The port error for ``exc``, or None when it is not a known API or transport error."""
    prefix = f"Google Calendar {operation} failed"
    if isinstance(exc, HttpError):
        status = _status(exc)
        reasons = _error_reasons(exc)
        message = f"{prefix}: HTTP {status}"
        if reasons:
            message += f" ({', '.join(sorted(reasons))})"
        rate_limited = status == 403 and bool(reasons & _RATE_LIMIT_REASONS)
        if status in _RETRYABLE_STATUSES or status >= 500 or rate_limited:
            return TransientError(message)
        return PermanentError(message)
    if isinstance(exc, auth_exceptions.RefreshError):
        error_type = TransientError if exc.retryable else PermanentError
        return error_type(f"{prefix}: could not refresh the access token")
    if isinstance(exc, _TRANSIENT_ERRORS):
        return TransientError(f"{prefix}: {type(exc).__name__}")
    return None


def _status(exc: Any) -> int:
    return int(exc.resp.status)


def _error_reasons(exc: Any) -> set[str]:
    """``reason`` values from ``error.errors[]`` and ``error.details[]`` of the JSON body."""
    try:
        body = json.loads(exc.content)
    except (TypeError, ValueError):
        return set()
    error = body.get("error") if isinstance(body, dict) else None
    if not isinstance(error, dict):
        return set()
    reasons: set[str] = set()
    for key in ("errors", "details"):
        entries = error.get(key)
        if isinstance(entries, list):
            reasons |= {
                entry["reason"]
                for entry in entries
                if isinstance(entry, dict) and isinstance(entry.get("reason"), str)
            }
    return reasons


# --------------------------------------------------------------------------- helpers


def _rfc3339_utc(value: datetime) -> str:
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _require_aware(value: datetime, name: str) -> None:
    if value.utcoffset() is None:
        raise PermanentError(f"{name} must be timezone-aware")
