"""The slot finder on random and extreme calendars, checked against an independent oracle.

The oracle below does not use the module under test. It reads wall clocks with
``datetime.fromtimestamp`` on POSIX seconds, finds blocked instants by sampling, and
enumerates the :00/:30 grid from local wall-clock times (both folds) rather than by
stepping through UTC.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta, timezone, tzinfo
from zoneinfo import ZoneInfo

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from assistant.config import SchedulingConfig
from assistant.domain.models import BusyEvent, SlotProposal, SlotStatus, TimeSlot
from assistant.scheduling.slots import propose_slot, search_window

from .support import is_accepted

BERLIN = ZoneInfo("Europe/Berlin")
NEW_YORK = ZoneInfo("America/New_York")
STEP = 300  # every instant in these tests lies on a five-minute grid

# --------------------------------------------------------------------------- the oracle


def seconds(value: datetime) -> int:
    return round(value.timestamp())


def wall(instant: int, zone: ZoneInfo) -> datetime:
    return datetime.fromtimestamp(instant, zone)


def oracle_working_time(start: int, end: int, config: SchedulingConfig) -> bool:
    zone = ZoneInfo(config.timezone)
    if end <= start:
        return False
    local_start, local_end = wall(start, zone), wall(end, zone)
    return (
        local_start.date() == local_end.date()
        and local_start.weekday() in config.working_days
        and config.working_hours_start <= local_start.time()
        and local_end.time() <= config.working_hours_end
    )


def own_dates(event: BusyEvent) -> set[date]:
    """The calendar dates of an all-day event as written: its start date up to, not
    including, its end date (at least the start date)."""
    first, end = event.start.date(), event.end.date()
    return {first + timedelta(days=k) for k in range(max(1, (end - first).days))}


def oracle_blocked(start: int, end: int, busy: list[BusyEvent], config: SchedulingConfig) -> bool:
    """True when [start - pad, end + pad) meets an opaque event. An all-day event blocks
    its own dates as whole days in the manager's zone, whatever zone it was written in."""
    zone = ZoneInfo(config.timezone)
    pad = config.buffer_minutes * 60
    for event in busy:
        if event.transparent:
            continue
        if not event.all_day:
            if seconds(event.start) < end + pad and start - pad < seconds(event.end):
                return True
            continue
        days = own_dates(event)
        if any(wall(t, zone).date() in days for t in range(start - pad, end + pad, STEP)):
            return True
    return False


def oracle_free(slot: TimeSlot, busy: list[BusyEvent], config: SchedulingConfig) -> bool:
    start, end = seconds(slot.start), seconds(slot.end)
    return oracle_working_time(start, end, config) and not oracle_blocked(start, end, busy, config)


