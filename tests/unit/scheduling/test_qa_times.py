"""QA: adversarial tests for resolve_proposed_times. Expected instants are worked out by hand."""

from __future__ import annotations

from datetime import datetime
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


# --------------------------------------------------------------------------- out-of-range dates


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
