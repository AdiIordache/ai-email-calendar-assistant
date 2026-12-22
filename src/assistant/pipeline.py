"""The decision pipeline: one parsed email in, what should happen out.

Composes the parts (signals, prompts, guardrails, policy, templates, approval
text, ids, time resolution, slot finder) into the functions that both the workflow
activities and the offline eval runner call, so the eval measures the same logic that
runs in production. The only side effects are the model call and the calendar read;
everything that leaves the system is built here, so recipients and headers are decided
by code in one place.
"""

from __future__ import annotations

import json
import re
import unicodedata
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field

from assistant.config import SchedulingConfig, Settings
from assistant.domain import action_names, ids
from assistant.domain.approval import (
    approval_subject,
    render_approval_request,
    render_manager_notification,
)
from assistant.domain.guardrails import (
    AUTO_SUBMITTED,
    BULK,
    DMARC_FAIL,
    FROM_SELF,
    NOREPLY,
    RATE_LIMITED,
    REPLY_TO_MISMATCH,
    SUSPICIOUS_LINK,
    apply_guardrails,
)
from assistant.domain.models import (
    NEEDS_REVIEW_LABEL,
    Action,
    ActionPlan,
    ActionRecord,
    ActionType,
    ApprovalRequest,
    AuditEntry,
    BusyEvent,
    CalendarEvent,
    Classification,
    Decision,
    DraftPurpose,
    Email,
    Link,
    MeetingDetails,
    ModelUsage,
    Outcome,
    OutgoingEmail,
    ReplyDraft,
    Signals,
    SlotProposal,
    SlotStatus,
    TemplateId,
    TimeSlot,
)
from assistant.domain.policy import build_plan, causes_notice, label_names, refine_meeting_plan
from assistant.domain.templates import render_template, reply_subject, single_line
from assistant.llm.prompts import (
    build_classify_request,
    build_draft_request,
    parse_classification,
    parse_draft,
)
from assistant.mail.signals import compute_signals
from assistant.ports import KEY_HEADER, CalendarPort, LLMClient, PermanentError
from assistant.scheduling.slots import propose_slot, search_window
from assistant.scheduling.times import resolve_proposed_times

NO_MEETING_DETAILS_NOTE = "no meeting details were extracted from the email"
HELD_TIME_NOTE = "another meeting that waits for your approval holds a requested time"
EVENT_SUMMARY_CHARS = 120
EVENT_LOCATION_CHARS = 200
AUDIT_TEXT_CHARS = 500

# Why a reply was held back, as the audit entry and the dashboard show it: fixed phrases only,
# never text from the email or a provider.
AUTO_REPLY_LIMIT_REACHED = "automatic reply limit reached"
ONE_AUTO_REPLY_PER_THREAD = "one automatic reply per thread"
NOTICE_LIMIT_REACHED = "urgent notice limit reached"
NO_NOTICE_FOR_AUTOMATIC_MAIL = "no urgent notice for automatic mail"
SENDER_ADDRESS_TOO_LONG = "the sender's address is too long"
APPROVED_TIME_TAKEN = "the approved time is no longer free"
OFFERED_TIME_TAKEN = "an offered time is no longer free"
FILED_BY_GMAIL = "Gmail had already filed it as spam"
REQUEST_WITHDRAWN = "the approval request was withdrawn"
_UNCERTAIN = "the classification is uncertain"
_BLOCK_PHRASES = {
    SUSPICIOUS_LINK: "suspicious link",
    DMARC_FAIL: "sender not authenticated (DMARC)",
    REPLY_TO_MISMATCH: "answers would go to another domain (Reply-To)",
    BULK: "bulk mail",
    AUTO_SUBMITTED: "automatic mail",
    NOREPLY: "no-reply sender",
    FROM_SELF: "sent by the assistant's own address",
    RATE_LIMITED: AUTO_REPLY_LIMIT_REACHED,
}

