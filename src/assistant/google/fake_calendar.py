"""In-memory ``CalendarPort`` for workflow tests, with failure injection.

Behaves like ``CalendarAdapter``: listing returns events overlapping the window,
creation validates the id and is idempotent by id, an event deleted since is not created
again, and what Google answers with a 400 is a ``PermanentError``. Failures can be injected before a
call changes anything, or after an event was created (a response lost on the way back).
"""

from __future__ import annotations

from collections import deque
from datetime import UTC, datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from assistant.domain.models import BusyEvent, CalendarEvent
from assistant.google.calendar import deleted_event_error, validate_event_id
from assistant.ports import CalendarPort, PermanentError

_METHODS = ("list_events", "create_event", "event_exists")


class FakeCalendar(CalendarPort):
    """A calendar held in memory. ``created`` lists the events created, in order."""

    def __init__(self) -> None:
        self.created: list[CalendarEvent] = []
        self._busy: list[BusyEvent] = []
        self._not_busy: list[BusyEvent] = []  # cancelled or declined: held, never listed
        self._own_busy: dict[str, BusyEvent] = {}  # busy time of created events, by id
        self._deleted: set[str] = set()
        self._failures: dict[str, deque[Exception]] = {name: deque() for name in _METHODS}
        self._after_create: Exception | None = None

    def add_busy(
        self,
        start: datetime,
        end: datetime,
        summary: str | None = None,
        transparent: bool = False,
        all_day: bool = False,
        *,
        cancelled: bool = False,
        declined: bool = False,
    ) -> None:
        """Put an existing event in the calendar. A cancelled event, or one the owner
        declined, is held but not listed as busy, like the real adapter."""
        for value in (start, end):
            if value.utcoffset() is None:
                raise ValueError("busy times must be timezone-aware")
        held = self._not_busy if cancelled or declined else self._busy
        held.append(
            BusyEvent(
                start=start, end=end, summary=summary, transparent=transparent, all_day=all_day
            )
        )

    def delete_event(self, event_id: str) -> None:
        """Delete a created event, as the manager would in the calendar. ``created`` keeps
        it; its busy time is gone and its id stays taken."""
        if event_id not in self._own_busy:
            raise ValueError(f"no event {event_id!r} to delete")
        gone = self._own_busy.pop(event_id)
        self._busy = [event for event in self._busy if event is not gone]
        self._deleted.add(event_id)

    def fail_next(self, method_name: str, error: Exception, times: int = 1) -> None:
        """Make the next ``times`` calls of ``method_name`` raise ``error``, changing nothing."""
        if method_name not in self._failures:
            raise ValueError(f"unknown method {method_name!r}; use one of {', '.join(_METHODS)}")
        if times < 1:
            raise ValueError("times must be at least 1")
        self._failures[method_name].extend([error] * times)

    def fail_after_create(self, error: Exception) -> None:
        """Make the next ``create_event`` create the event and then raise ``error``."""
        self._after_create = error

    async def list_events(self, start: datetime, end: datetime) -> list[BusyEvent]:
        """Copies of the events overlapping the window, sorted by start."""
        self._raise_injected("list_events")
        _require_aware(start, end)
        # Compared in UTC: datetimes sharing a ZoneInfo compare by wall clock, ignoring fold.
        window_start, window_end = _utc(start), _utc(end)
        if window_start >= window_end:
            raise PermanentError("the calendar window must end after it starts")
        overlapping = [
            e for e in self._busy if _utc(e.start) < window_end and window_start < _utc(e.end)
        ]
        overlapping.sort(key=lambda e: _utc(e.start))
        return [e.model_copy() for e in overlapping]

    async def create_event(self, event: CalendarEvent) -> str:
        """Create the event once per id; it becomes busy time."""
        validate_event_id(event.event_id)
        _require_aware(event.start, event.end)
        self._raise_injected("create_event")
        if _utc(event.end) <= _utc(event.start):
            raise PermanentError("the calendar event must end after it starts")
        _require_known_zone(event.timezone)
        if event.event_id in self._deleted:
            raise deleted_event_error(event.event_id)
        if event.event_id not in self._own_busy:
            busy = BusyEvent(start=event.start, end=event.end, summary=event.summary)
            self.created.append(event.model_copy(deep=True))
            self._busy.append(busy)
            self._own_busy[event.event_id] = busy
        if self._after_create is not None:
            error, self._after_create = self._after_create, None
            raise error
        return event.event_id

    async def event_exists(self, event_id: str) -> bool:
        """True when ``create_event`` made the event and it was not deleted since."""
        validate_event_id(event_id)
        self._raise_injected("event_exists")
        return event_id in self._own_busy

    def _raise_injected(self, method_name: str) -> None:
        failures = self._failures[method_name]
        if failures:
            raise failures.popleft()


def _utc(value: datetime) -> datetime:
    return value.astimezone(UTC)


def _require_aware(*values: datetime) -> None:
    """Refuse naive times with the error the real adapter raises."""
    if any(value.utcoffset() is None for value in values):
        raise PermanentError("calendar times must be timezone-aware")


def _require_known_zone(name: str) -> None:
    try:
        ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, OSError):  # OSError: the name is a directory
        raise PermanentError("the calendar event has an unknown time zone") from None
