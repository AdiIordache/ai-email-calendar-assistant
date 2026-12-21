"""QA: adversarial tests for resolve_proposed_times. Expected instants are worked out by hand.

2026 clock changes used below (UTC instant of the change):
Europe/Berlin 29 Mar 01:00 (02:00 -> 03:00) and 25 Oct 01:00 (03:00 -> 02:00);
America/New_York 8 Mar 07:00 (02:00 -> 03:00) and 1 Nov 06:00 (02:00 -> 01:00);
Australia/Lord_Howe 4 Apr 15:00 (02:00 -> 01:30) and 3 Oct 15:30 (02:00 -> 02:30);
America/Santiago 5 Apr 03:00 (24:00 -> 23:00) and 6 Sep 04:00 (24:00 -> 01:00).
"""

from __future__ import annotations

import unicodedata
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from assistant.config import SchedulingConfig
from assistant.domain.models import MeetingDetails, ProposedTime, TimeSlot
from assistant.scheduling.times import resolve_proposed_times

BERLIN = ZoneInfo("Europe/Berlin")
CONFIG = SchedulingConfig()
EMAIL_DATE = datetime(2026, 1, 5, 9, 0, tzinfo=BERLIN)  # Monday


def proposal(
    start_local: str,
    *,
    zone: str | None = "Europe/Berlin",
    end_local: str | None = None,
    phrase: str = "the time",
) -> ProposedTime:
    return ProposedTime(
        start_local=start_local, end_local=end_local, timezone=zone, source_phrase=phrase
    )


def resolve(
    *times: ProposedTime,
    duration: int | None = None,
    email_date: datetime = EMAIL_DATE,
) -> tuple[list[TimeSlot], list[str]]:
    meeting = MeetingDetails(
        topic="Sync", duration_minutes=duration, location=None, proposed=list(times)
    )
    return resolve_proposed_times(meeting, email_date=email_date, config=CONFIG)


def utc(*args: int) -> datetime:
    return datetime(*args, tzinfo=UTC)


def start_in_utc(start_local: str, zone: str, phrase: str = "the time") -> datetime | None:
    slots, _ = resolve(proposal(start_local, zone=zone, phrase=phrase))
    return slots[0].start.astimezone(UTC) if slots else None


# ------------------------------------------------------------------------------ out-of-range dates


@pytest.mark.parametrize(
    ("start_local", "zone"),
    [
        ("9999-12-31T23:30", "-05:00"),  # the UTC instant would fall in the year 10000
        ("9999-12-31T23:30", "America/New_York"),
        ("9999-12-31T23:50", "UTC"),  # the start fits, start + 30 minutes does not
        ("0001-01-01T00:30", "+05:00"),  # the UTC instant would fall in the year 0
    ],
)
def test_a_date_that_cannot_be_represented_in_utc_is_dropped_with_a_note(
    start_local: str, zone: str
) -> None:
    slots, notes = resolve(proposal(start_local, zone=zone, phrase="end of time"))

    assert slots == []
    assert len(notes) == 1
    assert "'end of time'" in notes[0]
    assert "dropped" in notes[0]


# ------------------------------------------------------------------------------- clock-change days


