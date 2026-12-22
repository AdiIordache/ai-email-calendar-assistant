"""Totals over a window of audit entries, for the overview page and the metrics.

Pure functions over ``AuditEntry`` lists; reading the window from the store is the
caller's job.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime

from assistant.domain.models import (
    NEEDS_REVIEW_LABEL,
    URGENT_LABEL,
    AuditEntry,
    Outcome,
    PrimaryLabel,
)

# Entries the totals cover: the most recent ones (the page says "last 500 emails").
WINDOW = 500

# The label bucket of an entry that carries no primary label, such as a run that failed
# before classification.
NO_LABEL = "none"

type LabelBucket = PrimaryLabel | str

_PRIMARY = {label.value: label for label in PrimaryLabel}


@dataclass(frozen=True)
class UsageRow:
    """Model calls and tokens of one provider and model."""

    provider: str
    model: str
    calls: int
    input_tokens: int
    output_tokens: int


@dataclass(frozen=True)
class Totals:
    """The counts of one window. The dicts hold every key, with 0 where nothing was counted."""

    emails: int
    by_label: dict[LabelBucket, int]  # every primary label and NO_LABEL, in enum order
    by_outcome: dict[Outcome, int]  # every outcome, in enum order
    by_label_and_outcome: dict[tuple[LabelBucket, Outcome], int]  # every pair
    urgent: int
    needs_review: int
    failed: int
    usage: list[UsageRow] = field(default_factory=list)  # by provider, then model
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
    pairs = Counter((_bucket(entry), entry.outcome) for entry in entries)
    by_label = dict.fromkeys(buckets, 0)
    by_outcome = dict.fromkeys(Outcome, 0)
    for (bucket, outcome), count in pairs.items():
        by_label[bucket] += count
        by_outcome[outcome] += count
    return Totals(
        emails=len(entries),
        by_label=by_label,
        by_outcome=by_outcome,
        by_label_and_outcome={
            (bucket, outcome): pairs[(bucket, outcome)] for bucket in buckets for outcome in Outcome
        },
        urgent=sum(1 for entry in entries if is_urgent(entry)),
        needs_review=sum(1 for entry in entries if needs_review(entry)),
        failed=by_outcome[Outcome.FAILED],
        usage=_usage(entries),
        last_received=max((_received(entry) for entry in entries), default=None),
    )


def _received(entry: AuditEntry) -> datetime:
    """When the email arrived, at the latest when it was processed: ``received_at`` is
    the sender's Date header when Gmail gave no time, and that may lie in the future."""
    return min(entry.received_at, entry.updated_at)


def _bucket(entry: AuditEntry) -> LabelBucket:
    label = primary_label(entry)
    return NO_LABEL if label is None else label


def _usage(entries: Iterable[AuditEntry]) -> list[UsageRow]:
    calls: Counter[tuple[str, str]] = Counter()
    inputs: Counter[tuple[str, str]] = Counter()
    outputs: Counter[tuple[str, str]] = Counter()
    for entry in entries:
        for call in entry.model_usage:
            key = (call.provider, call.model)
            calls[key] += 1
            inputs[key] += call.input_tokens
            outputs[key] += call.output_tokens
    return [
        UsageRow(
            provider=provider,
            model=model,
            calls=calls[(provider, model)],
            input_tokens=inputs[(provider, model)],
            output_tokens=outputs[(provider, model)],
        )
        for provider, model in sorted(calls)
    ]
