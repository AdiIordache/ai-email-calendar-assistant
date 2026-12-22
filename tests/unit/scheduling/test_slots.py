"""Example tests for the slot finder. March 2026: Monday 2, Saturday 7, Monday 9."""

from __future__ import annotations

from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest

from assistant.config import SchedulingConfig
from assistant.domain.models import BusyEvent, SlotProposal, SlotStatus, TimeSlot
from assistant.scheduling.slots import propose_slot, search_window

from .support import is_accepted

BERLIN = ZoneInfo("Europe/Berlin")
NEW_YORK = ZoneInfo("America/New_York")
CONFIG = SchedulingConfig()  # Europe/Berlin, 09:00-17:00, Monday to Friday, 30 minutes
NOW = datetime(2026, 3, 2, 8, 0, tzinfo=BERLIN)  # Monday, before work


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


def booked(*days: int) -> list[BusyEvent]:
    """Whole working days taken by meetings."""
    return [busy(at(day, 9), at(day, 17)) for day in days]


def propose(
    candidates: list[TimeSlot],
    events: list[BusyEvent],
    *,
    now: datetime = NOW,
    config: SchedulingConfig = CONFIG,
) -> SlotProposal:
    return propose_slot(candidates, events, now=now, config=config)


def starts(slots: list[TimeSlot]) -> list[tuple[int, int, int]]:
    """(day, hour, minute) of each slot in Berlin time."""
    local = [s.start.astimezone(BERLIN) for s in slots]
    return [(s.day, s.hour, s.minute) for s in local]


def minutes_of(timeslot: TimeSlot) -> float:
    return (timeslot.end.astimezone(UTC) - timeslot.start.astimezone(UTC)).total_seconds() / 60


# --------------------------------------------------------------------------- one slot: working time


def test_a_slot_inside_working_hours_on_a_working_day_is_accepted() -> None:
    assert is_accepted(slot(3, 10), [], CONFIG)


@pytest.mark.parametrize(("hour", "minute"), [(9, 0), (16, 30)])
def test_a_slot_touching_the_edges_of_the_working_day_is_accepted(hour: int, minute: int) -> None:
    assert is_accepted(slot(3, hour, minute), [], CONFIG)


@pytest.mark.parametrize(("hour", "minute"), [(8, 30), (8, 59), (16, 45), (17, 0), (22, 0)])
def test_a_slot_reaching_outside_working_hours_is_not_free(hour: int, minute: int) -> None:
    assert not is_accepted(slot(3, hour, minute), [], CONFIG)


@pytest.mark.parametrize("day", [7, 8])
def test_a_slot_on_the_weekend_is_not_free(day: int) -> None:
    assert not is_accepted(slot(day, 10), [], CONFIG)


def test_working_days_come_from_the_configuration() -> None:
    config = SchedulingConfig(working_days=[5])

    assert is_accepted(slot(7, 10), [], config)
    assert not is_accepted(slot(3, 10), [], config)


def test_a_slot_over_midnight_is_not_free_even_with_round_the_clock_hours() -> None:
    config = SchedulingConfig(working_hours_start=time(0, 0), working_hours_end=time(23, 59))
    overnight = TimeSlot(start=at(3, 23, 30), end=at(4, 0, 30))

    assert not is_accepted(overnight, [], config)


@pytest.mark.parametrize("minutes", [0, -30])
def test_a_slot_that_does_not_end_after_it_starts_is_not_free(minutes: int) -> None:
    assert not is_accepted(slot(3, 10, minutes=minutes), [], CONFIG)


def test_working_hours_are_evaluated_in_the_configured_zone() -> None:
    # 04:00 in New York on 3 March is 10:00 in Berlin.
    start = at(3, 4, zone=NEW_YORK)
    early_in_new_york = TimeSlot(start=start, end=start + timedelta(minutes=30))

    assert is_accepted(early_in_new_york, [], CONFIG)
    assert not is_accepted(early_in_new_york, [], SchedulingConfig(timezone="America/New_York"))


