"""Google Calendar adapter (Calendar API v3, events resource) behind ``CalendarPort``.

The googleapiclient resource is synchronous and not thread-safe, so each operation runs
whole in one worker thread while holding one lock: two calls never use it at once, even
when the caller of one of them is cancelled.

Google errors become the port's errors (see ``errors``). Their messages carry the status and
reason only, never the calendar id or the request URL, and the Google error is not chained,
because it holds that URL.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
from collections.abc import Callable
from datetime import UTC, date, datetime, time, tzinfo
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from googleapiclient.errors import HttpError

from assistant.domain.models import BusyEvent, CalendarEvent
from assistant.google.errors import port_error
from assistant.ports import CalendarPort, PermanentError, TransientError

logger = logging.getLogger(__name__)

SEND_UPDATES_VALUES = ("all", "externalOnly", "none")
_EVENT_ID = re.compile(r"[a-v0-9]{5,1024}")
MAX_PAGES = 100  # of one listing; Google puts 250 events on a page by default


def validate_event_id(event_id: str) -> None:
    """Google accepts 5 to 1024 characters from a-v and 0-9 (base32hex) as an event id."""
    if not _EVENT_ID.fullmatch(event_id):
        raise PermanentError(
            f"invalid calendar event id {event_id[:40]!r}: "
            "use 5 to 1024 characters from a-v and 0-9"
        )


def deleted_event_error(event_id: str) -> PermanentError:
    """Google keeps a deleted event's id taken; creating it again would undo the deletion."""
    return PermanentError(f"calendar event {event_id} was deleted and will not be re-created")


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
        """Events overlapping the window; recurring expanded, cancelled and declined left out."""
        _require_aware(start, "start")
        _require_aware(end, "end")
        return await self._run("list events", lambda: self._list_events(start, end))

    async def create_event(self, event: CalendarEvent) -> str:
        """Insert the event under its own id; an event that already has the id is success.

        A deleted event with the id is a ``PermanentError``: it is not created again.
        """
        validate_event_id(event.event_id)
        _require_aware(event.start, "event start")
        _require_aware(event.end, "event end")
        return await self._run("create event", lambda: self._create_event(event))

    async def event_exists(self, event_id: str) -> bool:
        """True when an event with this id exists and is not cancelled (deleted)."""
        validate_event_id(event_id)
        return await self._run("read event", lambda: self._event_exists(event_id))

    async def calendar_timezone(self) -> str | None:
        """The calendar's own time zone name, None when Google gives none. Not in the port.

        Read from an events listing: ``calendars.get`` needs a scope the assistant does not
        ask for.
        """
        return await self._run("read time zone", self._calendar_timezone)

    async def _run[T](self, operation: str, work: Callable[[], T]) -> T:
        """Run ``work`` in a worker thread, alone, and map its failure to a port error."""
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
            # Raised outside the handler, so the Google error is neither cause nor context.
            raise mapped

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
        seen: set[str] = set()
        for _ in range(MAX_PAGES):
            response = self._service.events().list(**query).execute()
            zone = _calendar_zone(response.get("timeZone"))
            for item in response.get("items", []):
                event = _busy_event(item, zone)
                if event is not None:
                    events.append(event)
            token = response.get("nextPageToken")
            if not token:
                return events
            if token in seen:
                raise TransientError("Google Calendar list events failed: repeated page token")
            seen.add(token)
            query["pageToken"] = token
        # A partial list would show busy time as free, so it is an error, not a result.
        raise PermanentError(f"Google Calendar list events failed: more than {MAX_PAGES} pages")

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
        id_taken = False
        try:
            request.execute()
        except HttpError as exc:
            if exc.status_code != 409:
                raise
            id_taken = True
        # Outside the handler, so that the Google error is not chained to the one raised here.
        if id_taken:
            if not self._event_exists(event.event_id):
                raise deleted_event_error(event.event_id)
            logger.info("calendar event %s already exists", event.event_id)
        return event.event_id

    def _event_exists(self, event_id: str) -> bool:
        request = self._service.events().get(
            calendarId=self._calendar_id, eventId=event_id, fields="id,status"
        )
        try:
            item = request.execute()
        except HttpError as exc:
            if exc.status_code in (404, 410):
                return False
            raise
        return bool(item.get("status") != "cancelled")

    def _calendar_timezone(self) -> str | None:
        response = (
            self._service.events()
            .list(calendarId=self._calendar_id, maxResults=1, fields="timeZone")
            .execute()
        )
        name = response.get("timeZone")
        return name if isinstance(name, str) and name else None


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
        if end < start:
            raise ValueError("end before start")
        summary = item.get("summary")
        return BusyEvent(
            start=start,
            end=end,
            summary=summary if isinstance(summary, str) else None,
            transparent=item.get("transparency") == "transparent",
            all_day=all_day,
        )
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        event_id = item.get("id") if isinstance(item, dict) else None
        # The type only: the text can quote the event's title or guests.
        logger.warning("skipping malformed calendar event %s: %s", event_id, type(exc).__name__)
        return None


def _declined_by_owner(item: dict[str, Any]) -> bool:
    """Whether the calendar's owner declined. Unreadable attendees count as not declined: the
    event stays busy."""
    attendees = item.get("attendees")
    return isinstance(attendees, list) and any(
        isinstance(attendee, dict)
        and attendee.get("self") is True
        and attendee.get("responseStatus") == "declined"
        for attendee in attendees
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


def _map_error(operation: str, exc: Exception) -> PermanentError | TransientError | None:
    """``port_error`` for a calendar call, without Google's words: they may name the calendar,
    a guest or the title of an event."""
    return port_error(exc, f"Google Calendar {operation}", quote=False)


# --------------------------------------------------------------------------- helpers


def _rfc3339_utc(value: datetime) -> str:
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _require_aware(value: datetime, name: str) -> None:
    if value.utcoffset() is None:
        raise PermanentError(f"{name} must be timezone-aware")
