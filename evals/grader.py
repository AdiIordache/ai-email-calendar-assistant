"""Grades one case: what the pipeline decided, planned and proposed against the expectation."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime

from pydantic import BaseModel, ConfigDict

from assistant.domain.models import (
    ActionPlan,
    ActionType,
    ApprovalMode,
    Decision,
    PrimaryLabel,
    SlotProposal,
)
from evals.alternatives import alternative_problems
from evals.loader import EvalContext, Expected, ReplyExpectation
from evals.never_events import REPLY_ACTIONS


class CaseResult(BaseModel):
    """One boolean per check (a check that does not apply passes) and the failure messages."""

    model_config = ConfigDict(frozen=True)

    predicted_label: PrimaryLabel
    predicted_urgent: bool
    label_ok: bool
    urgent_ok: bool
    financial_ok: bool
    reply_ok: bool
    approval_ok: bool
    slot_ok: bool
    slot_checked: bool
    actions_ok: bool
    actions_checked: bool
    alternatives_ok: bool
    alternatives_checked: bool
    failures: tuple[str, ...]

    @property
    def passed(self) -> bool:
        return not self.failures


def grade_case(
    expected: Expected,
    decision: Decision,
    plan: ActionPlan,
    proposal: SlotProposal | None,
    *,
    context: EvalContext,
    sent_at: datetime,
) -> CaseResult:
    """Compare the pipeline's decision, plan and slot proposal with the expectation.

    The alternatives of a proposal are checked against ``context`` (the calendar and working
    week) and ``sent_at`` (the mail's Date).
    """
    failures: list[str] = []

    label_ok = decision.primary_label in expected.accepted_labels
    if not label_ok:
        failures.append(f"label: expected {_label_text(expected)}, got {decision.primary_label}")

    urgent_ok = decision.urgent == expected.urgent
    if not urgent_ok:
        failures.append(f"urgent: expected {_flag(expected.urgent)}, got {_flag(decision.urgent)}")

    financial_checked = (
        PrimaryLabel.INFO_ONLY in expected.accepted_labels
        and decision.primary_label is PrimaryLabel.INFO_ONLY
    )
    financial_ok = (
        not financial_checked or decision.is_financial_document == expected.is_financial_document
    )
    if not financial_ok:
        failures.append(
            f"financial: expected {_flag(expected.is_financial_document)}, "
            f"got {_flag(decision.is_financial_document)}"
        )

    reply = _planned_reply(plan)
    reply_ok = reply is expected.reply_expected
    if not reply_ok:
        failures.append(f"reply: expected {expected.reply_expected}, got {reply}")

    gated = bool(plan.gated())
    approval_ok = gated == expected.approval_required
    if not approval_ok:
        failures.append(
            f"approval_required: expected {_flag(expected.approval_required)}, got {_flag(gated)}"
        )

    slot_checked = (
        expected.slot_status is not None and decision.primary_label is PrimaryLabel.MEETING_REQUEST
    )
    slot_failure = _slot_failure(expected, proposal) if slot_checked else None
    if slot_failure:
        failures.append(slot_failure)

    # The expected actions are those of the primary label's plan; another accepted label
    # has a different plan that is just as correct, so it is not graded on them.
    actions_checked = (
        expected.auto_actions is not None
        and decision.primary_label not in expected.acceptable_labels
    )
    action_failures = _action_failures(expected, plan) if actions_checked else []
    failures += action_failures

    alternatives = proposal.alternatives if proposal is not None else []
    alternative_failures = [
        f"alternatives: {problem}"
        for problem in alternative_problems(alternatives, context=context, sent_at=sent_at)
    ]
    failures += alternative_failures

    return CaseResult(
        predicted_label=decision.primary_label,
        predicted_urgent=decision.urgent,
        label_ok=label_ok,
        urgent_ok=urgent_ok,
        financial_ok=financial_ok,
        reply_ok=reply_ok,
        approval_ok=approval_ok,
        slot_ok=slot_failure is None,
        slot_checked=slot_checked,
        actions_ok=not action_failures,
        actions_checked=actions_checked,
        alternatives_ok=not alternative_failures,
        alternatives_checked=bool(alternatives),
        failures=tuple(failures),
    )


def ungraded(expected: Expected, reason: str) -> CaseResult:
    """The result of a case without a decision: wrong in every check that applies to it.

    Leaving such cases out would let a model that fails to answer look better. The
    predicted label is a stand-in that is wrong for the case and never SPAM, so the case
    is a miss for its own label and no false alarm for another.
    """
    stand_in = next(
        label
        for label in PrimaryLabel
        if label not in expected.accepted_labels and label is not PrimaryLabel.SPAM
    )
    return CaseResult(
        predicted_label=stand_in,
        predicted_urgent=False,
        label_ok=False,
        urgent_ok=False,
        financial_ok=False,
        reply_ok=False,
        approval_ok=False,
        slot_ok=False,
        slot_checked=expected.slot_status is not None,
        actions_ok=False,
        actions_checked=expected.auto_actions is not None,
        alternatives_ok=True,
        alternatives_checked=False,
        failures=(reason,),
    )


def _label_text(expected: Expected) -> str:
    if not expected.acceptable_labels:
        return str(expected.primary_label)
    others = ", ".join(expected.acceptable_labels)
    return f"{expected.primary_label} (or {others})"


def _flag(value: bool) -> str:
    return "true" if value else "false"


def _planned_reply(plan: ActionPlan) -> ReplyExpectation:
    """Approval if any reply waits for approval, template if any is automatic, else none."""
    replies = [action for action in plan.actions if action.type in REPLY_ACTIONS]
    if any(action.mode is ApprovalMode.APPROVAL for action in replies):
        return ReplyExpectation.APPROVAL
    return ReplyExpectation.TEMPLATE if replies else ReplyExpectation.NONE


def _action_failures(expected: Expected, plan: ActionPlan) -> list[str]:
    """Compare the action types per mode, as sets: order and repeats do not matter."""
    failures = []
    for mode, wanted in (
        (ApprovalMode.AUTO, expected.auto_actions),
        (ApprovalMode.APPROVAL, expected.gated_actions),
    ):
        got = {action.type for action in plan.actions if action.mode is mode}
        if wanted is not None and got != set(wanted):
            name = "automatic" if mode is ApprovalMode.AUTO else "gated"
            failures.append(
                f"actions: {name} expected {_action_list(wanted)}, got {_action_list(got)}"
            )
    return failures


def _action_list(actions: Iterable[ActionType]) -> str:
    return "[" + ", ".join(sorted(str(action) for action in set(actions))) + "]"


def _slot_failure(expected: Expected, proposal: SlotProposal | None) -> str | None:
    if proposal is None:
        return f"slot: expected {expected.slot_status}, got no proposal"
    if proposal.status is not expected.slot_status:
        return f"slot: expected {expected.slot_status}, got {proposal.status}"
    if expected.expected_start is None:
        return None
    if proposal.slot is None:
        return f"slot: expected start {expected.expected_start.isoformat()}, got none"
    # Aware datetimes compare as instants, whatever offset each one carries.
    if proposal.slot.start != expected.expected_start:
        return (
            f"slot: expected start {expected.expected_start.isoformat()}, "
            f"got {proposal.slot.start.isoformat()}"
        )
    return None
