"""Turn the meeting times the model extracted into validated, timezone-aware slots.

Pure and deterministic: no clock, no I/O. Every proposal that is dropped or adjusted
produces a note for the manager. Instants are compared and added in UTC; a slot keeps
the zone its sender wrote.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, timezone, tzinfo
from functools import cache
from zoneinfo import ZoneInfo, available_timezones

from assistant.config import MAX_MEETING_MINUTES, MIN_MEETING_MINUTES, SchedulingConfig
from assistant.domain.calendar_names import WEEKDAY_NAMES
from assistant.domain.characters import CONTROL_AND_FORMAT
from assistant.domain.models import MeetingDetails, ProposedTime, TimeSlot

# The same bounds as for the configured default length.
MIN_DURATION_MINUTES = MIN_MEETING_MINUTES
MAX_DURATION_MINUTES = MAX_MEETING_MINUTES
MAX_PROPOSALS = 10  # an email proposing more is noise or an attack; the rest get one note
HORIZON = timedelta(days=365)  # later starts are more likely a misread year than a plan
NOTE_PHRASE_LIMIT = 80

_LOCAL_TIME = re.compile(r"\s*(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})(?::(\d{2}))?\s*")
_OFFSET = re.compile(r"(?:(?:UTC|GMT)\s*)?([+\-\u2212])\s*(\d{1,2})(?::?(\d{2}))?", re.IGNORECASE)
_MAX_OFFSET = timedelta(hours=14)  # the largest in use: UTC+14, Pacific/Kiritimati

# Checked before IANA names: tzdata also has zones called CET, EET, EST and MST, and the
# first two observe summer time, which the abbreviation as written does not. An abbreviation
# keeps its fixed offset; the home zone only decides whether a note says it is out of season.
_ABBREVIATIONS: dict[str, tuple[int, str]] = {
    "CET": (1, "Europe/Berlin"),
    "MEZ": (1, "Europe/Berlin"),
    "CEST": (2, "Europe/Berlin"),
    "MESZ": (2, "Europe/Berlin"),
    "EET": (2, "Europe/Athens"),
    "EEST": (3, "Europe/Athens"),
    "GMT": (0, "Europe/London"),
    "BST": (1, "Europe/London"),
    "EST": (-5, "America/New_York"),
    "EDT": (-4, "America/New_York"),
    "CST": (-6, "America/Chicago"),
    "CDT": (-5, "America/Chicago"),
    "MST": (-7, "America/Denver"),
    "MDT": (-6, "America/Denver"),
    "PST": (-8, "America/Los_Angeles"),
    "PDT": (-7, "America/Los_Angeles"),
}

# Full names count on word boundaries, with a plural or adverbial "s" and the German
# time-of-day compounds ("Mondays", "montags", "Dienstagvormittag"), but not as the start of
# another word ("Montage", "Montagetermin").
_FULL_WEEKDAYS: dict[str, int] = {
    "monday": 0,
    "tuesday": 1,
    "wednesday": 2,
    "thursday": 3,
    "friday": 4,
    "saturday": 5,
    "sunday": 6,
    "montag": 0,
    "dienstag": 1,
    "mittwoch": 2,
    "donnerstag": 3,
    "freitag": 4,
    "samstag": 5,
    "sonnabend": 5,
    "sonntag": 6,
}
_FULL_NAME_ENDINGS = r"(?:s|vormittags?|nachmittags?|mittags?|abends?|morgens?|nachts?|früh)?"
# English short forms count only capitalised or in capitals ("Sat", "SAT"), so that
# "I sat", "C'mon" and "the sun" are not read as weekdays.
_SHORT_WEEKDAYS: dict[str, int] = {
    "Mon": 0,
    "Tue": 1,
    "Tues": 1,
    "Wed": 2,
    "Thu": 3,
    "Thur": 3,
    "Thurs": 3,
    "Fri": 4,
    "Sat": 5,
    "Sun": 6,
}
_SHORT_WEEKDAY_FORMS: dict[str, int] = _SHORT_WEEKDAYS | {
    name.upper(): day for name, day in _SHORT_WEEKDAYS.items()
}
# German two-letter forms count only capitalised and directly before a day-of-month date
# ("Fr., 16.1.", "So 18.1."), so that "So, dann", "Fr. Schmidt" and "So 15 Uhr" are not.
_GERMAN_TWO_LETTER: dict[str, int] = {"Mo": 0, "Di": 1, "Mi": 2, "Do": 3, "Fr": 4, "Sa": 5, "So": 6}


def _pattern(names: dict[str, int]) -> str:
    return "|".join(sorted(names, key=len, reverse=True))


_FULL_WEEKDAY_RE = re.compile(
    rf"\b({_pattern(_FULL_WEEKDAYS)}){_FULL_NAME_ENDINGS}\b", re.IGNORECASE
)
_SHORT_WEEKDAY_RE = re.compile(rf"\b({_pattern(_SHORT_WEEKDAY_FORMS)})\b")
_GERMAN_TWO_LETTER_RE = re.compile(rf"\b({_pattern(_GERMAN_TWO_LETTER)})(?=\.?,?\s*\d{{1,2}}\.)")


class _Dropped(Exception):
    """A proposal that cannot be used; the message is the note for the manager."""


@dataclass(frozen=True)
class _Context:
    meeting: MeetingDetails
    email_date: datetime  # UTC
    default_zone: ZoneInfo
    config: SchedulingConfig


def resolve_proposed_times(
    meeting: MeetingDetails, *, email_date: datetime, config: SchedulingConfig
) -> tuple[list[TimeSlot], list[str]]:
    """Validated slots for the proposed times, sorted by start, plus notes for the manager.

    Dropped: unreadable starts, local times skipped by a clock change, starts not after
    ``email_date`` or more than ``HORIZON`` after it, and times whose phrase names one
    weekday that disagrees with the date. Noted but kept: an assumed time zone, several
    weekdays named, and an unusable end (not after the start, or not 5 to 480 minutes).
    Duplicates (same instants) are kept once, and so are identical notes. Only the first
    ``MAX_PROPOSALS`` proposals are handled; one note counts the rest.
    """
    require_aware(email_date, "email_date")
    context = _Context(
        meeting=meeting,
        email_date=email_date.astimezone(UTC),
        default_zone=ZoneInfo(config.timezone),
        config=config,
    )
    unique: dict[tuple[datetime, datetime], TimeSlot] = {}
    notes: list[str] = []
    for proposal in meeting.proposed[:MAX_PROPOSALS]:
        try:
            slot = _resolve_one(proposal, context, notes)
        except _Dropped as dropped:
            notes.append(str(dropped))
            continue
        except OverflowError:  # the instant or its end lies outside what datetime can hold
            notes.append(
                f"{_quote(proposal.source_phrase)}: {_quote(proposal.start_local)} "
                "is out of range, dropped"
            )
            continue
        unique.setdefault((slot.start.astimezone(UTC), slot.end.astimezone(UTC)), slot)
    ignored = len(meeting.proposed) - MAX_PROPOSALS
    if ignored > 0:
        notes.append(
            f"{ignored} more proposed times were not checked; only the first {MAX_PROPOSALS} are"
        )
    return [unique[key] for key in sorted(unique)], list(dict.fromkeys(notes))


def _resolve_one(proposal: ProposedTime, context: _Context, notes: list[str]) -> TimeSlot:
    """The slot for one proposal. Adds what the manager should know to ``notes``; raises
    _Dropped for a proposal that cannot be used."""
    phrase = _quote(proposal.source_phrase)
    naive_start = _parse_local(proposal.start_local)
    if naive_start is None:
        raise _Dropped(
            f"could not read the time {_quote(proposal.start_local)} for {phrase}, dropped"
        )
    zone, zone_note = _resolve_zone(proposal.timezone, phrase, context.default_zone)
    if zone_note:
        notes.append(zone_note)
    start = _localize(naive_start, zone)
    if start is None:
        raise _Dropped(
            f"{phrase}: {naive_start:%Y-%m-%d %H:%M} does not exist in {_zone_label(zone)} "
            "(clock change), dropped"
        )
    if start.astimezone(UTC) <= context.email_date:
        raise _Dropped(
            f"{phrase} ({start:%Y-%m-%d %H:%M} {_zone_label(zone)}) is not after the email "
            "date, dropped"
        )
    if start.astimezone(UTC) - context.email_date > HORIZON:
        raise _Dropped(
            f"{phrase} ({start:%Y-%m-%d}) is more than {HORIZON.days} days after the email, dropped"
        )
    _check_weekday(start, _named_weekdays(proposal.source_phrase), phrase, notes)
    season_note = _season_note(zone, naive_start, phrase)
    if season_note:
        notes.append(season_note)
    if _happens_twice(naive_start, zone):
        notes.append(f"{phrase}: {_repeated(naive_start, zone)}")
    return TimeSlot(start=start, end=_end(start, zone, proposal, context, phrase, notes))


def _check_weekday(start: datetime, named: set[int], phrase: str, notes: list[str]) -> None:
    """Drop a proposal whose phrase names one weekday and whose date falls on another."""
    if len(named) > 1:  # a range or a choice ("Mon-Fri", "Monday or Tuesday")
        days = ", ".join(WEEKDAY_NAMES[d] for d in sorted(named))
        notes.append(f"{phrase} names several weekdays ({days}); the date was not checked")
    elif named and start.weekday() not in named:
        (day,) = named
        raise _Dropped(
            f"{phrase} names {WEEKDAY_NAMES[day]} but {start:%Y-%m-%d} is a "
            f"{WEEKDAY_NAMES[start.weekday()]}, dropped"
        )


def _end(
    start: datetime,
    zone: tzinfo,
    proposal: ProposedTime,
    context: _Context,
    phrase: str,
    notes: list[str],
) -> datetime:
    """The stated end if usable, otherwise start plus the meeting or default duration."""
    minutes = _duration_minutes(context.meeting, context.config)
    raw_end = (proposal.end_local or "").strip()
    if raw_end:
        naive_end = _parse_local(raw_end)
        end = _localize(naive_end, zone) if naive_end else None
        if end is None:
            notes.append(
                f"could not read the end time {_quote(raw_end)} for {phrase}, "
                f"used {minutes} minutes"
            )
        elif end.astimezone(UTC) <= start.astimezone(UTC):
            notes.append(f"the end of {phrase} is not after its start, used {minutes} minutes")
        elif not _plausible(end.astimezone(UTC) - start.astimezone(UTC)):
            stated = int((end.astimezone(UTC) - start.astimezone(UTC)).total_seconds() // 60)
            notes.append(
                f"the end of {phrase} gives {stated} minutes, not {MIN_DURATION_MINUTES} to "
                f"{MAX_DURATION_MINUTES} minutes, used {minutes} minutes"
            )
        else:
            if naive_end is not None and _happens_twice(naive_end, zone):
                notes.append(f"the end of {phrase}: {_repeated(naive_end, zone)}")
            return end
    return (start.astimezone(UTC) + timedelta(minutes=minutes)).astimezone(zone)


def _named_weekdays(phrase: str) -> set[int]:
    """Weekdays (Monday = 0) named in ``phrase``, in English or German."""
    named = {_FULL_WEEKDAYS[m.lower()] for m in _FULL_WEEKDAY_RE.findall(phrase)}
    named |= {_SHORT_WEEKDAY_FORMS[m] for m in _SHORT_WEEKDAY_RE.findall(phrase)}
    named |= {_GERMAN_TWO_LETTER[m] for m in _GERMAN_TWO_LETTER_RE.findall(phrase)}
    return named


def _plausible(length: timedelta) -> bool:
    return (
        timedelta(minutes=MIN_DURATION_MINUTES) <= length <= timedelta(minutes=MAX_DURATION_MINUTES)
    )


def _duration_minutes(meeting: MeetingDetails, config: SchedulingConfig) -> int:
    """The length the email states, or the default when it states none or an unusable one."""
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


def _happens_twice(naive: datetime, zone: tzinfo) -> bool:
    """True for a local time that a clock change repeats (the hour turned back)."""
    first = naive.replace(tzinfo=zone, fold=0)
    second = naive.replace(tzinfo=zone, fold=1)
    return first.utcoffset() != second.utcoffset() and _localize(naive, zone) is not None


def _repeated(naive: datetime, zone: tzinfo) -> str:
    """The note text for a time that happens twice."""
    first = naive.replace(tzinfo=zone, fold=0)
    return (
        f"{naive:%Y-%m-%d %H:%M} happens twice in {_zone_label(zone)} (clock change), "
        f"used the first (UTC{_offset_label(first.utcoffset())})"
    )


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
    """The zone for an abbreviation, a UTC offset or an IANA name, in any letter case."""
    upper = text.upper()
    if upper in ("UTC", "Z"):
        return UTC
    if upper in _ABBREVIATIONS:
        return timezone(timedelta(hours=_ABBREVIATIONS[upper][0]), upper)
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


def _season_note(zone: tzinfo, naive: datetime, phrase: str) -> str | None:
    """A note when an abbreviation names the other season of its home zone ("CET" in July)."""
    name = zone.tzname(None) if isinstance(zone, timezone) else None
    if name not in _ABBREVIATIONS:
        return None
    hours, home = _ABBREVIATIONS[name]
    actual = ZoneInfo(home).utcoffset(naive)
    if actual is None or actual == timedelta(hours=hours):
        return None
    return (
        f"{phrase}: {name} is UTC{_offset_label(timedelta(hours=hours))}, but {home} is on "
        f"UTC{_offset_label(actual)} on {naive:%Y-%m-%d}; used the time as written in {name}"
    )


def _offset_label(offset: timedelta | None) -> str:
    seconds = int((offset or timedelta(0)).total_seconds())
    sign = "-" if seconds < 0 else "+"
    hours, rest = divmod(abs(seconds), 3600)
    return f"{sign}{hours:02d}:{rest // 60:02d}"


def _zone_label(zone: tzinfo) -> str:
    if isinstance(zone, ZoneInfo):
        return zone.key
    return zone.tzname(None) or "UTC"


# --------------------------------------------------------------------------- helpers


def _quote(text: str) -> str:
    """``text`` in single quotes for a note: one line, no hidden characters, capped in length."""
    # Control and format characters could hide or reorder text in a note the manager reads.
    visible = "".join(
        c for c in text if c.isspace() or unicodedata.category(c) not in CONTROL_AND_FORMAT
    )
    collapsed = " ".join(visible.split())
    if len(collapsed) > NOTE_PHRASE_LIMIT:
        collapsed = collapsed[: NOTE_PHRASE_LIMIT - 1] + "\u2026"
    return f"'{collapsed}'"


def require_aware(value: datetime, name: str) -> None:
    """Guards ``now`` and ``email_date``, plain arguments of this package: converting a naive one
    would silently use the host's zone. ``ValueError``; ``pipeline.checks`` has its own."""
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{name} must be timezone-aware")