def grid(day: date, zone: ZoneInfo) -> list[int]:
    """Every instant of ``day`` whose local wall clock reads :00 or :30, in order."""
    found: set[int] = set()
    for minute_of_day in range(0, 24 * 60, 30):
        naive = datetime.combine(day, time(minute_of_day // 60, minute_of_day % 60))
        for fold in (0, 1):
            instant = seconds(naive.replace(tzinfo=zone, fold=fold))
            if wall(instant, zone).replace(tzinfo=None) == naive:
                found.add(instant)
    return sorted(found)


def search_days(scenario: Scenario) -> list[date]:
    zone = ZoneInfo(scenario.config.timezone)
    first = wall(seconds(scenario.now), zone).date()
    if scenario.candidates:
        first = max(first, wall(seconds(scenario.candidates[0].start), zone).date())
    return [first + timedelta(days=k) for k in range(scenario.config.search_days)]


def free_grid_starts(scenario: Scenario, day: date, length: int) -> list[int]:
    zone = ZoneInfo(scenario.config.timezone)
    now = seconds(scenario.now)
    return [
        t
        for t in grid(day, zone)
        if t > now
        and oracle_working_time(t, t + length, scenario.config)
        and not oracle_blocked(t, t + length, scenario.busy, scenario.config)
    ]


# --------------------------------------------------------------------------- scenarios


CONFIG_ZONES = [
    "Europe/Berlin",
    "America/New_York",
    "Australia/Lord_Howe",  # 30-minute clock change
    "America/Santiago",  # midnight skipped or repeated
    "Asia/Kathmandu",  # +05:45
    "Pacific/Chatham",  # +12:45 / +13:45
]
INPUT_ZONES: list[tzinfo] = [
    UTC,
    BERLIN,
    NEW_YORK,
    ZoneInfo("Pacific/Kiritimati"),
    ZoneInfo("America/Los_Angeles"),
    timezone(timedelta(hours=5, minutes=30)),
]
BASES = [  # a day or so before clock changes in the configured zones, and plain days
    datetime(2026, 3, 27, 12, tzinfo=UTC),
    datetime(2026, 10, 23, 12, tzinfo=UTC),
    datetime(2026, 3, 6, 12, tzinfo=UTC),
    datetime(2026, 10, 30, 12, tzinfo=UTC),
    datetime(2026, 4, 3, 12, tzinfo=UTC),
    datetime(2026, 10, 2, 12, tzinfo=UTC),
    datetime(2026, 9, 4, 12, tzinfo=UTC),
    datetime(2026, 9, 25, 12, tzinfo=UTC),
    datetime(2026, 12, 30, 12, tzinfo=UTC),
    datetime(2028, 2, 27, 12, tzinfo=UTC),
]
HOURS = [
    (time(0, 0), time(23, 59)),
    (time(9, 0), time(17, 0)),
    (time(8, 30), time(18, 0)),
    (time(0, 0), time(5, 0)),
]


@dataclass(frozen=True)
class Scenario:
    config: SchedulingConfig
    now: datetime
    candidates: list[TimeSlot]
    busy: list[BusyEvent]

    def propose(self) -> SlotProposal:
        return propose_slot(self.candidates, self.busy, now=self.now, config=self.config)


def instant_near(draw: st.DrawFn, base: datetime, span_days: int) -> datetime:
    offset = timedelta(minutes=5 * draw(st.integers(-288, span_days * 288)))
    return (base + offset).astimezone(draw(st.sampled_from(INPUT_ZONES)))


@st.composite
def scenarios(draw: st.DrawFn) -> Scenario:
    hours = draw(st.sampled_from(HOURS))
    config = SchedulingConfig(
        timezone=draw(st.sampled_from(CONFIG_ZONES)),
        working_hours_start=hours[0],
        working_hours_end=hours[1],
        working_days=draw(st.sampled_from([[0, 1, 2, 3, 4], list(range(7)), [5, 6], [2]])),
        default_meeting_minutes=draw(st.sampled_from([15, 30, 45, 60])),
        buffer_minutes=draw(st.sampled_from([0, 5, 15, 30])),
        alternatives=draw(st.integers(1, 5)),
        search_days=draw(st.integers(1, 4)),
    )
    base = draw(st.sampled_from(BASES))
    candidates = []
    for _ in range(draw(st.integers(0, 3))):
        start = instant_near(draw, base, 3)
        length = timedelta(minutes=5 * draw(st.integers(1, 48)))
        candidates.append(TimeSlot(start=start, end=(start + length).astimezone(start.tzinfo)))
    busy = []
    for _ in range(draw(st.integers(0, 10))):
        transparent = draw(st.integers(0, 4)) == 0
        if draw(st.integers(0, 3)) == 0:
            # All-day: midnight to midnight in the calendar's zone, which may not be the
            # manager's zone.
            calendar_zone = draw(st.sampled_from([ZoneInfo(config.timezone), *INPUT_ZONES]))
            first = base.astimezone(calendar_zone).date() + timedelta(draw(st.integers(-1, 4)))
            last = first + timedelta(days=draw(st.integers(1, 2)))
            busy.append(
                BusyEvent(
                    start=datetime.combine(first, time(0), tzinfo=calendar_zone),
                    end=datetime.combine(last, time(0), tzinfo=calendar_zone),
                    all_day=True,
                    transparent=transparent,
                )
            )
            continue
        start = instant_near(draw, base, 4)
        length = timedelta(minutes=5 * draw(st.integers(1, 600)))
        busy.append(
            BusyEvent(
                start=start,
                end=(start + length).astimezone(start.tzinfo),
                transparent=transparent,
            )
        )
    busy += [BusyEvent(start=c.start, end=c.end) for c in candidates if draw(st.booleans())]
    return Scenario(
        config=config, now=instant_near(draw, base, 2), candidates=candidates, busy=busy
    )


# --------------------------------------------------------------------------- properties


@settings(max_examples=400, deadline=None)
@given(scenarios())
def test_every_slot_handed_back_is_free_by_the_independent_oracle(scenario: Scenario) -> None:
    proposal = scenario.propose()
    now = seconds(scenario.now)

    returned = ([proposal.slot] if proposal.slot else []) + proposal.alternatives
    for slot in returned:
        assert seconds(slot.start) > now
        assert oracle_free(slot, scenario.busy, scenario.config), slot


@settings(max_examples=300, deadline=None)
@given(scenarios())
def test_the_chosen_candidate_is_the_first_one_the_oracle_accepts(scenario: Scenario) -> None:
    proposal = scenario.propose()
    now = seconds(scenario.now)

    usable = [
        c
        for c in scenario.candidates
        if seconds(c.start) > now and oracle_free(c, scenario.busy, scenario.config)
    ]
    if usable:
        assert proposal.status is SlotStatus.PROPOSED_FREE
        assert proposal.slot == usable[0]
    else:
        assert proposal.slot is None
        assert proposal.status is (
            SlotStatus.COUNTER_PROPOSAL if scenario.candidates else SlotStatus.NO_VALID_TIME
        )


@settings(max_examples=300, deadline=None)
@given(scenarios())
def test_alternatives_take_the_earliest_free_grid_slot_of_each_day_and_skip_no_day(
    scenario: Scenario,
) -> None:
    proposal = scenario.propose()
    if proposal.status is SlotStatus.PROPOSED_FREE:
        return
    zone = ZoneInfo(scenario.config.timezone)
    if scenario.candidates:
        length = seconds(scenario.candidates[0].end) - seconds(scenario.candidates[0].start)
    else:
        length = scenario.config.default_meeting_minutes * 60

    by_day: dict[date, list[int]] = {}
    for alternative in proposal.alternatives:
        start = seconds(alternative.start)
        local = wall(start, zone)
        assert (local.minute, local.second) in ((0, 0), (30, 0))
        assert seconds(alternative.end) - start == length
        by_day.setdefault(local.date(), []).append(start)
    assert set(by_day) <= set(search_days(scenario))

    taken = 0
    for day in search_days(scenario):
        if taken >= scenario.config.alternatives:
            break
        free = free_grid_starts(scenario, day, length)
        chosen = by_day.get(day, [])
        if not free:
            assert chosen == []
            continue
        assert chosen, f"{day} has a free slot but no alternative"
        assert chosen[0] == free[0]
        assert len(chosen) <= 2
        if len(chosen) == 2:
            assert chosen[0] + length <= chosen[1]  # distinct and not overlapping
            assert wall(chosen[0], zone).time() < wall(chosen[1], zone).time()
        taken += len(chosen)


# --------------------------------------------------------------------------- examples


def at(day: int, hour: int, minute: int = 0, zone: ZoneInfo = BERLIN, month: int = 3) -> datetime:
    return datetime(2026, month, day, hour, minute, tzinfo=zone)


def slot(start: datetime, minutes: int = 30) -> TimeSlot:
    return TimeSlot(start=start, end=start + timedelta(minutes=minutes))


ROUND_THE_CLOCK = SchedulingConfig(
    working_hours_start=time(0, 0), working_hours_end=time(23, 59), working_days=list(range(7))
)


def test_an_event_longer_than_a_day_blocks_the_whole_day_in_between() -> None:
    event = BusyEvent(start=at(2, 15), end=at(4, 11))  # Monday 15:00 to Wednesday 11:00

    assert not is_accepted(slot(at(3, 9)), [event], SchedulingConfig())
    assert not is_accepted(slot(at(3, 16, 30)), [event], SchedulingConfig())
    assert not is_accepted(slot(at(4, 10, 30)), [event], SchedulingConfig())
    assert is_accepted(slot(at(4, 11)), [event], SchedulingConfig())


def test_a_chain_of_overlapping_events_pushes_the_first_alternative_past_all_of_them() -> None:
    events = [
        BusyEvent(start=at(3, 9), end=at(3, 10)),
        BusyEvent(start=at(3, 9, 30), end=at(3, 11)),
        BusyEvent(start=at(3, 10, 55), end=at(3, 12)),
        BusyEvent(start=at(3, 9, 0), end=at(3, 17), transparent=True),
    ]

    proposal = propose_slot(
        [slot(at(3, 9))], events, now=at(2, 8), config=SchedulingConfig(alternatives=1)
    )

    assert [a.start for a in proposal.alternatives] == [at(3, 12)]


def test_a_transparent_event_does_not_hide_an_opaque_one_under_it() -> None:
    events = [
        BusyEvent(start=at(3, 9), end=at(3, 17), transparent=True),
        BusyEvent(start=at(3, 10), end=at(3, 11)),
    ]

    assert not is_accepted(slot(at(3, 10, 30)), events, SchedulingConfig())


def test_the_buffer_is_exact_on_both_sides() -> None:
    config = SchedulingConfig(buffer_minutes=15)
    event = [BusyEvent(start=at(3, 10), end=at(3, 11))]

    assert is_accepted(slot(at(3, 9, 15)), event, config)  # ends 09:45, exactly 15 before
    assert not is_accepted(slot(at(3, 9, 20)), event, config)  # ends 09:50
    assert is_accepted(slot(at(3, 11, 15)), event, config)  # starts exactly 15 after
    assert not is_accepted(slot(at(3, 11, 10)), event, config)


def test_a_slot_partly_inside_working_hours_is_not_free() -> None:
    config = SchedulingConfig()

    assert not is_accepted(slot(at(3, 8, 45)), [], config)
    assert not is_accepted(slot(at(3, 16, 45)), [], config)
    assert is_accepted(slot(at(3, 16, 30)), [], config)  # ends exactly at 17:00


def test_an_all_day_event_on_the_short_and_long_clock_change_days() -> None:
    spring = BusyEvent(start=at(29, 0), end=at(30, 0), all_day=True)  # a 23-hour day
    autumn = BusyEvent(
        start=at(25, 0, month=10), end=at(26, 0, month=10), all_day=True
    )  # a 25-hour day
    second_two_thirty = datetime(2026, 10, 25, 1, 30, tzinfo=UTC)  # 02:30 CET, second time

    assert not is_accepted(slot(at(29, 23, 30)), [spring], ROUND_THE_CLOCK)
    assert is_accepted(slot(at(30, 0)), [spring], ROUND_THE_CLOCK)
    assert not is_accepted(slot(second_two_thirty), [autumn], ROUND_THE_CLOCK)
    assert is_accepted(slot(at(26, 0, month=10)), [autumn], ROUND_THE_CLOCK)


def test_a_new_york_time_in_the_three_weeks_the_offsets_differ_by_five_hours() -> None:
    # 16 March: New York on EDT (-4), Berlin still on CET (+1). 10:00 EDT is 15:00 CET.
    morning_in_new_york = slot(datetime(2026, 3, 16, 10, 0, tzinfo=NEW_YORK))
    late_in_new_york = slot(datetime(2026, 3, 16, 11, 30, tzinfo=NEW_YORK))  # 16:30 CET
    later_in_new_york = slot(datetime(2026, 3, 16, 12, 0, tzinfo=NEW_YORK))  # 17:00 CET

    assert is_accepted(morning_in_new_york, [], SchedulingConfig())
    assert is_accepted(late_in_new_york, [], SchedulingConfig())
    assert not is_accepted(later_in_new_york, [], SchedulingConfig())


def test_a_meeting_that_crosses_midnight_in_the_managers_zone_is_never_free() -> None:
    # 18:30 to 19:30 in New York on 16 March is 23:30 to 00:30 in Berlin.
    crossing = slot(datetime(2026, 3, 16, 18, 30, tzinfo=NEW_YORK), minutes=60)

    proposal = propose_slot([crossing], [], now=at(2, 8), config=ROUND_THE_CLOCK)

    assert proposal.status is SlotStatus.COUNTER_PROPOSAL
    assert proposal.notes[0].endswith("is outside working hours")


def test_alternatives_never_start_at_or_before_now() -> None:
    now = datetime(2026, 3, 3, 10, 0, 1, tzinfo=BERLIN)

    proposal = propose_slot([], [], now=now, config=SchedulingConfig(alternatives=1))

    assert [a.start for a in proposal.alternatives] == [at(3, 10, 30)]


def test_notes_never_carry_event_titles() -> None:
    secret = "Board: acquisition of Example GmbH with ceo@example.com"
    events = [
        BusyEvent(start=at(3, 9), end=at(3, 17), summary=secret),
        BusyEvent(start=at(4, 0), end=at(5, 0), summary=secret, all_day=True),
    ]

    proposal = propose_slot(
        [slot(at(3, 10)), slot(at(4, 10))],
        events,
        now=at(2, 8),
        config=SchedulingConfig(search_days=2),
    )

    assert proposal.notes
    assert all("Example" not in note and "@" not in note for note in proposal.notes)


# ------------------------------------------------------------- all-day events from other zones
#
# An all-day event is a set of calendar dates. Whatever zone the calendar that holds it is
# in, it blocks those dates as whole days in the manager's zone.

ALL_DAY_ZONES = [
    "Europe/Berlin",
    "UTC",
    "America/Los_Angeles",
    "Pacific/Kiritimati",  # +14
    "Pacific/Pago_Pago",  # -11
    "Asia/Tokyo",
    "Asia/Kathmandu",
]


@pytest.mark.parametrize("calendar_zone", ALL_DAY_ZONES)
def test_an_all_day_event_blocks_its_own_dates_in_the_managers_zone(calendar_zone: str) -> None:
    zone = ZoneInfo(calendar_zone)
    event = BusyEvent(
        start=datetime(2026, 3, 3, tzinfo=zone), end=datetime(2026, 3, 4, tzinfo=zone), all_day=True
    )

    assert not is_accepted(slot(at(3, 0)), [event], ROUND_THE_CLOCK)
    assert not is_accepted(slot(at(3, 23, 29)), [event], ROUND_THE_CLOCK)
    assert is_accepted(slot(at(2, 23, 29)), [event], ROUND_THE_CLOCK)
    assert is_accepted(slot(at(4, 0)), [event], ROUND_THE_CLOCK)


@pytest.mark.parametrize("calendar_zone", ALL_DAY_ZONES)
def test_an_all_day_event_over_three_dates_blocks_exactly_those_three_days(
    calendar_zone: str,
) -> None:
    zone = ZoneInfo(calendar_zone)
    event = BusyEvent(
        start=datetime(2026, 3, 3, tzinfo=zone), end=datetime(2026, 3, 6, tzinfo=zone), all_day=True
    )

    free = [day for day in range(1, 9) if is_accepted(slot(at(day, 12)), [event], ROUND_THE_CLOCK)]

    assert free == [1, 2, 6, 7, 8]


def test_a_los_angeles_holiday_on_monday_leaves_tuesday_afternoon_in_berlin_free() -> None:
    # Read as instants, the LA all-day Monday 2 March would block Berlin until Tuesday 09:00.
    la = ZoneInfo("America/Los_Angeles")
    monday = BusyEvent(
        start=datetime(2026, 3, 2, tzinfo=la), end=datetime(2026, 3, 3, tzinfo=la), all_day=True
    )

    proposal = propose_slot(
        [slot(at(2, 10))], [monday], now=at(1, 8), config=SchedulingConfig(alternatives=1)
    )

    assert proposal.status is SlotStatus.COUNTER_PROPOSAL
    assert [a.start for a in proposal.alternatives] == [at(3, 9)]


def test_the_buffer_pads_an_all_day_event_by_the_managers_midnights() -> None:
    config = SchedulingConfig(
        working_hours_start=time(0, 0),
        working_hours_end=time(23, 59),
        working_days=list(range(7)),
        buffer_minutes=30,
    )
    kiritimati = ZoneInfo("Pacific/Kiritimati")
    event = BusyEvent(
        start=datetime(2026, 3, 3, tzinfo=kiritimati),
        end=datetime(2026, 3, 4, tzinfo=kiritimati),
        all_day=True,
    )

    assert is_accepted(slot(at(2, 23)), [event], config)  # ends 23:30, 30 minutes before midnight
    assert not is_accepted(slot(at(2, 23, 5)), [event], config)
    assert is_accepted(slot(at(4, 0, 30)), [event], config)
    assert not is_accepted(slot(at(4, 0, 25)), [event], config)


# ------------------------------------------------------------------- dates at the end of time


EXTREME_ZONES: list[tzinfo] = [
    UTC,
    BERLIN,
    NEW_YORK,
    ZoneInfo("Pacific/Kiritimati"),
    ZoneInfo("Pacific/Pago_Pago"),
    timezone(timedelta(hours=-12)),
    timezone(timedelta(hours=14)),
]
LAST_EVENING = datetime(9999, 12, 31, 23, 30)
FIRST_MORNING = datetime(1, 1, 1, 0, 30)


@pytest.mark.parametrize("zone", EXTREME_ZONES, ids=str)
@pytest.mark.parametrize("naive", [LAST_EVENING, FIRST_MORNING, datetime(9999, 12, 28, 10)])
def test_the_slot_finder_never_overflows_at_the_ends_of_the_calendar(
    zone: tzinfo, naive: datetime
) -> None:
    config = SchedulingConfig(search_days=60, alternatives=10, buffer_minutes=240)
    start = naive.replace(tzinfo=zone)
    candidate = TimeSlot(start=start, end=datetime.max.replace(tzinfo=zone))
    events = [
        BusyEvent(start=start, end=datetime.max.replace(tzinfo=zone)),
        BusyEvent(start=datetime.min.replace(tzinfo=zone), end=start, all_day=True),
    ]

    for now in (start, datetime(2026, 3, 2, tzinfo=BERLIN)):
        proposal = propose_slot([candidate], events, now=now, config=config)
        window = search_window([candidate], now=now, config=config)

        assert proposal.status is SlotStatus.COUNTER_PROPOSAL
        assert proposal.notes
        assert window[0] < window[1]


def test_an_event_spanning_all_of_time_blocks_every_alternative() -> None:
    everything = BusyEvent(
        start=datetime.min.replace(tzinfo=timezone(timedelta(hours=14))),
        end=datetime.max.replace(tzinfo=timezone(timedelta(hours=-12))),
    )

    proposal = propose_slot([], [everything], now=at(2, 8), config=SchedulingConfig())

    assert proposal.alternatives == []
    assert not is_accepted(slot(at(3, 10)), [everything], SchedulingConfig())


def test_an_out_of_range_candidate_is_noted_without_its_instant_being_converted() -> None:
    start = LAST_EVENING.replace(tzinfo=timezone(timedelta(hours=-5)))  # year 10000 in UTC
    candidate = TimeSlot(start=start, end=datetime.max.replace(tzinfo=start.tzinfo))

    proposal = propose_slot([candidate], [], now=at(2, 8), config=SchedulingConfig())

    assert proposal.notes[0].endswith("is out of range")
    assert len(proposal.alternatives) == SchedulingConfig().alternatives


def any_time(zones: list[tzinfo]) -> st.SearchStrategy[datetime]:
    return st.datetimes(
        min_value=datetime(1, 1, 1),
        max_value=datetime(9999, 12, 31, 23, 59),
        timezones=st.sampled_from(zones),
    )


def cheap_blocked(slot: TimeSlot, busy: list[BusyEvent], config: SchedulingConfig) -> bool:
    """The oracle's rule without sampling, for events that may span thousands of years."""
    zone = ZoneInfo(config.timezone)
    pad = config.buffer_minutes * 60
    start, end = seconds(slot.start), seconds(slot.end)
    for event in busy:
        if event.transparent:
            continue
        if not event.all_day:
            if seconds(event.start) < end + pad and start - pad < seconds(event.end):
                return True
            continue
        first = event.start.date()
        last = (
            max(first, event.end.date() - timedelta(days=1)) if event.end.date() > first else first
        )
        if wall(start - pad, zone).date() <= last and first <= wall(end + pad - 1, zone).date():
            return True
    return False


@settings(max_examples=300, deadline=None)
@given(
    times=st.lists(any_time(EXTREME_ZONES), min_size=2, max_size=8),
    all_day=st.lists(st.booleans(), min_size=4, max_size=4),
    now=any_time(EXTREME_ZONES),
)
def test_any_datetime_reaching_the_slot_finder_gives_an_answer_and_only_free_slots(
    times: list[datetime], all_day: list[bool], now: datetime
) -> None:
    config = SchedulingConfig(search_days=5, alternatives=4, buffer_minutes=15)
    candidates = [TimeSlot(start=a, end=b) for a, b in zip(times[::2], times[1::2], strict=False)]
    events = [
        BusyEvent(start=a, end=b, all_day=flag)
        for (a, b), flag in zip(zip(times[1::2], times[2::2], strict=False), all_day, strict=False)
    ]

    proposal = propose_slot(candidates, events, now=now, config=config)
    search_window(candidates, now=now, config=config)
    for candidate in candidates:
        propose_slot([candidate], events, now=now, config=config)

    for found in [proposal.slot, *proposal.alternatives]:
        if found is not None:
            assert oracle_working_time(seconds(found.start), seconds(found.end), config)
            assert not cheap_blocked(found, events, config)
