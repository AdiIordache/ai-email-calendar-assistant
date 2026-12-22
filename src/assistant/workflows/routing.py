"""What a mailbox change is: a new email, an answer to an approval request, or nothing.

Pure: the caller looks up the approval request the message answers and acts on the result. An
answer needs two proofs, the request's token and the manager as its sender; the thread is only
the usual way to find the request. A message in an approval thread is never a new email, so a
forged approval is neither obeyed nor classified and answered.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from assistant.domain.approval import (
    APPROVAL_SUBJECT_START,
    URGENT_SUBJECT_START,
    VERDICT_STATUS,
    contains_token,
    is_authentic_manager_reply,
    parse_verdict,
    quotes_subject,
)
from assistant.domain.models import (
    SYS_INBOX,
    SYS_SENT,
    SYS_SPAM,
    ApprovalRequest,
    ApprovalStatus,
    ApprovalVerdict,
    Email,
    Signals,
)
from assistant.mail.quotes import strip_quoted_reply
from assistant.ports import KEY_HEADER

_DRAFT, _CHAT = "DRAFT", "CHAT"  # Gmail system labels


@dataclass(frozen=True)
class Manager:
    """Who answers approval requests. ``is_inbox``: from the monitored inbox itself, which is
    then what proves the sender."""

    address: str
    is_inbox: bool

    def wrote(self, email: Email, signals: Signals) -> bool:
        """Whether ``email`` is proven to come from the manager."""
        return is_authentic_manager_reply(
            email, signals, manager_address=self.address, manager_is_inbox=self.is_inbox
        )


class IgnoreReason(StrEnum):
    """Why a message is no new email and no answer; counted in the ``poll_completed`` log line."""

    OWN_MAIL = "own_mail"  # sent by the assistant itself
    DRAFT = "draft"
    CHAT = "chat"
    NOT_IN_INBOX = "not_in_inbox"
    FILED_AS_SPAM = "filed_as_spam"  # by Gmail itself
    WRONG_SENDER = "wrong_sender"  # in an approval thread, not from the manager
    UNVERIFIED_SENDER = "unverified_sender"  # claims to be the manager, without proof
    MISSING_TOKEN = "missing_token"  # noqa: S105 (a reason, not a secret)
    AUTOMATIC_REPLY = "automatic_reply"  # the manager's out-of-office reply
    ANSWER_TO_NOTICE = "answer_to_notice"  # to mail the assistant sent the manager


@dataclass(frozen=True)
class Ignore:
    """The message starts no workflow and answers no request."""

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
class ApprovalReplyRepeated:
    """The very answer that decided the request, routed again after a crash."""

    request_id: str


@dataclass(frozen=True)
class NewEmail:
    """An email to handle: it gets a workflow of its own."""


type Route = (
    Ignore
    | ApprovalReply
    | ApprovalReplyUnclear
    | ApprovalReplyLate
    | ApprovalReplyRepeated
    | NewEmail
)


class RouteKind(StrEnum):
    """What became of one message; each value is also a counter of ``poller.PollSummary``."""

    STARTED = "started"  # a new email: its workflow runs
    SIGNALLED = "signalled"  # APPROVE or REJECT, handed to the waiting workflow
    UNCLEAR = "unclear"  # the manager was asked again (or often enough)
    LATE = "late"  # an answer to a closed request
    IGNORED = "ignored"


def route(
    email: Email,
    signals: Signals,
    *,
    manager: Manager,
    pending: ApprovalRequest | None,
    in_notice_thread: bool = False,
) -> Route:
    """Decide what ``email`` is. ``pending`` is the approval request it answers, in whatever
    status: the latest of its thread, or the one whose token it carries; None when there is none.
    ``in_notice_thread``: the assistant opened the thread with another mail to the manager."""
    not_incoming = not_incoming_reason(email)
    if not_incoming is not None:
        return Ignore(not_incoming)
    if pending is not None:
        return _answer(email, signals, pending, manager)
    if SYS_INBOX not in email.label_ids:
        spam = SYS_SPAM in email.label_ids
        return Ignore(IgnoreReason.FILED_AS_SPAM if spam else IgnoreReason.NOT_IN_INBOX)
    # The answer quotes the subject, so it would be urgent again and cause the next notice: a
    # machine that answers every mail, or a bounce, would keep that going for ever.
    if in_notice_thread or _answers_a_notice(email, signals, manager):
        return Ignore(IgnoreReason.ANSWER_TO_NOTICE)
    return NewEmail()


def _answers_a_notice(email: Email, signals: Signals, manager: Manager) -> bool:
    """Whether the manager's mail system answered the assistant in a new thread. Only for
    proven manager mail: the subject alone would let anyone hide an email. A clear verdict that
    belongs to no known request stays a new email that somebody sees."""
    about_notice = quotes_subject(email.subject, URGENT_SUBJECT_START)
    if not about_notice and not quotes_subject(email.subject, APPROVAL_SUBJECT_START):
        return False
    if not manager.wrote(email, signals):
        return False
    verdict = parse_verdict(strip_quoted_reply(email.body_text))
    return about_notice or verdict is ApprovalVerdict.UNCLEAR


def decided_by(request: ApprovalRequest, email: Email) -> bool:
    """Whether ``email`` is the answer that closed the request: the run records the time of
    that answer with the decision."""
    verdict = parse_verdict(strip_quoted_reply(email.body_text))
    return request.decided_at == email.date and VERDICT_STATUS.get(verdict) is request.status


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


def _answer(email: Email, signals: Signals, request: ApprovalRequest, manager: Manager) -> Route:
    """What a message about ``request`` is, once both proofs were checked: never a new email."""
    if not manager.wrote(email, signals):
        claims_manager = email.from_address.strip().lower() == manager.address.strip().lower()
        return Ignore(
            IgnoreReason.UNVERIFIED_SENDER if claims_manager else IgnoreReason.WRONG_SENDER
        )
    if not contains_token(email.subject, email.body_text, request.token):
        return Ignore(IgnoreReason.MISSING_TOKEN)
    verdict = parse_verdict(strip_quoted_reply(email.body_text))
    pending = request.status is ApprovalStatus.PENDING
    if pending and verdict is not ApprovalVerdict.UNCLEAR:
        return ApprovalReply(request.request_id, verdict)
    if decided_by(request, email):
        return ApprovalReplyRepeated(request.request_id)
    # Every other answer gets a mail back, which an answering machine would answer again.
    if signals.is_auto_submitted:
        return Ignore(IgnoreReason.AUTOMATIC_REPLY)
    if not pending:
        return ApprovalReplyLate(request.request_id)
    return ApprovalReplyUnclear(request.request_id)