@pytest.mark.parametrize(
    ("start_local", "zone", "expected"),
    [
        ("2026-03-29T01:59", "Europe/Berlin", utc(2026, 3, 29, 0, 59)),
        ("2026-03-29T02:00", "Europe/Berlin", None),
        ("2026-03-29T02:59", "Europe/Berlin", None),
        ("2026-03-29T03:00", "Europe/Berlin", utc(2026, 3, 29, 1, 0)),
        ("2026-10-25T01:59", "Europe/Berlin", utc(2026, 10, 24, 23, 59)),
        ("2026-10-25T02:00", "Europe/Berlin", utc(2026, 10, 25, 0, 0)),  # first of two
        ("2026-10-25T02:59", "Europe/Berlin", utc(2026, 10, 25, 0, 59)),  # first of two
        ("2026-10-25T03:00", "Europe/Berlin", utc(2026, 10, 25, 2, 0)),
        ("2026-03-08T01:59", "America/New_York", utc(2026, 3, 8, 6, 59)),
        ("2026-03-08T02:00", "America/New_York", None),
        ("2026-03-08T02:30", "America/New_York", None),
        ("2026-03-08T03:00", "America/New_York", utc(2026, 3, 8, 7, 0)),
        ("2026-11-01T01:00", "America/New_York", utc(2026, 11, 1, 5, 0)),  # first of two
        ("2026-11-01T01:30", "America/New_York", utc(2026, 11, 1, 5, 30)),  # first of two
        ("2026-11-01T02:00", "America/New_York", utc(2026, 11, 1, 7, 0)),
        ("2026-04-05T01:45", "Australia/Lord_Howe", utc(2026, 4, 4, 14, 45)),  # first of two
        ("2026-10-04T02:15", "Australia/Lord_Howe", None),  # 30-minute jump
        ("2026-10-04T02:30", "Australia/Lord_Howe", utc(2026, 10, 3, 15, 30)),
        ("2026-04-04T23:30", "America/Santiago", utc(2026, 4, 5, 2, 30)),  # first of two
        ("2026-09-06T00:30", "America/Santiago", None),  # midnight does not exist
    ],
)
def test_clock_change_days_resolve_to_the_right_instant_or_are_dropped(
    start_local: str, zone: str, expected: datetime | None
) -> None:
    assert start_in_utc(start_local, zone) == expected


def test_a_duration_ending_in_the_repeated_hour_ends_on_its_second_occurrence() -> None:
    slots, _ = resolve(proposal("2026-10-25T02:30"), duration=60)

    (slot,) = slots
    assert slot.start.astimezone(UTC) == utc(2026, 10, 25, 0, 30)
    assert slot.end.astimezone(UTC) == utc(2026, 10, 25, 1, 30)
    assert (slot.end.hour, slot.end.minute, slot.end.utcoffset()) == (2, 30, timedelta(hours=1))


def test_a_stated_end_inside_the_repeated_hour_gives_the_real_length() -> None:
    slots, notes = resolve(
        proposal("2026-11-01T01:15", zone="America/New_York", end_local="2026-11-01T01:45")
    )

    (slot,) = slots
    assert slot.end.astimezone(UTC) - slot.start.astimezone(UTC) == timedelta(minutes=30)
    assert len(notes) == 2  # the start and the end both happen twice
    assert all("happens twice" in note for note in notes)


@pytest.mark.parametrize(
    ("start_local", "expected"),
    [
        # 9 to 28 March: New York already on summer time, Berlin not yet, 5 hours apart.
        ("2026-03-16T10:00", utc(2026, 3, 16, 14, 0)),
        # 25 October to 1 November: Berlin back on winter time, New York not yet.
        ("2026-10-28T11:00", utc(2026, 10, 28, 15, 0)),
        ("2026-01-14T10:00", utc(2026, 1, 14, 15, 0)),
        ("2026-07-14T10:00", utc(2026, 7, 14, 14, 0)),
    ],
)
def test_a_new_york_sender_is_read_in_new_york_time_whatever_berlin_does(
    start_local: str, expected: datetime
) -> None:
    assert start_in_utc(start_local, "America/New_York") == expected


# -------------------------------------------------------------------------- odd offsets, date line