# --------------------------------------------------------------------------- one slot: events


def test_an_overlapping_event_blocks_the_slot() -> None:
    assert not is_accepted(slot(3, 10), [busy(at(3, 10, 15), at(3, 10, 45))], CONFIG)
    assert not is_accepted(slot(3, 10, minutes=120), [busy(at(3, 11), at(3, 11, 15))], CONFIG)
    assert not is_accepted(slot(3, 10), [busy(at(3, 9), at(3, 12))], CONFIG)


def test_touching_an_event_without_a_buffer_is_not_an_overlap() -> None:
    events = [busy(at(3, 9), at(3, 10)), busy(at(3, 10, 30), at(3, 11))]

    assert is_accepted(slot(3, 10), events, CONFIG)


def test_events_are_compared_as_instants_whatever_their_zone() -> None:
    # 09:00 to 09:30 UTC is 10:00 to 10:30 in Berlin on 3 March.
    event = busy(datetime(2026, 3, 3, 9, 0, tzinfo=UTC), datetime(2026, 3, 3, 9, 30, tzinfo=UTC))

    assert not is_accepted(slot(3, 10), [event], CONFIG)
    assert is_accepted(slot(3, 9), [event], CONFIG)


def test_a_transparent_event_never_blocks() -> None:
    events = [
        busy(at(3, 9), at(3, 17), transparent=True),
        busy(at(3, 0), at(4, 0), transparent=True, all_day=True),
    ]

    assert is_accepted(slot(3, 10), events, CONFIG)


def test_the_buffer_pads_both_sides_of_an_event() -> None:
    config = SchedulingConfig(buffer_minutes=15)
    events = [busy(at(3, 11), at(3, 12))]

    assert not is_accepted(slot(3, 10, 30), events, config)  # ends 11:00, inside the buffer before
    assert is_accepted(slot(3, 10, 15), events, config)  # ends 10:45, just clear
    assert not is_accepted(slot(3, 12), events, config)  # starts 12:00, inside the buffer after
    assert is_accepted(slot(3, 12, 15), events, config)


def test_an_all_day_event_blocks_its_whole_local_day() -> None:
    events = [all_day(3)]

    assert not is_accepted(slot(3, 9), events, CONFIG)
    assert not is_accepted(slot(3, 16, 30), events, CONFIG)
    assert is_accepted(slot(2, 16, 30), events, CONFIG)
    assert is_accepted(slot(4, 9), events, CONFIG)


def test_an_all_day_event_over_several_days_blocks_each_of_them() -> None:
    events = [all_day(3, days=2)]

    assert not is_accepted(slot(3, 10), events, CONFIG)
    assert not is_accepted(slot(4, 10), events, CONFIG)
    assert is_accepted(slot(5, 10), events, CONFIG)


def test_an_all_day_event_from_another_zone_blocks_its_own_date_in_the_local_zone() -> None:
    # 3 March as a UTC day runs to 01:00 on 4 March in Berlin, but an all-day event is a
    # date: it blocks Berlin's 3 March and nothing of 4 March.
    event = busy(datetime(2026, 3, 3, tzinfo=UTC), datetime(2026, 3, 4, tzinfo=UTC), all_day=True)

    assert not is_accepted(slot(3, 10), [event], CONFIG)
    assert is_accepted(slot(4, 9), [event], CONFIG)
    assert is_accepted(slot(4, 16), [event], CONFIG)


# --------------------------------------------------------------------------- several slots


def test_a_free_proposed_time_is_proposed() -> None:
    proposal = propose([slot(3, 10)], [])

    assert proposal == SlotProposal(status=SlotStatus.PROPOSED_FREE, slot=slot(3, 10))


