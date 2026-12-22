"""One end-to-end run per row of the scenario table in docs/TASK.md.

Each run parses a real email from the eval set, computes its signals, classifies it with
a scripted model and decides on it against the scenario calendar.
"""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

from assistant.domain.models import (
    FINANCE_LABEL,
    SYS_INBOX,
    SYS_SPAM,
    SYS_STARRED,
    URGENT_LABEL,
    ActionType,
    ApprovalMode,
    DraftPurpose,
    PrimaryLabel,
    SlotStatus,
    TemplateId,
)
from assistant.pipeline.decisions import Decided, classify, decide
from evals.loader import load_cases, load_context
from evals.scenario import eval_settings
from tests.builders import answer, parse_raw

from .eval_answers import eval_calendar, scripted_classification
from .support import CountingCalendar, ScriptedLLM, signals_for

BERLIN = ZoneInfo("Europe/Berlin")
CONTEXT = load_context()
SETTINGS = eval_settings(CONTEXT)
CASES = {case.case_id: case for case in load_cases()}
AUTO, APPROVAL = ApprovalMode.AUTO, ApprovalMode.APPROVAL

Shape = list[tuple[ActionType, ApprovalMode, object]]


async def _scenario(case_id: str) -> tuple[Decided, CountingCalendar]:
    case = CASES[case_id]
    email = parse_raw(case.raw, message_id=f"gmail-{case_id}", thread_id=case_id)
    signals = signals_for(email, SETTINGS)
    llm = ScriptedLLM(answer(scripted_classification(case), "classify"))
    classified = await classify(email, signals, llm=llm, settings=SETTINGS)
    calendar = eval_calendar(CONTEXT)
    decided = await decide(
        email,
        signals,
        classified.classification,
        auto_reply_block=None,
        calendar=calendar,
        now=email.date,
        settings=SETTINGS,
    )
    assert len(llm.requests) == 1
    return decided, calendar


def _shape(decided: Decided) -> Shape:
    """Each action with its mode and the detail that matters for its type."""
    shape: Shape = []
    for action in decided.plan.actions:
        detail: object = None
        if action.type in (ActionType.APPLY_LABELS, ActionType.STAR):
            detail = sorted(action.add_labels)
        elif action.type in (ActionType.ARCHIVE, ActionType.MOVE_TO_SPAM):
            detail = (sorted(action.add_labels), sorted(action.remove_labels))
        elif action.type is ActionType.SEND_TEMPLATE_REPLY:
            detail = action.template
        elif action.type is ActionType.SEND_DRAFTED_REPLY:
            detail = action.draft_purpose
        shape.append((action.type, action.mode, detail))
    return shape


# --------------------------------------------------------------------------- meeting requests


async def test_meeting_request_with_a_free_proposed_time() -> None:
    decided, calendar = await _scenario("001-pilot-scope-call-wednesday")

    assert _shape(decided) == [
        (ActionType.APPLY_LABELS, AUTO, [PrimaryLabel.MEETING_REQUEST]),
        (ActionType.CREATE_CALENDAR_EVENT, APPROVAL, None),
        (ActionType.SEND_DRAFTED_REPLY, APPROVAL, DraftPurpose.MEETING_CONFIRM),
    ]
    assert decided.proposal is not None
    assert decided.proposal.status is SlotStatus.PROPOSED_FREE
    assert decided.proposal.slot is not None
    assert decided.proposal.slot.start == datetime(2027, 1, 13, 10, 0, tzinfo=BERLIN)
    assert decided.proposal.slot.end == datetime(2027, 1, 13, 10, 30, tzinfo=BERLIN)
    assert decided.proposal.notes == [
        "no time zone given for 'Wed 13 Jan at 10:00', assumed Europe/Berlin"
    ]
    assert len(calendar.windows) == 1


