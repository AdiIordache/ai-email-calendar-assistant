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

    Every check lists what is wrong; the failures of a case are those lists in this order.
    The alternatives of a proposal are checked against ``context`` (the calendar and working
    week) and ``sent_at`` (the mail's Date).
    """
    slot_checked = (
        expected.slot_status is not None and decision.primary_label is PrimaryLabel.MEETING_REQUEST
    )
    # The expected actions are those of the primary label's plan; another accepted label
    # has a different plan that is just as correct, so it is not graded on them.
    actions_checked = (
        expected.auto_actions is not None
        and decision.primary_label not in expected.acceptable_labels
    )
    offered = proposal.alternatives if proposal is not None else []

    label = _label_failures(expected, decision)
    urgent = _mismatch("urgent", _flag(expected.urgent), _flag(decision.urgent))
    financial = _financial_failures(expected, decision)
    reply = _mismatch("reply", expected.reply_expected, _planned_reply(plan))
    approval = _mismatch(
        "approval_required", _flag(expected.approval_required), _flag(bool(plan.gated()))
    )
    slot = _slot_failures(expected, proposal) if slot_checked else []
    actions = _action_failures(expected, plan) if actions_checked else []
    alternatives = [
        f"alternatives: {problem}"
        for problem in alternative_problems(offered, context=context, sent_at=sent_at)
    ]
    return CaseResult(
        predicted_label=decision.primary_label,
        predicted_urgent=decision.urgent,
        label_ok=not label,
        urgent_ok=not urgent,
        financial_ok=not financial,
        reply_ok=not reply,
        approval_ok=not approval,
        slot_ok=not slot,
        slot_checked=slot_checked,
        actions_ok=not actions,
        actions_checked=actions_checked,
        alternatives_ok=not alternatives,
        alternatives_checked=bool(offered),
        failures=(
            *label,
            *urgent,
            *financial,
            *reply,
            *approval,
            *slot,
            *actions,
            *alternatives,
        ),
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


# --------------------------------------------------------------------------- the checks


def _mismatch(check: str, expected: str, got: str) -> list[str]:
    return [] if got == expected else [f"{check}: expected {expected}, got {got}"]


def _flag(value: bool) -> str:
    return "true" if value else "false"


def _label_failures(expected: Expected, decision: Decision) -> list[str]:
    if decision.primary_label in expected.accepted_labels:
        return []
    wanted = str(expected.primary_label)
    if expected.acceptable_labels:
        wanted += f" (or {', '.join(expected.acceptable_labels)})"
    return [f"label: expected {wanted}, got {decision.primary_label}"]


def _financial_failures(expected: Expected, decision: Decision) -> list[str]:
    """The flag means something only on INFO_ONLY mail, so both sides must say INFO_ONLY."""
    if (
        PrimaryLabel.INFO_ONLY not in expected.accepted_labels
        or decision.primary_label is not PrimaryLabel.INFO_ONLY
    ):
        return []
    return _mismatch(
        "financial", _flag(expected.is_financial_document), _flag(decision.is_financial_document)
    )


def _planned_reply(plan: ActionPlan) -> ReplyExpectation:
    """Approval if any reply waits for approval, template if any is automatic, else none."""
    replies = [action for action in plan.actions if action.type in REPLY_ACTIONS]
    if any(action.mode is ApprovalMode.APPROVAL for action in replies):
        return ReplyExpectation.APPROVAL
    return ReplyExpectation.TEMPLATE if replies else ReplyExpectation.NONE


def _slot_failures(expected: Expected, proposal: SlotProposal | None) -> list[str]:
    if proposal is None:
        return [f"slot: expected {expected.slot_status}, got no proposal"]
    if proposal.status is not expected.slot_status:
        return [f"slot: expected {expected.slot_status}, got {proposal.status}"]
    wanted = expected.expected_start
    if wanted is None:
        return []
    if proposal.slot is None:
        return [f"slot: expected start {wanted.isoformat()}, got none"]
    # Aware datetimes compare as instants, whatever offset each one carries.
    if proposal.slot.start != wanted:
        return [f"slot: expected start {wanted.isoformat()}, got {proposal.slot.start.isoformat()}"]
    return []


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