# The only headers any step reads. mail.signals needs Gmail's authentication results, the
# bulk-mail and the auto-reply headers; workflows.routing needs the idempotency key.
KEPT_HEADERS = frozenset(
    {
        "authentication-results",
        "auto-submitted",
        "list-id",
        "list-unsubscribe",
        "precedence",
        "x-auto-response-suppress",
        "x-autoreply",
        "x-autorespond",
        KEY_HEADER.lower(),
    }
)
_ACTION_WORDS = {
    ActionType.CREATE_CALENDAR_EVENT: "create the calendar event",
    ActionType.SEND_DRAFTED_REPLY: "send the reply",
    ActionType.SEND_TEMPLATE_REPLY: "send the reply",
}

BODY_CUT_MARKER = "\n[the rest of this message was cut by the assistant]"
# Bounds for the trimmed copy; together they keep it far below Temporal's payload limit.
_HEADER_CHARS = 2000  # per kept header, all its instances together
# The receiving server's own Authentication-Results grows with the number of signatures the
# sender adds, and the DMARC result comes last, so it gets more room than any other header.
_AUTH_RESULTS_CHARS = 32000
_SUBJECT_CHARS = 1000
_NAME_CHARS = 200  # display name, each attachment name
_URL_CHARS = 1000
_LINK_TEXT_CHARS = 200
_MAX_LATE_SUSPICIOUS_LINKS = 10  # flagged links kept beyond max_links
_MAX_ATTACHMENTS = 20
_MAX_RECIPIENTS = 20  # each of To and Cc
_ADDRESS_CHARS = 254  # the longest address SMTP can deliver to (RFC 5321)
_MAX_REFERENCES = 10
_MESSAGE_ID_CHARS = 250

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

# --------------------------------------------------------------------------- results


class Classified(BaseModel):
    """The model's classification of one email and what the call cost."""

    classification: Classification
    usage: ModelUsage


class Decided(BaseModel):
    """The decision after guardrails, the action plan, and the slot found for a meeting."""

    decision: Decision
    plan: ActionPlan
    proposal: SlotProposal | None = None  # only for meeting requests that reach the slot finder
    held_back: list[str] = Field(default_factory=list)  # why a reply that was due is not planned


class Drafted(BaseModel):
    """A model-written reply, shown to the manager before anything is sent."""

    draft: ReplyDraft
    usage: ModelUsage


class NoticeKind(StrEnum):
    """A short mail to the manager about an approval request; the value starts its action name."""

    REMINDER = "approval_reminder"
    EXPIRED = "approval_expired"
    SLOT_TAKEN = "approval_slot_taken"
    OFFER_OUTDATED = "approval_offer_outdated"
    WITHDRAWN = "approval_withdrawn"
    NOT_CARRIED_OUT = "approval_not_carried_out"


# --------------------------------------------------------------------------- model calls


async def classify(
    email: Email, signals: Signals, *, llm: LLMClient, settings: Settings
) -> Classified:
    """Model call 1. Errors from the model propagate unchanged (the caller retries)."""
    with _dates_in_range():
        request = build_classify_request(
            email,
            signals,
            manager_name=settings.manager_name,
            manager_timezone=settings.manager_timezone,
            working_hours=(settings.working_hours_start, settings.working_hours_end),
        )
    response = await llm.complete(request)
    return Classified(classification=parse_classification(response), usage=response.usage)


