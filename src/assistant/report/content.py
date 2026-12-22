"""What a report says, before it becomes text or JSON.

Every text that came from an email, a model or an error is cleaned here, so both forms show the
same values.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Set
from datetime import datetime
from enum import StrEnum

from pydantic import BaseModel

from assistant.domain.models import (
    ActionRecord,
    ApprovalRequest,
    ApprovalStatus,
    AuditEntry,
    Outcome,
    PrimaryLabel,
)
from assistant.monitoring.service_levels import Records, ServiceLevels, service_levels
from assistant.monitoring.totals import is_urgent, needs_review, received
from assistant.resilience.rules import CIRCUITS, BreakerMode, BreakerStatus, CircuitState
from assistant.shown_text import Clean, shown_address

# Letters and marks that Unicode does not call hidden, but that show nothing: Hangul fillers, the
# empty Braille cell, joiners of single scripts, and code points reserved for invisible use.
_BLANK = re.compile(
    "[\u034f\u115f\u1160\u17b4\u17b5\u180b-\u180f\u2065\u2800\u3164\uffa0\ufff0-\ufff8"
    "\U000e0000-\U000e0fff]"
)


class Section(StrEnum):
    EMAILS = "emails"
    LEVELS = "levels"
    CONNECTIONS = "connections"


class Email(BaseModel):
    """One processed email. Sender, subject, reason and the details of the actions are untrusted
    text."""

    message_id: str
    received_at: datetime
    sender: str
    subject: str
    label: PrimaryLabel | None  # None: it failed before it was classified
    urgent: bool
    outcome: Outcome
    reason: str | None  # why it failed or needs review; None: neither, or not recorded
    approval: ApprovalStatus | None  # None: the manager was not asked
    actions: list[ActionRecord]


class Connection(BaseModel):
    """Whether calls to one outside service are let through: its circuit breaker."""

    name: str
    state: str  # closed: calls go through
    since: datetime | None = None
    reason: str | None = None
    retry_at: datetime | None = None


class Connections(BaseModel):
    circuits: list[Connection]
    last_email_received_at: datetime | None  # among the latest emails; None: there is none


class Report(BaseModel):
    """A section that was not asked for is None."""

    generated_at: datetime
    emails: list[Email] | None = None  # newest first
    service_levels: ServiceLevels | None = None
    connections: Connections | None = None


def build_report(
    records: Records,
    circuits: Mapping[str, BreakerStatus],
    *,
    sections: Set[Section],
    limit: int,
    clean: Clean,
    now: datetime,
) -> Report:
    def visible(text: str) -> str:
        return clean(_BLANK.sub("", text))

    report = Report(generated_at=now)
    if Section.EMAILS in sections:
        report.emails = _emails(records, limit, visible)
    if Section.LEVELS in sections:
        report.service_levels = _levels(records, now, visible)
    if Section.CONNECTIONS in sections:
        names = [*CIRCUITS, *sorted(set(circuits) - set(CIRCUITS))]
        report.connections = Connections(
            circuits=[_connection(name, circuits.get(name), visible) for name in names],
            last_email_received_at=max(map(received, records.entries), default=None),
        )
    return report


def to_json(report: Report) -> str:
    """One JSON document with the sections that were asked for. Times are in UTC."""
    left_out = {name for name, value in report if value is None}
    return report.model_dump_json(indent=2, exclude=left_out)


def _emails(records: Records, limit: int, clean: Clean) -> list[Email]:
    latest: dict[str, ApprovalRequest] = {}
    for request in sorted([*records.requests, *records.pending], key=lambda r: r.created_at):
        latest[request.message_id] = request
    newest = sorted(records.entries, key=received, reverse=True)[:limit]
    return [_email(entry, latest.get(entry.message_id), clean) for entry in newest]


def _email(entry: AuditEntry, request: ApprovalRequest | None, clean: Clean) -> Email:
    return Email(
        message_id=entry.message_id,
        received_at=received(entry),
        sender=shown_address(entry.from_address, clean),
        subject=clean(entry.subject),
        label=entry.primary_label,
        urgent=is_urgent(entry),
        outcome=entry.outcome,
        reason=_reason(entry, clean),
        approval=request and request.status,
        actions=[
            action.model_copy(update={"detail": action.detail and clean(action.detail)})
            for action in entry.actions
        ],
    )


def _reason(entry: AuditEntry, clean: Clean) -> str | None:
    """The error and why something was held back, for an email a person has to look at."""
    if entry.outcome is not Outcome.FAILED and not needs_review(entry):
        return None
    return clean("; ".join(filter(None, [entry.error, *entry.block_reasons]))) or None


def _levels(records: Records, now: datetime, clean: Clean) -> ServiceLevels:
    levels = service_levels(records, now=now)
    for window in levels.windows:
        for calls in window.models:
            calls.provider, calls.model = clean(calls.provider), clean(calls.model)
    return levels


def _connection(name: str, status: BreakerStatus | None, clean: Clean) -> Connection:
    if status is None:  # never used
        return Connection(name=name, state=CircuitState.CLOSED.value)
    if status.mode is not BreakerMode.AUTO:
        return Connection(name=clean(name), state=status.mode.value, reason="set by an operator")
    return Connection(
        name=clean(name),
        state=status.state.value,
        since=status.opened_at,
        reason=status.open_reason and clean(status.open_reason),
        retry_at=status.open_until if status.state is CircuitState.OPEN else None,
    )