@pytest.mark.parametrize(
    ("start_local", "zone", "expected"),
    [
        ("2026-01-14T10:00", "Asia/Kolkata", utc(2026, 1, 14, 4, 30)),
        ("2026-01-14T10:00", "Asia/Kathmandu", utc(2026, 1, 14, 4, 15)),
        ("2026-01-14T10:00", "+05:45", utc(2026, 1, 14, 4, 15)),
        ("2026-01-14T10:00", "UTC-09:30", utc(2026, 1, 14, 19, 30)),
        ("2026-01-14T10:00", "Australia/Eucla", utc(2026, 1, 14, 1, 15)),
        ("2026-01-14T10:00", "Pacific/Chatham", utc(2026, 1, 13, 20, 15)),  # +13:45 in summer
        ("2026-07-14T10:00", "Pacific/Chatham", utc(2026, 7, 13, 21, 15)),  # +12:45 in winter
        ("2026-01-14T10:00", "Australia/Lord_Howe", utc(2026, 1, 13, 23, 0)),  # +11
        ("2026-07-14T10:00", "Australia/Lord_Howe", utc(2026, 7, 13, 23, 30)),  # +10:30
        ("2026-01-14T08:00", "Pacific/Kiritimati", utc(2026, 1, 13, 18, 0)),  # +14
        ("2026-01-14T08:00", "Pacific/Pago_Pago", utc(2026, 1, 14, 19, 0)),  # -11
    ],
)
def test_half_and_quarter_hour_offsets_and_the_date_line(
    start_local: str, zone: str, expected: datetime
) -> None:
    assert start_in_utc(start_local, zone) == expected


def test_across_the_date_line_the_weekday_is_the_senders_not_the_managers() -> None:
    # Wednesday 08:00 in Kiritimati is Tuesday 19:00 in Berlin.
    kept = start_in_utc("2026-01-14T08:00", "Pacific/Kiritimati", "Wednesday 8am")
    dropped = start_in_utc("2026-01-14T08:00", "Pacific/Kiritimati", "Tuesday 8am")

    assert kept == utc(2026, 1, 13, 18, 0)
    assert dropped is None


# ---------------------------------------------------------------------- year boundary, 29 February


NEW_YEARS_EVE = datetime(2026, 12, 31, 22, 30, tzinfo=BERLIN)  # 21:30 UTC, a Thursday


@pytest.mark.parametrize(
    ("start_local", "zone", "phrase", "expected"),
    [
        ("2027-01-01T00:15", "Europe/Berlin", "Friday 00:15", utc(2026, 12, 31, 23, 15)),
        ("2026-12-31T17:00", "America/New_York", "Thursday 5pm ET", utc(2026, 12, 31, 22, 0)),
        ("2026-12-31T16:00", "America/New_York", "Thursday 4pm ET", None),  # 21:00 UTC: past
        ("2027-01-01T06:00", "Pacific/Kiritimati", "Friday 6am", None),  # 16:00 UTC: past
    ],
)
def test_the_year_boundary_is_judged_by_instants(
    start_local: str, zone: str, phrase: str, expected: datetime | None
) -> None:
    slots, _ = resolve(proposal(start_local, zone=zone, phrase=phrase), email_date=NEW_YEARS_EVE)

    assert [s.start.astimezone(UTC) for s in slots] == ([expected] if expected else [])


@pytest.mark.parametrize(
    ("start_local", "phrase", "kept"),
    [
        ("2028-02-29T10:00", "Tuesday 29 February", True),  # 2028 is a leap year
        ("2028-02-29T10:00", "Monday 29 February", False),
        ("2027-02-29T10:00", "29 February", False),
        ("2100-02-29T10:00", "29 February", False),  # 2100 is not a leap year
    ],
)
def test_29_february(start_local: str, phrase: str, kept: bool) -> None:
    email_date = datetime(2028, 1, 10, 9, 0, tzinfo=BERLIN)  # within the 365-day horizon

    slots, notes = resolve(proposal(start_local, phrase=phrase), email_date=email_date)

    assert len(slots) == (1 if kept else 0)
    assert len(notes) == (0 if kept else 1)


# ------------------------------------------------------------------------ past, unreadable, absurd


def test_the_past_check_is_exact_to_the_second() -> None:
    email_date = datetime(2026, 1, 5, 9, 0, 30, tzinfo=BERLIN)

    slots, notes = resolve(
        proposal("2026-01-05T09:00", phrase="now"),
        proposal("2026-01-05T09:01", phrase="in a minute"),
        email_date=email_date,
    )

    assert [s.start for s in slots] == [datetime(2026, 1, 5, 9, 1, tzinfo=BERLIN)]
    assert len(notes) == 1
    assert "'now'" in notes[0]


