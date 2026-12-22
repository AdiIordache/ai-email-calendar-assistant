"""decide: guardrails, policy, and for meetings the calendar read and the slot proposal."""

from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from assistant.domain.guardrails import apply_guardrails
from assistant.domain.models import (
    NEEDS_REVIEW_LABEL,
    Action,
    ActionType,
    ApprovalMode,
    AuthResult,
    Classification,
    DraftPurpose,
    Email,
    PrimaryLabel,
    Signals,
    SlotStatus,
    TemplateId,
)
from assistant.domain.policy import build_plan
from assistant.pipeline import Decided, decide
from assistant.ports import NotFoundError, PermanentError, TransientError
from assistant.scheduling.slots import search_window
from assistant.scheduling.times import resolve_proposed_times
from tests.builders import (
    make_classification,
    make_email,
    make_meeting,
    make_settings,
    make_signals,
    proposed,
)

from .support import CountingCalendar

BERLIN = ZoneInfo("Europe/Berlin")
SETTINGS = make_settings()
# Monday 11 January 2027, 09:00 in Berlin; the email arrived at the same moment.
NOW = datetime(2027, 1, 11, 9, 0, tzinfo=BERLIN)
WEDNESDAY_10 = proposed("2027-01-13T10:00", "Wed 13 Jan at 10:00", timezone="Europe/Berlin")


def _meeting_classification(*times: object, **overrides: object) -> Classification:
    values: dict[str, object] = {
        "primary_label": "MEETING_REQUEST",
        "meeting": make_meeting(*times),  # type: ignore[arg-type]
    }
    return make_classification(**(values | overrides))


async def _decide(
    classification: Classification,
    *,
    email: Email | None = None,
    signals: Signals | None = None,
    calendar: CountingCalendar | None = None,
    recently_auto_replied: bool = False,
    now: datetime = NOW,
    **settings: object,
) -> Decided:
    return await decide(
        email or make_email(),
        signals or make_signals(),
        classification,
        recently_auto_replied=recently_auto_replied,
        calendar=calendar if calendar is not None else CountingCalendar(),
        now=now,
        settings=make_settings(**settings) if settings else SETTINGS,
    )


def _shape(actions: list[Action]) -> list[tuple[ActionType, ApprovalMode]]:
    return [(action.type, action.mode) for action in actions]


AUTO, APPROVAL = ApprovalMode.AUTO, ApprovalMode.APPROVAL


# --------------------------------------------------------------------------- not a meeting


@pytest.mark.parametrize(
    "classification",
    [
        make_classification(primary_label="SPAM"),
        make_classification(primary_label="MARKETING", reply_kind="acknowledge"),
        make_classification(primary_label="SALES_OUTREACH"),
        make_classification(primary_label="INFO_ONLY", is_financial_document=True),
        make_classification(primary_label="INFO_ONLY", reply_kind="thank_you"),
        make_classification(primary_label="TASK"),
        make_classification(primary_label="TASK", urgent=True),
        # meeting details on a label that is not a meeting never reach the calendar
        make_classification(primary_label="TASK", meeting=make_meeting(WEDNESDAY_10)),
    ],
    ids=[
        "spam",
        "marketing",
        "sales",
        "invoice",
        "thank-you",
        "task",
        "urgent-task",
        "task-with-meeting-details",
    ],
)
async def test_mail_that_is_not_a_meeting_request_never_touches_the_calendar(
    classification: Classification,
) -> None:
    calendar = CountingCalendar()

    decided = await _decide(classification, calendar=calendar)

    assert calendar.windows == []
    assert decided.proposal is None


async def test_without_a_meeting_the_result_is_exactly_guardrails_then_policy() -> None:
    classification = make_classification(primary_label="SALES_OUTREACH", urgent=True)
    signals = make_signals(sender_is_internal=True)

    decided = await _decide(classification, signals=signals)

    decision = apply_guardrails(classification, signals, recently_auto_replied=False)
    assert decided == Decided(
        decision=decision, plan=build_plan(decision, signals, SETTINGS.policy()), proposal=None
    )


async def test_the_policy_configuration_comes_from_the_settings() -> None:
    decided = await _decide(
        make_classification(primary_label="SALES_OUTREACH"),
        label_prefix="AI/",
        sales_decline_mode="approval",
    )

    labels, decline, archive = decided.plan.actions
    assert labels.add_labels == ["AI/SALES_OUTREACH"]
    assert (decline.type, decline.mode, decline.template) == (
        ActionType.SEND_TEMPLATE_REPLY,
        APPROVAL,
        TemplateId.SALES_DECLINE,
    )
    assert archive.type is ActionType.ARCHIVE


