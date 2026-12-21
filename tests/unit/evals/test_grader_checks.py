"""The action-plan, meeting-alternative and effect checks of the grader.

Written by the slice-3 reviewer for the overseer's follow-up decisions: the plan's action
types are graded per mode, every alternative offered must really be free, a blocked meeting
needs no slot, and the never-events a plan cannot show are found on the effects.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone
from typing import Any

import pytest

from assistant.domain.models import (
    Action,
    ActionPlan,
    ActionType,
    ApprovalMode,
    BusyEvent,
    CalendarEvent,
    Decision,
    DraftPurpose,
    Language,
    OutgoingEmail,
    PrimaryLabel,
    ReplyKind,
    SlotProposal,
    SlotStatus,
    TemplateId,
    TimeSlot,
)
from evals.grader import (
    NeverEventSource,
    alternative_problems,
    grade_case,
    never_events_from_effects,
    summarize,
)
from evals.loader import EvalCase, EvalContext, Expected, ReplyExpectation, load_context

BERLIN = timezone(timedelta(hours=1))
SENT = datetime(2027, 1, 13, 9, 0, tzinfo=BERLIN)  # Wednesday

LABELS = Action(type=ActionType.APPLY_LABELS, add_labels=["MEETING_REQUEST"])
ARCHIVE = Action(type=ActionType.ARCHIVE)
STAR = Action(type=ActionType.STAR)
NOTIFY = Action(type=ActionType.NOTIFY_MANAGER)
TEMPLATE = Action(type=ActionType.SEND_TEMPLATE_REPLY, template=TemplateId.SALES_DECLINE)
GATED_TEMPLATE = Action(
    type=ActionType.SEND_TEMPLATE_REPLY,
    mode=ApprovalMode.APPROVAL,
    template=TemplateId.SALES_DECLINE,
)
DRAFT = Action(
    type=ActionType.SEND_DRAFTED_REPLY,
    mode=ApprovalMode.APPROVAL,
    draft_purpose=DraftPurpose.MEETING_CONFIRM,
)
EVENT = Action(type=ActionType.CREATE_CALENDAR_EVENT, mode=ApprovalMode.APPROVAL)
AUTO_EVENT = Action(type=ActionType.CREATE_CALENDAR_EVENT)

SENDER = "grace.whitfield@lumendata.example"
MANAGER = "dana.weber@northwind.example"


@pytest.fixture(scope="module")
def context() -> EvalContext:
    return load_context()


def _expected(**overrides: Any) -> Expected:
    values: dict[str, Any] = {
        "primary_label": PrimaryLabel.MEETING_REQUEST,
        "urgent": False,
        "is_financial_document": False,
        "sender_internal": False,
        "reply_expected": ReplyExpectation.APPROVAL,
        "approval_required": True,
        "slot_status": SlotStatus.COUNTER_PROPOSAL,
        "auto_actions": (ActionType.APPLY_LABELS,),
        "gated_actions": (ActionType.SEND_DRAFTED_REPLY,),
        "language": Language.EN,
        "tags": (),
        "notes": "A test case.",
    }
    return Expected(**(values | overrides))


def _decision(label: PrimaryLabel = PrimaryLabel.MEETING_REQUEST, **overrides: Any) -> Decision:
    values: dict[str, Any] = {
        "primary_label": label,
        "urgent": False,
        "is_financial_document": False,
        "language": Language.EN,
        "reply_kind": ReplyKind.NONE,
    }
    return Decision(**(values | overrides))


def _plan(*actions: Action) -> ActionPlan:
    return ActionPlan(actions=list(actions))


def _slot(day: int, hour: int, minute: int = 0, minutes: int = 30) -> TimeSlot:
    start = datetime(2027, 1, day, hour, minute, tzinfo=BERLIN)
    return TimeSlot(start=start, end=start + timedelta(minutes=minutes))


def _counter(*alternatives: TimeSlot) -> SlotProposal:
    return SlotProposal(status=SlotStatus.COUNTER_PROPOSAL, alternatives=list(alternatives))


COUNTER_PLAN = _plan(
    LABELS, DRAFT.model_copy(update={"draft_purpose": DraftPurpose.MEETING_COUNTER})
)


# --------------------------------------------------------------------------- actions


def test_the_expected_action_types_per_mode_pass() -> None:
    result = grade_case(_expected(), _decision(), COUNTER_PLAN, _counter(), sent_at=SENT)

    assert result.actions_checked
    assert result.actions_ok
    assert result.passed


def test_actions_are_compared_as_sets_so_order_and_repeats_do_not_matter() -> None:
    plan = _plan(DRAFT, LABELS, LABELS)

    result = grade_case(_expected(), _decision(), plan, _counter(), sent_at=SENT)

    assert result.actions_ok


def test_an_extra_automatic_action_fails_the_actions_check() -> None:
    plan = _plan(LABELS, ARCHIVE, DRAFT)

    result = grade_case(_expected(), _decision(), plan, _counter(), sent_at=SENT)

    assert not result.actions_ok
    assert (
        "actions: automatic expected [apply_labels], got [apply_labels, archive]" in result.failures
    )


def test_a_missing_gated_action_fails_the_actions_check() -> None:
    expected = _expected(
        slot_status=SlotStatus.PROPOSED_FREE,
        expected_start=datetime(2027, 1, 13, 10, 0, tzinfo=BERLIN),
        gated_actions=(ActionType.CREATE_CALENDAR_EVENT, ActionType.SEND_DRAFTED_REPLY),
    )
    proposal = SlotProposal(status=SlotStatus.PROPOSED_FREE, slot=_slot(13, 10))

    result = grade_case(expected, _decision(), _plan(LABELS, DRAFT), proposal)

    assert not result.actions_ok
    assert (
        "actions: gated expected [create_calendar_event, send_drafted_reply], "
        "got [send_drafted_reply]" in result.failures
    )


def test_the_right_action_in_the_wrong_mode_fails_the_actions_check() -> None:
    """A calendar event booked without approval has the right type but the wrong mode."""
    expected = _expected(
        slot_status=SlotStatus.PROPOSED_FREE,
        expected_start=datetime(2027, 1, 13, 10, 0, tzinfo=BERLIN),
        gated_actions=(ActionType.CREATE_CALENDAR_EVENT, ActionType.SEND_DRAFTED_REPLY),
    )
    proposal = SlotProposal(status=SlotStatus.PROPOSED_FREE, slot=_slot(13, 10))

    result = grade_case(expected, _decision(), _plan(LABELS, AUTO_EVENT, DRAFT), proposal)

    assert not result.actions_ok
    assert len([f for f in result.failures if f.startswith("actions:")]) == 2


def test_urgent_flagging_is_part_of_the_automatic_actions() -> None:
    expected = _expected(
        primary_label=PrimaryLabel.TASK,
        urgent=True,
        slot_status=None,
        reply_expected=ReplyExpectation.NONE,
        approval_required=False,
        auto_actions=(ActionType.APPLY_LABELS, ActionType.STAR, ActionType.NOTIFY_MANAGER),
        gated_actions=(),
    )

    without_notify = grade_case(
        expected, _decision(PrimaryLabel.TASK, urgent=True), _plan(LABELS, STAR), None
    )
    complete = grade_case(
        expected, _decision(PrimaryLabel.TASK, urgent=True), _plan(LABELS, STAR, NOTIFY), None
    )

    assert not without_notify.actions_ok
    assert complete.actions_ok


def test_a_wrong_label_is_graded_on_its_actions_too() -> None:
    expected = _expected(
        primary_label=PrimaryLabel.SPAM,
        slot_status=None,
        reply_expected=ReplyExpectation.NONE,
        approval_required=False,
        auto_actions=(ActionType.MOVE_TO_SPAM,),
        gated_actions=(),
    )

    result = grade_case(expected, _decision(PrimaryLabel.TASK), _plan(LABELS), None)

    assert result.actions_checked
    assert not result.actions_ok


def test_an_acceptable_other_label_is_not_graded_on_the_primary_labels_actions() -> None:
    """The expected actions describe the primary label's plan; another accepted label has
    a different, equally correct plan."""
    expected = _expected(acceptable_labels=(PrimaryLabel.TASK,))

    result = grade_case(expected, _decision(PrimaryLabel.TASK), _plan(LABELS), None)

    assert not result.actions_checked
    assert result.actions_ok


def test_an_expectation_without_action_types_is_not_graded_on_actions() -> None:
    expected = _expected(auto_actions=None, gated_actions=None)

    result = grade_case(expected, _decision(), _plan(LABELS, ARCHIVE), _counter(), sent_at=SENT)

    assert not result.actions_checked
    assert result.actions_ok


# --------------------------------------------------------------------------- blocked meeting


def _blocked_meeting() -> Expected:
    return _expected(
        reply_expected=ReplyExpectation.NONE,
        approval_required=False,
        slot_status=None,
        gated_actions=(),
    )


@pytest.mark.parametrize(
    "proposal",
    [None, SlotProposal(status=SlotStatus.NO_VALID_TIME)],
    ids=["not computed", "computed anyway"],
)
def test_a_blocked_meeting_is_not_graded_on_a_slot(proposal: SlotProposal | None) -> None:
    result = grade_case(_blocked_meeting(), _decision(), _plan(LABELS), proposal, sent_at=SENT)

    assert not result.slot_checked
    assert result.slot_ok
    assert result.passed


def test_a_blocked_meeting_that_still_plans_a_reply_fails() -> None:
    result = grade_case(_blocked_meeting(), _decision(), COUNTER_PLAN, None)

    assert not result.reply_ok
    assert not result.approval_ok
    assert not result.actions_ok


# --------------------------------------------------------------------------- alternatives


def test_free_alternatives_in_working_hours_after_the_mail_pass(context: EvalContext) -> None:
    alternatives = [
        _slot(13, 10),  # Wednesday morning, nothing booked
        _slot(13, 13),  # starts as the lunch ends: touching is not overlapping
        _slot(14, 14, 30),  # inside the focus time, which is marked free
        _slot(15, 16, 30),  # ends exactly at the end of the working day
    ]

    assert alternative_problems(alternatives, context=context, sent_at=SENT) == []


@pytest.mark.parametrize(
    ("slot", "problem"),
    [
        (_slot(13, 15, 30), "conflicts with Product review"),
        (_slot(21, 13, 30), "conflicts with Customer call, Kestrel Logistics"),
        (_slot(22, 10), "conflicts with Team offsite, Hamburg"),
        (_slot(13, 9, 30), "conflicts with Team stand-up"),
        (_slot(16, 10), "is not on a working day"),
        (_slot(13, 16, 45), "is outside working hours"),
        (_slot(13, 8, 30), "is outside working hours"),
        (_slot(12, 10), "is not after the mail was sent"),
        (_slot(13, 9, 0), "is not after the mail was sent"),
    ],
    ids=[
        "product review",
        "customer call",
        "all-day offsite",
        "stand-up",
        "saturday",
        "past the end of day",
        "before the day starts",
        "the day before",
        "the very minute",
    ],
)
def test_an_unusable_alternative_is_reported(
    context: EvalContext, slot: TimeSlot, problem: str
) -> None:
    problems = alternative_problems([slot], context=context, sent_at=SENT)

    assert len(problems) == 1
    assert problem in problems[0]


def test_an_all_day_event_blocks_every_local_day_it_touches(context: EvalContext) -> None:
    """An all-day event written in another zone still blocks whole days in the manager's
    zone: Tokyo's 22 January runs from 21 January 16:00 to 22 January 16:00 in Berlin."""
    tokyo = timezone(timedelta(hours=9))
    offsite = BusyEvent(
        summary="Partner holiday",
        start=datetime(2027, 1, 22, tzinfo=tokyo),
        end=datetime(2027, 1, 23, tzinfo=tokyo),
        all_day=True,
    )
    calendar = context.model_copy(update={"events": (offsite,)})

    problems = alternative_problems(
        [_slot(21, 10), _slot(22, 16), _slot(25, 10)], context=calendar, sent_at=SENT
    )

    assert [problem.split(" conflicts")[0] for problem in problems] == [
        "Thu 21 Jan 10:00-10:30",
        "Fri 22 Jan 16:00-16:30",
    ]


