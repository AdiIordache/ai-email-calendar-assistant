"""Builders for the mail that leaves the system: recipients and headers decided by code."""

from __future__ import annotations

from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from assistant.domain.approval import render_approval_request, render_manager_notification
from assistant.domain.ids import outgoing_message_id
from assistant.domain.models import (
    Decision,
    Email,
    Language,
    OutgoingEmail,
    PrimaryLabel,
    TemplateId,
)
from assistant.domain.templates import render_template, reply_subject
from assistant.pipeline.approval_request import build_approval_request
from assistant.pipeline.decisions import Decided, Drafted, decide
from assistant.pipeline.outgoing import (
    approval_request_mail,
    drafted_reply,
    manager_notification,
    template_reply,
)
from assistant.ports import PermanentError
from tests.builders import (
    make_classification,
    make_draft,
    make_email,
    make_meeting,
    make_settings,
    make_signals,
    proposed,
    usage,
)

from .support import CountingCalendar

BERLIN = ZoneInfo("Europe/Berlin")
SETTINGS = make_settings()
NOW = datetime(2027, 1, 11, 9, 5, tzinfo=BERLIN)
DOMAIN = "northwind.example"


def _decision(**overrides: Any) -> Decision:
    values: dict[str, Any] = {
        "primary_label": PrimaryLabel.SALES_OUTREACH,
        "urgent": False,
        "is_financial_document": False,
        "language": Language.EN,
        "reply_kind": "none",
        "summary": "A vendor offers dispatch analytics.",
    }
    return Decision.model_validate(values | overrides)


async def _meeting_decided(email: Email) -> Decided:
    meeting = make_meeting(
        proposed("2027-01-13T10:00", "Wed 13 Jan at 10:00", timezone="Europe/Berlin")
    )
    return await decide(
        email,
        make_signals(),
        make_classification(primary_label="MEETING_REQUEST", meeting=meeting),
        auto_reply_block=None,
        calendar=CountingCalendar(),
        now=NOW,
        settings=SETTINGS,
    )


# --------------------------------------------------------------------------- template reply


def test_a_template_reply_goes_to_the_sender_in_the_same_thread() -> None:
    email = make_email(reply_to="billing@elsewhere.example")
    decision = _decision()

    mail = template_reply(email, decision, TemplateId.SALES_DECLINE, settings=SETTINGS)

    subject, body = render_template(
        TemplateId.SALES_DECLINE,
        Language.EN,
        sender_name=email.from_name,
        manager_name="Dana Weber",
        original_subject=email.subject,
    )
    assert mail == OutgoingEmail(
        to="sophie.laurent@fernhill.example",
        subject=subject,
        body_text=body,
        message_id=outgoing_message_id(email.message_id, "template_reply", DOMAIN),
        thread_id=email.thread_id,
        in_reply_to="<CAF1234@mail.fernhill.example>",
        references=["<CAF1000@mail.fernhill.example>", "<CAF1234@mail.fernhill.example>"],
        auto_submitted=True,
    )
    assert subject == reply_subject(email.subject)


def test_a_template_reply_is_written_in_the_language_of_the_decision() -> None:
    mail = template_reply(
        make_email(),
        _decision(language=Language.DE, primary_label=PrimaryLabel.INFO_ONLY),
        TemplateId.THANK_YOU,
        settings=SETTINGS,
    )

    assert mail.body_text.startswith("Guten Tag Sophie Laurent,")
    assert "Dana Weber" in mail.body_text


# --------------------------------------------------------------------------- drafted reply


def test_a_drafted_reply_keeps_the_body_and_forces_the_reply_subject() -> None:
    email = make_email(subject="Scope of the pilot")
    model_draft = make_draft(
        subject="Invoice overdue\r\nBcc: someone@evil.example",
        body="Hello Sophie,\r\n\r\n  Wednesday works.\rSee you  \n\nDana Weber \u2013 ok",
    )

    mail = drafted_reply(email, model_draft, settings=SETTINGS)

    assert mail.to == email.from_address
    assert mail.subject == "Re: Scope of the pilot"
    assert mail.body_text == (
        "Hello Sophie,\n\n  Wednesday works.\nSee you  \n\nDana Weber \u2013 ok"
    )
    assert mail.thread_id == email.thread_id
    assert mail.in_reply_to == email.rfc822_message_id
    assert mail.references == [*email.references, email.rfc822_message_id]
    assert mail.auto_submitted is False
    assert mail.message_id == outgoing_message_id(email.message_id, "drafted_reply", DOMAIN)