async def test_a_recent_automatic_reply_suppresses_the_next_template() -> None:
    decided = await _decide(
        make_classification(primary_label="SALES_OUTREACH"), recently_auto_replied=True
    )

    assert ActionType.SEND_TEMPLATE_REPLY not in [a.type for a in decided.plan.actions]
    assert decided.decision.replies_blocked


@pytest.mark.parametrize(
    ("signals", "reason"),
    [
        ({"suspicious_links": ["raw_ip_host:http://198.51.100.7/x"]}, "suspicious link"),
        ({"dmarc": "fail"}, "sender not authenticated (DMARC)"),
        ({"reply_to_mismatch": True}, "answers would go to another domain (Reply-To)"),
        ({"is_bulk": True}, "bulk mail"),
        ({"is_auto_submitted": True}, "automatic mail"),
        ({"sender_is_noreply": True}, "no-reply sender"),
        ({"is_from_self": True}, "sent by the assistant's own address"),
    ],
)
@pytest.mark.parametrize("label", ["SALES_OUTREACH", "MEETING_REQUEST"])
async def test_the_reason_a_reply_was_held_back_is_a_fixed_phrase(
    label: str, signals: dict[str, object], reason: str
) -> None:
    decided = await _decide(
        make_classification(primary_label=label), signals=make_signals(**signals)
    )

    assert not {a.type for a in decided.plan.actions} & {
        ActionType.SEND_TEMPLATE_REPLY,
        ActionType.SEND_DRAFTED_REPLY,
    }
    assert decided.held_back == [reason]


async def test_an_uncertain_classification_is_named_as_the_reason() -> None:
    decided = await _decide(make_classification(primary_label="SALES_OUTREACH", confidence="low"))

    assert decided.held_back == ["the classification is uncertain"]


@pytest.mark.parametrize("label", ["TASK", "MARKETING", "SPAM"])
async def test_nothing_was_held_back_where_no_reply_was_due(label: str) -> None:
    decided = await _decide(
        make_classification(primary_label=label), signals=make_signals(is_bulk=True)
    )

    assert decided.held_back == []


async def test_a_reply_the_configuration_turns_off_was_not_held_back() -> None:
    decided = await _decide(
        make_classification(primary_label="SALES_OUTREACH"),
        signals=make_signals(is_bulk=True),
        sales_decline_mode="off",
    )

    assert decided.held_back == []


async def test_guardrails_run_before_the_policy_and_force_spam() -> None:
    signals = make_signals(dmarc=AuthResult.FAIL, suspicious_links=["ip_host:http://192.0.2.7/"])
    calendar = CountingCalendar()

    decided = await _decide(
        _meeting_classification(WEDNESDAY_10, urgent=True), signals=signals, calendar=calendar
    )

    assert decided.decision.primary_label is PrimaryLabel.SPAM
    assert not decided.decision.urgent
    assert _shape(decided.plan.actions) == [(ActionType.MOVE_TO_SPAM, AUTO)]
    assert calendar.windows == []


# --------------------------------------------------------------------------- meetings


async def test_a_free_proposed_time_reads_the_calendar_once_and_keeps_the_booking() -> None:
    calendar = CountingCalendar()

    decided = await _decide(_meeting_classification(WEDNESDAY_10), calendar=calendar)

    assert len(calendar.windows) == 1
    assert decided.proposal is not None
    assert decided.proposal.status is SlotStatus.PROPOSED_FREE
    assert decided.proposal.slot is not None
    assert decided.proposal.slot.start == datetime(2027, 1, 13, 10, 0, tzinfo=BERLIN)
    assert decided.proposal.slot.end == datetime(2027, 1, 13, 10, 30, tzinfo=BERLIN)
    assert _shape(decided.plan.actions) == [
        (ActionType.APPLY_LABELS, AUTO),
        (ActionType.CREATE_CALENDAR_EVENT, APPROVAL),
        (ActionType.SEND_DRAFTED_REPLY, APPROVAL),
    ]
    assert decided.plan.actions[2].draft_purpose is DraftPurpose.MEETING_CONFIRM


async def test_the_calendar_window_is_the_one_the_slot_finder_needs() -> None:
    classification = _meeting_classification(WEDNESDAY_10)
    calendar = CountingCalendar()

    await _decide(classification, calendar=calendar)

    config = SETTINGS.scheduling()
    assert classification.meeting is not None
    candidates, _ = resolve_proposed_times(
        classification.meeting, email_date=make_email().date, config=config
    )
    assert calendar.windows == [search_window(candidates, now=NOW, config=config)]


