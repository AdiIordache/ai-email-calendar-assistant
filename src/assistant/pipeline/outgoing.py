"""Every mail the assistant sends: replies to the sender, and mails to the manager.

Recipients come from two places only: the parsed sender (``email.from_address``, never
Reply-To or an address in the text) and the configured manager. Subjects are one line,
a reply to the sender carries only well-formed message ids (always the other side's: Gmail
replaces the Message-ID of what we send), and ``OutgoingEmail.message_id`` is derived
from the email and the action, so a retried send carries the same idempotency key.

Read ``pipeline.approval_request`` next: it puts the same texts into the request the manager
approves.
"""

from __future__ import annotations

import re
import unicodedata
from enum import StrEnum
from zoneinfo import ZoneInfo

from assistant.config import Settings
from assistant.domain import action_names, ids
from assistant.domain.approval import (
    HOW_TO_ANSWER,
    approval_subject,
    render_approval_request,
    render_manager_notification,
)
from assistant.domain.models import (
    ActionRecord,
    ActionType,
    ApprovalRequest,
    ApprovalStatus,
    Decision,
    Email,
    OutgoingEmail,
    ReplyDraft,
    SlotProposal,
    TemplateId,
)
from assistant.domain.templates import render_template, reply_subject, single_line
from assistant.ports import PermanentError

_ACTION_WORDS = {
    ActionType.CREATE_CALENDAR_EVENT: "create the calendar event",
    ActionType.SEND_DRAFTED_REPLY: "send the reply",
    ActionType.SEND_TEMPLATE_REPLY: "send the reply",
}

# One address: no spaces, separators, brackets, quotes or second "@" (Gmail refuses the
# rest anyway; refusing here keeps the error next to the decision).
_ADDRESS = re.compile(r"[^\s@<>,;:\"()\[\]\\]+@[^\s@<>,;:\"()\[\]\\]+")
# RFC 5322 msg-id with dot-atom-text on both sides of the "@".
_ATOM = r"[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+"
_MESSAGE_ID = re.compile(rf"<{_ATOM}(?:\.{_ATOM})*@{_ATOM}(?:\.{_ATOM})*>")
# "=?" opens an RFC 2047 encoded word, which mail software decodes inside any header, even
# inside angle brackets: text copied from an email could otherwise carry an encoded CR/LF.
_ENCODED_WORD = "=?"
_ZERO_WIDTH_JOINER = "\u200d"  # joins emoji such as family or flag sequences


class NoticeKind(StrEnum):
    """A short mail to the manager about an approval request; the value starts its action name."""

    REMINDER = "approval_reminder"
    EXPIRED = "approval_expired"
    SLOT_TAKEN = "approval_slot_taken"
    OFFER_OUTDATED = "approval_offer_outdated"
    WITHDRAWN = "approval_withdrawn"
    NOT_CARRIED_OUT = "approval_not_carried_out"


def template_reply(
    email: Email, decision: Decision, template: TemplateId, *, settings: Settings
) -> OutgoingEmail:
    """A fixed-text reply to the sender, in the sender's thread, marked as automatic."""
    subject, body = template_text(email, decision, template, settings)
    action = action_names.TEMPLATE_REPLY
    return _reply(email, subject, body, action, auto_submitted=True, settings=settings)


def drafted_reply(email: Email, reply: ReplyDraft, *, settings: Settings) -> OutgoingEmail:
    """The approved model-written reply to the sender, in the sender's thread.

    The model's subject is ignored (a reply in a thread keeps the thread's subject); the
    body is sent as approved, with only its line endings normalised.
    """
    subject, body = draft_text(email, reply)
    action = action_names.DRAFTED_REPLY
    return _reply(email, subject, body, action, auto_submitted=False, settings=settings)


def manager_notification(email: Email, decision: Decision, *, settings: Settings) -> OutgoingEmail:
    """The note telling the manager an urgent email arrived, in a new thread."""
    subject, body = render_manager_notification(email, decision)
    return _to_manager(email, subject, body, action_names.NOTIFY_MANAGER, settings=settings)