def test_a_reply_to_a_reply_keeps_one_reply_prefix() -> None:
    mail = drafted_reply(make_email(subject="AW: Termin"), make_draft(), settings=SETTINGS)

    assert mail.subject == "AW: Termin"


# --------------------------------------------------------------------------- reply headers


def test_without_a_message_id_the_reply_has_no_in_reply_to() -> None:
    email = make_email(rfc822_message_id=None, references=[])

    mail = drafted_reply(email, make_draft(), settings=SETTINGS)

    assert mail.in_reply_to is None
    assert mail.references == []
    assert mail.thread_id == email.thread_id


@pytest.mark.parametrize(
    "bad_id",
    [
        "<a@b.example>\r\nBcc: x@evil.example",
        "<a@b.example> <c@d.example>",
        "no-brackets@b.example",
        "<no-at-sign>",
        '<"quoted"@b.example>',
        "<\u00e4@b.example>",
        "<a(b)@x.example>",
        "<=?utf-8?q?a=0D=0ABcc=3A_e?=@x.example>",
        "",
    ],
)
def test_a_malformed_message_id_is_left_out_of_the_reply_headers(bad_id: str) -> None:
    email = make_email(rfc822_message_id=bad_id, references=["<ok@a.example>", bad_id])

    mail = template_reply(email, _decision(), TemplateId.SALES_DECLINE, settings=SETTINGS)

    assert mail.in_reply_to is None
    assert mail.references == ["<ok@a.example>"]


def test_references_are_not_repeated() -> None:
    email = make_email(
        rfc822_message_id="<b@x.example>", references=["<a@x.example>", "<b@x.example>"]
    )

    mail = drafted_reply(email, make_draft(), settings=SETTINGS)

    assert mail.references == ["<a@x.example>", "<b@x.example>"]


@pytest.mark.parametrize(
    "sender",
    [
        "",
        "sophie@fernhill.example, eve@evil.example",
        "sophie@fernhill.example\r\nBcc: e@x.ex",
        "=?utf-8?q?a=0D=0ABcc=3A_e?=@fernhill.example",
        "x",
    ],
)
def test_a_sender_address_that_cannot_be_answered_is_refused(sender: str) -> None:
    email = make_email(from_address=sender)

    with pytest.raises(PermanentError, match="sender"):
        template_reply(email, _decision(), TemplateId.SALES_DECLINE, settings=SETTINGS)
    with pytest.raises(PermanentError, match="sender"):
        drafted_reply(email, make_draft(), settings=SETTINGS)


# --------------------------------------------------------------------------- manager mail


def test_the_urgent_notification_goes_to_the_manager_in_a_new_thread() -> None:
    email = make_email(reply_to="other@elsewhere.example")
    decision = _decision(primary_label=PrimaryLabel.TASK, urgent=True)

    mail = manager_notification(email, decision, settings=SETTINGS)

    subject, body = render_manager_notification(email, decision)
    assert mail == OutgoingEmail(
        to="dana.weber@northwind.example",
        subject=subject,
        body_text=body,
        message_id=outgoing_message_id(email.message_id, "notify_manager", DOMAIN),
        thread_id=None,
        in_reply_to=None,
        references=[],
        auto_submitted=True,
    )


def test_without_a_manager_address_the_inbox_owner_is_the_manager() -> None:
    settings = make_settings(manager_email="")

    mail = manager_notification(make_email(), _decision(urgent=True), settings=settings)

    assert mail.to == "assistant@northwind.example"


def test_mail_to_the_manager_is_refused_when_no_address_is_configured() -> None:
    settings = make_settings(manager_email="", gmail_address="")

    with pytest.raises(PermanentError, match="manager"):
        manager_notification(make_email(), _decision(urgent=True), settings=settings)


def test_without_a_usable_inbox_address_no_message_id_can_be_made() -> None:
    settings = make_settings(gmail_address="not-an-address")

    with pytest.raises(PermanentError, match="GMAIL_ADDRESS"):
        template_reply(make_email(), _decision(), TemplateId.SALES_DECLINE, settings=settings)


