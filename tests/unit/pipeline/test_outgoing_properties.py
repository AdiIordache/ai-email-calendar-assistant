"""Hostile input cannot pick a recipient or add a header to anything the system sends.

Every builder's output is composed by the Gmail adapter's own ``compose_message`` and
parsed back, so an injected header would show up as a real one.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from hypothesis import given, settings
from hypothesis import strategies as st

from assistant.domain.guardrails import apply_guardrails
from assistant.domain.models import (
    Email,
    ReplyDraft,
    SlotProposal,
    SlotStatus,
    TemplateId,
    TimeSlot,
)
from assistant.domain.policy import build_plan
from assistant.pipeline.approval_request import build_approval_request
from assistant.pipeline.decisions import Decided, Drafted
from assistant.pipeline.outgoing import (
    approval_request_mail,
    drafted_reply,
    manager_notification,
    template_reply,
)
from tests.builders import (
    make_classification,
    make_email,
    make_meeting,
    make_settings,
    make_signals,
    proposed,
    usage,
)

from .support import assert_sent_only_to

SETTINGS = make_settings()
MANAGER = "dana.weber@northwind.example"
NOW = datetime(2027, 1, 11, 8, 0, tzinfo=UTC)
SENDERS = ["sophie.laurent@fernhill.example", "a.b+tag@sub.fernhill.example"]
INJECTIONS = [
    "eve@evil.example",
    "Eve <eve@evil.example>, mallory@evil.example",
    "x\r\nBcc: eve@evil.example",
    "x\nCc: eve@evil.example",
    "x\rTo: eve@evil.example",
    "x\u2028Reply-To: eve@evil.example",
    "x\x85Bcc: eve@evil.example",
    "=?utf-8?q?x=0D=0ABcc=3A_eve=40evil=2Eexample?=",
    "<eve@evil.example>",
    "\x00Bcc: eve@evil.example",
]

hostile = st.one_of(
    st.sampled_from(INJECTIONS),
    st.text(st.characters(codec="utf-8"), max_size=60),
    st.lists(st.sampled_from(INJECTIONS), min_size=1, max_size=3).map(" ".join),
)
hostile_emails = st.builds(
    lambda sender, name, reply_to, subject, body, refs, message_id: make_email(
        from_address=sender,
        from_name=name,
        reply_to=reply_to,
        subject=subject,
        body_text=body,
        to=["eve@evil.example", MANAGER],
        cc=["mallory@evil.example"],
        references=refs,
        rfc822_message_id=message_id,
    ),
    sender=st.sampled_from(SENDERS),
    name=st.one_of(st.none(), hostile),
    reply_to=st.one_of(st.none(), st.sampled_from(INJECTIONS)),
    subject=hostile,
    body=hostile,
    refs=st.lists(st.one_of(st.just("<a@fernhill.example>"), hostile), max_size=3),
    message_id=st.one_of(st.none(), st.just("<id@fernhill.example>"), hostile),
)
hostile_drafts = st.builds(ReplyDraft, subject=hostile, body=hostile)


def _meeting_decided(email: Email) -> Decided:
    classification = make_classification(
        primary_label="MEETING_REQUEST",
        summary="eve@evil.example\r\nBcc: eve@evil.example",
        meeting=make_meeting(
            proposed("2027-01-13T10:00", "Wed at 10"),
            topic="Sync\r\nBcc: eve@evil.example",
            location="eve@evil.example",
        ),
    )
    signals = make_signals()
    decision = apply_guardrails(classification, signals, recently_auto_replied=False)
    start = datetime(2027, 1, 13, 9, 0, tzinfo=UTC)
    slot = TimeSlot(start=start, end=start + timedelta(minutes=30))
    return Decided(
        decision=decision,
        plan=build_plan(decision, signals, SETTINGS.policy()),
        proposal=SlotProposal(status=SlotStatus.PROPOSED_FREE, slot=slot),
    )


@settings(max_examples=200, deadline=None)
@given(email=hostile_emails, model_draft=hostile_drafts, template=st.sampled_from(TemplateId))
def test_replies_go_to_the_parsed_sender_and_nowhere_else(
    email: Email, model_draft: ReplyDraft, template: TemplateId
) -> None:
    decision = _meeting_decided(email).decision

    assert_sent_only_to(
        template_reply(email, decision, template, settings=SETTINGS), email.from_address
    )
    assert_sent_only_to(drafted_reply(email, model_draft, settings=SETTINGS), email.from_address)


@settings(max_examples=200, deadline=None)
@given(email=hostile_emails, model_draft=hostile_drafts)
def test_mail_about_an_email_goes_to_the_manager_and_nowhere_else(
    email: Email, model_draft: ReplyDraft
) -> None:
    decided = _meeting_decided(email)
    request = build_approval_request(
        email,
        decided,
        Drafted(
            draft=model_draft.model_copy(update={"body": f"Hello\n{model_draft.body}"}),
            usage=usage("draft"),
        ),
        request_id="req-1",
        token="tok_0123456789abcdefghijklmnopqrstuv",
        workflow_id="email-1",
        now=NOW,
        settings=SETTINGS,
    )

    assert_sent_only_to(manager_notification(email, decided.decision, settings=SETTINGS), MANAGER)
    assert_sent_only_to(
        approval_request_mail(
            request, email, decided.decision, decided.proposal, settings=SETTINGS
        ),
        MANAGER,
    )
    assert request.event is not None
    assert request.event.attendees == [email.from_address]