def approval_request_mail(
    request: ApprovalRequest,
    email: Email,
    decision: Decision,
    proposal: SlotProposal | None,
    *,
    settings: Settings,
) -> OutgoingEmail:
    """The approval request for the manager, in a new thread, with the token in the subject."""
    subject, body = render_approval_request(
        request, email, decision, proposal, timezone=settings.manager_timezone
    )
    action = action_names.approval_request(request.request_id)
    return _to_manager(email, subject, body, action, settings=settings)


def approval_notice_mail(
    request: ApprovalRequest,
    email: Email,
    kind: NoticeKind,
    actions: list[ActionRecord],
    *,
    asked: Email | None,
    settings: Settings,
) -> OutgoingEmail:
    """A short mail to the manager about an approval request, in the request's own thread, where
    an answer is recognised. ``asked`` is the request mail; without it a new thread starts.
    ``actions`` are listed with their result."""
    parent = asked.rfc822_message_id if asked else None
    subject = asked.subject if asked else approval_subject(request.token, email.subject)
    mail = _to_manager(
        email,
        f"Re: {subject}",
        _notice_text(kind, request, actions, settings),
        action_names.approval_notice(kind.value, request.request_id),
        settings=settings,
    )
    return mail.model_copy(
        update={
            "thread_id": asked.thread_id if asked else None,
            "in_reply_to": parent,
            "references": [parent] if parent else [],
        }
    )


def clarification_mail(
    request: ApprovalRequest, reply: Email, number: int, *, settings: Settings
) -> OutgoingEmail:
    """The ``number``-th question to the manager, whose ``reply`` was neither yes nor no."""
    lines = [
        "I could not read your answer, so nothing was done yet.",
        "Reply with only APPROVE or only REJECT on the first line.",
        f"The request expires on {_expiry(request, settings)}.",
    ]
    action = action_names.approval_clarification(number, request.request_id)
    return _answer_to_manager(request, reply, action, lines, settings)


def late_answer_mail(
    request: ApprovalRequest, reply: Email, *, settings: Settings
) -> OutgoingEmail:
    """The note that the manager's ``reply`` came after the request was closed."""
    closed = request.status if request.status is not ApprovalStatus.PENDING else "closed"
    lines = [
        f"This approval request was already {closed} when your answer arrived.",
        "Your answer changed nothing. If something still has to be done, "
        "please handle the email yourself.",
    ]
    action = action_names.approval_late(request.request_id)
    return _answer_to_manager(request, reply, action, lines, settings)


def _answer_to_manager(
    request: ApprovalRequest, reply: Email, action: str, lines: list[str], settings: Settings
) -> OutgoingEmail:
    """A short mail in the approval thread, where an answer to it is recognised."""
    parent = reply.rfc822_message_id
    subject = single_line(reply.subject)
    return OutgoingEmail(
        to=settings.manager_address,
        subject=subject if subject.casefold().startswith("re:") else f"Re: {subject}",
        body_text="\n".join(lines),
        message_id=_message_id(request.message_id, action, settings),
        thread_id=reply.thread_id,
        in_reply_to=parent,
        references=[parent] if parent else [],
        auto_submitted=True,
    )


def _expiry(request: ApprovalRequest, settings: Settings) -> str:
    expires = request.expires_at.astimezone(ZoneInfo(settings.manager_timezone))
    return f"{expires:%Y-%m-%d %H:%M %Z}"


def _notice_text(
    kind: NoticeKind, request: ApprovalRequest, actions: list[ActionRecord], settings: Settings
) -> str:
    """Fixed words, times and action names only: no text from the email or the model."""
    until = _expiry(request, settings)
    listing = [f"- {_ACTION_WORDS.get(a.type, a.type.value)}: {a.status.value}" for a in actions]
    match kind:
        case NoticeKind.REMINDER:
            lines = [
                "Reminder: this approval request is still waiting for your answer.",
                HOW_TO_ANSWER,
                f"It expires on {until}.",
            ]
        case NoticeKind.EXPIRED:
            lines = [
                f"This approval request expired on {until} without an answer.",
                "Nothing was sent to the sender and nothing was added to your calendar.",
            ]
        case NoticeKind.SLOT_TAKEN:
            lines = [
                "You approved this meeting, but its time can no longer be booked:",
                *[a.detail for a in actions if a.detail],
                "Nothing was added to your calendar and nothing was sent to the sender.",
                "Please answer the sender yourself.",
            ]
        case NoticeKind.OFFER_OUTDATED:
            lines = [
                "You approved this reply, but a time it offers can no longer be used:",
                *[a.detail for a in actions if a.detail],
                "The reply was not sent.",
                "Please answer the sender yourself.",
            ]
        case NoticeKind.WITHDRAWN:
            lines = [
                "This approval request was withdrawn: the assistant could not complete it.",
                "Nothing was sent to the sender and nothing was added to your calendar.",
                "An answer to the request has no effect. Please handle the email yourself.",
            ]
        case NoticeKind.NOT_CARRIED_OUT:
            lines = [
                "The assistant could not carry out everything you approved:",
                *listing,
                "Please handle the email yourself.",
            ]
    return "\n".join(lines)


