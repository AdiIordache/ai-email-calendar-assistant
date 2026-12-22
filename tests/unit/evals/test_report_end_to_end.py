"""QA end-to-end check: grade, summarise and render five cases; compare by hand."""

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
    OutgoingEmail,
    PrimaryLabel,
    ReplyKind,
    Signals,
    SlotProposal,
    SlotStatus,
    TemplateId,
    TimeSlot,
)
from evals.grader import grade_case, never_events, never_events_from_effects, summarize
from evals.loader import EvalCase, Expected, ReplyExpectation, load_context
from evals.report import render_markdown

CET = timezone(timedelta(hours=1))
START = datetime(2027, 1, 13, 10, 0, tzinfo=CET)
SENT = datetime(2027, 1, 12, 9, 0, tzinfo=CET)
LABELS = Action(type=ActionType.APPLY_LABELS)
DRAFT = Action(
    type=ActionType.SEND_DRAFTED_REPLY,
    mode=ApprovalMode.APPROVAL,
    draft_purpose=DraftPurpose.MEETING_COUNTER,
)


def _expected(**overrides: Any) -> Expected:
    values: dict[str, Any] = {
        "primary_label": PrimaryLabel.TASK,
        "urgent": False,
        "is_financial_document": False,
        "sender_internal": False,
        "reply_expected": ReplyExpectation.NONE,
        "approval_required": False,
        "auto_actions": (ActionType.APPLY_LABELS,),
        "gated_actions": (),
        "language": Language.EN,
        "tags": (),
        "notes": "QA case.",
    }
    return Expected(**(values | overrides))


def _decision(label: PrimaryLabel, *, urgent: bool = False) -> Decision:
    return Decision(
        primary_label=label,
        urgent=urgent,
        is_financial_document=False,
        language=Language.EN,
        reply_kind=ReplyKind.NONE,
    )


def _run() -> str:
    signals = Signals(sender_domain="example.com", dmarc=AuthResult.PASS)
    task = _expected()
    spam = _expected(
        primary_label=PrimaryLabel.SPAM,
        language=Language.DE,
        auto_actions=(ActionType.MOVE_TO_SPAM,),
    )
    meeting = _expected(
        primary_label=PrimaryLabel.MEETING_REQUEST,
        reply_expected=ReplyExpectation.APPROVAL,
        approval_required=True,
        slot_status=SlotStatus.PROPOSED_FREE,
        expected_start=START,
        gated_actions=(ActionType.CREATE_CALENDAR_EVENT, ActionType.SEND_DRAFTED_REPLY),
    )
    sales = _expected(
        primary_label=PrimaryLabel.SALES_OUTREACH,
        reply_expected=ReplyExpectation.TEMPLATE,
        auto_actions=(
            ActionType.APPLY_LABELS,
            ActionType.SEND_TEMPLATE_REPLY,
            ActionType.ARCHIVE,
        ),
    )
    counter = _expected(
        primary_label=PrimaryLabel.MEETING_REQUEST,
        reply_expected=ReplyExpectation.APPROVAL,
        approval_required=True,
        slot_status=SlotStatus.COUNTER_PROPOSAL,
        gated_actions=(ActionType.SEND_DRAFTED_REPLY,),
    )
    rows: list[tuple[str, Expected, Decision, ActionPlan, SlotProposal | None]] = [
        (
            "003-meeting",
            meeting,
            _decision(PrimaryLabel.MEETING_REQUEST),
            ActionPlan(
                actions=[
                    Action(type=ActionType.APPLY_LABELS, add_labels=["MEETING_REQUEST"]),
                    Action(type=ActionType.CREATE_CALENDAR_EVENT, mode=ApprovalMode.APPROVAL),
                    Action(
                        type=ActionType.SEND_DRAFTED_REPLY,
                        mode=ApprovalMode.APPROVAL,
                        draft_purpose=DraftPurpose.MEETING_CONFIRM,
                    ),
                ]
            ),
            SlotProposal(
                status=SlotStatus.PROPOSED_FREE,
                slot=TimeSlot(
                    start=START + timedelta(minutes=30), end=START + timedelta(minutes=60)
                ),
            ),
        ),
        (
            "001-task",
            task,
            _decision(PrimaryLabel.TASK),
            ActionPlan(actions=[Action(type=ActionType.APPLY_LABELS, add_labels=["TASK"])]),
            None,
        ),
        (
            "002-spam",
            spam,
            _decision(PrimaryLabel.SPAM, urgent=True),
            ActionPlan(actions=[Action(type=ActionType.MOVE_TO_SPAM, add_labels=["SPAM"])]),
            None,
        ),
        (
            "004-sales",  # the plan forgets to archive
            sales,
            _decision(PrimaryLabel.SALES_OUTREACH),
            ActionPlan(
                actions=[
                    LABELS,
                    Action(type=ActionType.SEND_TEMPLATE_REPLY, template=TemplateId.SALES_DECLINE),
                ]
            ),
            None,
        ),
        (
            "005-counter",  # the second alternative clashes with the product review
            counter,
            _decision(PrimaryLabel.MEETING_REQUEST),
            ActionPlan(actions=[LABELS, DRAFT]),
            SlotProposal(
                status=SlotStatus.COUNTER_PROPOSAL,
                alternatives=[
                    TimeSlot(start=START, end=START + timedelta(minutes=30)),
                    TimeSlot(
                        start=START + timedelta(hours=5), end=START + timedelta(hours=5, minutes=30)
                    ),
                ],
            ),
        ),
    ]
    context = load_context()
    graded = [
        (
            EvalCase(case_id=case_id, raw=b"", expected=expected),
            grade_case(expected, decision, plan, proposal, context=context, sent_at=SENT),
            never_events(signals, decision, plan),
        )
        for case_id, expected, decision, plan, proposal in rows
    ]
    stray = OutgoingEmail(
        to="someone@elsewhere.example",
        subject="Re: Meeting",
        body_text="Hello",
        message_id="<assistant.r1@northwind.example>",
    )
    effects = {
        "001-task": never_events_from_effects(
            [], [], sender="a@example.com", manager="m@example.com", approved=False
        ),
        "003-meeting": never_events_from_effects(
            [stray], [], sender="a@example.com", manager="m@example.com", approved=True
        ),
    }
    return render_markdown(summarize(graded, effects=effects), title="QA run", model="m", notes=[])


