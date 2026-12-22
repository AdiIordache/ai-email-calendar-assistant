"""Totals over a window of audit entries.

Pure functions over ``AuditEntry`` lists; reading the window from the store is the
caller's job.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

from assistant.domain.models import (
    NEEDS_REVIEW_LABEL,
    URGENT_LABEL,
    AuditEntry,
    Outcome,
    PrimaryLabel,
)

# Entries the totals cover: the most recent ones.
WINDOW = 500

# The label bucket of an entry that carries no primary label, such as a run that failed
# before classification.
NO_LABEL = "none"

type LabelBucket = PrimaryLabel | str

_PRIMARY = {label.value: label for label in PrimaryLabel}


@dataclass(frozen=True)
class Totals:
    """The counts of one window. The dicts hold every key, with 0 where nothing was counted."""

    emails: int
    by_label: dict[LabelBucket, int]  # every primary label and NO_LABEL, in enum order
    by_outcome: dict[Outcome, int]  # every outcome, in enum order
    urgent: int
    needs_review: int
    last_received: datetime | None = None


def primary_label(entry: AuditEntry) -> PrimaryLabel | None:
    """The entry's label from the fixed set of six, if it has one."""
    return next((_PRIMARY[name] for name in entry.labels if name in _PRIMARY), None)


def is_urgent(entry: AuditEntry) -> bool:
    return entry.urgent or URGENT_LABEL in entry.labels


def needs_review(entry: AuditEntry) -> bool:
    """The manager has to look: the run ended in review or the message got the label."""
    return entry.outcome is Outcome.NEEDS_REVIEW or NEEDS_REVIEW_LABEL in entry.labels


def summarize(entries: Sequence[AuditEntry]) -> Totals:
    buckets: list[LabelBucket] = [*PrimaryLabel, NO_LABEL]
    by_label = dict.fromkeys(buckets, 0)
    by_outcome = dict.fromkeys(Outcome, 0)
    for entry in entries:
        by_label[primary_label(entry) or NO_LABEL] += 1
        by_outcome[entry.outcome] += 1
    return Totals(
        emails=len(entries),
        by_label=by_label,
        by_outcome=by_outcome,
        urgent=sum(1 for entry in entries if is_urgent(entry)),
        needs_review=sum(1 for entry in entries if needs_review(entry)),
        last_received=max((received(entry) for entry in entries), default=None),
    )


def received(entry: AuditEntry) -> datetime:
    """When the email arrived, at the latest when it was processed: ``received_at`` is
    the sender's Date header when Gmail gave no time, and that may lie in the future."""
    return min(entry.received_at, entry.updated_at)
