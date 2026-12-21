"""Tests for turning the model's proposed meeting times into validated slots."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from assistant.config import SchedulingConfig
from assistant.domain.models import MeetingDetails, ProposedTime, TimeSlot
from assistant.scheduling.times import resolve_proposed_times

BERLIN = ZoneInfo("Europe/Berlin")
NEW_YORK = ZoneInfo("America/New_York")
CONFIG = SchedulingConfig()
EMAIL_DATE = datetime(2026, 3, 2, 9, 0, tzinfo=BERLIN)  # a Monday


def proposed(
    start_local: str,
    *,
    end_local: str | None = None,
    timezone: str | None = "Europe/Berlin",
    phrase: str = "the proposed time",
) -> ProposedTime:
    return ProposedTime(
        start_local=start_local, end_local=end_local, timezone=timezone, source_phrase=phrase
    )


def resolve(
    *times: ProposedTime,
    duration: int | None = None,
    email_date: datetime = EMAIL_DATE,
    config: SchedulingConfig = CONFIG,
) -> tuple[list[TimeSlot], list[str]]:
    meeting = MeetingDetails(
        topic="Sync", duration_minutes=duration, location=None, proposed=list(times)
    )
    return resolve_proposed_times(meeting, email_date=email_date, config=config)


def only_slot(*times: ProposedTime, duration: int | None = None) -> TimeSlot:
    slots, _ = resolve(*times, duration=duration)
    assert len(slots) == 1
    return slots[0]


# --------------------------------------------------------------------------- parsing


def test_a_valid_time_becomes_a_slot_of_the_default_length_in_its_zone() -> None:
    slots, notes = resolve(proposed("2026-03-10T10:00"))

    assert slots == [
        TimeSlot(
            start=datetime(2026, 3, 10, 10, 0, tzinfo=BERLIN),
            end=datetime(2026, 3, 10, 10, 30, tzinfo=BERLIN),
        )
    ]
    assert slots[0].start.tzinfo is BERLIN
    assert notes == []


def test_seconds_in_the_start_time_are_tolerated() -> None:
    slot = only_slot(proposed("2026-03-10T10:00:00"))

    assert slot.start == datetime(2026, 3, 10, 10, 0, tzinfo=BERLIN)


@pytest.mark.parametrize("start_local", ["next Tuesday", "2026-03-10", "10:00", "2026-03-10T25:00"])
def test_an_unreadable_start_is_dropped_with_a_note(start_local: str) -> None:
    slots, notes = resolve(proposed(start_local, phrase="Tuesday morning"))

    assert slots == []
    assert len(notes) == 1
    assert "could not read" in notes[0]
    assert "'Tuesday morning'" in notes[0]


def test_an_impossible_date_is_dropped_with_a_note() -> None:
    slots, notes = resolve(proposed("2026-02-30T10:00", phrase="30 February"))

    assert slots == []
    assert len(notes) == 1
    assert "'30 February'" in notes[0]


def test_an_empty_proposal_list_gives_no_slots_and_no_notes() -> None:
    assert resolve() == ([], [])


def test_a_naive_email_date_is_rejected() -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        resolve(proposed("2026-03-10T10:00"), email_date=datetime(2026, 3, 2, 9, 0))


# --------------------------------------------------------------------------- time zones


@pytest.mark.parametrize("zone", [None, "", "   "])
def test_a_missing_zone_falls_back_to_the_manager_zone_with_a_note(zone: str | None) -> None:
    slots, notes = resolve(proposed("2026-03-10T10:00", timezone=zone, phrase="Tuesday at 10"))

    assert [s.start for s in slots] == [datetime(2026, 3, 10, 10, 0, tzinfo=BERLIN)]
    assert notes == ["no time zone given for 'Tuesday at 10', assumed Europe/Berlin"]


def test_the_fallback_zone_comes_from_the_configuration() -> None:
    config = SchedulingConfig(timezone="America/New_York")

    slots, notes = resolve(proposed("2026-03-10T10:00", timezone=None), config=config)

    assert slots[0].start.tzinfo is NEW_YORK
    assert notes[0].endswith("assumed America/New_York")


@pytest.mark.parametrize("zone", ["UTC", "utc", "Z", "z"])
def test_utc_and_z_mean_utc(zone: str) -> None:
    slot = only_slot(proposed("2026-07-10T10:00", timezone=zone))

    assert slot.start.utcoffset() == timedelta(0)
    assert slot.start.astimezone(UTC) == datetime(2026, 7, 10, 10, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    ("zone", "hours"),
    [
        ("CET", 1),
        ("CEST", 2),
        ("EET", 2),
        ("EEST", 3),
        ("GMT", 0),
        ("BST", 1),
        ("EST", -5),
        ("EDT", -4),
        ("CST", -6),
        ("CDT", -5),
        ("MST", -7),
        ("MDT", -6),
        ("PST", -8),
        ("PDT", -7),
        ("cet", 1),
    ],
)
def test_common_abbreviations_are_fixed_offsets(zone: str, hours: int) -> None:
    # In July, the IANA zones called CET and EET observe summer time; the abbreviation does not.
    slot = only_slot(proposed("2026-07-10T10:00", timezone=zone))

    assert slot.start.utcoffset() == timedelta(hours=hours)
    assert (slot.start.hour, slot.start.minute) == (10, 0)


@pytest.mark.parametrize(
    ("zone", "offset"),
    [
        ("+02:00", timedelta(hours=2)),
        ("+0200", timedelta(hours=2)),
        ("-03:30", timedelta(hours=-3, minutes=-30)),
        ("UTC+2", timedelta(hours=2)),
        ("utc+05:30", timedelta(hours=5, minutes=30)),
        ("GMT-5", timedelta(hours=-5)),
        ("UTC \u22125", timedelta(hours=-5)),  # Unicode minus sign
    ],
)
def test_written_offsets_are_understood(zone: str, offset: timedelta) -> None:
    slot = only_slot(proposed("2026-07-10T10:00", timezone=zone))

    assert slot.start.utcoffset() == offset


@pytest.mark.parametrize("zone", ["America/New_York", "america/new_york", " AMERICA/NEW_YORK "])
def test_iana_names_match_without_regard_to_case(zone: str) -> None:
    slot = only_slot(proposed("2026-07-10T10:00", timezone=zone))

    assert slot.start.tzinfo is NEW_YORK
    assert slot.start.utcoffset() == timedelta(hours=-4)


@pytest.mark.parametrize("zone", ["Mars/Olympus_Mons", "UTC+25", "+99:00", "Berlin time"])
def test_an_unknown_zone_falls_back_to_the_manager_zone_with_a_note(zone: str) -> None:
    slots, notes = resolve(proposed("2026-03-10T10:00", timezone=zone, phrase="10 o'clock"))

    assert [s.start for s in slots] == [datetime(2026, 3, 10, 10, 0, tzinfo=BERLIN)]
    assert len(notes) == 1
    assert "not recognised" in notes[0]
    assert "'10 o'clock'" in notes[0]
    assert notes[0].endswith("assumed Europe/Berlin")


# --------------------------------------------------------------------------- daylight saving


def test_a_local_time_skipped_by_the_clock_change_is_dropped_with_a_note() -> None:
    # Europe/Berlin jumps from 02:00 to 03:00 on 29 March 2026.
    slots, notes = resolve(proposed("2026-03-29T02:30", phrase="Sunday 2:30"))

    assert slots == []
    assert len(notes) == 1
    assert "'Sunday 2:30'" in notes[0]
    assert "does not exist" in notes[0]


def test_a_repeated_local_time_uses_its_first_occurrence() -> None:
    # Europe/Berlin repeats 02:00 to 03:00 on 25 October 2026.
    slot = only_slot(proposed("2026-10-25T02:30"))

    assert slot.start.astimezone(UTC) == datetime(2026, 10, 25, 0, 30, tzinfo=UTC)


def test_durations_are_added_in_real_time_across_the_clock_change() -> None:
    slot = only_slot(proposed("2026-03-29T01:30"), duration=60)

    assert slot.end.astimezone(UTC) - slot.start.astimezone(UTC) == timedelta(minutes=60)
    assert (slot.end.hour, slot.end.minute) == (3, 30)
    assert slot.end.utcoffset() == timedelta(hours=2)