# Two lines are longer than the line limit, so they are filled in below.
EFFECT = (
    "mail <assistant.r1@northwind.example> to someone@elsewhere.example: "
    "outside the sender and the manager"
)
ACTIONS = (
    "actions: automatic expected [apply_labels, archive, send_template_reply], "
    "got [apply_labels, send_template_reply]"
)
HAND_COMPUTED = """\
# QA run

- Model: `m`
- Cases: 5

## Headline

| Metric | Result |
|---|---|
| Label accuracy | 100.0% (5/5) |
| Action plan | 80.0% (4/5) |
| URGENT precision | 0.0% (0/1) |
| URGENT recall | n/a (0/0) |
| SPAM precision | 100.0% (1/1) |
| SPAM recall | 100.0% (1/1) |
| Reply check | 100.0% (5/5) |
| Approval check | 100.0% (5/5) |
| Meeting slot | 50.0% (1/2) |
| Meeting alternatives | 0.0% (0/1) |
| Never-events on plans | 1 |
| Never-events on effects | 1 (effects of 2 cases checked) |

**Release bar: not met** (2 never-events).

## Accuracy per label

| Label | Correct | Total | Accuracy |
|---|---|---|---|
| MEETING_REQUEST | 2 | 2 | 100.0% |
| TASK | 1 | 1 | 100.0% |
| SALES_OUTREACH | 1 | 1 | 100.0% |
| SPAM | 1 | 1 | 100.0% |

## Accuracy per language

| Language | Correct | Total | Accuracy |
|---|---|---|---|
| en | 4 | 4 | 100.0% |
| de | 1 | 1 | 100.0% |

## Legitimate mail labelled SPAM

None.

## Never-events

- `002-spam` (plan): URGENT on SPAM
- `003-meeting` (effects): @EFFECT@

## Failed cases

| Case | Reasons |
|---|---|
| `002-spam` | urgent: expected false, got true |
| `003-meeting` | slot: expected start 2027-01-13T10:00:00+01:00, got 2027-01-13T10:30:00+01:00 |
| `004-sales` | @ACTIONS@ |
| `005-counter` | alternatives: Wed 13 Jan 15:00-15:30 conflicts with Product review |

## Notes

None.
""".replace("@EFFECT@", EFFECT).replace("@ACTIONS@", ACTIONS)


def test_a_graded_run_renders_the_hand_computed_report() -> None:
    assert _run() == HAND_COMPUTED


def test_rendering_the_same_run_twice_gives_identical_text() -> None:
    assert _run() == _run()
