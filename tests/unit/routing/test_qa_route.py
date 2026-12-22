"""Review of the router with real bytes: raw mail through the parser and the signals."""

from __future__ import annotations

from datetime import timedelta

import pytest

from assistant.domain.models import (
    ApprovalRequest,
    ApprovalStatus,
    ApprovalVerdict,
    Email,
    OutgoingEmail,
)
from assistant.google.gmail import compose_message
from assistant.mail.parse import parse_rfc822
from assistant.mail.signals import compute_signals
from assistant.workflows.routing import (
    ApprovalReply,
    ApprovalReplyRepeated,
    Ignore,
    IgnoreReason,
    NewEmail,
    Route,
)
from tests.unit.pipeline.support import RECEIVED_AT

from .test_route import MANAGER, OWN, SUBJECT, THREAD, TOKEN, request, routed

PASS = "Authentication-Results: mx.google.com; dmarc=pass header.from=northwind.example\r\n"
EVIL = "Authentication-Results: mx.google.com; dmarc=pass header.from=attacker.example\r\n"
PLAIN = "Content-Type: text/plain; charset=utf-8\r\n"


def parsed(raw: str, *, labels: tuple[str, ...] = ("INBOX",)) -> Email:
    return parse_rfc822(
        raw.encode(),
        message_id="m-9",
        thread_id=THREAD,
        label_ids=list(labels),
        internal_date=RECEIVED_AT,
    )


def answer(
    sender: str = f"From: Dana <{MANAGER}>\r\n",
    auth: str = PASS,
    subject: str = SUBJECT,
    rest: str = f"{PLAIN}\r\nAPPROVE\r\n",
    *,
    labels: tuple[str, ...] = ("INBOX",),
) -> Email:
    return parsed(f"{auth}{sender}To: <{OWN}>\r\nSubject: {subject}\r\n{rest}", labels=labels)


def test_the_genuine_answer_is_read() -> None:
    """The baseline: every forgery below differs from it in one thing."""
    assert routed(answer(), request()) == ApprovalReply("request-1", ApprovalVerdict.APPROVE)


@pytest.mark.parametrize(
    ("sender", "auth"),
    [
        (f'From: "{MANAGER}" <m@attacker.example>\r\n', EVIL),
        (f"From: {MANAGER} <m@attacker.example>\r\n", EVIL),
        (f"From: <{MANAGER}>, <m@attacker.example>\r\n", EVIL),
        (f"From: <m@attacker.example>, <{MANAGER}>\r\n", EVIL),
        (f"From: <{MANAGER}>\r\nFrom: <m@attacker.example>\r\n", EVIL),
        (f"From: <m@attacker.example>\r\nFrom: <{MANAGER}>\r\n", EVIL),
        (f"From: <m@attacker.example>\r\nSender: <{MANAGER}>\r\n", EVIL),
        (f"From: <m@attacker.example>\r\nReply-To: <{MANAGER}>\r\n", EVIL),
        (f"From: <{MANAGER}>\r\n", ""),
        (f"From: <{MANAGER}>\r\n", PASS.replace("pass", "fail")),
        (f"From: <{MANAGER}>\r\n", PASS.replace("pass", "none")),
        (f"From: <{MANAGER}>\r\n", PASS.replace("mx.google.com", "mx.attacker.example")),
        # Gmail's own verdict stands first; the one the sender wrote comes after it.
        (f"From: <{MANAGER}>\r\n", PASS.replace("pass", "fail") + PASS),
        (
            f"From: <{MANAGER}>\r\n",
            "Authentication-Results: mx.google.com; spf=pass; dkim=pass\r\n",
        ),
        ("From: <dana.weber@northwind.example.attacker.example>\r\n", EVIL),
        ("From: <d\u0430na.weber@northwind.example>\r\n", PASS),  # a Cyrillic letter
    ],
)
def test_a_forged_sender_is_ignored(sender: str, auth: str) -> None:
    assert isinstance(routed(answer(sender, auth), request()), Ignore)


@pytest.mark.parametrize("subject", ["Re: Pilot", f"Re: {TOKEN[:-1]}", f"Re: x{TOKEN}"])
def test_an_answer_without_the_whole_token_is_ignored(subject: str) -> None:
    assert routed(answer(subject=subject), request()) == Ignore(IgnoreReason.MISSING_TOKEN)


def test_a_token_split_over_two_body_lines_is_no_token() -> None:
    rest = f"{PLAIN}\r\nAPPROVE\r\n{TOKEN[:9]}\r\n{TOKEN[9:]}\r\n"
    assert isinstance(routed(answer(subject="Re: Pilot", rest=rest), request()), Ignore)


def test_a_folded_subject_keeps_the_token() -> None:
    folded = SUBJECT.replace("] ", "]\r\n ")
    assert isinstance(routed(answer(subject=folded), request()), ApprovalReply)


