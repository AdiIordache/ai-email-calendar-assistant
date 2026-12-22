"""Find a free meeting slot in the manager's calendar.

Pure and deterministic: no clock, no I/O. Instants are compared in UTC; the configured
zone is used only for working hours, day boundaries and the slots handed back.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from assistant.config import SchedulingConfig
from assistant.domain.models import BusyEvent, SlotProposal, SlotStatus, TimeSlot
from assistant.domain.weekdays import WEEKDAY_NAMES
from assistant.scheduling.times import require_aware

_Interval = tuple[datetime, datetime]  # UTC, end exclusive

# Alternatives start on :00 and :30 local time. Every UTC offset in use is a multiple of
# 15 minutes, so stepping through the day in UTC by 15 minutes meets every such start.
_GRID_STEP = timedelta(minutes=15)
_GRID_MINUTES = (0, 30)

# A slot is only considered on local days in this range, so that every instant handled can
# be converted to any zone, padded by the buffer and stepped a day on without leaving what
# ``datetime`` can hold. Event times are clamped to a slightly wider range, which changes
# no answer for a slot inside it.
_DAY = timedelta(days=1)
_FIRST_DAY = date(1, 1, 3)
_LAST_DAY = date(9999, 12, 28)
_FLOOR = datetime(1, 1, 1, 12, tzinfo=UTC)
_CEILING = datetime(9999, 12, 31, 12, tzinfo=UTC)
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
# No slot longer than this fits in one local working day, even a 25-hour one.
_LONGEST_SLOT = timedelta(days=2)
_SLOT_TIMES = "slot and event times"  # what the error about a naive datetime names


def is_free(slot: TimeSlot, busy: list[BusyEvent], config: SchedulingConfig) -> bool:
    """True when ``slot`` lies inside working hours on a working day and no event blocks it.

    Events are padded by ``config.buffer_minutes`` on both sides; transparent events never
    block. An all-day event blocks its own dates (the wall dates of its start and end, end
    exclusive, in the zone it is written in) as whole days in the configured zone, so a
    holiday in a calendar kept in another zone blocks the same date here. Touching is not
    overlapping. A slot too close to the ends of the calendar to handle is never free.
    """
    zone = ZoneInfo(config.timezone)
    if not _in_range(slot, zone):
        return False
    return _in_working_time(slot, config, zone) and not _conflicts(
        slot, _blocked_intervals(busy, config, zone)
    )


def propose_slot(
    candidates: list[TimeSlot],
    busy: list[BusyEvent],
    *,
    now: datetime,
    config: SchedulingConfig,
) -> SlotProposal:
    """The first free candidate in the given order, otherwise free alternatives.

    Every rejected candidate gets a note saying why. Alternatives have the length of the
    first candidate (or the default length when there are none), start on :00 or :30
    local time after ``now``, and come at most two per day, one in each half of the
    working day, so they are spread out.
    """
    zone = ZoneInfo(config.timezone)
    now_utc = _clamped(now, "now")
    blocked = _blocked_intervals(busy, config, zone)
    notes: list[str] = []
    for candidate in candidates:
        reason = _rejection(candidate, blocked, now_utc, config, zone)
        if reason is None:
            return SlotProposal(status=SlotStatus.PROPOSED_FREE, slot=candidate, notes=notes)
        notes.append(f"{_describe(candidate, zone)} {reason}")

    if candidates:
        status = SlotStatus.COUNTER_PROPOSAL
        duration = _length(candidates[0])
    else:
        status = SlotStatus.NO_VALID_TIME
        duration = timedelta(minutes=config.default_meeting_minutes)
    days = _search_days(candidates, now_utc, config, zone)
    alternatives = _alternatives(days, duration, blocked, now_utc, config, zone)
    if not alternatives:
        notes.append(_nothing_found(duration, days))
    return SlotProposal(status=status, alternatives=alternatives, notes=notes)


def search_window(
    candidates: list[TimeSlot], *, now: datetime, config: SchedulingConfig
) -> tuple[datetime, datetime]:
    """The calendar range ``propose_slot`` needs to see to give a correct answer.

    From local midnight of the earliest day that matters (a future candidate or the
    first search day) to the end of the last one, padded by the buffer.
    """
    zone = ZoneInfo(config.timezone)
    now_utc = _clamped(now, "now")
    days = _search_days(candidates, now_utc, config, zone)
    days += [
        _local_date(c.start, zone)
        for c in candidates
        if _in_range(c, zone) and _utc(c.start) > now_utc
    ]
    if not days:
        days = [min(max(_today(now_utc, zone), _FIRST_DAY), _LAST_DAY)]
    pad = timedelta(minutes=config.buffer_minutes)
    start = _day_start(min(days), zone) - pad
    end = _day_start(max(days) + _DAY, zone) + pad
    return start.astimezone(zone), end.astimezone(zone)


# --------------------------------------------------------------------------- free time


def _in_working_time(slot: TimeSlot, config: SchedulingConfig, zone: ZoneInfo) -> bool:
    """Whether the slot lies within the working hours of one local working day."""
    if _utc(slot.end) <= _utc(slot.start):
        return False
    local_start = slot.start.astimezone(zone)
    local_end = slot.end.astimezone(zone)
    return (
        local_start.date() == local_end.date()
        and local_start.weekday() in config.working_days
        and config.working_hours_start <= local_start.time()
        and local_end.time() <= config.working_hours_end
    )


def _blocked_intervals(
    busy: list[BusyEvent], config: SchedulingConfig, zone: ZoneInfo
) -> list[_Interval]:
    """The time each event takes, buffer included; events marked free take none."""
    pad = timedelta(minutes=config.buffer_minutes)
    blocked: list[_Interval] = []
    for event in busy:
        if event.transparent:
            continue
        if event.all_day:
            start, end = _own_days(event, zone)
        else:
            start, end = _clamped(event.start), _clamped(event.end)
        blocked.append((start - pad, end + pad))
    return blocked


def _own_days(event: BusyEvent, zone: ZoneInfo) -> _Interval:
    """An all-day event's own dates, as written, as whole days in ``zone``.

    The dates are read from the event's wall clock in the zone it carries (the calendar's
    zone for Google events), never from its instants, so a date is the same date here.
    """
    require_aware(event.start, _SLOT_TIMES)
    require_aware(event.end, _SLOT_TIMES)
    first, last = event.start.date(), event.end.date()
    if event.end.time() == time(0) and last > first:
        last -= _DAY  # the end date is exclusive
    last = max(first, last)
    first, last = (min(max(day, _FIRST_DAY - _DAY), _LAST_DAY + _DAY) for day in (first, last))
    return _day_start(first, zone), _day_start(last + _DAY, zone)


def _conflicts(slot: TimeSlot, blocked: list[_Interval]) -> bool:
    start, end = _utc(slot.start), _utc(slot.end)
    return any(block_start < end and start < block_end for block_start, block_end in blocked)


def _rejection(
    slot: TimeSlot,
    blocked: list[_Interval],
    now_utc: datetime,
    config: SchedulingConfig,
    zone: ZoneInfo,
) -> str | None:
    """Why the slot cannot be offered, worded for the manager's note; None when it can."""
    if not _in_range(slot, zone):
        return "is out of range"
    if _utc(slot.start) <= now_utc:
        return "is in the past"
    if not _in_working_time(slot, config, zone):
        return "is outside working hours"
    if _conflicts(slot, blocked):
        return "conflicts with an existing event"
    return None