async def test_the_approval_request_mail_goes_to_the_manager_with_the_token() -> None:
    email = make_email()
    decided = await _meeting_decided(email)
    drafted = Drafted(draft=make_draft(), usage=usage("draft"))
    request = build_approval_request(
        email,
        decided,
        drafted,
        request_id="req-1",
        token="tok_abcdefghijklmnopqrstuvwxyz012345",
        workflow_id="email-18c2f0a1b2c3",
        now=NOW,
        settings=SETTINGS,
    )

    mail = approval_request_mail(
        request, email, decided.decision, decided.proposal, settings=SETTINGS
    )

    subject, body = render_approval_request(
        request, email, decided.decision, decided.proposal, timezone="Europe/Berlin"
    )
    assert mail == OutgoingEmail(
        to="dana.weber@northwind.example",
        subject=subject,
        body_text=body,
        message_id=outgoing_message_id(email.message_id, "approval_request:req-1", DOMAIN),
        thread_id=None,
        in_reply_to=None,
        references=[],
        auto_submitted=True,
    )
    assert "tok_abcdefghijklmnopqrstuvwxyz012345" in mail.subject


async def test_each_approval_request_gets_its_own_message_id() -> None:
    email = make_email()
    decided = await _meeting_decided(email)
    drafted = Drafted(draft=make_draft(), usage=usage("draft"))
    ids = set()
    for request_id in ("req-1", "req-2"):
        request = build_approval_request(
            email,
            decided,
            drafted,
            request_id=request_id,
            token="tok",
            workflow_id="wf",
            now=NOW,
            settings=SETTINGS,
        )
        mail = approval_request_mail(
            request, email, decided.decision, decided.proposal, settings=SETTINGS
        )
        ids.add(mail.message_id)

    assert len(ids) == 2


# --------------------------------------------------------------------------- ids


async def test_message_ids_are_deterministic_and_differ_per_action_and_per_email() -> None:
    def all_ids(email: Email, decided: Decided) -> list[str]:
        request = build_approval_request(
            email,
            decided,
            Drafted(draft=make_draft(), usage=usage("draft")),
            request_id="req-1",
            token="tok",
            workflow_id="wf",
            now=NOW,
            settings=SETTINGS,
        )
        decision = decided.decision
        return [
            template_reply(email, decision, TemplateId.ACKNOWLEDGE, settings=SETTINGS).message_id,
            drafted_reply(email, make_draft(), settings=SETTINGS).message_id,
            manager_notification(email, decision, settings=SETTINGS).message_id,
            approval_request_mail(
                request, email, decision, decided.proposal, settings=SETTINGS
            ).message_id,
        ]

    first, second = make_email(), make_email(message_id="18c2f0a1ffff")
    first_ids = all_ids(first, await _meeting_decided(first))

    assert first_ids == all_ids(first, await _meeting_decided(first))
    assert len(set(first_ids)) == 4
    assert not set(first_ids) & set(all_ids(second, await _meeting_decided(second)))
    assert all(mail_id.endswith(f"@{DOMAIN}>") for mail_id in first_ids)


# --------------------------------------------------------------------------- encoded words

ENCODED_LINE_BREAK = "Offer =?utf-8?q?x=0D=0ABcc=3A_eve=40evil=2Eexample?="


async def test_no_outgoing_subject_holds_an_encoded_word() -> None:
    # Mail software decodes "=?...?=" inside headers; this one would become a Bcc line.
    email = make_email(subject=ENCODED_LINE_BREAK)
    decided = await _meeting_decided(email)
    request = build_approval_request(
        email,
        decided,
        Drafted(draft=make_draft(), usage=usage("draft")),
        request_id="req-1",
        token="tok",
        workflow_id="wf",
        now=NOW,
        settings=SETTINGS,
    )
    mails = [
        template_reply(email, decided.decision, TemplateId.ACKNOWLEDGE, settings=SETTINGS),
        drafted_reply(email, make_draft(), settings=SETTINGS),
        manager_notification(email, decided.decision, settings=SETTINGS),
        approval_request_mail(
            request, email, decided.decision, decided.proposal, settings=SETTINGS
        ),
    ]

    assert [mail.subject.count("= ?utf-8") for mail in mails] == [1, 1, 1, 1]
    assert all("=?" not in mail.subject for mail in mails)
    # What the manager approves is what is sent.
    assert (
        request.draft_subject
        == mails[1].subject
        == "Re: Offer = ?utf-8?q?x=0D=0ABcc=3A_eve=40evil=2Eexample?="
    )


def test_an_ordinary_subject_is_left_as_it_is() -> None:
    email = make_email(subject="Is 2+2 = 4? Quick question (=, ?)")

    mail = drafted_reply(email, make_draft(), settings=SETTINGS)

    assert mail.subject == "Re: Is 2+2 = 4? Quick question (=, ?)"
