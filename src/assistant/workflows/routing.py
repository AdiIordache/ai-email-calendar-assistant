"""What a mailbox change is: a new email, an answer to an approval request, or nothing.

Pure: the caller looks up the approval request of the message's thread and acts on the
result. A message in an approval thread is never a new email, so a forged approval is
neither obeyed nor classified and answered.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from assistant.domain.approval import contains_token, is_authentic_manager_reply, parse_verdict
from assistant.domain.models import (
    SYS_INBOX,
    SYS_SENT,
    ApprovalRequest,
    ApprovalStatus,
    ApprovalVerdict,
    Email,
    Signals,
)
from assistant.google.gmail import KEY_HEADER
from assistant.mail.parse import strip_quoted_reply

_DRAFT, _CHAT = "DRAFT", "CHAT"  # Gmail system labels


class IgnoreReason(StrEnum):
    OWN_MAIL = "own_mail"  # sent by the assistant itself
    DRAFT = "draft"
    CHAT = "chat"
    NOT_IN_INBOX = "not_in_inbox"
    WRONG_SENDER = "wrong_sender"  # in an approval thread, not from the manager
    UNVERIFIED_SENDER = "unverified_sender"  # claims to be the manager, without proof
    MISSING_TOKEN = "missing_token"  # noqa: S105 (a reason, not a secret)
    AUTOMATIC_REPLY = "automatic_reply"  # the manager's out-of-office reply


@dataclass(frozen=True)
class Ignore:
    reason: IgnoreReason


@dataclass(frozen=True)
class ApprovalReply:
    """The manager's APPROVE or REJECT, for the workflow that waits for it."""

    request_id: str
    verdict: ApprovalVerdict


@dataclass(frozen=True)
class ApprovalReplyUnclear:
    """The manager answered, but neither APPROVE nor REJECT."""

    request_id: str


@dataclass(frozen=True)
class ApprovalReplyLate:
    """The manager answered a request that is already decided or expired."""

    request_id: str


@dataclass(frozen=True)
class NewEmail:
    pass


type Route = Ignore | ApprovalReply | ApprovalReplyUnclear | ApprovalReplyLate | NewEmail


def route(
    email: Email,
    signals: Signals,
    *,
    manager_address: str,
    manager_is_inbox: bool,
    pending: ApprovalRequest | None,
) -> Route:
    """Decide what ``email`` is. ``pending`` is the latest approval request of its thread, in
    whatever status, or None when the thread is not an approval thread."""
    not_incoming = not_incoming_reason(email)
    if not_incoming is not None:
        return Ignore(not_incoming)
    if pending is not None:
        return _answer(
            email,
            signals,
            pending,
            manager_address=manager_address,
            manager_is_inbox=manager_is_inbox,
        )
    if SYS_INBOX not in email.label_ids:
        return Ignore(IgnoreReason.NOT_IN_INBOX)
    return NewEmail()


def not_incoming_reason(email: Email) -> IgnoreReason | None:
    """Why the message is ignored wherever it is, or None: nobody sent it to the assistant."""
    if _DRAFT in email.label_ids:
        return IgnoreReason.DRAFT
    if _CHAT in email.label_ids:
        return IgnoreReason.CHAT
    # Outside mail can copy the header but never has the SENT label; Gmail replaces the
    # Message-ID of sent mail, so that cannot be used.
    if SYS_SENT in email.label_ids and KEY_HEADER.lower() in email.headers:
        return IgnoreReason.OWN_MAIL
    return None


def _answer(
    email: Email,
    signals: Signals,
    request: ApprovalRequest,
    *,
    manager_address: str,
    manager_is_inbox: bool,
) -> Route:
    if not is_authentic_manager_reply(
        email, signals, manager_address=manager_address, manager_is_inbox=manager_is_inbox
    ):
        claims_manager = email.from_address.strip().lower() == manager_address.strip().lower()
        return Ignore(
            IgnoreReason.UNVERIFIED_SENDER if claims_manager else IgnoreReason.WRONG_SENDER
        )
    if not contains_token(email.subject, email.body_text, request.token):
        return Ignore(IgnoreReason.MISSING_TOKEN)
    verdict = parse_verdict(strip_quoted_reply(email.body_text))
    pending = request.status is ApprovalStatus.PENDING
    if pending and verdict is not ApprovalVerdict.UNCLEAR:
        return ApprovalReply(request.request_id, verdict)
    # Every other answer gets a mail back, which an answering machine would answer again.
    if signals.is_auto_submitted:
        return Ignore(IgnoreReason.AUTOMATIC_REPLY)
    if not pending:
        return ApprovalReplyLate(request.request_id)
    return ApprovalReplyUnclear(request.request_id)