def _reply(
    email: Email,
    subject: str,
    body: str,
    action: str,
    *,
    auto_submitted: bool,
    settings: Settings,
) -> OutgoingEmail:
    """A mail to the sender of ``email``, in its thread."""
    parent = email.rfc822_message_id if _is_message_id(email.rfc822_message_id) else None
    references = [ref for ref in email.references if _is_message_id(ref)]
    if parent is not None:
        references.append(parent)
    return OutgoingEmail(
        to=sender_address(email),
        subject=subject,
        body_text=body,
        message_id=_message_id(email.message_id, action, settings),
        thread_id=email.thread_id,
        in_reply_to=parent,
        references=list(dict.fromkeys(references)),
        auto_submitted=auto_submitted,
    )


def _to_manager(
    email: Email, subject: str, body: str, action: str, *, settings: Settings
) -> OutgoingEmail:
    """A mail about ``email`` to the manager, in a new thread."""
    manager = settings.manager_address
    if not manager:
        raise PermanentError("no manager address configured (MANAGER_EMAIL or GMAIL_ADDRESS)")
    return OutgoingEmail(
        to=manager,
        subject=_header_text(subject),
        body_text=body,
        message_id=_message_id(email.message_id, action, settings),
        auto_submitted=True,
    )


def template_text(
    email: Email, decision: Decision, template: TemplateId, settings: Settings
) -> tuple[str, str]:
    subject, body = render_template(
        template,
        decision.language,
        sender_name=email.from_name,
        manager_name=settings.manager_name,
        original_subject=email.subject,
    )
    return _header_text(subject), body


def draft_text(email: Email, reply: ReplyDraft) -> tuple[str, str]:
    body = reply.body.replace("\r\n", "\n").replace("\r", "\n")
    return _header_text(reply_subject(email.subject)), _visible(body)


def _visible(text: str) -> str:
    """The text without characters a reader cannot see: control characters, direction
    overrides, zero-width and tag characters. The manager approves what is shown, so
    nothing invisible may travel with it. Line breaks and tabs stay."""
    kept = []
    for char in text:
        category = unicodedata.category(char)
        hidden = (category == "Cc" and char not in "\n\t") or (
            category in ("Cf", "Co", "Cs", "Cn") and char != _ZERO_WIDTH_JOINER
        )
        if not hidden:
            kept.append(char)
    return "".join(kept)


def _header_text(text: str) -> str:
    """Header text that mail software cannot decode into something else (see _ENCODED_WORD).

    Inserting a space cannot form a new "=?", so the result is safe and changing it again
    leaves it as it is.
    """
    return text.replace(_ENCODED_WORD, "= ?")


def sender_address(email: Email) -> str:
    """The parsed sender, the only outside address the system writes to or invites."""
    address = email.from_address
    if not address.isprintable() or _ENCODED_WORD in address or _ADDRESS.fullmatch(address) is None:
        raise PermanentError("the sender address is not a single address that can be answered")
    return address


def _message_id(source_message_id: str, action: str, settings: Settings) -> str:
    """The idempotency key of the mail that ``action`` sends about that message."""
    local, at, domain = settings.gmail_address.rpartition("@")
    try:
        if not (local and at):
            raise ValueError("no local part")
        return ids.outgoing_message_id(source_message_id, action, domain)
    except ValueError as err:
        raise PermanentError("GMAIL_ADDRESS is not an address to build a Message-ID with") from err


def _is_message_id(value: str | None) -> bool:
    """A well-formed id that is safe in In-Reply-To and References."""
    return (
        value is not None
        and _ENCODED_WORD not in value
        and _MESSAGE_ID.fullmatch(value) is not None
    )
