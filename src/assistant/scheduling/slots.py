"""Decide whether a meeting slot is free in the manager's calendar.

Pure and deterministic: no clock, no I/O. Instants are compared in UTC; the configured
zone is used only for working hours, day boundaries and the slots handed back.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from assistant.config import SchedulingConfig
from assistant.domain.models import BusyEvent, TimeSlot

_Interval = tuple[datetime, datetime]  # UTC, end exclusive


def is_free(slot: TimeSlot, busy: list[BusyEvent], config: SchedulingConfig) -> bool:
    """True when ``slot`` lies inside working hours on a working day and no event blocks it.

    Events are padded by ``config.buffer_minutes`` on both sides; transparent events never
    block; an all-day event blocks every local day it touches. Touching is not overlapping.
    """
    zone = ZoneInfo(config.timezone)
    return _in_working_time(slot, config, zone) and not _conflicts(
        slot, _blocked_intervals(busy, config, zone)
    )


def _in_working_time(slot: TimeSlot, config: SchedulingConfig, zone: ZoneInfo) -> bool:
    if slot.end.astimezone(UTC) <= slot.start.astimezone(UTC):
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
        start, end = event.start.astimezone(UTC), event.end.astimezone(UTC)
        if event.all_day:
            start, end = _whole_local_days(start, end, zone)
        blocked.append((start - pad, end + pad))
    return blocked


def _whole_local_days(start: datetime, end: datetime, zone: ZoneInfo) -> _Interval:
    """From the start of the first local day touched to the end of the last one."""
    first = start.astimezone(zone).date()
    last = (end - timedelta(microseconds=1)).astimezone(zone).date() if end > start else first
    return _day_start(first, zone), _day_start(last + timedelta(days=1), zone)


def _conflicts(slot: TimeSlot, blocked: list[_Interval]) -> bool:
    start, end = slot.start.astimezone(UTC), slot.end.astimezone(UTC)
    return any(block_start < end and start < block_end for block_start, block_end in blocked)


def _day_start(day: date, zone: ZoneInfo) -> datetime:
    """The first instant (UTC) of ``day`` in ``zone``, also when midnight is skipped."""
    return datetime.combine(day, time(0), tzinfo=zone).astimezone(UTC)