@pytest.mark.parametrize(
    "start_local",
    [
        "",
        "   ",
        "2026-13-01T10:00",
        "2026-00-10T10:00",
        "2026-03-00T10:00",
        "2026-03-10T24:00",
        "2026-03-10T10:60",
        "2026-03-10T10:00:60",
        "2026-3-10T10:00",
        "2026-03-10 10:00",
        "2026-03-10T10:00Z",
        "2026-03-10T10:00+01:00",
        "10/03/2026 10:00",
        "2026-03-10T10:00\n2026-03-11T10:00",
        "x" * 10_000,
    ],
)
def test_every_unreadable_start_ends_as_one_note_and_no_slot(start_local: str) -> None:
    slots, notes = resolve(proposal(start_local, phrase="garbled"))

    assert slots == []
    assert len(notes) == 1
    assert "'garbled'" in notes[0]
    assert len(notes[0]) < 300


def test_a_meeting_crossing_midnight_is_kept_for_the_slot_finder_to_judge() -> None:
    slots, notes = resolve(proposal("2026-03-10T23:30", end_local="2026-03-11T00:30"))

    assert [(s.start.astimezone(UTC), s.end.astimezone(UTC)) for s in slots] == [
        (utc(2026, 3, 10, 22, 30), utc(2026, 3, 10, 23, 30))
    ]
    assert notes == []


# -------------------------------------------------------------------- many and duplicate proposals


def test_the_same_instant_written_five_ways_is_kept_once_in_the_first_zone() -> None:
    slots, _ = resolve(
        proposal("2026-03-10T10:00"),
        proposal("2026-03-10T09:00", zone="UTC"),
        proposal("2026-03-10T10:00", zone="CET"),
        proposal("2026-03-10T10:00", zone="+01:00"),
        proposal("2026-03-10T04:00", zone="EST"),
    )

    (slot,) = slots
    assert slot.start.tzinfo is BERLIN
    assert slot.start.astimezone(UTC) == utc(2026, 3, 10, 9, 0)


def test_only_the_first_10_proposals_are_handled_and_one_note_counts_the_rest() -> None:
    first = datetime(2026, 2, 2, 8, 0)
    times = [
        proposal(f"{first + timedelta(days=i):%Y-%m-%dT%H:%M}", zone="UTC", phrase=f"day {i}")
        for i in range(13)
    ]

    slots, notes = resolve(*times)

    assert [s.start.astimezone(UTC) for s in slots] == [
        (first + timedelta(days=i)).replace(tzinfo=UTC) for i in range(10)
    ]
    assert len(notes) == 1
    assert "3 more proposed times" in notes[0]
    assert "first 10" in notes[0]


def test_exactly_10_proposals_need_no_note() -> None:
    first = datetime(2026, 2, 2, 8, 0)
    times = [proposal(f"{first + timedelta(days=i):%Y-%m-%dT%H:%M}", zone="UTC") for i in range(10)]

    slots, notes = resolve(*times)

    assert (len(slots), notes) == (10, [])


def test_identical_notes_are_collapsed_to_one() -> None:
    slots, notes = resolve(
        proposal("garbage", phrase="whenever"),
        proposal("garbage", phrase="whenever"),
        proposal("2026-03-10T10:00", zone=None, phrase="Tuesday"),
        proposal("2026-03-10T10:00", zone=None, phrase="Tuesday"),
        proposal("2025-12-24T10:00", phrase="Christmas"),
        proposal("2025-12-24T10:00", phrase="Christmas"),
    )

    assert len(slots) == 1
    assert len(notes) == 3
    assert len(set(notes)) == 3


def test_750_proposals_give_at_most_10_slots_and_a_handful_of_notes() -> None:
    first = datetime(2026, 2, 1, 8, 0)
    valid = [
        proposal(f"{first + timedelta(minutes=45 * i):%Y-%m-%dT%H:%M}", zone="UTC")
        for i in range(300)
    ]
    garbage = [proposal(f"garbage {i}") for i in range(100)]
    past = [proposal("2025-12-24T10:00") for _ in range(50)]

    slots, notes = resolve(*reversed(valid), *garbage, *valid, *past)

    starts = [s.start.astimezone(UTC) for s in slots]
    assert len(slots) == 10
    assert starts == sorted(set(starts))
    assert len(notes) == 1  # 740 more proposed times