def test_a_conflicting_time_gets_alternatives_of_the_same_length() -> None:
    proposal = propose([slot(3, 10, minutes=60)], [busy(at(3, 10), at(3, 11))])

    assert proposal.status is SlotStatus.COUNTER_PROPOSAL
    assert proposal.slot is None
    assert starts(proposal.alternatives) == [(3, 9, 0), (3, 13, 0), (4, 9, 0)]
    assert [minutes_of(a) for a in proposal.alternatives] == [60, 60, 60]
    assert len(proposal.notes) == 1
    assert proposal.notes[0].endswith("conflicts with an existing event")
    assert "2026-03-03 10:00" in proposal.notes[0]


def test_a_time_outside_working_hours_gets_a_counter_proposal() -> None:
    proposal = propose([slot(3, 18)], [])

    assert proposal.status is SlotStatus.COUNTER_PROPOSAL
    assert starts(proposal.alternatives) == [(3, 9, 0), (3, 13, 0), (4, 9, 0)]
    assert proposal.notes[0].endswith("is outside working hours")


def test_a_weekend_time_gets_alternatives_from_the_next_working_day() -> None:
    proposal = propose([slot(7, 10)], [])

    assert proposal.status is SlotStatus.COUNTER_PROPOSAL
    assert starts(proposal.alternatives) == [(9, 9, 0), (9, 13, 0), (10, 9, 0)]
    assert proposal.notes[0].endswith("is outside working hours")


def test_a_past_time_gets_a_counter_proposal_that_starts_after_now() -> None:
    now = at(2, 10, 10)

    proposal = propose([slot(2, 10)], [], now=now)

    assert proposal.status is SlotStatus.COUNTER_PROPOSAL
    assert starts(proposal.alternatives) == [(2, 10, 30), (2, 13, 0), (3, 9, 0)]
    assert proposal.notes[0].endswith("is in the past")


def test_a_time_starting_exactly_now_is_in_the_past() -> None:
    proposal = propose([slot(2, 10)], [], now=at(2, 10))

    assert proposal.status is SlotStatus.COUNTER_PROPOSAL
    assert proposal.notes[0].endswith("is in the past")


def test_when_only_the_second_candidate_is_free_it_is_proposed() -> None:
    proposal = propose([slot(3, 10), slot(4, 10)], [busy(at(3, 10), at(3, 11))])

    assert proposal.status is SlotStatus.PROPOSED_FREE
    assert proposal.slot == slot(4, 10)
    assert proposal.alternatives == []
    assert len(proposal.notes) == 1
    assert proposal.notes[0].startswith("Tue 2026-03-03 10:00-10:30 CET")


def test_with_several_candidates_the_first_free_one_is_proposed_and_the_others_noted() -> None:
    events = [busy(at(3, 10), at(3, 11))]

    proposal = propose([slot(3, 10), slot(3, 18), slot(3, 14), slot(3, 15)], events)

    assert proposal.status is SlotStatus.PROPOSED_FREE
    assert proposal.slot == slot(3, 14)
    assert proposal.alternatives == []
    assert len(proposal.notes) == 2
    assert proposal.notes[0].endswith("conflicts with an existing event")
    assert proposal.notes[1].endswith("is outside working hours")


def test_candidates_are_tried_in_the_given_order_not_by_time() -> None:
    proposal = propose([slot(5, 10), slot(3, 10)], [])

    assert proposal.slot == slot(5, 10)


def test_an_all_day_event_moves_the_alternatives_to_the_next_day() -> None:
    proposal = propose([slot(3, 10)], [all_day(3)])

    assert proposal.status is SlotStatus.COUNTER_PROPOSAL
    assert starts(proposal.alternatives) == [(4, 9, 0), (4, 13, 0), (5, 9, 0)]


def test_a_transparent_event_does_not_prevent_the_proposal() -> None:
    proposal = propose([slot(3, 10)], [busy(at(3, 9), at(3, 17), transparent=True)])

    assert proposal.status is SlotStatus.PROPOSED_FREE