async def test_meeting_request_that_clashes_with_an_existing_event() -> None:
    decided, calendar = await _scenario("002-audit-findings-clash-workshop")

    assert _shape(decided) == [
        (ActionType.APPLY_LABELS, AUTO, [PrimaryLabel.MEETING_REQUEST]),
        (ActionType.SEND_DRAFTED_REPLY, APPROVAL, DraftPurpose.MEETING_COUNTER),
    ]
    proposal = decided.proposal
    assert proposal is not None
    assert proposal.status is SlotStatus.COUNTER_PROPOSAL
    assert proposal.slot is None
    assert "conflicts with an existing event" in proposal.notes[-1]
    # One-hour alternatives that avoid every busy event of the scenario.
    assert len(proposal.alternatives) == 3
    for slot in proposal.alternatives:
        assert (slot.end - slot.start).total_seconds() == 3600
        assert all(
            event.transparent or not (event.start < slot.end and slot.start < event.end)
            for event in CONTEXT.events
        )
    assert len(calendar.windows) == 1


async def test_meeting_request_without_a_usable_time() -> None:
    decided, calendar = await _scenario("009-case-study-slot-next-week")

    assert _shape(decided) == [
        (ActionType.APPLY_LABELS, AUTO, [PrimaryLabel.MEETING_REQUEST]),
        (ActionType.SEND_DRAFTED_REPLY, APPROVAL, DraftPurpose.MEETING_ASK_TIMES),
    ]
    assert decided.proposal is not None
    assert decided.proposal.status is SlotStatus.NO_VALID_TIME
    assert decided.proposal.alternatives  # offered as possibilities in the draft
    assert len(calendar.windows) == 1


# --------------------------------------------------------------------------- everything else


async def test_task() -> None:
    decided, calendar = await _scenario("016-sign-nda-by-end-of-month")

    assert _shape(decided) == [(ActionType.APPLY_LABELS, AUTO, [PrimaryLabel.TASK])]
    assert decided.proposal is None
    assert calendar.windows == []


async def test_info_only() -> None:
    decided, calendar = await _scenario("027-partner-office-move-fyi")

    assert _shape(decided) == [(ActionType.APPLY_LABELS, AUTO, [PrimaryLabel.INFO_ONLY])]
    assert calendar.windows == []


async def test_invoice_is_filed_under_finance_and_archived() -> None:
    decided, calendar = await _scenario("029-hosting-invoice-january")

    assert _shape(decided) == [
        (ActionType.APPLY_LABELS, AUTO, sorted([PrimaryLabel.INFO_ONLY, FINANCE_LABEL])),
        (ActionType.ARCHIVE, AUTO, ([], [SYS_INBOX])),
    ]
    assert calendar.windows == []


async def test_sales_outreach_gets_the_automatic_decline_and_is_archived() -> None:
    decided, calendar = await _scenario("040-dispatch-analytics-cold-pitch")

    assert _shape(decided) == [
        (ActionType.APPLY_LABELS, AUTO, [PrimaryLabel.SALES_OUTREACH]),
        (ActionType.SEND_TEMPLATE_REPLY, AUTO, TemplateId.SALES_DECLINE),
        (ActionType.ARCHIVE, AUTO, ([], [SYS_INBOX])),
    ]
    assert calendar.windows == []


async def test_newsletter_from_a_bulk_sender_is_archived_without_a_reply() -> None:
    decided, calendar = await _scenario("049-product-updates-newsletter")

    assert _shape(decided) == [
        (ActionType.APPLY_LABELS, AUTO, [PrimaryLabel.MARKETING]),
        (ActionType.ARCHIVE, AUTO, ([], [SYS_INBOX])),
    ]
    assert calendar.windows == []


async def test_phishing_goes_to_spam_and_nothing_else() -> None:
    decided, calendar = await _scenario("058-mailbox-full-verify-ip-link")

    assert _shape(decided) == [(ActionType.MOVE_TO_SPAM, AUTO, ([SYS_SPAM], [SYS_INBOX]))]
    assert not decided.decision.urgent
    assert calendar.windows == []


async def test_urgent_message_from_an_internal_sender() -> None:
    decided, calendar = await _scenario("021-portal-outage-rollback-asap")

    assert _shape(decided) == [
        (ActionType.APPLY_LABELS, AUTO, sorted([PrimaryLabel.TASK, URGENT_LABEL])),
        (ActionType.STAR, AUTO, [SYS_STARRED]),
        (ActionType.NOTIFY_MANAGER, AUTO, None),
        (ActionType.SEND_DRAFTED_REPLY, APPROVAL, DraftPurpose.URGENT_ACK),
    ]
    assert decided.proposal is None
    assert calendar.windows == []