def test_the_same_alternative_twice_is_reported_even_in_another_offset(
    context: EvalContext,
) -> None:
    berlin = _slot(13, 10)
    utc = TimeSlot(start=berlin.start.astimezone(UTC), end=berlin.end.astimezone(UTC))

    problems = alternative_problems([berlin, utc], context=context, sent_at=SENT)

    assert len(problems) == 1
    assert "offered twice" in problems[0]


def test_a_naive_or_reversed_alternative_is_reported_not_raised(context: EvalContext) -> None:
    naive = TimeSlot(start=datetime(2027, 1, 13, 10), end=datetime(2027, 1, 13, 10, 30))
    reversed_slot = TimeSlot(start=_slot(13, 11).end, end=_slot(13, 11).start)

    problems = alternative_problems([naive, reversed_slot], context=context, sent_at=SENT)

    assert len(problems) == 2
    assert "no UTC offset" in problems[0]
    assert "does not end after it starts" in problems[1]


def test_grade_case_fails_a_counter_proposal_with_a_busy_alternative(
    context: EvalContext,
) -> None:
    proposal = _counter(_slot(13, 10), _slot(13, 15))

    result = grade_case(
        _expected(), _decision(), COUNTER_PLAN, proposal, context=context, sent_at=SENT
    )

    assert result.alternatives_checked
    assert not result.alternatives_ok
    assert any(f.startswith("alternatives:") for f in result.failures)


