"""Every alternative offered must really be free, in working hours and after the mail."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone

import pytest

from assistant.domain.models import BusyEvent, TimeSlot
from evals.alternatives import alternative_problems

from .grading_builders import CONTEXT, SENT, make_slot


def test_free_alternatives_in_working_hours_after_the_mail_pass() -> None:
    alternatives = [
        make_slot(13, 10),  # Wednesday morning, nothing booked
        make_slot(13, 13),  # starts as the lunch ends: touching is not overlapping
        make_slot(14, 14, 30),  # inside the focus time, which is marked free
        make_slot(15, 16, 30),  # ends exactly at the end of the working day
    ]

    assert alternative_problems(alternatives, context=CONTEXT, sent_at=SENT) == []


@pytest.mark.parametrize(
    ("slot", "problem"),
    [
        (make_slot(13, 15, 30), "conflicts with Product review"),
        (make_slot(21, 13, 30), "conflicts with Customer call, Kestrel Logistics"),
        (make_slot(22, 10), "conflicts with Team offsite, Hamburg"),
        (make_slot(13, 9, 30), "conflicts with Team stand-up"),
        (make_slot(16, 10), "is not on a working day"),
        (make_slot(13, 16, 45), "is outside working hours"),
        (make_slot(13, 8, 30), "is outside working hours"),
        (make_slot(12, 10), "is not after the mail was sent"),
        (make_slot(13, 9, 0), "is not after the mail was sent"),
    ],
    ids=[
        "product review",
        "customer call",
        "all-day offsite",
        "stand-up",
        "saturday",
        "past the end of day",
        "before the day starts",
        "the day before",
        "the very minute",
    ],
)
def test_an_unusable_alternative_is_reported(slot: TimeSlot, problem: str) -> None:
    problems = alternative_problems([slot], context=CONTEXT, sent_at=SENT)

    assert len(problems) == 1
    assert problem in problems[0]


def test_an_all_day_event_blocks_every_local_day_it_touches() -> None:
    """An all-day event written in another zone still blocks whole days in the manager's
    zone: Tokyo's 22 January runs from 21 January 16:00 to 22 January 16:00 in Berlin."""
    tokyo = timezone(timedelta(hours=9))
    offsite = BusyEvent(
        summary="Partner holiday",
        start=datetime(2027, 1, 22, tzinfo=tokyo),
        end=datetime(2027, 1, 23, tzinfo=tokyo),
        all_day=True,
    )
    calendar = CONTEXT.model_copy(update={"events": (offsite,)})

    problems = alternative_problems(
        [make_slot(21, 10), make_slot(22, 16), make_slot(25, 10)], context=calendar, sent_at=SENT
    )

    assert [problem.split(" conflicts")[0] for problem in problems] == [
        "Thu 21 Jan 10:00-10:30",
        "Fri 22 Jan 16:00-16:30",
    ]


def test_the_same_alternative_twice_is_reported_even_in_another_offset() -> None:
    berlin = make_slot(13, 10)
    utc = TimeSlot(start=berlin.start.astimezone(UTC), end=berlin.end.astimezone(UTC))

    problems = alternative_problems([berlin, utc], context=CONTEXT, sent_at=SENT)

    assert len(problems) == 1
    assert "offered twice" in problems[0]


def test_a_reversed_alternative_is_reported_not_raised() -> None:
    reversed_slot = TimeSlot(start=make_slot(13, 11).end, end=make_slot(13, 11).start)

    problems = alternative_problems([reversed_slot], context=CONTEXT, sent_at=SENT)

    assert len(problems) == 1
    assert "does not end after it starts" in problems[0]