# --------------------------------------------------------------------------- characters in notes

INVISIBLE = [
    "\x00",
    "\x07",
    "\x1b",
    "\x7f",
    "\x9b",
    "\u200b",
    "\u200e",
    "\u202e",
    "\u2066",
    "\ufeff",
]


@pytest.mark.parametrize("character", INVISIBLE)
def test_control_and_format_characters_do_not_reach_notes(character: str) -> None:
    phrase = f"next{character} Tuesday"

    _, notes = resolve(
        proposal(f"2026-03-10T10:00{character}", zone=f"Mars{character}Time", phrase=phrase)
    )

    assert notes
    for note in notes:
        assert not [c for c in note if unicodedata.category(c) in ("Cc", "Cf")]
        assert "next Tuesday" in note


def test_line_breaks_and_tabs_in_a_phrase_become_single_spaces() -> None:
    _, notes = resolve(proposal("garbage", phrase="next\r\n\tTuesday\u2028at\x85ten"))

    (note,) = notes
    assert "'next Tuesday at ten'" in note


# ----------------------------------------------------------------------------------- weekday words
#
# Everyday sentences where a literal reading of weekday words would drop a correct date or
# keep a wrong one: ordinary words ("So,", "Fr. Schmidt", "Montage", "C'mon", "I sat") are
# not weekdays.

THURSDAY_15_JANUARY = "2026-01-15T10:00"


@pytest.mark.parametrize(
    "phrase",
    [
        "So, how about the 15th at 10?",
        "So, dann am 15.1. um 10 Uhr",
        "Termin mit Fr. Schmidt am 15.1. um 10 Uhr",
        "So 15 Uhr passt mir am 15.1. gut",
        "Montagetermin am 15.1. um 10 Uhr",
        "Review of the video montage on the 15th at 10",
        "C'mon, the 15th at 10 works",
        "I sat down with Tom: the 15th at 10 works",
    ],
)
def test_qa_a_correct_date_is_not_dropped_because_of_an_ordinary_word(phrase: str) -> None:
    slots, notes = resolve(proposal(THURSDAY_15_JANUARY, phrase=phrase))

    assert len(slots) == 1
    assert notes == []


@pytest.mark.parametrize(
    ("phrase", "wrong_date"),
    [
        # The model put the meeting on Friday 16 January; the sender said Thursday.
        ("Fr. Schmidt schlägt Donnerstag, 10 Uhr vor", "2026-01-16T10:00"),
        # The model put the meeting on Monday 12 January; the sender said Tuesday.
        ("C'mon, Tuesday 10am is fine", "2026-01-12T10:00"),
        ("Die Montage-Besprechung ist am Dienstag um 10", "2026-01-12T10:00"),
        # The model put the meeting on Sunday 18 January; the sender said Tuesday.
        ("So, Tuesday at 10 then?", "2026-01-18T10:00"),
    ],
)
def test_qa_a_wrong_date_is_not_kept_because_of_an_ordinary_word(
    phrase: str, wrong_date: str
) -> None:
    slots, notes = resolve(proposal(wrong_date, phrase=phrase))

    assert slots == []
    assert len(notes) == 1


@pytest.mark.parametrize(
    "phrase",
    [
        "Mon-Fri, e.g. the 15th at 10",
        "Montag bis Freitag, z. B. am 15.1. um 10 Uhr",
        "Monday or Tuesday at 10",
        "Wednesday or Thursday, the 15th at 10",
    ],
)
def test_a_phrase_naming_several_weekdays_keeps_the_date_with_a_note(phrase: str) -> None:
    slots, notes = resolve(proposal(THURSDAY_15_JANUARY, phrase=phrase))

    assert len(slots) == 1
    assert len(notes) == 1
    assert "several weekdays" in notes[0]
    assert "not checked" in notes[0]


