"""Tests for turning the model's proposed meeting times into validated slots."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from assistant.config import SchedulingConfig
from assistant.domain.models import MeetingDetails, ProposedTime, TimeSlot
from assistant.scheduling.times import (
    MAX_DURATION_MINUTES,
    MIN_DURATION_MINUTES,
    resolve_proposed_times,
)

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


# --------------------------------------------------------------------------- end and duration


def test_a_stated_end_after_the_start_is_used() -> None:
    slot = only_slot(proposed("2026-03-10T10:00", end_local="2026-03-10T11:15"), duration=30)

    assert slot.end == datetime(2026, 3, 10, 11, 15, tzinfo=BERLIN)


@pytest.mark.parametrize("minutes", [5, 45, 480])
def test_the_meeting_duration_is_used_when_no_end_is_given(minutes: int) -> None:
    slot = only_slot(proposed("2026-03-10T09:00"), duration=minutes)

    assert slot.end.astimezone(UTC) - slot.start.astimezone(UTC) == timedelta(minutes=minutes)


@pytest.mark.parametrize("minutes", [0, 4, 481, -30])
def test_an_implausible_meeting_duration_falls_back_to_the_default(minutes: int) -> None:
    slot = only_slot(proposed("2026-03-10T09:00"), duration=minutes)

    assert slot.end == datetime(2026, 3, 10, 9, 30, tzinfo=BERLIN)


def test_the_configuration_has_the_same_bounds_for_the_default_length() -> None:
    """The configured default length accepts exactly what a length stated in an email may be."""
    for minutes in (MIN_DURATION_MINUTES, MAX_DURATION_MINUTES):
        SchedulingConfig(default_meeting_minutes=minutes)
    for minutes in (MIN_DURATION_MINUTES - 1, MAX_DURATION_MINUTES + 1):
        with pytest.raises(ValueError, match="DEFAULT_MEETING_MINUTES"):
            SchedulingConfig(default_meeting_minutes=minutes)


@pytest.mark.parametrize("end_local", ["2026-03-10T10:00", "2026-03-10T09:00"])
def test_an_end_not_after_the_start_is_noted_and_the_default_duration_used(end_local: str) -> None:
    slots, notes = resolve(
        proposed("2026-03-10T10:00", end_local=end_local, phrase="10 to 9"), duration=45
    )

    assert [s.end for s in slots] == [datetime(2026, 3, 10, 10, 45, tzinfo=BERLIN)]
    assert len(notes) == 1
    assert "'10 to 9'" in notes[0]
    assert "45 minutes" in notes[0]


@pytest.mark.parametrize("end_local", ["eleven", "2026-03-10T11:61", "2026-03-10"])
def test_an_unreadable_end_is_noted_and_the_default_duration_used(end_local: str) -> None:
    slots, notes = resolve(proposed("2026-03-10T10:00", end_local=end_local, phrase="10 till late"))

    assert [s.end for s in slots] == [datetime(2026, 3, 10, 10, 30, tzinfo=BERLIN)]
    assert len(notes) == 1
    assert "'10 till late'" in notes[0]
    assert "30 minutes" in notes[0]


@pytest.mark.parametrize("end_local", ["", "  "])
def test_an_empty_end_counts_as_not_given(end_local: str) -> None:
    slots, notes = resolve(proposed("2026-03-10T10:00", end_local=end_local))

    assert [s.end for s in slots] == [datetime(2026, 3, 10, 10, 30, tzinfo=BERLIN)]
    assert notes == []


def test_an_end_skipped_by_the_clock_change_is_noted_and_the_default_duration_used() -> None:
    slots, notes = resolve(proposed("2026-03-29T01:30", end_local="2026-03-29T02:30"))

    assert [s.end.astimezone(UTC) for s in slots] == [datetime(2026, 3, 29, 1, 0, tzinfo=UTC)]
    assert len(notes) == 1


def test_the_end_is_read_in_the_same_zone_as_the_start() -> None:
    slot = only_slot(
        proposed("2026-03-10T10:00", end_local="2026-03-10T11:00", timezone="America/New_York")
    )

    assert slot.end == datetime(2026, 3, 10, 11, 0, tzinfo=NEW_YORK)
    assert slot.end.tzinfo is NEW_YORK


# --------------------------------------------------------------------------- past times


@pytest.mark.parametrize(
    "start_local", ["2026-03-02T08:00", "2026-03-02T09:00", "2026-02-27T15:00"]
)
def test_a_start_not_after_the_email_date_is_dropped_with_a_note(start_local: str) -> None:
    slots, notes = resolve(proposed(start_local, phrase="this morning"))

    assert slots == []
    assert len(notes) == 1
    assert "'this morning'" in notes[0]
    assert "email" in notes[0]


def test_the_past_check_compares_instants_not_wall_clocks() -> None:
    # 03:30 in New York is 09:30 in Berlin, after the 09:00 email.
    email_date = datetime(2026, 3, 2, 9, 0, tzinfo=BERLIN)

    slots, _ = resolve(
        proposed("2026-03-02T03:30", timezone="America/New_York"), email_date=email_date
    )

    assert len(slots) == 1


# --------------------------------------------------------------------------- weekdays


@pytest.mark.parametrize(
    ("phrase", "start_local"),
    [
        ("Tuesday at 10", "2026-03-10T10:00"),
        ("tue 10am", "2026-03-10T10:00"),
        ("Tues. 10 March", "2026-03-10T10:00"),
        ("Thurs 12 March", "2026-03-12T10:00"),
        ("Dienstag um 10 Uhr", "2026-03-10T10:00"),
        ("am Dienstagvormittag", "2026-03-10T10:00"),
        ("Sonnabend um 10", "2026-03-14T10:00"),
        ("Samstag um 10", "2026-03-14T10:00"),
        ("Di., 10.3. um 10 Uhr", "2026-03-10T10:00"),
        ("Di, 10.3.", "2026-03-10T10:00"),
        ("Di 10.3. 10 Uhr", "2026-03-10T10:00"),
        ("So, 15.3. 15 Uhr", "2026-03-15T15:00"),
    ],
)
def test_a_weekday_that_matches_the_date_keeps_the_time(phrase: str, start_local: str) -> None:
    slots, notes = resolve(proposed(start_local, phrase=phrase))

    assert len(slots) == 1
    assert notes == []


@pytest.mark.parametrize(
    ("phrase", "named"),
    [
        ("Tuesday at 10", "Tuesday"),
        ("TUESDAY at 10", "Tuesday"),
        ("Sat. morning", "Saturday"),
        ("Sun, 11 March", "Sunday"),
        ("Donnerstag um 10", "Thursday"),
        ("Sonnabend um 10", "Saturday"),
        ("montags um 10", "Monday"),
        ("Fr. 13.3. 10 Uhr", "Friday"),
        ("So 15.3. 10 Uhr", "Sunday"),
        ("Mo, 11.3.", "Monday"),
    ],
)
def test_a_weekday_that_disagrees_with_the_date_drops_the_time(phrase: str, named: str) -> None:
    # 2026-03-11 is a Wednesday.
    slots, notes = resolve(proposed("2026-03-11T10:00", phrase=phrase))

    assert slots == []
    assert len(notes) == 1
    assert named in notes[0]
    assert "Wednesday" in notes[0]


@pytest.mark.parametrize(
    "phrase",
    [
        "so gegen 15 Uhr",
        "Do you have time at 10?",
        "Sofort, 10 Uhr",
        "a monthly review on 11 March",
        "sunny side up, 11 March",
        "satisfied with 11 March",
        "fried chicken at 10",
        "Wednesday-ish, 11 March",
        "Mittwoch, 11. M\u00e4rz",
        "Mi., 11.3.",
    ],
)
def test_words_that_are_not_other_weekday_names_are_ignored(phrase: str) -> None:
    # 2026-03-11 is a Wednesday.
    slots, notes = resolve(proposed("2026-03-11T10:00", phrase=phrase))

    assert len(slots) == 1
    assert notes == []


def test_the_weekday_is_checked_against_the_local_date_in_the_stated_zone() -> None:
    # Tuesday 22:00 in New York is already Wednesday in Berlin.
    slots, notes = resolve(
        proposed("2026-03-10T22:00", timezone="America/New_York", phrase="Tuesday 10pm ET")
    )

    assert len(slots) == 1
    assert notes == []


# --------------------------------------------------------------------------- the result


def test_slots_are_sorted_by_start_and_keep_their_own_zone() -> None:
    slots, _ = resolve(
        proposed("2026-03-12T10:00"),
        proposed("2026-03-10T10:00", timezone="America/New_York"),
        proposed("2026-03-11T10:00", timezone="UTC"),
    )

    assert [s.start.astimezone(UTC).day for s in slots] == [10, 11, 12]
    assert slots[0].start.tzinfo is NEW_YORK
    assert slots[1].start.utcoffset() == timedelta(0)
    assert slots[2].start.tzinfo is BERLIN


def test_the_same_instant_proposed_twice_is_kept_once() -> None:
    slots, _ = resolve(
        proposed("2026-03-10T10:00", phrase="Tuesday 10:00"),
        proposed("2026-03-10T09:00", timezone="UTC", phrase="Tuesday 9:00 UTC"),
        proposed("2026-03-10T10:00", phrase="10 March, 10am"),
    )

    assert len(slots) == 1
    assert slots[0].start.tzinfo is BERLIN


def test_the_same_start_with_different_ends_gives_two_slots() -> None:
    slots, _ = resolve(
        proposed("2026-03-10T10:00"),
        proposed("2026-03-10T10:00", end_local="2026-03-10T11:00"),
    )

    assert [s.end.hour for s in slots] == [10, 11]


def test_quoted_phrases_in_notes_are_collapsed_and_capped() -> None:
    phrase = "sometime\n\n   next    week, " + "or maybe the week after " * 10

    _, notes = resolve(proposed("2026-03-10T10:00", timezone=None, phrase=phrase))

    quoted = notes[0].split("'")[1]
    assert quoted.startswith("sometime next week, or maybe")
    assert "\n" not in quoted
    assert "  " not in quoted
    assert len(quoted) <= 80


def test_every_dropped_or_adjusted_time_has_its_own_note() -> None:
    slots, notes = resolve(
        proposed("2026-03-10T10:00", timezone=None, phrase="a"),
        proposed("garbage", phrase="b"),
        proposed("2026-03-01T10:00", phrase="c"),
        proposed("2026-03-11T10:00", phrase="Tuesday"),
    )

    assert len(slots) == 1
    assert [n.split("'")[1] for n in notes] == ["a", "garbage", "c", "Tuesday"]