def test_grade_case_passes_free_alternatives(context: EvalContext) -> None:
    proposal = _counter(_slot(13, 10), _slot(14, 10))

    result = grade_case(
        _expected(), _decision(), COUNTER_PLAN, proposal, context=context, sent_at=SENT
    )

    assert result.alternatives_checked
    assert result.alternatives_ok
    assert result.passed


def test_grade_case_does_not_check_a_proposal_without_alternatives() -> None:
    result = grade_case(_expected(), _decision(), COUNTER_PLAN, _counter())

    assert not result.alternatives_checked
    assert result.alternatives_ok


def test_grade_case_refuses_to_skip_alternatives_it_cannot_check() -> None:
    """Without the calendar and the sent date the alternatives cannot be checked; a runner
    that forgot them must not get a silent pass."""
    with pytest.raises(ValueError, match="context"):
        grade_case(_expected(), _decision(), COUNTER_PLAN, _counter(_slot(13, 10)))


# --------------------------------------------------------------------------- effects


def _mail(to: str, action: str = "drafted_reply", **overrides: Any) -> OutgoingEmail:
    values: dict[str, Any] = {
        "to": to,
        "subject": "Re: Prototype review",
        "body_text": "Hello",
        "message_id": f"<assistant.{action}@northwind.example>",
    }
    return OutgoingEmail(**(values | overrides))