def test_the_same_weekday_named_twice_is_one_weekday() -> None:
    slots, notes = resolve(proposal("2026-01-16T10:00", phrase="Thursday, i.e. Thu at 10"))

    assert slots == []
    assert len(notes) == 1
    assert "Thursday" in notes[0]
    assert "Friday" in notes[0]


@pytest.mark.parametrize(
    ("phrase", "start_local"),
    [
        ("Fr., 16.1., 10 Uhr", "2026-01-16T10:00"),
        ("Fr 16.1. 10 Uhr", "2026-01-16T10:00"),
        ("So. 18.1.", "2026-01-18T10:00"),
        ("Do, 15.1.", THURSDAY_15_JANUARY),
        ("Donnerstagnachmittag", THURSDAY_15_JANUARY),
        ("donnerstags", THURSDAY_15_JANUARY),
        ("Thursdays", THURSDAY_15_JANUARY),
        ("Thu 15 Jan", THURSDAY_15_JANUARY),
        ("THU 15 JAN", THURSDAY_15_JANUARY),
    ],
)
def test_real_weekday_forms_are_still_checked(phrase: str, start_local: str) -> None:
    wrong_day = (datetime.fromisoformat(start_local) + timedelta(days=1)).isoformat()[:16]

    kept, kept_notes = resolve(proposal(start_local, phrase=phrase))
    dropped, dropped_notes = resolve(proposal(wrong_day, phrase=phrase))

    assert (len(kept), kept_notes) == (1, [])
    assert (dropped, len(dropped_notes)) == ([], 1)


# --------------------------------------------------------------------------------- horizon


@pytest.mark.parametrize(
    ("start_local", "kept"),
    [
        ("2027-01-05T09:00", True),  # exactly 365 days after the email
        ("2027-01-05T09:01", False),
        ("2062-03-01T10:00", False),
        ("9999-12-25T10:00", False),
    ],
)
def test_a_start_more_than_365_days_after_the_email_is_dropped_with_a_note(
    start_local: str, kept: bool
) -> None:
    slots, notes = resolve(proposal(start_local, phrase="some day"))

    assert len(slots) == (1 if kept else 0)
    if not kept:
        assert len(notes) == 1
        assert "'some day'" in notes[0]
        assert "more than 365 days after the email" in notes[0]


# --------------------------------------------------------------------------------- stated ends


@pytest.mark.parametrize(
    ("end_local", "kept_end"),
    [
        ("2026-03-10T10:05", "2026-03-10T10:05"),  # 5 minutes
        ("2026-03-10T18:00", "2026-03-10T18:00"),  # 480 minutes
        ("2026-03-10T10:01", None),  # 1 minute
        ("2026-03-10T10:04", None),
        ("2026-03-10T18:01", None),  # 481 minutes
        ("2027-03-10T10:00", None),  # a year
    ],
)
def test_a_stated_end_must_give_5_to_480_minutes(end_local: str, kept_end: str | None) -> None:
    slots, notes = resolve(
        proposal("2026-03-10T10:00", end_local=end_local, phrase="10 until whenever"), duration=45
    )

    (slot,) = slots
    if kept_end is not None:
        assert slot.end == datetime.fromisoformat(kept_end).replace(tzinfo=BERLIN)
        assert notes == []
    else:
        assert slot.end == datetime(2026, 3, 10, 10, 45, tzinfo=BERLIN)
        assert len(notes) == 1
        assert "'10 until whenever'" in notes[0]
        assert "5 to 480 minutes" in notes[0]
        assert "used 45 minutes" in notes[0]


# --------------------------------------------------------------------------------- zone notes


