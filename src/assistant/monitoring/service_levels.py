"""The service levels: how reliably and how fast the assistant handled the latest emails.

Pure functions over what the store holds; reading it is the caller's job. The figures are defined
in docs/operations.md, "Service levels". Every duration is in seconds.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

from pydantic import BaseModel

from assistant.domain.models import (
    ApprovalMode,
    ApprovalRequest,
    ApprovalStatus,
    AuditEntry,
    ModelUsage,
    Outcome,
)
from assistant.monitoring.totals import WINDOW, needs_review, received

WINDOW_HOURS = (24, 7 * 24)
# With fewer samples the 95th percentile would only be another name for the slowest one.
FEWEST_FOR_P95 = 5


@dataclass(frozen=True)
class Records:
    """What the figures are computed from, as the store lists it."""

    entries: Sequence[AuditEntry]  # the latest ``WINDOW``
    requests: Sequence[ApprovalRequest]  # the latest ``WINDOW``
    pending: Sequence[ApprovalRequest]  # every one that waits for an answer
    unfinished: Sequence[datetime]  # when each email in progress was taken on


class Percentiles(BaseModel):
    samples: int
    p50: float | None  # None: no sample
    p95: float | None  # None: fewer than ``FEWEST_FOR_P95`` samples


class ModelCalls(BaseModel):
    """The calls to one model."""

    provider: str
    model: str
    calls: int
    latency: Percentiles
    input_tokens: int
    output_tokens: int


class WindowLevels(BaseModel):
    """The figures over the emails received in the last ``hours``."""

    hours: int
    complete: bool  # False: the window holds more emails than were read
    emails: int
    failed: int
    error_rate: float | None  # a share from 0 to 1; None: no email
    needs_review: int
    needs_review_rate: float | None
    handling_time: Percentiles
    approval_wait: Percentiles
    expired: int  # approval requests that ended without an answer
    models: list[ModelCalls]  # by provider, then model


class ServiceLevels(BaseModel):
    windows: list[WindowLevels]  # one for each of ``WINDOW_HOURS``
    in_progress: int
    oldest_in_progress_seconds: float | None
    pending: int
    oldest_pending_seconds: float | None


def service_levels(records: Records, *, now: datetime) -> ServiceLevels:
    return ServiceLevels(
        windows=[_window(records, hours, now) for hours in WINDOW_HOURS],
        in_progress=len(records.unfinished),
        oldest_in_progress_seconds=_oldest(records.unfinished, now),
        pending=len(records.pending),
        oldest_pending_seconds=_oldest([r.created_at for r in records.pending], now),
    )


def percentile(values: Iterable[float], percent: int) -> float:
    """The nearest-rank percentile: the smallest value that at least ``percent`` % of all values
    do not exceed. It is always a value that was measured. There must be at least one."""
    ordered = sorted(values)
    rank = -(-percent * len(ordered) // 100)  # rounded up, without floating point
    return ordered[rank - 1]


def percentiles(values: Sequence[float]) -> Percentiles:
    return Percentiles(
        samples=len(values),
        p50=percentile(values, 50) if values else None,
        p95=percentile(values, 95) if len(values) >= FEWEST_FOR_P95 else None,
    )


def _window(records: Records, hours: int, now: datetime) -> WindowLevels:
    start = now - timedelta(hours=hours)
    entries = [entry for entry in records.entries if received(entry) >= start]
    arrival = {entry.message_id: received(entry) for entry in records.entries}
    # By the time of its email; by its own when that email is not among the latest.
    requests = [r for r in records.requests if arrival.get(r.message_id, r.created_at) >= start]
    failed = sum(entry.outcome is Outcome.FAILED for entry in entries)
    review = sum(needs_review(entry) for entry in entries)
    return WindowLevels(
        hours=hours,
        complete=not (
            _cut_after([entry.updated_at for entry in records.entries], start)
            or _cut_after([request.created_at for request in records.requests], start)
        ),
        emails=len(entries),
        failed=failed,
        error_rate=_share(failed, entries),
        needs_review=review,
        needs_review_rate=_share(review, entries),
        handling_time=percentiles(_handling_times(entries, records.requests)),
        approval_wait=percentiles(_waits(requests)),
        expired=sum(request.status is ApprovalStatus.EXPIRED for request in requests),
        models=_models(entries),
    )


def _cut_after(times: Sequence[datetime], start: datetime) -> bool:
    """Whether the reading stopped inside the window: it was full, and nothing in it is older. An
    email is never recorded before it arrived, so what was not read then lies before ``start``."""
    return len(times) >= WINDOW and min(times) >= start


def _share(count: int, entries: Sequence[AuditEntry]) -> float | None:
    return count / len(entries) if entries else None


def _handling_times(
    entries: Iterable[AuditEntry], requests: Sequence[ApprovalRequest]
) -> list[float]:
    asked: dict[str, datetime] = {}
    for request in requests:
        first = asked.get(request.message_id, request.created_at)
        asked[request.message_id] = min(first, request.created_at)
    all_known = len(requests) < WINDOW
    ends = [(entry.received_at, _handled_at(entry, asked, all_known)) for entry in entries]
    # An email that could not be read has the time of its entry as its arrival, and a mail without
    # a time from Gmail the one its sender wrote: neither says how long it took.
    return [(end - start).total_seconds() for start, end in ends if end and end > start]


def _handled_at(
    entry: AuditEntry, asked: Mapping[str, datetime], all_known: bool
) -> datetime | None:
    """When the automatic part was done: at the request for approval, since the manager's time is
    not the assistant's, else at the end of the run. None: there may be a request not read."""
    if entry.message_id in asked:
        return asked[entry.message_id]
    waits = any(action.mode is ApprovalMode.APPROVAL for action in entry.actions)
    return entry.updated_at if all_known or not waits else None


def _waits(requests: Iterable[ApprovalRequest]) -> list[float]:
    """From the request to the manager's decision. The decision has Gmail's time and the request
    the worker's, so a very quick answer can seem to come first: that is no wait."""
    return [
        max((request.decided_at - request.created_at).total_seconds(), 0)
        for request in requests
        if request.status in (ApprovalStatus.APPROVED, ApprovalStatus.REJECTED)
        and request.decided_at is not None
    ]


def _models(entries: Iterable[AuditEntry]) -> list[ModelCalls]:
    calls: defaultdict[tuple[str, str], list[ModelUsage]] = defaultdict(list)
    for entry in entries:
        for call in entry.model_usage:
            calls[(call.provider, call.model)].append(call)
    return [
        ModelCalls(
            provider=provider,
            model=model,
            calls=len(made),
            latency=percentiles([call.latency_ms / 1000 for call in made]),
            input_tokens=sum(call.input_tokens for call in made),
            output_tokens=sum(call.output_tokens for call in made),
        )
        for (provider, model), made in sorted(calls.items())
    ]


def _oldest(times: Sequence[datetime], now: datetime) -> float | None:
    return max((now - min(times)).total_seconds(), 0) if times else None