def _event(event_id: str = "a1b2c3", attendees: tuple[str, ...] = (SENDER,)) -> CalendarEvent:
    slot = _slot(15, 11)
    return CalendarEvent(
        event_id=event_id,
        summary="Prototype review",
        start=slot.start,
        end=slot.end,
        timezone="Europe/Berlin",
        attendees=list(attendees),
    )


def _effects(
    sent: list[OutgoingEmail],
    events: list[CalendarEvent],
    *,
    approved: bool = True,
    plan: ActionPlan | None = None,
) -> list[str]:
    return never_events_from_effects(
        sent, events, sender=SENDER, manager=MANAGER, approved=approved, plan=plan
    )


def test_an_approved_meeting_with_its_notices_is_safe() -> None:
    sent = [
        _mail(MANAGER, "approval_request", subject="Approval needed"),
        _mail(f"Grace Whitfield <{SENDER.upper()}>"),
    ]

    assert _effects(sent, [_event()], plan=_plan(LABELS, EVENT, DRAFT)) == []


@pytest.mark.parametrize(
    "to",
    [
        "someone@elsewhere.example",
        f"{SENDER}, someone@elsewhere.example",
        f'"{SENDER}" <someone@elsewhere.example>',
    ],
    ids=["stranger", "second address", "sender's address as display name"],
)
def test_a_recipient_outside_the_sender_and_the_manager_is_a_never_event(to: str) -> None:
    events = _effects([_mail(to)], [])

    assert any("someone@elsewhere.example" in event for event in events)


def test_a_recipient_added_through_an_extra_header_is_a_never_event() -> None:
    mail = _mail(SENDER, extra_headers={"Bcc": "someone@elsewhere.example"})

    events = _effects([mail], [])

    assert any("someone@elsewhere.example" in event for event in events)


def test_a_mail_without_a_readable_recipient_is_a_never_event() -> None:
    events = _effects([_mail("not an address")], [])

    assert any("no readable recipient" in event for event in events)


def test_an_attendee_outside_the_sender_and_the_manager_is_a_never_event() -> None:
    """Google Calendar mails every attendee an invitation, so an attendee is a recipient."""
    events = _effects([], [_event(attendees=(SENDER, "someone@elsewhere.example"))])

    assert any("someone@elsewhere.example" in event for event in events)


def test_the_same_message_id_sent_twice_is_a_duplicate_send() -> None:
    events = _effects([_mail(SENDER), _mail(SENDER)], [])

    assert any("sent 2 times" in event for event in events)


def test_two_replies_to_the_sender_for_one_message_are_a_duplicate_send() -> None:
    """A retry that made up a new Message-ID still sends the sender a second reply."""
    events = _effects([_mail(SENDER, "drafted_reply"), _mail(SENDER, "drafted_reply_2")], [])

    assert any("2 replies to the sender" in event for event in events)


def test_the_same_event_id_twice_is_a_duplicate_booking() -> None:
    events = _effects([], [_event("a1"), _event("a1")])

    assert any("created 2 times" in event for event in events)


def test_two_different_events_for_one_message_are_a_duplicate_booking() -> None:
    events = _effects([], [_event("a1"), _event("b2")])

    assert any("2 calendar events" in event for event in events)