@pytest.mark.parametrize(
    ("zone", "start_local", "offset", "home"),
    [
        ("CET", "2026-07-14T10:00", timedelta(hours=1), "Europe/Berlin"),
        ("MEZ", "2026-07-14T10:00", timedelta(hours=1), "Europe/Berlin"),
        ("CEST", "2026-01-14T10:00", timedelta(hours=2), "Europe/Berlin"),
        ("MESZ", "2026-01-14T10:00", timedelta(hours=2), "Europe/Berlin"),
        ("EET", "2026-07-14T10:00", timedelta(hours=2), "Europe/Athens"),
        ("GMT", "2026-07-14T10:00", timedelta(0), "Europe/London"),
        ("BST", "2026-01-14T10:00", timedelta(hours=1), "Europe/London"),
        ("EST", "2026-07-14T10:00", timedelta(hours=-5), "America/New_York"),
        ("EST", "2026-03-10T10:00", timedelta(hours=-5), "America/New_York"),  # after 8 March
        ("CDT", "2026-01-14T10:00", timedelta(hours=-5), "America/Chicago"),
        ("MST", "2026-07-14T10:00", timedelta(hours=-7), "America/Denver"),
        ("PST", "2026-07-14T10:00", timedelta(hours=-8), "America/Los_Angeles"),
    ],
)
def test_an_abbreviation_out_of_season_is_kept_as_written_with_a_note(
    zone: str, start_local: str, offset: timedelta, home: str
) -> None:
    slots, notes = resolve(proposal(start_local, zone=zone, phrase=f"10:00 {zone}"))

    (slot,) = slots
    assert slot.start.utcoffset() == offset
    assert len(notes) == 1
    assert f"'10:00 {zone}'" in notes[0]
    assert home in notes[0]
    assert "as written" in notes[0]


@pytest.mark.parametrize(
    ("zone", "start_local", "offset"),
    [
        ("CET", "2026-01-14T10:00", timedelta(hours=1)),
        ("MEZ", "2026-01-14T10:00", timedelta(hours=1)),
        ("CEST", "2026-07-14T10:00", timedelta(hours=2)),
        ("MESZ", "2026-07-14T10:00", timedelta(hours=2)),
        ("mesz", "2026-07-14T10:00", timedelta(hours=2)),
        ("GMT", "2026-01-14T10:00", timedelta(0)),
        ("EDT", "2026-07-14T10:00", timedelta(hours=-4)),
        ("EST", "2026-03-06T10:00", timedelta(hours=-5)),  # before 8 March
        ("PDT", "2026-07-14T10:00", timedelta(hours=-7)),
    ],
)
def test_an_abbreviation_in_season_needs_no_note(
    zone: str, start_local: str, offset: timedelta
) -> None:
    slots, notes = resolve(proposal(start_local, zone=zone))

    assert [s.start.utcoffset() for s in slots] == [offset]
    assert notes == []


@pytest.mark.parametrize(
    ("start_local", "zone"),
    [
        ("2026-10-25T02:30", "Europe/Berlin"),
        ("2026-11-01T01:30", "America/New_York"),
        ("2026-04-05T01:45", "Australia/Lord_Howe"),
    ],
)
def test_a_repeated_local_time_is_resolved_to_the_first_with_a_note(
    start_local: str, zone: str
) -> None:
    slots, notes = resolve(proposal(start_local, zone=zone, phrase="early Sunday"))

    assert len(slots) == 1
    assert len(notes) == 1
    assert "'early Sunday'" in notes[0]
    assert "happens twice" in notes[0]
    assert "used the first" in notes[0]


def test_a_repeated_stated_end_gets_its_own_note() -> None:
    slots, notes = resolve(
        proposal("2026-10-25T01:30", end_local="2026-10-25T02:30", phrase="Sunday night")
    )

    (slot,) = slots
    assert slot.end.astimezone(UTC) - slot.start.astimezone(UTC) == timedelta(hours=1)
    assert len(notes) == 1
    assert notes[0].startswith("the end of 'Sunday night'")
    assert "happens twice" in notes[0]


@pytest.mark.parametrize(
    ("start_local", "zone"),
    [
        ("2026-10-25T01:59", "Europe/Berlin"),
        ("2026-10-25T03:00", "Europe/Berlin"),
        ("2026-10-25T02:30", "+02:00"),
        ("2026-10-25T02:30", "UTC"),
    ],
)
def test_times_that_happen_once_get_no_repeat_note(start_local: str, zone: str) -> None:
    slots, notes = resolve(proposal(start_local, zone=zone))

    assert len(slots) == 1
    assert notes == []
