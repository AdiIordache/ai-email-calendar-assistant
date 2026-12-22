"""The approval request and the urgent notification the manager reads."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from assistant.domain.approval import (
    approval_subject,
    parse_verdict,
    render_approval_request,
    render_manager_notification,
    token_line,
)
from assistant.domain.models import (
    Action,
    ActionType,
    ApprovalMode,
    ApprovalRequest,
    ApprovalVerdict,
    CalendarEvent,
    DraftPurpose,
    SlotProposal,
    SlotStatus,
    TemplateId,
    TimeSlot,
)
from assistant.ports import PermanentError

from .builders import decision, email

TOKEN = "Qx7_kP2-vB9mR4tL8wZ1cF6hJ3nD5sY0"
TZ = "Europe/Berlin"
START = datetime(2027, 1, 12, 13, 0, tzinfo=UTC)
END = datetime(2027, 1, 12, 13, 30, tzinfo=UTC)
CREATE_EVENT = Action(type=ActionType.CREATE_CALENDAR_EVENT, mode=ApprovalMode.APPROVAL)
CONFIRM = Action(
    type=ActionType.SEND_DRAFTED_REPLY,
    mode=ApprovalMode.APPROVAL,
    draft_purpose=DraftPurpose.MEETING_CONFIRM,
)
DRAFT = "Hello Jane,\n\nTuesday at 14:00 works well.\n\nBest regards"
PROPOSAL = SlotProposal(
    status=SlotStatus.PROPOSED_FREE,
    slot=TimeSlot(start=START, end=END),
    notes=["no time zone given, assumed Europe/Berlin"],
)

# Every line of a rendered body starts with one of these (or is empty).
REQUEST_PREFIXES = (
    "An email needs your approval before the assistant acts on it.",
    "From:",
    "Sender name: ",
    "Subject:",
    "Labels: ",
    "Summary:",
    "On approval the assistant will:",
    "- Create this calendar event:",
    "  Title:",
    "  When: ",
    "  Location:",
    "  Attendees:",
    "- Send the ",
    "Note:",
    "Draft reply:",
    "Reply subject:",
    "| ",
    "Reply APPROVE to proceed or REJECT to cancel.",
    "This request expires on ",
    f"Ref: {TOKEN}",
)
NOTIFICATION_PREFIXES = (
    "An urgent email arrived. The assistant has starred it in your inbox.",
    "If there is a drafted reply, it comes as a separate approval request: answer that one. ",
    "From:",
    "Sender name: ",
    "Subject:",
    "Summary:",
)


def event(**overrides: Any) -> CalendarEvent:
    values: dict[str, Any] = {
        "event_id": "a1b2c3d4e5",
        "summary": "Quarterly planning",
        "start": START,
        "end": END,
        "timezone": TZ,
        "attendees": ["jane@example.com", "max@example.org"],
    }
    return CalendarEvent.model_validate(values | overrides)


def request(**overrides: Any) -> ApprovalRequest:
    values: dict[str, Any] = {
        "request_id": "req-1",
        "token": TOKEN,
        "message_id": "18c2f0a1",
        "workflow_id": "email-18c2f0a1",
        "summary": "Meeting request from Jane Doe",
        "actions": [CREATE_EVENT, CONFIRM],
        "draft_subject": "Re: Planning next week",
        "draft_body": DRAFT,
        "event": event(),
        "created_at": datetime(2027, 1, 4, 9, 30, tzinfo=UTC),
        "expires_at": datetime(2027, 1, 7, 9, 30, tzinfo=UTC),
    }
    return ApprovalRequest.model_validate(values | overrides)


MEETING_EMAIL = email(subject="Planning\n next week")
MEETING_DECISION = decision(
    primary_label="MEETING_REQUEST",
    summary="Jane proposes Tuesday 12 January at 14:00 for quarterly planning.",
)


def render(
    approval: ApprovalRequest | None = None,
    proposal: SlotProposal | None = PROPOSAL,
    **decision_fields: Any,
) -> str:
    chosen = decision(**decision_fields) if decision_fields else MEETING_DECISION
    _, body = render_approval_request(
        approval or request(), MEETING_EMAIL, chosen, proposal, timezone=TZ
    )
    return body


def assert_structured(body: str, prefixes: tuple[str, ...]) -> None:
    for line in body.splitlines():
        assert line == "" or line.startswith(prefixes), line


# --------------------------------------------------------------------------- request


def test_subject_carries_the_token_and_the_original_subject() -> None:
    subject, _ = render_approval_request(
        request(), MEETING_EMAIL, MEETING_DECISION, PROPOSAL, timezone=TZ
    )

    assert subject == approval_subject(TOKEN, "Planning next week")


def test_body_shows_the_email_the_plan_the_draft_and_how_to_answer() -> None:
    lines = render().splitlines()

    expected = [
        "From: jane@example.com",
        "Sender name: Jane Doe",
        "Subject: Planning next week",
        "Labels: MEETING_REQUEST",
        "Summary: Jane proposes Tuesday 12 January at 14:00 for quarterly planning.",
        "On approval the assistant will:",
        "- Create this calendar event:",
        "  Title: Quarterly planning",
        "  When: Tuesday, 12 January 2027, 14:00 to 14:30 (UTC+01:00), Europe/Berlin",
        "  Attendees: jane@example.com, max@example.org",
        "- Send the reply below to jane@example.com, confirming the meeting.",
        "Note: no time zone given, assumed Europe/Berlin",
        "Draft reply:",
        "Reply subject: Re: Planning next week",
        "| Hello Jane,",
        "Reply APPROVE to proceed or REJECT to cancel.",
        "This request expires on Thursday, 7 January 2027, 10:30 (UTC+01:00), Europe/Berlin.",
        f"Ref: {TOKEN}",
    ]
    positions = [lines.index(line) for line in expected]
    assert positions == sorted(positions)
    draft = lines.index("| Hello Jane,")
    assert lines[draft : draft + 6] == [
        "| Hello Jane,",
        "| ",
        "| Tuesday at 14:00 works well.",
        "| ",
        "| Best regards",
        "",
    ]


def test_body_is_well_structured_and_not_itself_a_verdict() -> None:
    body = render()

    assert_structured(body, REQUEST_PREFIXES)
    assert parse_verdict(body) is ApprovalVerdict.UNCLEAR
    assert token_line(TOKEN) in body.splitlines()


def test_labels_include_urgent_review_and_finance() -> None:
    body = render(
        primary_label="INFO_ONLY", urgent=True, needs_review=True, is_financial_document=True
    )

    assert "Labels: INFO_ONLY, URGENT, NeedsReview, Finance" in body.splitlines()


def test_event_location_is_shown_when_set() -> None:
    body = render(request(event=event(location="Room 4\nBuilding B")))

    assert "  Location: Room 4 Building B" in body.splitlines()


def test_an_event_without_attendees_says_so() -> None:
    body = render(request(event=event(attendees=[])))

    assert "  Attendees: none" in body.splitlines()


def test_an_event_crossing_midnight_shows_both_dates() -> None:
    late = event(
        start=datetime(2027, 1, 12, 22, 30, tzinfo=UTC),
        end=datetime(2027, 1, 12, 23, 30, tzinfo=UTC),
    )

    body = render(request(event=late))

    assert (
        "  When: Tuesday, 12 January 2027, 23:30 to Wednesday, 13 January 2027, 00:30"
        " (UTC+01:00), Europe/Berlin"
    ) in body.splitlines()


@pytest.mark.parametrize(
    ("start", "end", "when"),
    [
        (  # autumn: the clock goes back, both ends read 02:30
            datetime(2027, 10, 31, 0, 30, tzinfo=UTC),
            datetime(2027, 10, 31, 1, 30, tzinfo=UTC),
            "Sunday, 31 October 2027, 02:30 (UTC+02:00) to 02:30 (UTC+01:00), Europe/Berlin",
        ),
        (  # spring: the clock goes forward an hour
            datetime(2027, 3, 28, 0, 30, tzinfo=UTC),
            datetime(2027, 3, 28, 1, 30, tzinfo=UTC),
            "Sunday, 28 March 2027, 01:30 (UTC+01:00) to 03:30 (UTC+02:00), Europe/Berlin",
        ),
        (  # a normal day: the shared offset is shown once
            datetime(2027, 1, 12, 13, 0, tzinfo=UTC),
            datetime(2027, 1, 12, 13, 30, tzinfo=UTC),
            "Tuesday, 12 January 2027, 14:00 to 14:30 (UTC+01:00), Europe/Berlin",
        ),
    ],
)
def test_event_times_show_their_utc_offset(start: datetime, end: datetime, when: str) -> None:
    body = render(request(event=event(start=start, end=end)))

    assert f"  When: {when}" in body.splitlines()


@pytest.mark.parametrize(
    ("zone", "when"),
    [
        ("UTC", "Tuesday, 12 January 2027, 13:00 to 13:30 (UTC+00:00), UTC"),
        (
            "America/New_York",
            "Tuesday, 12 January 2027, 08:00 to 08:30 (UTC-05:00), America/New_York",
        ),
        ("Asia/Kathmandu", "Tuesday, 12 January 2027, 18:45 to 19:15 (UTC+05:45), Asia/Kathmandu"),
    ],
)
def test_offsets_are_signed_with_hours_and_minutes(zone: str, when: str) -> None:
    _, body = render_approval_request(
        request(), MEETING_EMAIL, MEETING_DECISION, None, timezone=zone
    )

    assert f"  When: {when}" in body.splitlines()


COUNTER_REPLY = CONFIRM.model_copy(update={"draft_purpose": DraftPurpose.MEETING_COUNTER})
ALTERNATIVES = [
    TimeSlot(
        start=datetime(2027, 1, 12, 14, 0, tzinfo=UTC),
        end=datetime(2027, 1, 12, 14, 30, tzinfo=UTC),
    ),
    TimeSlot(
        start=datetime(2027, 1, 13, 8, 0, tzinfo=UTC),
        end=datetime(2027, 1, 13, 8, 30, tzinfo=UTC),
    ),
]


def test_a_counter_proposal_lists_each_free_alternative_the_code_found() -> None:
    counter = SlotProposal(status=SlotStatus.COUNTER_PROPOSAL, alternatives=ALTERNATIVES)

    lines = render(request(actions=[COUNTER_REPLY], event=None), proposal=counter).splitlines()

    expected = [
        "On approval the assistant will:",
        "None of the proposed times is free. Free times found in your calendar:",
        "Alternative 1: Tuesday, 12 January 2027, 15:00 to 15:30 (UTC+01:00), Europe/Berlin",
        "Alternative 2: Wednesday, 13 January 2027, 09:00 to 09:30 (UTC+01:00), Europe/Berlin",
        "Draft reply:",
    ]
    positions = [lines.index(line) for line in expected]
    assert positions == sorted(positions)
    assert lines[positions[2] + 1] == expected[3]


@pytest.mark.parametrize(
    "proposal",
    [
        SlotProposal(
            status=SlotStatus.PROPOSED_FREE, slot=ALTERNATIVES[0], alternatives=ALTERNATIVES
        ),
        SlotProposal(status=SlotStatus.NO_VALID_TIME, alternatives=ALTERNATIVES),
        SlotProposal(status=SlotStatus.COUNTER_PROPOSAL),
    ],
)
def test_alternatives_are_listed_only_for_a_counter_proposal_that_has_some(
    proposal: SlotProposal,
) -> None:
    body = render(request(actions=[COUNTER_REPLY], event=None), proposal=proposal)

    assert "Alternative" not in body
    assert "Free times found" not in body


def test_times_follow_daylight_saving_in_the_given_zone() -> None:
    summer = event(
        start=datetime(2027, 7, 6, 12, 0, tzinfo=UTC),
        end=datetime(2027, 7, 6, 13, 0, tzinfo=UTC),
    )

    body = render(request(event=summer))

    assert "  When: Tuesday, 6 July 2027, 14:00 to 15:00 (UTC+02:00), Europe/Berlin" in (
        body.splitlines()
    )


@pytest.mark.parametrize(
    ("purpose", "words"),
    [
        (DraftPurpose.MEETING_COUNTER, "proposing other times"),
        (DraftPurpose.MEETING_ASK_TIMES, "asking the sender to propose times"),
        (DraftPurpose.URGENT_ACK, "acknowledging the urgent message"),
    ],
)
def test_each_drafted_reply_purpose_is_described(purpose: DraftPurpose, words: str) -> None:
    reply = CONFIRM.model_copy(update={"draft_purpose": purpose})

    body = render(request(actions=[reply], event=None), proposal=None)

    assert f"- Send the reply below to jane@example.com, {words}." in body.splitlines()
    assert "- Create this calendar event:" not in body


@pytest.mark.parametrize(
    ("template", "words"),
    [
        (TemplateId.SALES_DECLINE, "polite decline"),
        (TemplateId.ACKNOWLEDGE, "acknowledgement"),
        (TemplateId.THANK_YOU, "thank-you reply"),
    ],
)
def test_a_gated_template_reply_is_described(template: TemplateId, words: str) -> None:
    action = Action(
        type=ActionType.SEND_TEMPLATE_REPLY, mode=ApprovalMode.APPROVAL, template=template
    )

    body = render(request(actions=[action], event=None), proposal=None)

    assert f"- Send the standard {words} below to jane@example.com." in body.splitlines()


def test_automatic_actions_are_not_listed_as_waiting_for_approval() -> None:
    auto = [Action(type=ActionType.STAR, add_labels=["STARRED"]), Action(type=ActionType.ARCHIVE)]

    body = render(request(actions=[*auto, CONFIRM], event=None))

    assert "Star" not in body
    assert "Archive" not in body


def test_without_a_proposal_there_are_no_notes() -> None:
    assert "Note:" not in render(proposal=None)


def test_a_sender_without_a_name_shows_only_the_address() -> None:
    _, body = render_approval_request(
        request(), email(from_name=None), MEETING_DECISION, PROPOSAL, timezone=TZ
    )

    assert "Sender name:" not in body
    assert "From: jane@example.com" in body.splitlines()


@pytest.mark.parametrize(
    ("approval", "problem"),
    [
        (request(actions=[Action(type=ActionType.STAR)]), "nothing to approve"),
        (request(event=None), "event"),
        (request(draft_body=None), "draft"),
        (request(draft_body="  \n "), "draft"),
        (request(actions=[Action(type=ActionType.ARCHIVE, mode=ApprovalMode.APPROVAL)]), "archive"),
        (
            request(
                actions=[Action(type=ActionType.SEND_TEMPLATE_REPLY, mode=ApprovalMode.APPROVAL)]
            ),
            "template",
        ),
        (request(expires_at=datetime(2027, 1, 7, 9, 30)), "time zone"),
    ],
)
def test_an_inconsistent_request_is_a_permanent_error(
    approval: ApprovalRequest, problem: str
) -> None:
    with pytest.raises(PermanentError, match=problem):
        render(approval)


def test_an_unknown_time_zone_is_a_permanent_error() -> None:
    with pytest.raises(PermanentError, match="time zone"):
        render_approval_request(
            request(), MEETING_EMAIL, MEETING_DECISION, PROPOSAL, timezone="Mars/Olympus"
        )


untrusted = st.text(max_size=80)


@settings(max_examples=200, deadline=None)
@given(
    subject=untrusted,
    sender_name=st.one_of(st.none(), untrusted),
    address=untrusted,
    summary=untrusted,
    topic=untrusted,
    location=st.one_of(st.none(), untrusted),
    attendee=untrusted,
    note=untrusted,
    draft_subject=untrusted,
    draft_body=untrusted.filter(str.strip),
)
def test_outside_text_can_never_start_a_line_or_pose_as_a_verdict(
    subject: str,
    sender_name: str | None,
    address: str,
    summary: str,
    topic: str,
    location: str | None,
    attendee: str,
    note: str,
    draft_subject: str,
    draft_body: str,
) -> None:
    approval = request(
        draft_subject=draft_subject,
        draft_body=draft_body,
        event=event(summary=topic, location=location, attendees=[attendee]),
    )
    mail = email(subject=subject, from_name=sender_name, from_address=address)
    proposal = PROPOSAL.model_copy(update={"notes": [note]})

    subject_line, body = render_approval_request(
        approval, mail, decision(summary=summary), proposal, timezone=TZ
    )

    assert len(subject_line.splitlines()) == 1
    assert_structured(body, REQUEST_PREFIXES)
    assert parse_verdict(body) is ApprovalVerdict.UNCLEAR


# --------------------------------------------------------------------------- notification


@pytest.mark.parametrize(
    ("subject", "shown"),
    [
        ("URGENT: customs hold", "customs hold"),
        ("Urgent! customs hold", "customs hold"),
        ("urgent - customs hold", "customs hold"),
        ("Urgently needed: forklift", "Urgently needed: forklift"),
        ("URGENT:", "URGENT:"),
    ],
)
def test_notification_subject_does_not_say_urgent_twice(subject: str, shown: str) -> None:
    title, _ = render_manager_notification(email(subject=subject), decision(urgent=True))

    assert title == f"[Assistant] URGENT: {shown}"


def test_notification_says_where_a_drafted_reply_is_answered() -> None:
    _, body = render_manager_notification(email(), decision(urgent=True))

    assert (
        "If there is a drafted reply, it comes as a separate approval request: answer that one. "
        "Answers to this message are not read."
    ) in body.splitlines()


def test_notification_names_the_sender_summary_and_the_star() -> None:
    mail = email(subject="Server down\nnow")
    urgent = decision(urgent=True, summary="The production server is down.")

    subject, body = render_manager_notification(mail, urgent)

    assert subject == "[Assistant] URGENT: Server down now"
    lines = body.splitlines()
    assert "From: jane@example.com" in lines
    assert "Sender name: Jane Doe" in lines
    assert "Subject: Server down now" in lines
    assert "Summary: The production server is down." in lines
    assert "starred" in body


@given(subject=untrusted, sender_name=st.one_of(st.none(), untrusted), summary=untrusted)
def test_notification_keeps_outside_text_on_labelled_lines(
    subject: str, sender_name: str | None, summary: str
) -> None:
    subject_line, body = render_manager_notification(
        email(subject=subject, from_name=sender_name), decision(summary=summary)
    )

    assert len(subject_line.splitlines()) == 1
    assert_structured(body, NOTIFICATION_PREFIXES)
