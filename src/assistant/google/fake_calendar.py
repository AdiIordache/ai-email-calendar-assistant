"""In-memory ``CalendarPort`` for workflow tests, with failure injection.

Behaves like ``CalendarAdapter``: listing returns events overlapping the window,
creation validates the id and is idempotent by id. Failures can be injected before a
call changes anything, or after an event was created (a response lost on the way back).
"""

from __future__ import annotations

from collections import deque
from datetime import UTC, datetime

from assistant.domain.models import BusyEvent, CalendarEvent
from assistant.google.calendar import validate_event_id
from assistant.ports import CalendarPort, PermanentError

_METHODS = ("list_events", "create_event")


class FakeCalendar(CalendarPort):
    """A calendar held in memory. ``created`` lists the events created, in order."""

    def __init__(self) -> None:
        self.created: list[CalendarEvent] = []
        self._busy: list[BusyEvent] = []
        self._failures: dict[str, deque[Exception]] = {name: deque() for name in _METHODS}
        self._after_create: Exception | None = None

    def add_busy(
        self,
        start: datetime,
        end: datetime,
        summary: str | None = None,
        transparent: bool = False,
        all_day: bool = False,
    ) -> None:
        """Put an existing event in the calendar."""
        for value in (start, end):
            if value.utcoffset() is None:
                raise ValueError("busy times must be timezone-aware")
        self._busy.append(
            BusyEvent(
                start=start, end=end, summary=summary, transparent=transparent, all_day=all_day
            )
        )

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
        if all(existing.event_id != event.event_id for existing in self.created):
            self.created.append(event.model_copy(deep=True))
            self._busy.append(BusyEvent(start=event.start, end=event.end, summary=event.summary))
        if self._after_create is not None:
            error, self._after_create = self._after_create, None
            raise error
        return event.event_id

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
