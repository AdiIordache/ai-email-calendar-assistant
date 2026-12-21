"""Example tests for the slot finder. March 2026: Monday 2, Saturday 7, Monday 9."""

from __future__ import annotations

from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest

from assistant.config import SchedulingConfig
from assistant.domain.models import BusyEvent, TimeSlot
from assistant.scheduling.slots import is_free

BERLIN = ZoneInfo("Europe/Berlin")
NEW_YORK = ZoneInfo("America/New_York")
CONFIG = SchedulingConfig()  # Europe/Berlin, 09:00-17:00, Monday to Friday, 30 minutes


def at(day: int, hour: int, minute: int = 0, zone: ZoneInfo = BERLIN) -> datetime:
    return datetime(2026, 3, day, hour, minute, tzinfo=zone)


def slot(day: int, hour: int, minute: int = 0, *, minutes: int = 30) -> TimeSlot:
    start = at(day, hour, minute)
    return TimeSlot(start=start, end=start + timedelta(minutes=minutes))


def busy(
    start: datetime, end: datetime, *, transparent: bool = False, all_day: bool = False
) -> BusyEvent:
    return BusyEvent(start=start, end=end, transparent=transparent, all_day=all_day)


def all_day(day: int, days: int = 1) -> BusyEvent:
    return busy(at(day, 0), at(day + days, 0), all_day=True)


# --------------------------------------------------------------------------- is_free: time


def test_a_slot_inside_working_hours_on_a_working_day_is_free() -> None:
    assert is_free(slot(3, 10), [], CONFIG)


@pytest.mark.parametrize(("hour", "minute"), [(9, 0), (16, 30)])
def test_a_slot_touching_the_edges_of_the_working_day_is_free(hour: int, minute: int) -> None:
    assert is_free(slot(3, hour, minute), [], CONFIG)


@pytest.mark.parametrize(("hour", "minute"), [(8, 30), (8, 59), (16, 45), (17, 0), (22, 0)])
def test_a_slot_reaching_outside_working_hours_is_not_free(hour: int, minute: int) -> None:
    assert not is_free(slot(3, hour, minute), [], CONFIG)


@pytest.mark.parametrize("day", [7, 8])
def test_a_slot_on_the_weekend_is_not_free(day: int) -> None:
    assert not is_free(slot(day, 10), [], CONFIG)


def test_working_days_come_from_the_configuration() -> None:
    config = SchedulingConfig(working_days=[5])

    assert is_free(slot(7, 10), [], config)
    assert not is_free(slot(3, 10), [], config)


def test_a_slot_over_midnight_is_not_free_even_with_round_the_clock_hours() -> None:
    config = SchedulingConfig(working_hours_start=time(0, 0), working_hours_end=time(23, 59))
    overnight = TimeSlot(start=at(3, 23, 30), end=at(4, 0, 30))

    assert not is_free(overnight, [], config)


@pytest.mark.parametrize("minutes", [0, -30])
def test_a_slot_that_does_not_end_after_it_starts_is_not_free(minutes: int) -> None:
    assert not is_free(slot(3, 10, minutes=minutes), [], CONFIG)


def test_working_hours_are_evaluated_in_the_configured_zone() -> None:
    # 04:00 in New York on 3 March is 10:00 in Berlin.
    start = at(3, 4, zone=NEW_YORK)
    early_in_new_york = TimeSlot(start=start, end=start + timedelta(minutes=30))

    assert is_free(early_in_new_york, [], CONFIG)
    assert not is_free(early_in_new_york, [], SchedulingConfig(timezone="America/New_York"))


# --------------------------------------------------------------------------- is_free: events


def test_an_overlapping_event_blocks_the_slot() -> None:
    assert not is_free(slot(3, 10), [busy(at(3, 10, 15), at(3, 10, 45))], CONFIG)
    assert not is_free(slot(3, 10, minutes=120), [busy(at(3, 11), at(3, 11, 15))], CONFIG)
    assert not is_free(slot(3, 10), [busy(at(3, 9), at(3, 12))], CONFIG)


def test_touching_an_event_without_a_buffer_is_not_an_overlap() -> None:
    events = [busy(at(3, 9), at(3, 10)), busy(at(3, 10, 30), at(3, 11))]

    assert is_free(slot(3, 10), events, CONFIG)


def test_events_are_compared_as_instants_whatever_their_zone() -> None:
    # 09:00 to 09:30 UTC is 10:00 to 10:30 in Berlin on 3 March.
    event = busy(datetime(2026, 3, 3, 9, 0, tzinfo=UTC), datetime(2026, 3, 3, 9, 30, tzinfo=UTC))

    assert not is_free(slot(3, 10), [event], CONFIG)
    assert is_free(slot(3, 9), [event], CONFIG)


def test_a_transparent_event_never_blocks() -> None:
    events = [
        busy(at(3, 9), at(3, 17), transparent=True),
        busy(at(3, 0), at(4, 0), transparent=True, all_day=True),
    ]

    assert is_free(slot(3, 10), events, CONFIG)


def test_the_buffer_pads_both_sides_of_an_event() -> None:
    config = SchedulingConfig(buffer_minutes=15)
    events = [busy(at(3, 11), at(3, 12))]

    assert not is_free(slot(3, 10, 30), events, config)  # ends 11:00, inside the buffer before
    assert is_free(slot(3, 10, 15), events, config)  # ends 10:45, just clear
    assert not is_free(slot(3, 12), events, config)  # starts 12:00, inside the buffer after
    assert is_free(slot(3, 12, 15), events, config)


def test_an_all_day_event_blocks_its_whole_local_day() -> None:
    events = [all_day(3)]

    assert not is_free(slot(3, 9), events, CONFIG)
    assert not is_free(slot(3, 16, 30), events, CONFIG)
    assert is_free(slot(2, 16, 30), events, CONFIG)
    assert is_free(slot(4, 9), events, CONFIG)


def test_an_all_day_event_over_several_days_blocks_each_of_them() -> None:
    events = [all_day(3, days=2)]

    assert not is_free(slot(3, 10), events, CONFIG)
    assert not is_free(slot(4, 10), events, CONFIG)
    assert is_free(slot(5, 10), events, CONFIG)


def test_an_all_day_event_from_another_zone_blocks_every_local_day_it_touches() -> None:
    # 3 March as a UTC day runs from 01:00 on 3 March to 01:00 on 4 March in Berlin.
    event = busy(
        datetime(2026, 3, 3, tzinfo=UTC), datetime(2026, 3, 4, tzinfo=UTC), all_day=True
    )

    assert not is_free(slot(3, 10), [event], CONFIG)
    assert not is_free(slot(4, 16), [event], CONFIG)
    assert is_free(slot(5, 10), [event], CONFIG)
