"""Property tests for the slot finder, including the daylight-saving change days."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta, timezone, tzinfo
from zoneinfo import ZoneInfo

from hypothesis import given, settings
from hypothesis import strategies as st

from assistant.config import SchedulingConfig
from assistant.domain.models import BusyEvent, SlotProposal, SlotStatus, TimeSlot
from assistant.scheduling.slots import propose_slot, search_window

from .support import is_accepted

BERLIN = ZoneInfo("Europe/Berlin")
INPUT_ZONES: list[tzinfo] = [
    BERLIN,
    UTC,
    ZoneInfo("America/New_York"),
    ZoneInfo("Asia/Kathmandu"),
    timezone(timedelta(hours=-3, minutes=-30)),
]
MARCH = datetime(2026, 3, 2, tzinfo=UTC)
SPRING_FORWARD = datetime(2026, 3, 28, 12, tzinfo=UTC)  # the day before 29 March
FALL_BACK = datetime(2026, 10, 24, 12, tzinfo=UTC)  # the day before 25 October
ROUND_THE_CLOCK = SchedulingConfig(
    working_hours_start=time(0, 0),
    working_hours_end=time(23, 59),
    working_days=[0, 1, 2, 3, 4, 5, 6],
)


@dataclass(frozen=True)
class Scenario:
    config: SchedulingConfig
    now: datetime
    candidates: list[TimeSlot]
    busy: list[BusyEvent]

    def propose(self, busy: list[BusyEvent] | None = None) -> SlotProposal:
        return propose_slot(
            self.candidates,
            self.busy if busy is None else busy,
            now=self.now,
            config=self.config,
        )


def utc(value: datetime) -> datetime:
    return value.astimezone(UTC)


def instants(base: datetime, span_days: int) -> st.SearchStrategy[datetime]:
    """Instants on a five-minute grid after ``base``, expressed in assorted zones."""
    steps = st.integers(0, span_days * 24 * 12)
    return st.builds(
        lambda step, zone: (base + timedelta(minutes=5 * step)).astimezone(zone),
        steps,
        st.sampled_from(INPUT_ZONES),
    )


def slots(base: datetime, span_days: int) -> st.SearchStrategy[TimeSlot]:
    return st.builds(
        lambda start, minutes: TimeSlot(
            start=start, end=(utc(start) + timedelta(minutes=minutes)).astimezone(start.tzinfo)
        ),
        instants(base, span_days),
        st.integers(1, 48).map(lambda n: n * 5),
    )


@st.composite
def busy_events(draw: st.DrawFn, base: datetime, span_days: int, zone: ZoneInfo) -> BusyEvent:
    transparent = draw(st.sampled_from([False, False, False, True]))
    if draw(st.integers(0, 4)) == 0:
        # All-day events run from local midnight to local midnight, as the adapter maps them.
        first = utc(base).astimezone(zone).date() + timedelta(days=draw(st.integers(-1, span_days)))
        days = draw(st.integers(1, 3))
        return BusyEvent(
            start=datetime.combine(first, time(0), tzinfo=zone),
            end=datetime.combine(first + timedelta(days=days), time(0), tzinfo=zone),
            transparent=transparent,
            all_day=True,
        )
    start = draw(instants(base, span_days))
    minutes = draw(st.integers(1, 96).map(lambda n: n * 5))
    end = (utc(start) + timedelta(minutes=minutes)).astimezone(start.tzinfo)
    return BusyEvent(start=start, end=end, transparent=transparent)


MARCH_BASES = st.just(MARCH)

configs = st.builds(
    SchedulingConfig,
    timezone=st.sampled_from(["Europe/Berlin", "America/New_York", "Asia/Kathmandu"]),
    working_hours_start=st.sampled_from([time(0, 0), time(8, 0), time(9, 0), time(9, 30)]),
    working_hours_end=st.sampled_from([time(16, 45), time(17, 0), time(18, 0), time(23, 59)]),
    working_days=st.sampled_from([[0, 1, 2, 3, 4], [0, 1, 2, 3, 4, 5, 6], [1, 3]]),
    default_meeting_minutes=st.sampled_from([15, 30, 60]),
    buffer_minutes=st.sampled_from([0, 10, 15, 30]),
    alternatives=st.integers(0, 5),
    search_days=st.integers(1, 10),
)

dst_configs = st.builds(
    lambda buffer, alternatives: ROUND_THE_CLOCK.model_copy(
        update={"buffer_minutes": buffer, "alternatives": alternatives}
    ),
    st.sampled_from([0, 15]),
    st.integers(1, 5),
)


@st.composite
def scenarios(
    draw: st.DrawFn,
    config_strategy: st.SearchStrategy[SchedulingConfig] = configs,
    bases: st.SearchStrategy[datetime] = MARCH_BASES,
    span_days: int = 21,
) -> Scenario:
    config = draw(config_strategy)
    base = draw(bases)
    zone = ZoneInfo(config.timezone)
    candidates = draw(st.lists(slots(base, span_days), max_size=4))
    busy = draw(st.lists(busy_events(base, span_days, zone), max_size=12))
    # Some candidates collide with an event, so conflicts are common rather than rare.
    busy += [BusyEvent(start=c.start, end=c.end) for c in candidates if draw(st.booleans())]
    return Scenario(
        config=config, now=draw(instants(base, span_days)), candidates=candidates, busy=busy
    )


dst_scenarios = scenarios(
    config_strategy=dst_configs,
    bases=st.sampled_from([SPRING_FORWARD, FALL_BACK]),
    span_days=2,
)


def returned_slots(proposal: SlotProposal) -> list[TimeSlot]:
    return ([proposal.slot] if proposal.slot else []) + proposal.alternatives


def check_slots_are_valid(scenario: Scenario, proposal: SlotProposal) -> None:
    """Free, after now, in order, never overlapping, on the half-hour grid, the right length."""
    zone = ZoneInfo(scenario.config.timezone)
    for timeslot in returned_slots(proposal):
        assert is_accepted(timeslot, scenario.busy, scenario.config)
        assert utc(timeslot.start) > utc(scenario.now)
        assert utc(timeslot.end) > utc(timeslot.start)

    if scenario.candidates:
        expected_length = utc(scenario.candidates[0].end) - utc(scenario.candidates[0].start)
    else:
        expected_length = timedelta(minutes=scenario.config.default_meeting_minutes)
    per_day: dict[date, int] = {}
    for alternative in proposal.alternatives:
        local = alternative.start.astimezone(zone)
        assert alternative.start.tzinfo is zone
        assert (local.minute, local.second, local.microsecond) in ((0, 0, 0), (30, 0, 0))
        assert utc(alternative.end) - utc(alternative.start) == expected_length
        per_day[local.date()] = per_day.get(local.date(), 0) + 1
    assert all(count <= 2 for count in per_day.values())
    assert len(proposal.alternatives) <= scenario.config.alternatives

    pairs = zip(proposal.alternatives, proposal.alternatives[1:], strict=False)
    assert all(utc(first.end) <= utc(second.start) for first, second in pairs)


# --------------------------------------------------------------------------- properties


@settings(max_examples=300, deadline=None)
@given(scenarios())
def test_every_returned_slot_is_free_after_now_and_well_formed(scenario: Scenario) -> None:
    check_slots_are_valid(scenario, scenario.propose())


@settings(max_examples=200, deadline=None)
@given(scenarios())
def test_the_first_usable_candidate_is_chosen_and_every_earlier_one_noted(
    scenario: Scenario,
) -> None:
    proposal = scenario.propose()

    usable = [
        index
        for index, candidate in enumerate(scenario.candidates)
        if utc(candidate.start) > utc(scenario.now)
        and is_accepted(candidate, scenario.busy, scenario.config)
    ]
    if usable:
        assert proposal.status is SlotStatus.PROPOSED_FREE
        assert proposal.slot == scenario.candidates[usable[0]]
        assert proposal.alternatives == []
        assert len(proposal.notes) == usable[0]
    else:
        expected = SlotStatus.COUNTER_PROPOSAL if scenario.candidates else SlotStatus.NO_VALID_TIME
        assert proposal.status is expected
        assert proposal.slot is None
        assert len(proposal.notes) == len(scenario.candidates) + (not proposal.alternatives)


@settings(max_examples=200, deadline=None)
@given(scenarios())
def test_results_are_deterministic_and_ignore_the_order_of_events(scenario: Scenario) -> None:
    first = scenario.propose()

    assert scenario.propose() == first
    assert scenario.propose(list(reversed(scenario.busy))) == first


@settings(max_examples=300, deadline=None)
@given(scenarios())
def test_events_outside_the_search_window_do_not_change_the_result(scenario: Scenario) -> None:
    start, end = search_window(scenario.candidates, now=scenario.now, config=scenario.config)
    inside = [e for e in scenario.busy if utc(e.end) > utc(start) and utc(e.start) < utc(end)]

    assert scenario.propose(inside) == scenario.propose()


@settings(max_examples=200, deadline=None)
@given(scenarios())
def test_the_search_window_contains_every_returned_slot(scenario: Scenario) -> None:
    start, end = search_window(scenario.candidates, now=scenario.now, config=scenario.config)

    assert utc(start) < utc(end)
    for timeslot in returned_slots(scenario.propose()):
        assert utc(start) <= utc(timeslot.start)
        assert utc(timeslot.end) <= utc(end)


@settings(max_examples=300, deadline=None)
@given(dst_scenarios)
def test_clock_change_days_give_no_invalid_or_overlapping_slots(scenario: Scenario) -> None:
    proposal = scenario.propose()

    check_slots_are_valid(scenario, proposal)
    for timeslot in returned_slots(proposal):
        for value in (timeslot.start, timeslot.end):
            assert utc(value).astimezone(value.tzinfo) == value  # an instant that exists


@settings(max_examples=100, deadline=None)
@given(dst_scenarios.map(lambda s: Scenario(s.config, s.now, [], s.busy)))
def test_clock_change_days_give_valid_alternatives_without_candidates(scenario: Scenario) -> None:
    check_slots_are_valid(scenario, scenario.propose())


# --------------------------------------------------------------------------- clock-change examples


def test_the_grid_skips_the_hour_lost_in_spring() -> None:
    now = datetime(2026, 3, 29, 0, 10, tzinfo=UTC)  # 01:10 in Berlin
    busy = [  # 01:30 until the clock jumps from 02:00 to 03:00
        BusyEvent(
            start=datetime(2026, 3, 29, 0, 30, tzinfo=UTC), end=datetime(2026, 3, 29, 1, tzinfo=UTC)
        )
    ]
    config = ROUND_THE_CLOCK.model_copy(update={"alternatives": 1})

    proposal = propose_slot([], busy, now=now, config=config)

    assert [a.start for a in proposal.alternatives] == [datetime(2026, 3, 29, 3, 0, tzinfo=BERLIN)]
    assert proposal.alternatives[0].start.utcoffset() == timedelta(hours=2)


def test_the_repeated_hour_in_autumn_offers_its_second_occurrence_when_the_first_is_busy() -> None:
    now = datetime(2026, 10, 24, 22, 0, tzinfo=UTC)  # midnight in Berlin
    first_occurrence = BusyEvent(
        start=datetime(2026, 10, 24, 22, 0, tzinfo=UTC),
        end=datetime(2026, 10, 25, 1, 0, tzinfo=UTC),
    )
    config = ROUND_THE_CLOCK.model_copy(update={"working_hours_end": time(5, 0)})

    proposal = propose_slot([], [first_occurrence], now=now, config=config)

    local = [(a.start.hour, a.start.minute, a.start.utcoffset()) for a in proposal.alternatives]
    assert local[:2] == [(2, 0, timedelta(hours=1)), (2, 30, timedelta(hours=1))]