async def decide(
    email: Email,
    signals: Signals,
    classification: Classification,
    *,
    recently_auto_replied: bool,
    calendar: CalendarPort,
    now: datetime,
    settings: Settings,
    auto_reply_block: str = AUTO_REPLY_LIMIT_REACHED,
    held: Sequence[TimeSlot] = (),
) -> Decided:
    """Guardrails, then policy; for a meeting the plan still books, the slot search.

    ``recently_auto_replied`` means the sender gets no automatic reply now;
    ``auto_reply_block`` is the phrase that says why. ``held`` are times other meetings that
    wait for approval would take: they count as busy.

    The calendar is read once, and only when the plan still holds meeting actions (a
    blocked meeting request is handed to the manager without them). Calendar errors
    propagate unchanged; a naive ``now`` is refused before anything is read.
    """
    _require_aware(now, "now")
    decision = apply_guardrails(
        classification, signals, recently_auto_replied=recently_auto_replied
    )
    plan = build_plan(decision, signals, settings.policy())
    held_back = _held_back(decision, plan, signals, auto_reply_block, settings)
    if decision.urgent and not causes_notice(signals):
        held_back.append(NO_NOTICE_FOR_AUTOMATIC_MAIL)
    if not _books_a_meeting(plan):
        return Decided(decision=decision, plan=plan, held_back=held_back)
    proposal = await _find_slot(
        email,
        decision.meeting,
        held,
        calendar=calendar,
        now=now,
        config=settings.scheduling(),
    )
    return Decided(
        decision=decision,
        plan=refine_meeting_plan(plan, proposal),
        proposal=proposal,
        held_back=held_back,
    )


def _held_back(
    decision: Decision,
    plan: ActionPlan,
    signals: Signals,
    auto_reply_block: str,
    settings: Settings,
) -> list[str]:
    """Why the plan lacks a reply that the policy would otherwise hold; empty when it lacks none."""
    unblocked = decision.model_copy(
        update={"replies_blocked": False, "block_reasons": [], "needs_review": False}
    )
    if _has_reply(plan) or not _has_reply(build_plan(unblocked, signals, settings.policy())):
        return []
    phrases = _BLOCK_PHRASES | {RATE_LIMITED: auto_reply_block}
    reasons = [phrases[reason] for reason in decision.block_reasons if reason in phrases]
    return [*reasons, _UNCERTAIN] if decision.needs_review else reasons


def _has_reply(plan: ActionPlan) -> bool:
    kinds = (ActionType.SEND_TEMPLATE_REPLY, ActionType.SEND_DRAFTED_REPLY)
    return any(action.type in kinds for action in plan.actions)


def _books_a_meeting(plan: ActionPlan) -> bool:
    """Whether the plan holds the meeting actions the slot search refines (see policy)."""
    return any(
        action.type is ActionType.CREATE_CALENDAR_EVENT
        or action.draft_purpose is DraftPurpose.MEETING_CONFIRM
        for action in plan.actions
    )


async def _find_slot(
    email: Email,
    meeting: MeetingDetails | None,
    held: Sequence[TimeSlot],
    *,
    calendar: CalendarPort,
    now: datetime,
    config: SchedulingConfig,
) -> SlotProposal:
    """The slot proposal; its notes start with those from reading the proposed times.

    A meeting request without meeting details is treated as one without a usable time:
    the reply asks the sender for times rather than booking anything.
    """
    _require_aware(email.date, "the email date")
    candidates: list[TimeSlot] = []
    notes = [NO_MEETING_DETAILS_NOTE]
    with _dates_in_range():
        if meeting is not None:
            candidates, notes = resolve_proposed_times(
                meeting, email_date=email.date, config=config
            )
        start, end = search_window(candidates, now=now, config=config)
    busy = await calendar.list_events(start, end)
    waiting = [BusyEvent(start=slot.start, end=slot.end) for slot in held]
    with _dates_in_range():
        proposal = propose_slot(candidates, [*busy, *waiting], now=now, config=config)
        if waiting and propose_slot(candidates, busy, now=now, config=config).slot != proposal.slot:
            # The manager's calendar shows nothing at that time, so the request has to say why.
            notes = [*notes, HELD_TIME_NOTE]
    return proposal.model_copy(update={"notes": [*notes, *proposal.notes]})


