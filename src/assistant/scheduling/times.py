"""Turn the meeting times the model extracted into validated, timezone-aware slots.

Pure and deterministic: no clock, no I/O. Every proposal that is dropped or adjusted
produces a note for the manager. Instants are compared and added in UTC; a slot keeps
the zone its sender wrote.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta, timezone, tzinfo
from functools import cache
from zoneinfo import ZoneInfo, available_timezones

from assistant.config import SchedulingConfig
from assistant.domain.models import MeetingDetails, ProposedTime, TimeSlot

MIN_DURATION_MINUTES = 5
MAX_DURATION_MINUTES = 480
NOTE_PHRASE_LIMIT = 80

_LOCAL_TIME = re.compile(r"\s*(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})(?::(\d{2}))?\s*")
_OFFSET = re.compile(r"(?:(?:UTC|GMT)\s*)?([+\-\u2212])\s*(\d{1,2})(?::?(\d{2}))?", re.IGNORECASE)
_MAX_OFFSET = timedelta(hours=14)

# Checked before IANA names: tzdata also has zones called CET, EET, EST and MST, and the
# first two observe summer time, which the abbreviation as written does not.
_ABBREVIATIONS: dict[str, int] = {
    "CET": 1,
    "CEST": 2,
    "EET": 2,
    "EEST": 3,
    "GMT": 0,
    "BST": 1,
    "EST": -5,
    "EDT": -4,
    "CST": -6,
    "CDT": -5,
    "MST": -7,
    "MDT": -6,
    "PST": -8,
    "PDT": -7,
}


class _Dropped(Exception):
    """A proposal that cannot be used; the message is the note for the manager."""


def resolve_proposed_times(
    meeting: MeetingDetails, *, email_date: datetime, config: SchedulingConfig
) -> tuple[list[TimeSlot], list[str]]:
    """Validated slots for the proposed times, sorted by start, plus notes for the manager."""
    _require_aware(email_date, "email_date")
    default_zone = ZoneInfo(config.timezone)
    slots: list[TimeSlot] = []
    notes: list[str] = []
    for proposal in meeting.proposed:
        try:
            slots.append(_resolve_one(proposal, meeting, default_zone, config, notes))
        except _Dropped as dropped:
            notes.append(str(dropped))
    return slots, notes


def _resolve_one(
    proposal: ProposedTime,
    meeting: MeetingDetails,
    default_zone: ZoneInfo,
    config: SchedulingConfig,
    notes: list[str],
) -> TimeSlot:
    phrase = _quote(proposal.source_phrase)
    naive_start = _parse_local(proposal.start_local)
    if naive_start is None:
        raise _Dropped(f"could not read the time {_quote(proposal.start_local)} for {phrase}")
    zone, zone_note = _resolve_zone(proposal.timezone, phrase, default_zone)
    if zone_note:
        notes.append(zone_note)
    start = _localize(naive_start, zone)
    if start is None:
        raise _Dropped(
            f"{phrase}: {naive_start:%Y-%m-%d %H:%M} does not exist in {_zone_label(zone)} "
            "(clock change), dropped"
        )
    minutes = _duration_minutes(meeting, config)
    end = (start.astimezone(UTC) + timedelta(minutes=minutes)).astimezone(zone)
    return TimeSlot(start=start, end=end)


def _duration_minutes(meeting: MeetingDetails, config: SchedulingConfig) -> int:
    stated = meeting.duration_minutes
    if stated is not None and MIN_DURATION_MINUTES <= stated <= MAX_DURATION_MINUTES:
        return stated
    return config.default_meeting_minutes


# --------------------------------------------------------------------------- parsing


def _parse_local(text: str) -> datetime | None:
    """A naive wall-clock time from ``YYYY-MM-DDTHH:MM[:SS]``; None when unreadable."""
    match = _LOCAL_TIME.fullmatch(text)
    if match is None:
        return None
    year, month, day, hour, minute, second = (int(g) if g else 0 for g in match.groups())
    try:
        return datetime(year, month, day, hour, minute, second)
    except ValueError:
        return None


def _localize(naive: datetime, zone: tzinfo) -> datetime | None:
    """Attach ``zone`` (first occurrence of a repeated time); None for a skipped time."""
    aware = naive.replace(tzinfo=zone)
    if aware.astimezone(UTC).astimezone(zone).replace(tzinfo=None) != naive:
        return None
    return aware


# --------------------------------------------------------------------------- time zones


def _resolve_zone(raw: str | None, phrase: str, default: ZoneInfo) -> tuple[tzinfo, str | None]:
    """The zone the sender meant, and a note when the manager's zone had to be assumed."""
    text = (raw or "").strip()
    if not text:
        return default, f"no time zone given for {phrase}, assumed {default.key}"
    zone = _known_zone(text)
    if zone is None:
        return default, (
            f"time zone {_quote(text)} for {phrase} not recognised, assumed {default.key}"
        )
    return zone, None


def _known_zone(text: str) -> tzinfo | None:
    upper = text.upper()
    if upper in ("UTC", "Z"):
        return UTC
    if upper in _ABBREVIATIONS:
        return timezone(timedelta(hours=_ABBREVIATIONS[upper]), upper)
    offset = _parse_offset(text)
    if offset is not None:
        return timezone(offset)
    name = _iana_names().get(text.lower())
    return ZoneInfo(name) if name else None


def _parse_offset(text: str) -> timedelta | None:
    match = _OFFSET.fullmatch(text)
    if match is None:
        return None
    sign, hours, minutes = match.groups()
    if int(minutes or 0) >= 60:
        return None
    offset = timedelta(hours=int(hours), minutes=int(minutes or 0))
    if offset > _MAX_OFFSET:
        return None
    return -offset if sign != "+" else offset


@cache
def _iana_names() -> dict[str, str]:
    return {name.lower(): name for name in available_timezones()}


def _zone_label(zone: tzinfo) -> str:
    if isinstance(zone, ZoneInfo):
        return zone.key
    return zone.tzname(None) or "UTC"


# --------------------------------------------------------------------------- helpers


def _quote(text: str) -> str:
    """``text`` for a note: whitespace collapsed, capped in length, in single quotes."""
    collapsed = " ".join(text.split())
    if len(collapsed) > NOTE_PHRASE_LIMIT:
        collapsed = collapsed[: NOTE_PHRASE_LIMIT - 1] + "\u2026"
    return f"'{collapsed}'"


def _require_aware(value: datetime, name: str) -> None:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{name} must be timezone-aware")