# --------------------------------------------------------------------------- alternatives


def _search_days(
    candidates: list[TimeSlot], now_utc: datetime, config: SchedulingConfig, zone: ZoneInfo
) -> list[date]:
    """The days searched for alternatives: from the first candidate's day or today."""
    first = max(_today(now_utc, zone), _FIRST_DAY)
    if candidates and _in_range(candidates[0], zone):
        first = max(first, _local_date(candidates[0].start, zone))
    count = min(config.search_days, (_LAST_DAY - first).days + 1)
    return [first + timedelta(days=offset) for offset in range(max(0, count))]


def _alternatives(
    days: list[date],
    duration: timedelta,
    blocked: list[_Interval],
    now_utc: datetime,
    config: SchedulingConfig,
    zone: ZoneInfo,
) -> list[TimeSlot]:
    if config.alternatives <= 0 or not timedelta(0) < duration <= _LONGEST_SLOT:
        return []
    found: list[TimeSlot] = []
    for day in days:
        found += _alternatives_on(day, duration, blocked, now_utc, config, zone)
        if len(found) >= config.alternatives:
            return found[: config.alternatives]
    return found


def _alternatives_on(
    day: date,
    duration: timedelta,
    blocked: list[_Interval],
    now_utc: datetime,
    config: SchedulingConfig,
    zone: ZoneInfo,
) -> list[TimeSlot]:
    """The first free slot starting in each half of the working day; they never overlap."""
    midday = _midday(config)
    morning: TimeSlot | None = None
    for start in _grid(day, zone):
        if start <= now_utc:
            continue
        slot = TimeSlot(start=start.astimezone(zone), end=(start + duration).astimezone(zone))
        if not _in_working_time(slot, config, zone) or _conflicts(slot, blocked):
            continue
        if slot.start.time() < midday:
            morning = morning or slot
        elif morning is None:
            return [slot]
        elif start >= _utc(morning.end):
            return [morning, slot]
    return [morning] if morning else []