async def test_proposed_times_are_resolved_against_the_email_date_not_now() -> None:
    # "tomorrow at 10" in an email sent on Wednesday is Thursday, whatever day it is now.
    email = make_email(date=datetime(2027, 1, 13, 16, 20, tzinfo=BERLIN))
    tomorrow = proposed("2027-01-14T10:00", "tomorrow at 10:00", timezone="Europe/Berlin")

    decided = await _decide(
        _meeting_classification(tomorrow),
        email=email,
        now=datetime(2027, 1, 13, 16, 21, tzinfo=BERLIN),
    )

    assert decided.proposal is not None
    assert decided.proposal.slot is not None
    assert decided.proposal.slot.start == datetime(2027, 1, 14, 10, 0, tzinfo=BERLIN)


async def test_a_busy_proposed_time_becomes_a_counter_proposal_without_a_booking() -> None:
    calendar = CountingCalendar()
    calendar.add_busy(
        datetime(2027, 1, 13, 9, 30, tzinfo=BERLIN), datetime(2027, 1, 13, 11, 0, tzinfo=BERLIN)
    )

    decided = await _decide(_meeting_classification(WEDNESDAY_10), calendar=calendar)

    assert len(calendar.windows) == 1
    assert decided.proposal is not None
    assert decided.proposal.status is SlotStatus.COUNTER_PROPOSAL
    assert decided.proposal.slot is None
    assert decided.proposal.alternatives
    assert _shape(decided.plan.actions) == [
        (ActionType.APPLY_LABELS, AUTO),
        (ActionType.SEND_DRAFTED_REPLY, APPROVAL),
    ]
    assert decided.plan.actions[1].draft_purpose is DraftPurpose.MEETING_COUNTER


async def test_no_concrete_time_asks_the_sender_for_times() -> None:
    calendar = CountingCalendar()

    decided = await _decide(_meeting_classification(), calendar=calendar)

    assert len(calendar.windows) == 1
    assert decided.proposal is not None
    assert decided.proposal.status is SlotStatus.NO_VALID_TIME
    assert decided.proposal.alternatives
    assert _shape(decided.plan.actions) == [
        (ActionType.APPLY_LABELS, AUTO),
        (ActionType.SEND_DRAFTED_REPLY, APPROVAL),
    ]
    assert decided.plan.actions[1].draft_purpose is DraftPurpose.MEETING_ASK_TIMES


async def test_a_meeting_request_without_meeting_details_asks_for_times() -> None:
    calendar = CountingCalendar()

    decided = await _decide(
        make_classification(primary_label="MEETING_REQUEST", meeting=None), calendar=calendar
    )

    assert len(calendar.windows) == 1
    assert decided.proposal is not None
    assert decided.proposal.status is SlotStatus.NO_VALID_TIME
    assert decided.proposal.notes[0] == "no meeting details were extracted from the email"
    assert decided.plan.actions[-1].draft_purpose is DraftPurpose.MEETING_ASK_TIMES
    assert ActionType.CREATE_CALENDAR_EVENT not in [a.type for a in decided.plan.actions]


async def test_notes_from_time_resolution_come_before_the_slot_finders_notes() -> None:
    no_zone = proposed("2027-01-13T10:00", "Wednesday at 10")
    calendar = CountingCalendar()
    calendar.add_busy(
        datetime(2027, 1, 13, 10, 0, tzinfo=BERLIN), datetime(2027, 1, 13, 11, 0, tzinfo=BERLIN)
    )

    decided = await _decide(_meeting_classification(no_zone), calendar=calendar)

    assert decided.proposal is not None
    assert decided.proposal.notes[0] == (
        "no time zone given for 'Wednesday at 10', assumed Europe/Berlin"
    )
    assert "conflicts with an existing event" in decided.proposal.notes[1]


async def test_a_proposal_naming_the_wrong_weekday_is_dropped_with_a_note() -> None:
    wrong_day = proposed("2027-01-19T11:00", "Monday, 19 January at 11:00", timezone="CET")

    decided = await _decide(_meeting_classification(wrong_day))

    assert decided.proposal is not None
    assert decided.proposal.status is SlotStatus.NO_VALID_TIME
    assert "names Monday but 2027-01-19 is a Tuesday, dropped" in decided.proposal.notes[0]


async def test_the_first_free_option_wins_when_several_are_proposed() -> None:
    calendar = CountingCalendar()
    calendar.add_busy(
        datetime(2027, 1, 13, 10, 0, tzinfo=BERLIN), datetime(2027, 1, 13, 11, 0, tzinfo=BERLIN)
    )
    options = [
        WEDNESDAY_10,
        proposed("2027-01-14T15:00", "Thu 14 Jan at 15:00", timezone="Europe/Berlin"),
    ]

    decided = await _decide(_meeting_classification(*options), calendar=calendar)

    assert len(calendar.windows) == 1
    assert decided.proposal is not None
    assert decided.proposal.slot is not None
    assert decided.proposal.slot.start == datetime(2027, 1, 14, 15, 0, tzinfo=BERLIN)


