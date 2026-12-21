"""QA: the fake calendar lists what the real adapter would list for the same calendar.

The stand-in for Google applies the documented events.list filter (an event is returned
when its end is after timeMin and its start is before timeMax) and orders by start time.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta, tzinfo
from typing import Any
from zoneinfo import ZoneInfo

from hypothesis import given, settings
from hypothesis import strategies as st

from assistant.domain.models import BusyEvent
from assistant.google.calendar import CalendarAdapter
from assistant.google.fake_calendar import FakeCalendar

CALENDAR_ZONE = ZoneInfo("Europe/Berlin")
ZONES: list[tzinfo] = [UTC, CALENDAR_ZONE, ZoneInfo("America/New_York"), ZoneInfo("Asia/Kolkata")]
BASE = datetime(2026, 10, 24, 0, 0, tzinfo=UTC)  # the Berlin clock change is on the 25th


@dataclass(frozen=True)
class Stored:
    start: datetime
    end: datetime
    summary: str
    transparent: bool
    all_day: bool


class _Request:
    def __init__(self, response: dict[str, Any]) -> None:
        self._response = response

    def execute(self) -> dict[str, Any]:
        return self._response


class GoogleStandIn:
    def __init__(self, stored: list[Stored]) -> None:
        self._stored = stored

    def events(self) -> GoogleStandIn:
        return self

    def list(self, **query: Any) -> _Request:
        time_min = datetime.fromisoformat(query["timeMin"])
        time_max = datetime.fromisoformat(query["timeMax"])
        hits = [s for s in self._stored if s.end > time_min and s.start < time_max]
        hits.sort(key=lambda s: s.start.astimezone(UTC))
        return _Request({"timeZone": CALENDAR_ZONE.key, "items": [_item(s) for s in hits]})


def _item(stored: Stored) -> dict[str, Any]:
    if stored.all_day:
        start: dict[str, str] = {"date": stored.start.date().isoformat()}
        end: dict[str, str] = {"date": stored.end.date().isoformat()}
    else:
        start = {"dateTime": stored.start.isoformat()}
        end = {"dateTime": stored.end.isoformat()}
    item: dict[str, Any] = {"id": "x", "summary": stored.summary, "start": start, "end": end}
    if stored.transparent:
        item["transparency"] = "transparent"
    return item


@st.composite
def stored_events(draw: st.DrawFn, index: int) -> Stored:
    transparent = draw(st.booleans())
    if draw(st.integers(0, 3)) == 0:
        first = date(2026, 10, 23) + timedelta(days=draw(st.integers(0, 4)))
        last = first + timedelta(days=draw(st.integers(1, 2)))
        return Stored(
            start=datetime.combine(first, time(0), tzinfo=CALENDAR_ZONE),
            end=datetime.combine(last, time(0), tzinfo=CALENDAR_ZONE),
            summary=f"e{index}",
            transparent=transparent,
            all_day=True,
        )
    zone = draw(st.sampled_from(ZONES))
    start = BASE + timedelta(minutes=15 * draw(st.integers(0, 4 * 24 * 4)))
    end = start + timedelta(minutes=15 * draw(st.integers(0, 4 * 24)))
    return Stored(
        start=start.astimezone(zone),
        end=end.astimezone(zone),
        summary=f"e{index}",
        transparent=transparent,
        all_day=False,
    )


@st.composite
def calendars(draw: st.DrawFn) -> tuple[list[Stored], datetime, datetime]:
    count = draw(st.integers(0, 8))
    stored = [draw(stored_events(i)) for i in range(count)]
    start = BASE + timedelta(minutes=15 * draw(st.integers(0, 4 * 24 * 4)))
    end = start + timedelta(minutes=15 * draw(st.integers(1, 4 * 24 * 2)))
    zone = draw(st.sampled_from(ZONES))
    return stored, start.astimezone(zone), end.astimezone(zone)


def key(event: BusyEvent) -> tuple[datetime, datetime, str | None, bool, bool]:
    return (
        event.start.astimezone(UTC),
        event.end.astimezone(UTC),
        event.summary,
        event.transparent,
        event.all_day,
    )


@settings(max_examples=300, deadline=None)
@given(calendars())
async def test_qa_the_fake_and_the_adapter_list_the_same_events(
    calendar: tuple[list[Stored], datetime, datetime],
) -> None:
    stored, start, end = calendar
    fake = FakeCalendar()
    for s in stored:
        fake.add_busy(s.start, s.end, s.summary, transparent=s.transparent, all_day=s.all_day)

    from_fake = await fake.list_events(start, end)
    from_adapter = await CalendarAdapter(GoogleStandIn(stored)).list_events(start, end)

    assert sorted(map(key, from_fake)) == sorted(map(key, from_adapter))
    assert [e.start.astimezone(UTC) for e in from_fake] == [
        e.start.astimezone(UTC) for e in from_adapter
    ]