def test_the_buffer_applies_to_the_candidate_and_the_alternatives() -> None:
    config = SchedulingConfig(buffer_minutes=15)
    events = [busy(at(3, 9, 30), at(3, 12))]

    proposal = propose([slot(3, 12)], events, config=config)

    assert proposal.status is SlotStatus.COUNTER_PROPOSAL
    assert starts(proposal.alternatives) == [(3, 12, 30), (3, 13, 0), (4, 9, 0)]


def test_fully_booked_days_are_skipped() -> None:
    proposal = propose([slot(3, 10)], booked(3, 4, 5))

    assert starts(proposal.alternatives) == [(6, 9, 0), (6, 13, 0), (9, 9, 0)]


def test_a_fully_booked_horizon_gives_no_alternatives_and_says_so() -> None:
    proposal = propose([slot(3, 10)], booked(*range(2, 31)))

    assert proposal.status is SlotStatus.COUNTER_PROPOSAL
    assert proposal.alternatives == []
    assert len(proposal.notes) == 2
    assert proposal.notes[0].endswith("conflicts with an existing event")
    assert proposal.notes[1].startswith("no free 30-minute slot")


def test_the_search_horizon_comes_from_the_configuration() -> None:
    config = SchedulingConfig(search_days=2)

    proposal = propose([slot(3, 10)], booked(3, 4), config=config)

    assert proposal.alternatives == []
    assert proposal.notes[-1].startswith("no free 30-minute slot")


def test_at_most_two_alternatives_per_day_one_in_each_half() -> None:
    config = SchedulingConfig(alternatives=5)

    proposal = propose([slot(3, 10)], [busy(at(3, 10), at(3, 11))], config=config)

    assert starts(proposal.alternatives) == [
        (3, 9, 0),
        (3, 13, 0),
        (4, 9, 0),
        (4, 13, 0),
        (5, 9, 0),
    ]


def test_the_afternoon_alternative_is_offered_when_the_morning_is_taken() -> None:
    proposal = propose([slot(3, 9)], [busy(at(3, 9), at(3, 13))])

    assert starts(proposal.alternatives) == [(3, 13, 0), (4, 9, 0), (4, 13, 0)]


def test_alternatives_of_one_day_never_overlap() -> None:
    proposal = propose([slot(3, 10, minutes=360)], [busy(at(3, 10), at(3, 11))])

    assert starts(proposal.alternatives) == [(3, 11, 0), (4, 9, 0), (5, 9, 0)]
    assert [minutes_of(a) for a in proposal.alternatives] == [360, 360, 360]


def test_alternatives_start_on_the_first_candidates_day_when_it_is_later_than_today() -> None:
    proposal = propose([slot(10, 10)], [busy(at(10, 10), at(10, 10, 30))])

    assert starts(proposal.alternatives) == [(10, 9, 0), (10, 13, 0), (11, 9, 0)]


def test_alternatives_are_in_the_configured_zone_whatever_the_candidates_zone() -> None:
    start = at(3, 4, zone=NEW_YORK)  # 10:00 in Berlin
    candidate = TimeSlot(start=start, end=start + timedelta(minutes=45))

    proposal = propose([candidate], [busy(at(3, 10), at(3, 11))])

    assert starts(proposal.alternatives) == [(3, 9, 0), (3, 13, 0), (4, 9, 0)]
    assert all(a.start.tzinfo is BERLIN for a in proposal.alternatives)
    assert all(a.end.tzinfo is BERLIN for a in proposal.alternatives)
    assert [minutes_of(a) for a in proposal.alternatives] == [45, 45, 45]


def test_without_candidates_alternatives_start_at_the_next_working_time() -> None:
    proposal = propose([], [], now=at(6, 16, 50))  # Friday, ten minutes before the end

    assert proposal.status is SlotStatus.NO_VALID_TIME
    assert proposal.slot is None
    assert starts(proposal.alternatives) == [(9, 9, 0), (9, 13, 0), (10, 9, 0)]
    assert [minutes_of(a) for a in proposal.alternatives] == [30, 30, 30]
    assert proposal.notes == []


