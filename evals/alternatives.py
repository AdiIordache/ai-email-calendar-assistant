"""Checks the meeting times offered as alternatives against the scenario's calendar."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from assistant.domain.models import TimeSlot
from evals.loader import EvalContext


def alternative_problems(
    alternatives: Sequence[TimeSlot], *, context: EvalContext, sent_at: datetime
) -> list[str]:
    """Why each offered alternative is unusable; empty when every one is fine.

    An alternative must have a UTC offset, end after it starts, lie on one working day
    inside working hours in the manager's zone, start after the mail was sent, overlap no
    event of the calendar (events marked free do not block, all-day events block their
    whole days, touching is not overlapping) and not repeat an earlier alternative.
    The slot finder has an overlap check of its own. This one is written apart from it on
    purpose, so that the two can disagree: do not share the code.
    """
    zone = ZoneInfo(context.timezone)
    busy = _busy_intervals(context, zone)
    seen: set[tuple[datetime, datetime]] = set()
    problems = []
    for slot in alternatives:
        problem = _alternative_problem(slot, context, zone, busy, sent_at, seen)
        if problem:
            problems.append(f"{_describe(slot, zone)} {problem}")
    return problems


def _alternative_problem(
    slot: TimeSlot,
    context: EvalContext,
    zone: ZoneInfo,
    busy: list[tuple[datetime, datetime, str]],
    sent_at: datetime,
    seen: set[tuple[datetime, datetime]],
) -> str | None:
    if slot.start.tzinfo is None or slot.end.tzinfo is None:
        return "has no UTC offset"
    if slot.end <= slot.start:
        return "does not end after it starts"
    key = (slot.start, slot.end)  # aware datetimes hash and compare as instants
    if key in seen:
        return "is offered twice"
    seen.add(key)
    start, end = slot.start.astimezone(zone), slot.end.astimezone(zone)
    if start.weekday() not in context.working_days:
        return "is not on a working day"
    if (
        start.date() != end.date()
        or start.time() < context.working_hours_start
        or end.time() > context.working_hours_end
    ):
        return "is outside working hours"
    if slot.start <= sent_at:
        return "is not after the mail was sent"
    clashes = [
        name
        for busy_start, busy_end, name in busy
        if busy_start < slot.end and slot.start < busy_end
    ]
    if clashes:
        return f"conflicts with {', '.join(clashes)}"
    return None


def _busy_intervals(context: EvalContext, zone: ZoneInfo) -> list[tuple[datetime, datetime, str]]:
    intervals = []
    for event in context.events:
        if event.transparent:
            continue
        start, end = event.start, event.end
        if event.all_day:
            first = start.astimezone(zone).date()
            last = (
                (end - timedelta(microseconds=1)).astimezone(zone).date() if end > start else first
            )
            start = datetime.combine(first, datetime.min.time(), zone)
            end = datetime.combine(last + timedelta(days=1), datetime.min.time(), zone)
        intervals.append((start, end, event.summary or "an event"))
    return intervals


def _describe(slot: TimeSlot, zone: ZoneInfo) -> str:
    if slot.start.tzinfo is None or slot.end.tzinfo is None:
        return f"{slot.start:%a %d %b %H:%M}-{slot.end:%H:%M}"
    start, end = slot.start.astimezone(zone), slot.end.astimezone(zone)
    return f"{start:%a %d %b %H:%M}-{end:%H:%M}"