async def slot_problem(
    slots: list[TimeSlot], *, calendar: CalendarPort, now: datetime, settings: Settings
) -> str | None:
    """Why the first unusable one of ``slots`` cannot be used any more (over, taken, outside
    the working hours), or None when all are free: the slot search's own rules, on a fresh
    look at the calendar. Fixed words and times only."""
    config = settings.scheduling()
    start, end = search_window(slots, now=now, config=config)
    busy = await calendar.list_events(start, end)
    for slot in slots:
        proposal = propose_slot([slot], busy, now=now, config=config)
        if proposal.status is not SlotStatus.PROPOSED_FREE:
            return proposal.notes[0]
    return None


async def draft(
    email: Email,
    decision: Decision,
    purpose: DraftPurpose,
    proposal: SlotProposal | None,
    *,
    llm: LLMClient,
    settings: Settings,
) -> Drafted:
    """Model call 2, only for an approval-gated reply. Errors propagate unchanged."""
    with _dates_in_range():
        request = build_draft_request(
            email,
            decision,
            purpose,
            proposal=proposal,
            manager_name=settings.manager_name,
            manager_timezone=settings.manager_timezone,
        )
    response = await llm.complete(request)
    return Drafted(draft=parse_draft(response), usage=response.usage)


# --------------------------------------------------------------------------- outgoing mail
#
# Recipients come from two places only: the parsed sender (``email.from_address``, never
# Reply-To or an address in the text) and the configured manager. Subjects are one line,
# reply headers carry only well-formed message ids (always the other side's: Gmail
# replaces the Message-ID of what we send), and ``OutgoingEmail.message_id`` is derived
# from the email and the action, so a retried send carries the same idempotency key.


def template_reply(
    email: Email, decision: Decision, template: TemplateId, *, settings: Settings
) -> OutgoingEmail:
    """A fixed-text reply to the sender, in the sender's thread, marked as automatic."""
    subject, body = _template_text(email, decision, template, settings)
    action = action_names.TEMPLATE_REPLY
    return _reply(email, subject, body, action, auto_submitted=True, settings=settings)


def drafted_reply(email: Email, reply: ReplyDraft, *, settings: Settings) -> OutgoingEmail:
    """The approved model-written reply to the sender, in the sender's thread.

    The model's subject is ignored (a reply in a thread keeps the thread's subject); the
    body is sent as approved, with only its line endings normalised.
    """
    subject, body = _draft_text(email, reply)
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