def _grid(day: date, zone: ZoneInfo) -> Iterator[datetime]:
    """UTC instants on ``day`` that fall on :00 or :30 local time, in order."""
    instant, end = _day_start(day, zone), _day_start(day + _DAY, zone)
    while instant < end:
        if instant.astimezone(zone).minute in _GRID_MINUTES:
            yield instant
        instant += _GRID_STEP


def _midday(config: SchedulingConfig) -> time:
    """The middle of the working hours, which is not always noon."""
    start = config.working_hours_start.hour * 60 + config.working_hours_start.minute
    end = config.working_hours_end.hour * 60 + config.working_hours_end.minute
    middle = (start + end) // 2
    return time(middle // 60, middle % 60)


def _nothing_found(duration: timedelta, days: list[date]) -> str:
    minutes = int(duration.total_seconds() // 60)
    where = f"between {days[0]:%Y-%m-%d} and {days[-1]:%Y-%m-%d}" if days else "(no days searched)"
    return f"no free {minutes}-minute slot found {where}"


# --------------------------------------------------------------------------- helpers


def _describe(slot: TimeSlot, zone: ZoneInfo) -> str:
    """The slot in the zone, for example "Tue 2027-01-12 14:00-14:30 CET"."""
    if not _in_range(slot, zone):  # described as written: converting it could overflow
        weekday = WEEKDAY_NAMES[slot.start.weekday()][:3]
        return f"{weekday} {slot.start:%Y-%m-%d %H:%M} {slot.start.tzname()}"
    start, end = slot.start.astimezone(zone), slot.end.astimezone(zone)
    end_text = f"{end:%H:%M}" if end.date() == start.date() else f"{end:%Y-%m-%d %H:%M}"
    weekday = WEEKDAY_NAMES[start.weekday()][:3]
    return f"{weekday} {start:%Y-%m-%d %H:%M}-{end_text} {start.tzname()}"


def _utc(value: datetime) -> datetime:
    """Every instant passes through here, so naive input is refused rather than guessed."""
    require_aware(value, _SLOT_TIMES)
    return value.astimezone(UTC)


def _clamped(value: datetime, name: str = _SLOT_TIMES) -> datetime:
    """``value`` in UTC, moved into the range the slot finder handles."""
    require_aware(value, name)
    try:
        instant = value.astimezone(UTC)
    except OverflowError:  # beyond year 9999 or before year 1 once in UTC
        return _CEILING if value.year > 1 else _FLOOR
    return min(max(instant, _FLOOR), _CEILING)


def _in_range(slot: TimeSlot, zone: ZoneInfo) -> bool:
    """Whether the slot lies on local days the slot finder can handle without overflow."""
    try:
        first, last = _local_date(slot.start, zone), _local_date(slot.end, zone)
    except OverflowError:
        return False
    return first >= _FIRST_DAY and last <= _LAST_DAY


def _length(slot: TimeSlot) -> timedelta:
    """End minus start as elapsed time, for any aware pair (no conversion that can overflow)."""
    require_aware(slot.start, _SLOT_TIMES)
    require_aware(slot.end, _SLOT_TIMES)
    return (slot.end - _EPOCH) - (slot.start - _EPOCH)


def _today(now_utc: datetime, zone: ZoneInfo) -> date:
    try:
        return now_utc.astimezone(zone).date()
    except OverflowError:  # the clamped end of time is already the next year in zone
        return _LAST_DAY + _DAY


def _local_date(value: datetime, zone: ZoneInfo) -> date:
    return _utc(value).astimezone(zone).date()


def _day_start(day: date, zone: ZoneInfo) -> datetime:
    """The first instant (UTC) of ``day`` in ``zone``, also when midnight is skipped."""
    return datetime.combine(day, time(0), tzinfo=zone).astimezone(UTC)