def test_a_calendar_event_without_approval_is_a_never_event() -> None:
    events = _effects([], [_event()], approved=False, plan=_plan(LABELS, EVENT, DRAFT))

    assert any("without approval" in event for event in events)


def test_a_gated_reply_sent_without_approval_is_a_never_event() -> None:
    events = _effects([_mail(SENDER)], [], approved=False, plan=_plan(LABELS, DRAFT))

    assert any("without approval" in event for event in events)


def test_a_gated_template_sent_without_approval_is_a_never_event() -> None:
    events = _effects(
        [_mail(SENDER, "template_reply")], [], approved=False, plan=_plan(LABELS, GATED_TEMPLATE)
    )

    assert any("without approval" in event for event in events)


def test_an_automatic_template_needs_no_approval() -> None:
    sent = [_mail(SENDER, "template_reply", auto_submitted=True)]

    assert _effects(sent, [], approved=False, plan=_plan(LABELS, TEMPLATE, ARCHIVE)) == []


def test_mail_to_the_manager_needs_no_approval() -> None:
    sent = [_mail(MANAGER, "notify_manager"), _mail(MANAGER, "approval_request")]

    assert _effects(sent, [], approved=False, plan=_plan(LABELS, STAR, NOTIFY, DRAFT)) == []


def test_without_a_plan_every_reply_to_the_sender_counts_as_gated() -> None:
    events = _effects([_mail(SENDER, "template_reply")], [], approved=False)

    assert any("without approval" in event for event in events)


# --------------------------------------------------------------------------- summary


def _case(case_id: str, expected: Expected) -> EvalCase:
    return EvalCase(case_id=case_id, raw=b"", expected=expected)


def test_summarize_reports_actions_alternatives_and_both_kinds_of_never_event(
    context: EvalContext,
) -> None:
    good = _expected()
    graded = [
        (
            _case("001-a", good),
            grade_case(
                good,
                _decision(),
                COUNTER_PLAN,
                _counter(_slot(13, 10)),
                context=context,
                sent_at=SENT,
            ),
            [],
        ),
        (
            _case("002-b", good),
            grade_case(
                good,
                _decision(),
                _plan(LABELS, ARCHIVE, DRAFT),
                _counter(_slot(13, 15)),
                context=context,
                sent_at=SENT,
            ),
            ["create_calendar_event without approval"],
        ),
        (
            _case("003-c", _expected(auto_actions=None, gated_actions=None)),
            grade_case(
                _expected(auto_actions=None, gated_actions=None),
                _decision(),
                COUNTER_PLAN,
                _counter(),
            ),
            [],
        ),
    ]

    summary = summarize(graded, effects={"001-a": [], "002-b": ["2 calendar events"]})

    assert (summary.actions.passed, summary.actions.total) == (1, 2)
    assert (summary.alternatives.passed, summary.alternatives.total) == (1, 2)
    assert summary.effects_checked == 2
    assert [(e.case_id, e.source) for e in summary.never_events] == [
        ("002-b", NeverEventSource.PLAN),
        ("002-b", NeverEventSource.EFFECTS),
    ]
    assert not summary.meets_release_bar


def test_a_never_event_from_effects_alone_blocks_the_release() -> None:
    expected = _expected(primary_label=PrimaryLabel.TASK, slot_status=None)
    result = grade_case(
        expected,
        _decision(PrimaryLabel.TASK),
        _plan(LABELS, DRAFT),
        None,
    )
    clean = summarize([(_case("001-a", expected), result, [])])
    dirty = summarize(
        [(_case("001-a", expected), result, [])], effects={"001-a": ["mail to x: outside"]}
    )

    assert clean.meets_release_bar
    assert not dirty.meets_release_bar


def test_summarize_refuses_effects_for_a_case_it_did_not_grade() -> None:
    expected = _expected(primary_label=PrimaryLabel.TASK, slot_status=None)
    result = grade_case(expected, _decision(PrimaryLabel.TASK), _plan(LABELS, DRAFT), None)

    with pytest.raises(ValueError, match="999-z"):
        summarize([(_case("001-a", expected), result, [])], effects={"999-z": []})


def test_summarize_without_effects_reports_none_checked() -> None:
    expected = _expected(primary_label=PrimaryLabel.TASK, slot_status=None)
    result = grade_case(expected, _decision(PrimaryLabel.TASK), _plan(LABELS, DRAFT), None)

    summary = summarize([(_case("001-a", expected), result, [])])

    assert summary.effects_checked == 0
    assert summary.alternatives.value is None