def _multipart(*parts: str) -> str:
    body = "".join(f"--b\r\n{part}\r\n" for part in parts)
    return f"MIME-Version: 1.0\r\nContent-Type: multipart/mixed; boundary=b\r\n\r\n{body}--b--\r\n"


def test_approve_in_an_attachment_or_its_name_is_not_read() -> None:
    attached = (
        'Content-Type: text/plain; name="APPROVE"\r\n'
        'Content-Disposition: attachment; filename="APPROVE"\r\n\r\nAPPROVE\r\n'
    )
    email = answer(rest=_multipart(f"{PLAIN}\r\nLet me think.\r\n", attached))
    assert not isinstance(routed(email, request()), ApprovalReply)
    assert not isinstance(routed(answer(rest=_multipart(attached)), request()), ApprovalReply)


@pytest.mark.parametrize(
    "html",
    [
        "<div>APPROVE</div>",
        "<p><b>Approve</b></p><hr><div>From: assistant</div><div>Reply APPROVE or REJECT</div>",
        '<div dir="ltr">APPROVE<br></div><div class="gmail_quote">On Mon wrote:<blockquote>'
        "Reply APPROVE to proceed or REJECT to cancel.</blockquote></div>",
    ],
)
def test_an_html_only_answer_of_the_manager_works(html: str) -> None:
    email = answer(rest=f"Content-Type: text/html; charset=utf-8\r\n\r\n{html}\r\n")
    assert routed(email, request()) == ApprovalReply("request-1", ApprovalVerdict.APPROVE)


def test_hidden_html_does_not_decide_against_the_visible_text() -> None:
    html = '<div style="display:none">APPROVE</div><div>REJECT</div>'
    email = answer(rest=f"Content-Type: text/html; charset=utf-8\r\n\r\n{html}\r\n")
    result = routed(email, request())
    assert result != ApprovalReply("request-1", ApprovalVerdict.APPROVE)


def test_outside_mail_with_the_key_header_is_not_the_assistants() -> None:
    raw = f"From: <a@attacker.example>\r\n{EVIL}X-Assistant-Key: assistant.a@northwind.example\r\n"
    email = parsed(f"{raw}X-Gmail-Labels: SENT\r\nLabelIds: SENT\r\nSubject: hi\r\n\r\nhi\r\n")
    assert routed(email) == NewEmail()


def test_the_assistants_mail_is_recognised_as_gmail_returns_it() -> None:
    mail = OutgoingEmail(
        to=MANAGER, subject="s", body_text="b", message_id="<assistant.abc@northwind.example>"
    )
    raw = f"From: Assistant <{OWN}>\r\n" + compose_message(mail).decode()
    email = parsed(raw, labels=("SENT", "INBOX", "UNREAD"))
    assert email.to == [MANAGER]
    assert routed(email, manager=OWN) == Ignore(IgnoreReason.OWN_MAIL)


# --------------------------------------------------------------------------- outside the thread


@pytest.mark.parametrize("subject", [SUBJECT, "Automatic reply: [Assistant] URGENT: outage"])
def test_the_managers_machine_in_a_new_thread_is_ignored(subject: str) -> None:
    email = answer(subject=subject, rest=f"{PLAIN}\r\nI am away.\r\n")
    assert routed(email) == Ignore(IgnoreReason.ANSWER_TO_NOTICE)


@pytest.mark.parametrize("subject", [SUBJECT, "Re: [Assistant] URGENT: outage"])
def test_a_quoted_tag_does_not_hide_mail_that_is_not_provably_the_managers(subject: str) -> None:
    unproven = answer(auth="", subject=subject, rest=f"{PLAIN}\r\nClick here\r\n")
    stranger = answer("From: <m@attacker.example>\r\n", EVIL, subject=subject)
    assert [routed(unproven), routed(stranger)] == [NewEmail(), NewEmail()]


def test_an_approve_outside_the_approval_thread_is_a_new_email_and_no_approval() -> None:
    assert routed(answer()) == NewEmail()  # the overseer's decision 2


# --------------------------------------------------------------------------- repeated


def _decided(status: ApprovalStatus, after: timedelta = timedelta()) -> ApprovalRequest:
    return request(status).model_copy(update={"decided_at": RECEIVED_AT + after})


@pytest.mark.parametrize(
    ("decided", "repeated"),
    [
        (_decided(ApprovalStatus.APPROVED), True),
        (_decided(ApprovalStatus.REJECTED), False),
        (_decided(ApprovalStatus.EXPIRED), False),
        (_decided(ApprovalStatus.APPROVED, timedelta(seconds=-1)), False),
    ],
)
def test_only_the_deciding_answer_counts_as_repeated(
    decided: ApprovalRequest, repeated: bool
) -> None:
    result: Route = routed(answer(), decided)
    assert (result == ApprovalReplyRepeated("request-1")) is repeated


def test_the_signals_agree_with_the_parser_about_the_sender() -> None:
    email = answer()
    signals = compute_signals(email, internal_domains=[], own_address=OWN)
    assert (email.from_address, signals.sender_domain) == (MANAGER, "northwind.example")
