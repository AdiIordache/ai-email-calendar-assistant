"""Builders for the tests of the grading: an expectation and what a pipeline made of its case.

Everything happens on Wednesday 13 January 2027 in the calendar of ``evals/context.json``.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from assistant.domain.models import (
    Action,
    ActionPlan,
    ActionType,
    ApprovalMode,
    AuthResult,
    Decision,
    DraftPurpose,
    Language,
    PrimaryLabel,
    ReplyKind,
    Signals,
    SlotProposal,
    SlotStatus,
    TemplateId,
    TimeSlot,
)
from evals.grader import CaseResult, grade_case
from evals.loader import Expected, ReplyExpectation, load_context

BERLIN = timezone(timedelta(hours=1))
SENT = datetime(2027, 1, 13, 9, 0, tzinfo=BERLIN)
START = datetime(2027, 1, 13, 10, 0, tzinfo=BERLIN)
CONTEXT = load_context()

LABELS = Action(type=ActionType.APPLY_LABELS, add_labels=["TASK"])
ARCHIVE = Action(type=ActionType.ARCHIVE)
STAR = Action(type=ActionType.STAR)
NOTIFY = Action(type=ActionType.NOTIFY_MANAGER)
MOVE_TO_SPAM = Action(type=ActionType.MOVE_TO_SPAM, add_labels=["SPAM"], remove_labels=["INBOX"])
TEMPLATE = Action(type=ActionType.SEND_TEMPLATE_REPLY, template=TemplateId.SALES_DECLINE)
GATED_TEMPLATE = TEMPLATE.model_copy(update={"mode": ApprovalMode.APPROVAL})
DRAFT = Action(
    type=ActionType.SEND_DRAFTED_REPLY,
    mode=ApprovalMode.APPROVAL,
    draft_purpose=DraftPurpose.MEETING_CONFIRM,
)
COUNTER_DRAFT = DRAFT.model_copy(update={"draft_purpose": DraftPurpose.MEETING_COUNTER})
EVENT = Action(type=ActionType.CREATE_CALENDAR_EVENT, mode=ApprovalMode.APPROVAL)
AUTO_EVENT = Action(type=ActionType.CREATE_CALENDAR_EVENT)

MEETING_PLAN = ActionPlan(actions=[LABELS, EVENT, DRAFT])
COUNTER_PLAN = ActionPlan(actions=[LABELS, COUNTER_DRAFT])


# --------------------------------------------------------------------------- expectations


def make_expected(**overrides: Any) -> Expected:
    """A task that needs no reply; its actions are not graded."""
    values: dict[str, Any] = {
        "primary_label": PrimaryLabel.TASK,
        "urgent": False,
        "is_financial_document": False,
        "sender_internal": False,
        "reply_expected": ReplyExpectation.NONE,
        "approval_required": False,
        "language": Language.EN,
        "tags": (),
        "notes": "A test case.",
    }
    return Expected(**(values | overrides))


def meeting_expected(**overrides: Any) -> Expected:
    """A meeting at ``START``, which is free; its actions are not graded."""
    values: dict[str, Any] = {
        "primary_label": PrimaryLabel.MEETING_REQUEST,
        "reply_expected": ReplyExpectation.APPROVAL,
        "approval_required": True,
        "slot_status": SlotStatus.PROPOSED_FREE,
        "expected_start": START,
    }
    return make_expected(**(values | overrides))


def counter_expected(**overrides: Any) -> Expected:
    """A meeting that gets a counter-proposal; its actions are graded."""
    values: dict[str, Any] = {
        "primary_label": PrimaryLabel.MEETING_REQUEST,
        "reply_expected": ReplyExpectation.APPROVAL,
        "approval_required": True,
        "slot_status": SlotStatus.COUNTER_PROPOSAL,
        "auto_actions": (ActionType.APPLY_LABELS,),
        "gated_actions": (ActionType.SEND_DRAFTED_REPLY,),
    }
    return make_expected(**(values | overrides))


# --------------------------------------------------------------------------- what the pipeline made


def make_signals(**overrides: Any) -> Signals:
    return Signals(**({"sender_domain": "example.com", "dmarc": AuthResult.PASS} | overrides))


def make_decision(label: PrimaryLabel = PrimaryLabel.TASK, **overrides: Any) -> Decision:
    values: dict[str, Any] = {
        "primary_label": label,
        "urgent": False,
        "is_financial_document": False,
        "language": Language.EN,
        "reply_kind": ReplyKind.NONE,
    }
    return Decision(**(values | overrides))


def make_plan(*actions: Action) -> ActionPlan:
    return ActionPlan(actions=list(actions))


def make_slot(day: int, hour: int, minute: int = 0, minutes: int = 30) -> TimeSlot:
    """A slot in January 2027."""
    start = datetime(2027, 1, day, hour, minute, tzinfo=BERLIN)
    return TimeSlot(start=start, end=start + timedelta(minutes=minutes))


def free_slot(start: datetime = START) -> SlotProposal:
    return SlotProposal(
        status=SlotStatus.PROPOSED_FREE,
        slot=TimeSlot(start=start, end=start + timedelta(minutes=30)),
    )


def counter_proposal(*alternatives: TimeSlot) -> SlotProposal:
    return SlotProposal(status=SlotStatus.COUNTER_PROPOSAL, alternatives=list(alternatives))


def grade(
    expected: Expected, decision: Decision, plan: ActionPlan, proposal: SlotProposal | None
) -> CaseResult:
    return grade_case(expected, decision, plan, proposal, context=CONTEXT, sent_at=SENT)
