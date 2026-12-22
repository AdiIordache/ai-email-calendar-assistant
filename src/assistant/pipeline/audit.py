"""The audit entry: the one record of what was decided and done about a message.

The last step. ``pipeline.trim`` stands apart: it bounds the email all steps are given.
"""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, Field

from assistant.domain import ids
from assistant.domain.models import (
    NEEDS_REVIEW_LABEL,
    ActionPlan,
    ActionRecord,
    AuditEntry,
    Email,
    ModelUsage,
    Outcome,
)
from assistant.domain.policy import label_names
from assistant.domain.templates import capped_line
from assistant.pipeline.checks import require_aware
from assistant.pipeline.decisions import Decided

AUDIT_TEXT_CHARS = 500


class AuditInput(BaseModel):
    """What is known about the message when its audit entry is written."""

    message_id: str
    email: Email | None = None  # None when it could not be read
    decided: Decided | None = None
    actions: list[ActionRecord] = Field(default_factory=list)
    usage: list[ModelUsage] = Field(default_factory=list)
    outcome: Outcome
    error: str | None = None
    note: str | None = None  # the summary of a message that never got a decision
    marked: bool = False  # the failure path applied the NeedsReview label
    held_back: list[str] = Field(default_factory=list)  # reasons found after the decision
    retried_steps: list[str] = Field(default_factory=list)  # steps that needed a second budget


def audit_entry(
    run: AuditInput, *, now: datetime, received_at: datetime | None = None
) -> AuditEntry:
    """The audit record of one message. Never holds body text; the error and the summary are
    single, capped lines. ``received_at`` replaces the email's own date."""
    require_aware(now, "now")
    decided = run.decided
    decision = decided.decision if decided else None
    email = run.email or Email(message_id=run.message_id, thread_id="", from_address="", date=now)
    labels = _audit_labels(decided) if decided else []
    if run.marked and NEEDS_REVIEW_LABEL not in labels:
        labels.append(NEEDS_REVIEW_LABEL)
    summary = decision.summary if decision else ""
    held_back = [*(decided.held_back if decided else []), *run.held_back]
    return AuditEntry(
        message_id=run.message_id,
        thread_id=email.thread_id,
        workflow_id=ids.workflow_id(run.message_id),
        from_address=email.from_address,
        subject=email.subject,
        received_at=received_at or email.date,
        labels=labels,
        urgent=decision.urgent if decision else False,
        actions=run.actions,
        outcome=run.outcome,
        model_usage=run.usage,
        summary=capped_line(summary if run.note is None else run.note, AUDIT_TEXT_CHARS),
        error=None if run.error is None else capped_line(run.error, AUDIT_TEXT_CHARS),
        block_reasons=list(dict.fromkeys(held_back)),
        retried_steps=run.retried_steps,
        overrides=decision.overrides if decision else [],
        updated_at=now,
    )


def plan_needs_review(plan: ActionPlan) -> bool:
    """Whether the plan itself hands the message to the manager, by the NeedsReview label."""
    # Label names may carry the configured prefix, so match on the ending.
    labels = [label for action in plan.actions for label in action.add_labels]
    return any(label.endswith(NEEDS_REVIEW_LABEL) for label in labels)


def _audit_labels(decided: Decided) -> list[str]:
    """The label names the plan applies, without the prefix. NeedsReview is read from the
    plan: the policy also adds it when it hands a message to the manager, and never to spam."""
    needs_review = plan_needs_review(decided.plan)
    return label_names(decided.decision.model_copy(update={"needs_review": needs_review}))
