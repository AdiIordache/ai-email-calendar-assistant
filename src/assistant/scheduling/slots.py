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
from assistant.scheduling.times import WEEKDAY_NAMES, require_aware

_Interval = tuple[datetime, datetime]  # UTC, end exclusive

# Alternatives start on :00 and :30 local time. Every UTC offset in use is a multiple of
# 15 minutes, so stepping through the day in UTC by 15 minutes meets every such start.
_GRID_STEP = timedelta(minutes=15)
_GRID_MINUTES = (0, 30)


def is_free(slot: TimeSlot, busy: list[BusyEvent], config: SchedulingConfig) -> bool:
    """True when ``slot`` lies inside working hours on a working day and no event blocks it.

    Events are padded by ``config.buffer_minutes`` on both sides; transparent events never
    block; an all-day event blocks every local day it touches. Touching is not overlapping.
    """
    zone = ZoneInfo(config.timezone)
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
    require_aware(now, "now")
    zone = ZoneInfo(config.timezone)
    now_utc = now.astimezone(UTC)
    blocked = _blocked_intervals(busy, config, zone)
    notes: list[str] = []
    for candidate in candidates:
        reason = _rejection(candidate, blocked, now_utc, config, zone)
        if reason is None:
            return SlotProposal(status=SlotStatus.PROPOSED_FREE, slot=candidate, notes=notes)
        notes.append(f"{_describe(candidate, zone)} {reason}")

    if candidates:
        status = SlotStatus.COUNTER_PROPOSAL
        duration = _utc(candidates[0].end) - _utc(candidates[0].start)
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
    require_aware(now, "now")
    zone = ZoneInfo(config.timezone)
    now_utc = now.astimezone(UTC)
    days = _search_days(candidates, now_utc, config, zone)
    days += [_local_date(c.start, zone) for c in candidates if _utc(c.start) > now_utc]
    if not days:
        days = [_local_date(now_utc, zone)]
    pad = timedelta(minutes=config.buffer_minutes)
    start = _day_start(min(days), zone) - pad
    end = _day_start(max(days) + timedelta(days=1), zone) + pad
    return start.astimezone(zone), end.astimezone(zone)


# --------------------------------------------------------------------------- free time


def _in_working_time(slot: TimeSlot, config: SchedulingConfig, zone: ZoneInfo) -> bool:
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
    pad = timedelta(minutes=config.buffer_minutes)
    blocked: list[_Interval] = []
    for event in busy:
        if event.transparent:
            continue
        start, end = _utc(event.start), _utc(event.end)
        if event.all_day:
            start, end = _whole_local_days(start, end, zone)
        blocked.append((start - pad, end + pad))
    return blocked


def _whole_local_days(start: datetime, end: datetime, zone: ZoneInfo) -> _Interval:
    """From the start of the first local day touched to the end of the last one."""
    first = _local_date(start, zone)
    last = _local_date(end - timedelta(microseconds=1), zone) if end > start else first
    return _day_start(first, zone), _day_start(last + timedelta(days=1), zone)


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
    first = _local_date(now_utc, zone)
    if candidates:
        first = max(first, _local_date(candidates[0].start, zone))
    return [first + timedelta(days=offset) for offset in range(config.search_days)]


def _alternatives(
    days: list[date],
    duration: timedelta,
    blocked: list[_Interval],
    now_utc: datetime,
    config: SchedulingConfig,
    zone: ZoneInfo,
) -> list[TimeSlot]:
    if config.alternatives <= 0 or duration <= timedelta(0):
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
    instant, end = _day_start(day, zone), _day_start(day + timedelta(days=1), zone)
    while instant < end:
        if instant.astimezone(zone).minute in _GRID_MINUTES:
            yield instant
        instant += _GRID_STEP


def _midday(config: SchedulingConfig) -> time:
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
    start, end = slot.start.astimezone(zone), slot.end.astimezone(zone)
    end_text = f"{end:%H:%M}" if end.date() == start.date() else f"{end:%Y-%m-%d %H:%M}"
    weekday = WEEKDAY_NAMES[start.weekday()][:3]
    return f"{weekday} {start:%Y-%m-%d %H:%M}-{end_text} {start.tzname()}"


def _utc(value: datetime) -> datetime:
    """Every instant passes through here, so naive input is refused rather than guessed."""
    require_aware(value, "slot and event times")
    return value.astimezone(UTC)


def _local_date(value: datetime, zone: ZoneInfo) -> date:
    return _utc(value).astimezone(zone).date()


def _day_start(day: date, zone: ZoneInfo) -> datetime:
    """The first instant (UTC) of ``day`` in ``zone``, also when midnight is skipped."""
    return datetime.combine(day, time(0), tzinfo=zone).astimezone(UTC)