def test_without_candidates_alternatives_use_the_default_meeting_length() -> None:
    config = SchedulingConfig(default_meeting_minutes=60)

    proposal = propose([], [], config=config)

    assert starts(proposal.alternatives) == [(2, 9, 0), (2, 13, 0), (3, 9, 0)]
    assert [minutes_of(a) for a in proposal.alternatives] == [60, 60, 60]


def test_without_candidates_and_a_full_calendar_the_proposal_says_so() -> None:
    proposal = propose([], booked(*range(2, 31)))

    assert proposal.status is SlotStatus.NO_VALID_TIME
    assert proposal.alternatives == []
    assert len(proposal.notes) == 1
    assert proposal.notes[0].startswith("no free 30-minute slot")


def test_a_naive_now_is_rejected() -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        propose([slot(3, 10)], [], now=datetime(2026, 3, 2, 8, 0))


def test_naive_candidates_and_events_are_rejected() -> None:
    naive_slot = TimeSlot(start=datetime(2026, 3, 3, 10), end=datetime(2026, 3, 3, 10, 30))
    naive_event = busy(datetime(2026, 3, 3, 9), datetime(2026, 3, 3, 11))

    with pytest.raises(ValueError, match="timezone-aware"):
        propose([naive_slot], [])
    with pytest.raises(ValueError, match="timezone-aware"):
        propose([slot(3, 10)], [naive_event])
    with pytest.raises(ValueError, match="timezone-aware"):
        search_window([naive_slot], now=NOW, config=CONFIG)


# --------------------------------------------------------------------------- search_window


def test_without_candidates_the_window_covers_the_horizon_from_today() -> None:
    assert search_window([], now=NOW, config=CONFIG) == (at(2, 0), at(12, 0))


def test_the_window_starts_on_the_first_candidates_day_when_it_is_later() -> None:
    window = search_window([slot(20, 10)], now=NOW, config=CONFIG)

    assert window == (at(20, 0), at(30, 0))


def test_past_candidates_do_not_widen_the_window() -> None:
    now = at(5, 8)

    window = search_window([slot(3, 10), slot(6, 10)], now=now, config=CONFIG)

    assert window == (at(5, 0), at(15, 0))


def test_a_candidate_after_the_horizon_extends_the_window() -> None:
    window = search_window([slot(3, 10), slot(25, 10)], now=NOW, config=CONFIG)

    assert window == (at(3, 0), at(26, 0))


def test_an_earlier_candidate_extends_the_window_backwards() -> None:
    window = search_window([slot(20, 10), slot(4, 10)], now=NOW, config=CONFIG)

    assert window == (at(4, 0), at(30, 0))


def test_the_window_is_padded_by_the_buffer() -> None:
    config = SchedulingConfig(buffer_minutes=15)

    start, end = search_window([], now=NOW, config=config)

    assert start == at(2, 0) - timedelta(minutes=15)
    assert end == at(12, 0) + timedelta(minutes=15)


def test_the_window_reaches_events_whose_buffer_spills_into_the_searched_days() -> None:
    config = SchedulingConfig(
        buffer_minutes=30,
        working_hours_start=time(0, 0),
        working_hours_end=time(23, 59),
        search_days=1,
    )
    first, last = slot(3, 0), slot(3, 23, 15)
    before = busy(at(2, 23, 30), at(2, 23, 50))  # its buffer reaches 00:20 on the 3rd
    after = busy(at(4, 0, 10), at(4, 1))  # its buffer starts at 23:40 on the 3rd

    start, end = search_window([first, last], now=at(2, 10), config=config)

    assert not is_accepted(first, [before], config)
    assert not is_accepted(last, [after], config)
    assert start < before.end
    assert after.start < end