async def test_a_meeting_with_phishing_signals_is_handed_to_the_manager_unread() -> None:
    calendar = CountingCalendar()

    decided = await _decide(
        _meeting_classification(WEDNESDAY_10),
        signals=make_signals(reply_to_mismatch=True),
        calendar=calendar,
    )

    assert calendar.windows == []
    assert decided.proposal is None
    assert _shape(decided.plan.actions) == [(ActionType.APPLY_LABELS, AUTO)]
    assert NEEDS_REVIEW_LABEL in decided.plan.actions[0].add_labels


async def test_the_rate_limit_does_not_stop_an_approval_gated_meeting_reply() -> None:
    calendar = CountingCalendar()

    decided = await _decide(
        _meeting_classification(WEDNESDAY_10), calendar=calendar, recently_auto_replied=True
    )

    assert len(calendar.windows) == 1
    assert [a.type for a in decided.plan.gated()] == [
        ActionType.CREATE_CALENDAR_EVENT,
        ActionType.SEND_DRAFTED_REPLY,
    ]


async def test_the_scheduling_configuration_comes_from_the_settings() -> None:
    # Nine o'clock is outside a working day that starts at ten.
    nine = proposed("2027-01-13T09:00", "Wed 13 Jan at 9:00", timezone="Europe/Berlin")

    decided = await _decide(_meeting_classification(nine), working_hours_start="10:00")

    assert decided.proposal is not None
    assert decided.proposal.status is SlotStatus.COUNTER_PROPOSAL
    assert all(slot.start.astimezone(BERLIN).hour >= 10 for slot in decided.proposal.alternatives)


# --------------------------------------------------------------------------- errors


@pytest.mark.parametrize(
    "error",
    [TransientError("calendar 503"), PermanentError("calendar 403"), NotFoundError("no cal")],
    ids=["transient", "permanent", "not-found"],
)
async def test_calendar_errors_propagate_unchanged(error: Exception) -> None:
    calendar = CountingCalendar()
    calendar.fail_next("list_events", error)

    with pytest.raises(type(error)) as raised:
        await _decide(_meeting_classification(WEDNESDAY_10), calendar=calendar)

    assert raised.value is error


async def test_a_naive_now_is_rejected_before_anything_is_read() -> None:
    calendar = CountingCalendar()

    with pytest.raises(PermanentError, match="now"):
        await _decide(
            _meeting_classification(WEDNESDAY_10),
            calendar=calendar,
            now=datetime(2027, 1, 11, 9, 0),
        )

    assert calendar.windows == []


async def test_a_naive_now_is_rejected_for_mail_without_a_meeting_too() -> None:
    with pytest.raises(PermanentError, match="now"):
        await _decide(make_classification(), now=datetime(2027, 1, 11, 9, 0))


async def test_a_naive_email_date_is_rejected_for_a_meeting() -> None:
    email = make_email(date=datetime(2027, 1, 11, 9, 0))

    with pytest.raises(PermanentError, match="date"):
        await _decide(_meeting_classification(WEDNESDAY_10), email=email)


async def test_now_in_another_zone_means_the_same_instant() -> None:
    later = NOW + timedelta(hours=1)

    in_berlin = await _decide(_meeting_classification(), now=later)
    in_new_york = await _decide(
        _meeting_classification(), now=later.astimezone(ZoneInfo("America/New_York"))
    )

    assert in_berlin == in_new_york


@pytest.mark.parametrize("fact", ["is_bulk", "is_auto_submitted", "sender_is_noreply"])
@pytest.mark.parametrize("label", ["TASK", "MEETING_REQUEST"])
async def test_the_entry_says_why_automatic_urgent_mail_caused_no_notice(
    label: str, fact: str
) -> None:
    decided = await _decide(
        make_classification(primary_label=label, urgent=True), signals=make_signals(**{fact: True})
    )
    assert "no urgent notice for automatic mail" in decided.held_back
    calm = await _decide(
        make_classification(primary_label=label), signals=make_signals(**{fact: True})
    )
    assert "no urgent notice for automatic mail" not in calm.held_back


async def test_internal_automatic_urgent_mail_has_no_reason_for_a_missing_notice() -> None:
    decided = await _decide(
        make_classification(urgent=True),
        signals=make_signals(sender_is_internal=True, is_auto_submitted=True),
    )
    assert ActionType.NOTIFY_MANAGER in [a.type for a in decided.plan.actions]
    assert "no urgent notice for automatic mail" not in decided.held_back