def approval_notice(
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


def _notice_text(
    kind: NoticeKind, request: ApprovalRequest, actions: list[ActionRecord], settings: Settings
) -> str:
    """Fixed words, times and action names only: no text from the email or the model."""
    expires = request.expires_at.astimezone(ZoneInfo(settings.manager_timezone))
    until = f"{expires:%Y-%m-%d %H:%M %Z}"
    listing = [f"- {_ACTION_WORDS.get(a.type, a.type.value)}: {a.status.value}" for a in actions]
    match kind:
        case NoticeKind.REMINDER:
            lines = [
                "Reminder: this approval request is still waiting for your answer.",
                "Reply APPROVE to proceed or REJECT to cancel.",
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
        to=_sender(email),
        subject=subject,
        body_text=body,
        message_id=_message_id(email, action, settings),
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
        message_id=_message_id(email, action, settings),
        auto_submitted=True,
    )


def _template_text(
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


def _draft_text(email: Email, reply: ReplyDraft) -> tuple[str, str]:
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


def _sender(email: Email) -> str:
    """The parsed sender, the only outside address the system writes to or invites."""
    address = email.from_address
    if not address.isprintable() or _ENCODED_WORD in address or _ADDRESS.fullmatch(address) is None:
        raise PermanentError("the sender address is not a single address that can be answered")
    return address


def _message_id(email: Email, action: str, settings: Settings) -> str:
    """The idempotency key of the mail that ``action`` sends about ``email``."""
    local, at, domain = settings.gmail_address.rpartition("@")
    try:
        if not (local and at):
            raise ValueError("no local part")
        return ids.outgoing_message_id(email.message_id, action, domain)
    except ValueError as err:
        raise PermanentError("GMAIL_ADDRESS is not an address to build a Message-ID with") from err


def _is_message_id(value: str | None) -> bool:
    """A well-formed id that is safe in In-Reply-To and References."""
    return (
        value is not None
        and _ENCODED_WORD not in value
        and _MESSAGE_ID.fullmatch(value) is not None
    )


# --------------------------------------------------------------------------- approval


def calendar_event(
    email: Email, decision: Decision, slot: TimeSlot, *, settings: Settings
) -> CalendarEvent:
    """The event to create for ``slot``, inviting the sender and nobody else.

    The id is derived from the message and the slot's start in UTC: a retry of the same
    slot gets the same id (Calendar answers 409, which counts as success), while a slot
    proposed again after a conflict gets a new one.
    """
    _require_aware(slot.start, "the slot start")
    _require_aware(slot.end, "the slot end")
    meeting = decision.meeting
    key = json.dumps([email.message_id, slot.start.astimezone(UTC).isoformat()])
    topic = _one_line(meeting.topic if meeting else "", EVENT_SUMMARY_CHARS)
    location = _one_line(meeting.location or "" if meeting else "", EVENT_LOCATION_CHARS)
    return CalendarEvent(
        event_id=ids.calendar_event_id(key),
        summary=topic or _one_line(email.subject, EVENT_SUMMARY_CHARS) or "Meeting",
        start=slot.start,
        end=slot.end,
        timezone=settings.manager_timezone,
        attendees=[_sender(email)],
        location=location or None,
    )


def build_approval_request(
    email: Email,
    decided: Decided,
    drafted: Drafted | None,
    *,
    request_id: str,
    token: str,
    workflow_id: str,
    now: datetime,
    settings: Settings,
) -> ApprovalRequest:
    """The request for the plan's gated actions, holding exactly what will be done.

    The reply text is the text that will be sent (the reply subject, not the model's;
    for a gated template, the rendered template), and the event is the one that will be
    created. PermanentError when there is nothing to approve or a piece is missing.
    """
    _require_aware(now, "now")
    gated = decided.plan.gated()
    if not gated:
        raise PermanentError("the plan has nothing that needs approval")
    try:
        expires_at = now + timedelta(hours=settings.approval_expiry_hours)
    except (OverflowError, ValueError) as err:
        raise PermanentError("APPROVAL_EXPIRY_HOURS is not a usable duration") from err
    subject, body = _gated_reply_text(email, decided, drafted, gated, settings)
    return ApprovalRequest(
        request_id=request_id,
        token=token,
        message_id=email.message_id,
        workflow_id=workflow_id,
        summary=decided.decision.summary,
        actions=gated,
        draft_subject=subject,
        draft_body=body,
        event=_gated_event(email, decided, gated, settings),
        created_at=now,
        expires_at=expires_at,
    )


def _gated_reply_text(
    email: Email,
    decided: Decided,
    drafted: Drafted | None,
    gated: list[Action],
    settings: Settings,
) -> tuple[str | None, str | None]:
    """The (subject, body) of the reply the plan gates; (None, None) when it gates none."""
    for action in gated:
        if action.type is ActionType.SEND_DRAFTED_REPLY:
            if drafted is None:
                raise PermanentError("the plan sends a drafted reply but no draft was written")
            return _draft_text(email, drafted.draft)
        if action.type is ActionType.SEND_TEMPLATE_REPLY and action.template is not None:
            return _template_text(email, decided.decision, action.template, settings)
    return None, None


def _gated_event(
    email: Email, decided: Decided, gated: list[Action], settings: Settings
) -> CalendarEvent | None:
    """The event the plan creates, or None when it creates none."""
    if all(action.type is not ActionType.CREATE_CALENDAR_EVENT for action in gated):
        return None
    slot = decided.proposal.slot if decided.proposal else None
    if slot is None:
        raise PermanentError("the plan creates a calendar event but no free slot was found")
    return calendar_event(email, decided.decision, slot, settings=settings)


# --------------------------------------------------------------------------- audit


class AuditInput(BaseModel):
    """What is known about the message when its audit entry is written."""

    message_id: str
    email: Email | None = None  # None when it could not be read
    decided: Decided | None = None
    actions: list[ActionRecord] = Field(default_factory=list)
    usage: list[ModelUsage] = Field(default_factory=list)
    outcome: Outcome
    error: str | None = None
    note: str | None = None  # the summary of a message that never got a decision
    marked: bool = False  # the failure path applied the NeedsReview label
    held_back: list[str] = Field(default_factory=list)  # reasons found after the decision
    retried_steps: list[str] = Field(default_factory=list)  # steps that needed a second budget


def audit_entry(
    run: AuditInput, *, now: datetime, received_at: datetime | None = None
) -> AuditEntry:
    """The audit record of one message. Never holds body text; the error and the summary are
    single, capped lines. ``received_at`` replaces the email's own date."""
    _require_aware(now, "now")
    decided = run.decided
    decision = decided.decision if decided else None
    email = run.email or Email(message_id=run.message_id, thread_id="", from_address="", date=now)
    labels = _audit_labels(decided) if decided else []
    if run.marked and NEEDS_REVIEW_LABEL not in labels:
        labels.append(NEEDS_REVIEW_LABEL)
    summary = decision.summary if decision else ""
    held_back = [*(decided.held_back if decided else []), *run.held_back]
    return AuditEntry(
        message_id=run.message_id,
        thread_id=email.thread_id,
        workflow_id=ids.workflow_id(run.message_id),
        from_address=email.from_address,
        subject=email.subject,
        received_at=received_at or email.date,
        labels=labels,
        urgent=decision.urgent if decision else False,
        actions=_with_overrides(run.actions, decision),
        outcome=run.outcome,
        model_usage=run.usage,
        summary=_one_line(summary if run.note is None else run.note, AUDIT_TEXT_CHARS),
        error=None if run.error is None else _one_line(run.error, AUDIT_TEXT_CHARS),
        block_reasons=list(dict.fromkeys(held_back)),
        retried_steps=run.retried_steps,
        updated_at=now,
    )


def plan_needs_review(plan: ActionPlan) -> bool:
    """Whether the plan itself hands the message to the manager, by the NeedsReview label."""
    # Label names may carry the configured prefix, so match on the ending.
    labels = [label for action in plan.actions for label in action.add_labels]
    return any(label.endswith(NEEDS_REVIEW_LABEL) for label in labels)


def _with_overrides(actions: list[ActionRecord], decision: Decision | None) -> list[ActionRecord]:
    """The actions, where the detail of the first also says what the guardrails changed in the
    model's answer: the first action of every plan files the message, by its label or as spam."""
    if decision is None or not decision.overrides or not actions:
        return actions
    first, *others = actions
    words = [first.detail] if first.detail else []
    detail = "; ".join([*words, *decision.overrides])
    return [first.model_copy(update={"detail": detail}), *others]


def _audit_labels(decided: Decided) -> list[str]:
    """The label names the plan applies, without the prefix. NeedsReview is read from the
    plan: the policy also adds it when it hands a message to the manager, and never to spam."""
    needs_review = plan_needs_review(decided.plan)
    return label_names(decided.decision.model_copy(update={"needs_review": needs_review}))


# --------------------------------------------------------------------------- trimmed copy


def trim_email(email: Email, *, body_chars: int = 20000, max_links: int = 50) -> Email:
    """The bounded copy of ``email`` that travels through workflow history.

    The body is cut to ``body_chars`` (marker included), lists and sender-written fields
    are capped (links the signals flag outlive the link cap, within a bound), and only
    ``KEPT_HEADERS`` stay. The sender and Reply-To are never altered: replies and the
    reply-to check depend on their exact value. Trimming a trimmed copy changes nothing.
    """
    if body_chars <= len(BODY_CUT_MARKER) or max_links < 0:
        raise ValueError("the body budget must exceed the marker and max_links be >= 0")
    body = email.body_text
    if len(body) > body_chars:
        body = body[: body_chars - len(BODY_CUT_MARKER)] + BODY_CUT_MARKER
    message_id = email.rfc822_message_id
    return email.model_copy(
        update={
            "rfc822_message_id": message_id
            if message_id is None or len(message_id) <= _MESSAGE_ID_CHARS
            else None,
            "references": _trimmed_references(email.references),
            "from_name": None if email.from_name is None else email.from_name[:_NAME_CHARS],
            "to": _trimmed_addresses(email.to),
            "cc": _trimmed_addresses(email.cc),
            "subject": email.subject[:_SUBJECT_CHARS],
            "body_text": body,
            "links": _trimmed_links(email, max_links),
            "attachment_names": [
                name[:_NAME_CHARS] for name in email.attachment_names[:_MAX_ATTACHMENTS]
            ],
            "headers": {
                name: _trimmed_header(name, value)
                for name, value in email.headers.items()
                if name in KEPT_HEADERS
            },
        },
        deep=True,
    )


def _trimmed_links(email: Email, max_links: int) -> list[Link]:
    """The first ``max_links`` links, then the later ones the signals flag (up to a bound),
    in their order: harmless links in front must not push a phishing link out of sight."""
    late = email.links[max_links:]
    flagged: set[str] = set()
    if late:
        signals = compute_signals(
            email.model_copy(update={"links": late}), internal_domains=[], own_address=""
        )
        # A finding is "<reason>:<url>"; reasons hold no colon.
        flagged = {finding.partition(":")[2] for finding in signals.suspicious_links}
    kept = (
        email.links[:max_links]
        + [link for link in late if link.url in flagged][:_MAX_LATE_SUSPICIOUS_LINKS]
    )
    return [Link(url=link.url[:_URL_CHARS], text=link.text[:_LINK_TEXT_CHARS]) for link in kept]


def _trimmed_references(references: list[str]) -> list[str]:
    """The thread's first message and the latest ones, as RFC 5322 suggests when trimming."""
    usable = [ref for ref in references if len(ref) <= _MESSAGE_ID_CHARS]
    if len(usable) <= _MAX_REFERENCES:
        return usable
    return [usable[0], *usable[-(_MAX_REFERENCES - 1) :]]


def _trimmed_addresses(addresses: list[str]) -> list[str]:
    """Recipients other than us are only shown: an address too long to exist is dropped."""
    return [address for address in addresses if len(address) <= _ADDRESS_CHARS][:_MAX_RECIPIENTS]


def _trimmed_header(name: str, value: str) -> str:
    """Whole header instances (one per line, in order) while they fit the budget.

    The receiving server's own instance comes first, so it is kept (whole up to a larger
    bound for Authentication-Results); only instances below it, which the sender could have
    written anyway, are dropped.
    """
    first, *others = value.split("\n")
    cap = _AUTH_RESULTS_CHARS if name == "authentication-results" else _HEADER_CHARS
    kept = [first[:cap]]
    size = len(kept[0])
    for line in others:
        size += len(line) + 1
        if size > _HEADER_CHARS:
            break
        kept.append(line)
    return "\n".join(kept)


# --------------------------------------------------------------------------- helpers


def _require_aware(value: datetime, name: str) -> None:
    """A naive datetime is a caller's bug that no retry can fix."""
    if value.utcoffset() is None:
        raise PermanentError(f"{name} must be timezone-aware")


@contextmanager
def _dates_in_range() -> Iterator[None]:
    """A date at the edge of what datetime can hold (the sender writes the Date header and
    the proposed times) fails for good: retrying the step would never help."""
    try:
        yield
    except OverflowError as err:
        raise PermanentError("a date in the email is out of range") from err


def _one_line(text: str, limit: int) -> str:
    """Outside text on one line, invisible characters removed, at most ``limit`` long."""
    flat = single_line(text)
    return flat if len(flat) <= limit else flat[: limit - 1].rstrip() + "\u2026"
