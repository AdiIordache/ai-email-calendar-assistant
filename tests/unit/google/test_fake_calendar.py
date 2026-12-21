"""Tests for the in-memory calendar used by workflow tests."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from assistant.domain.models import BusyEvent, CalendarEvent
from assistant.google.fake_calendar import FakeCalendar
from assistant.ports import CalendarPort, PermanentError, TransientError

BERLIN = ZoneInfo("Europe/Berlin")
EVENT_ID = "0123456789abcdefghijklmnopqrstuv"


def at(day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 3, day, hour, minute, tzinfo=BERLIN)


def calendar_event(event_id: str = EVENT_ID, hour: int = 10) -> CalendarEvent:
    return CalendarEvent(
        event_id=event_id,
        summary="Project sync",
        start=at(3, hour),
        end=at(3, hour, 30),
        timezone="Europe/Berlin",
        attendees=["sender@example.com"],
    )


def summaries(events: list[BusyEvent]) -> list[str | None]:
    return [e.summary for e in events]


def test_the_fake_is_a_calendar_port() -> None:
    port: CalendarPort = FakeCalendar()

    assert isinstance(port, FakeCalendar)


# --------------------------------------------------------------------------- list_events


async def test_list_events_returns_the_overlapping_events_sorted_by_start() -> None:
    calendar = FakeCalendar()
    calendar.add_busy(at(3, 14), at(3, 15), summary="afternoon")
    calendar.add_busy(at(4, 9), at(4, 10), summary="next day")
    calendar.add_busy(at(3, 9), at(3, 10), summary="morning")
    calendar.add_busy(at(2, 23), at(3, 9, 30), summary="overnight")

    events = await calendar.list_events(at(3, 0), at(4, 0))

    assert summaries(events) == ["overnight", "morning", "afternoon"]


async def test_events_only_touching_the_window_are_left_out() -> None:
    calendar = FakeCalendar()
    calendar.add_busy(at(3, 8), at(3, 9), summary="ends at the start")
    calendar.add_busy(at(3, 12), at(3, 13), summary="starts at the end")
    calendar.add_busy(at(3, 8), at(3, 13), summary="covers it")

    events = await calendar.list_events(at(3, 9), at(3, 12))

    assert summaries(events) == ["covers it"]


async def test_windows_and_events_are_compared_as_instants() -> None:
    calendar = FakeCalendar()
    calendar.add_busy(datetime(2026, 3, 3, 9, tzinfo=UTC), datetime(2026, 3, 3, 10, tzinfo=UTC))

    assert len(await calendar.list_events(at(3, 10), at(3, 11))) == 1
    assert await calendar.list_events(at(3, 11), at(3, 12)) == []


async def test_busy_time_keeps_its_flags() -> None:
    calendar = FakeCalendar()
    calendar.add_busy(at(3, 0), at(4, 0), summary="holiday", all_day=True)
    calendar.add_busy(at(3, 9), at(3, 10), transparent=True)

    events = await calendar.list_events(at(3, 0), at(4, 0))

    assert events == [
        BusyEvent(start=at(3, 0), end=at(4, 0), summary="holiday", all_day=True),
        BusyEvent(start=at(3, 9), end=at(3, 10), transparent=True),
    ]


async def test_listed_events_are_copies() -> None:
    calendar = FakeCalendar()
    calendar.add_busy(at(3, 9), at(3, 10), summary="original")

    (event,) = await calendar.list_events(at(3, 0), at(4, 0))
    event.summary = "changed"

    assert summaries(await calendar.list_events(at(3, 0), at(4, 0))) == ["original"]


def test_naive_busy_times_are_refused() -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        FakeCalendar().add_busy(datetime(2026, 3, 3, 9), at(3, 10))


async def test_a_naive_window_is_refused_like_the_real_adapter() -> None:
    with pytest.raises(PermanentError):
        await FakeCalendar().list_events(datetime(2026, 3, 3), at(4, 0))


# --------------------------------------------------------------------------- create_event


async def test_a_created_event_is_recorded_and_becomes_busy_time() -> None:
    calendar = FakeCalendar()

    event_id = await calendar.create_event(calendar_event())

    assert event_id == EVENT_ID
    assert calendar.created == [calendar_event()]
    assert await calendar.list_events(at(3, 0), at(4, 0)) == [
        BusyEvent(start=at(3, 10), end=at(3, 10, 30), summary="Project sync")
    ]


async def test_creating_the_same_id_twice_is_idempotent() -> None:
    calendar = FakeCalendar()

    first = await calendar.create_event(calendar_event())
    second = await calendar.create_event(calendar_event(hour=15))

    assert first == second == EVENT_ID
    assert calendar.created == [calendar_event()]
    assert len(await calendar.list_events(at(3, 0), at(4, 0))) == 1


async def test_the_record_of_created_events_does_not_change_with_the_callers_object() -> None:
    calendar = FakeCalendar()
    event = calendar_event()

    await calendar.create_event(event)
    event.summary = "changed afterwards"

    assert calendar.created[0].summary == "Project sync"


async def test_an_invalid_event_id_is_refused_and_nothing_is_created() -> None:
    calendar = FakeCalendar()

    with pytest.raises(PermanentError):
        await calendar.create_event(calendar_event(event_id="Bad-Id"))

    assert calendar.created == []
    assert await calendar.list_events(at(3, 0), at(4, 0)) == []


async def test_a_naive_event_time_is_refused_like_the_real_adapter() -> None:
    calendar = FakeCalendar()
    event = calendar_event().model_copy(update={"start": datetime(2026, 3, 3, 10)})

    with pytest.raises(PermanentError):
        await calendar.create_event(event)

    assert calendar.created == []


# --------------------------------------------------------------------------- failure injection


async def test_fail_next_raises_before_anything_is_created() -> None:
    calendar = FakeCalendar()
    calendar.fail_next("create_event", TransientError("calendar down"))

    with pytest.raises(TransientError, match="calendar down"):
        await calendar.create_event(calendar_event())

    assert calendar.created == []
    assert await calendar.create_event(calendar_event()) == EVENT_ID
    assert len(calendar.created) == 1


async def test_fail_next_can_fail_several_times_in_a_row() -> None:
    calendar = FakeCalendar()
    calendar.add_busy(at(3, 9), at(3, 10))
    calendar.fail_next("list_events", TimeoutError(), times=2)

    for _ in range(2):
        with pytest.raises(TimeoutError):
            await calendar.list_events(at(3, 0), at(4, 0))

    assert len(await calendar.list_events(at(3, 0), at(4, 0))) == 1


async def test_failures_for_one_method_do_not_affect_the_other() -> None:
    calendar = FakeCalendar()
    calendar.fail_next("list_events", TransientError("list down"))

    assert await calendar.create_event(calendar_event()) == EVENT_ID
    with pytest.raises(TransientError, match="list down"):
        await calendar.list_events(at(3, 0), at(4, 0))


async def test_queued_failures_are_raised_in_order() -> None:
    calendar = FakeCalendar()
    calendar.fail_next("create_event", TransientError("first"))
    calendar.fail_next("create_event", PermanentError("second"))

    with pytest.raises(TransientError, match="first"):
        await calendar.create_event(calendar_event())
    with pytest.raises(PermanentError, match="second"):
        await calendar.create_event(calendar_event())
    assert await calendar.create_event(calendar_event()) == EVENT_ID


def test_fail_next_refuses_an_unknown_method() -> None:
    with pytest.raises(ValueError, match="send"):
        FakeCalendar().fail_next("send", TransientError("x"))


@pytest.mark.parametrize("times", [0, -1])
def test_fail_next_refuses_a_count_below_one(times: int) -> None:
    with pytest.raises(ValueError, match="times"):
        FakeCalendar().fail_next("list_events", TransientError("x"), times=times)


async def test_fail_after_create_creates_the_event_then_raises() -> None:
    calendar = FakeCalendar()
    calendar.fail_after_create(TimeoutError("response lost"))

    with pytest.raises(TimeoutError, match="response lost"):
        await calendar.create_event(calendar_event())

    assert calendar.created == [calendar_event()]
    assert len(await calendar.list_events(at(3, 0), at(4, 0))) == 1


async def test_a_retry_after_a_lost_response_finds_the_event_already_there() -> None:
    calendar = FakeCalendar()
    calendar.fail_after_create(TimeoutError("response lost"))
    with pytest.raises(TimeoutError):
        await calendar.create_event(calendar_event())

    assert await calendar.create_event(calendar_event()) == EVENT_ID
    assert len(calendar.created) == 1


async def test_fail_next_comes_before_fail_after_create() -> None:
    calendar = FakeCalendar()
    calendar.fail_after_create(TimeoutError("response lost"))
    calendar.fail_next("create_event", TransientError("unreachable"))

    with pytest.raises(TransientError):
        await calendar.create_event(calendar_event())
    assert calendar.created == []
    with pytest.raises(TimeoutError):
        await calendar.create_event(calendar_event())
    assert len(calendar.created) == 1


async def test_busy_time_added_later_shows_up_in_the_next_listing() -> None:
    calendar = FakeCalendar()
    window = (at(3, 0), at(3, 0) + timedelta(days=1))
    assert await calendar.list_events(*window) == []

    calendar.add_busy(at(3, 9), at(3, 10))

    assert len(await calendar.list_events(*window)) == 1


async def test_the_repeated_hour_in_autumn_is_told_apart() -> None:
    # On 25 October 2026 Berlin runs 02:00 to 03:00 twice; fold=1 is the second time.
    calendar = FakeCalendar()
    calendar.add_busy(
        datetime(2026, 10, 25, 2, 0, fold=1, tzinfo=BERLIN),
        datetime(2026, 10, 25, 2, 30, fold=1, tzinfo=BERLIN),
    )

    first_time_round = await calendar.list_events(
        datetime(2026, 10, 25, 2, 15, tzinfo=BERLIN), datetime(2026, 10, 25, 2, 45, tzinfo=BERLIN)
    )

    assert first_time_round == []
