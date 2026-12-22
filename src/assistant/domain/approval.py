"""Approval by email: the request the manager reads, and reading the manager's answer.

Text from the incoming email or from the model is only ever shown as data inside a
labelled line, so it can never pose as an instruction or as the manager's verdict.
"""

from __future__ import annotations

import re
import unicodedata
from datetime import datetime, timedelta
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from assistant.domain.characters import FORMAT
from assistant.domain.guardrails import (
    DMARC_FAIL,
    REPLY_TO_MISMATCH,
    SECURITY_REASONS,
    SUSPICIOUS_LINK,
)
from assistant.domain.models import (
    SYS_SENT,
    Action,
    ActionType,
    ApprovalMode,
    ApprovalRequest,
    ApprovalStatus,
    ApprovalVerdict,
    AuthResult,
    CalendarEvent,
    Decision,
    DraftPurpose,
    Email,
    Signals,
    SlotProposal,
    SlotStatus,
    TemplateId,
)
from assistant.domain.policy import label_names
from assistant.domain.templates import defang_links, single_line
from assistant.domain.weekdays import WEEKDAY_NAMES
from assistant.ports import PermanentError

# The status a clear verdict gives the request. UNCLEAR is missing: it decides nothing.
VERDICT_STATUS = {
    ApprovalVerdict.APPROVE: ApprovalStatus.APPROVED,
    ApprovalVerdict.REJECT: ApprovalStatus.REJECTED,
}

# How the subjects of the mails to the manager start. Routing recognises answers by them.
APPROVAL_SUBJECT_START = "[Assistant approval "  # then the token
URGENT_SUBJECT_START = "[Assistant] URGENT:"

_INSTRUCTION = "Reply APPROVE to proceed or REJECT to cancel."
_FIELD_MAX_CHARS = 300

# Written out here so the text never depends on the host's locale.
_MONTHS = (
    "January",
    "February",
    "March",
    "April",
    "May",
    "June",
    "July",
    "August",
    "September",
    "October",
    "November",
    "December",
)
_PURPOSE_WORDS = {
    DraftPurpose.MEETING_CONFIRM: ", confirming the meeting",
    DraftPurpose.MEETING_COUNTER: ", proposing other times",
    DraftPurpose.MEETING_ASK_TIMES: ", asking the sender to propose times",
    DraftPurpose.URGENT_ACK: ", acknowledging the urgent message",
}
_SECURITY_WORDS = {
    SUSPICIOUS_LINK: "suspicious link",
    DMARC_FAIL: "sender failed authentication (DMARC)",
    REPLY_TO_MISMATCH: "reply address differs from the sender",
}
_TEMPLATE_WORDS = {
    TemplateId.SALES_DECLINE: "polite decline",
    TemplateId.ACKNOWLEDGE: "acknowledgement",
    TemplateId.THANK_YOU: "thank-you reply",
}

_URLSAFE_ALPHABET = "A-Za-z0-9_-"  # the alphabet of secrets.token_urlsafe
_LINE_BREAK = re.compile(r"\r\n|\r|\n")
_VERDICT = re.compile(r"(approve|reject)[\s.!,;:]*", re.IGNORECASE | re.ASCII)
_LEADING_URGENT = re.compile(r"^urgent\s*[:!\-\u2013\u2014]+\s*", re.IGNORECASE)

# How links in outside text are shown: "exact" for addresses and the draft (the manager
# must see them as they are), "defang" for descriptive text, "strict" for descriptive text
# of a message with phishing signs (host names defanged too).
_Links = Literal["exact", "defang", "strict"]


def parse_verdict(body_text: str) -> ApprovalVerdict:
    """The manager's verdict: the first non-empty, non-quoted line, if it is a bare word.

    Invisible format characters (zero-width, bidi marks, soft hyphen, byte-order mark)
    are ignored; anything else beside the word makes the answer unclear. A quote header
    ("On ... wrote:", "Am ... schrieb ...:", "From:", "-----Original Message-----") is
    never a bare word, so it ends the search by itself and a verdict that only appears in
    the quoted request is never read. Runs in time linear in the length of the text.
    """
    for raw in _LINE_BREAK.split(body_text):
        line = _without_format_characters(raw).strip()
        if not line or line.startswith(">"):
            continue
        match = _VERDICT.fullmatch(line)
        if match is None:
            return ApprovalVerdict.UNCLEAR
        word = match.group(1).lower()
        return ApprovalVerdict.APPROVE if word == "approve" else ApprovalVerdict.REJECT
    return ApprovalVerdict.UNCLEAR


def _without_format_characters(text: str) -> str:
    if text.isascii():  # no format characters below U+0080
        return text
    return "".join(ch for ch in text if unicodedata.category(ch) not in FORMAT)


def approval_subject(token: str, original_subject: str) -> str:
    """The subject of an approval request. Replies keep the subject, and with it the token."""
    return f"{APPROVAL_SUBJECT_START}{token}] {single_line(original_subject)}".rstrip()


def quotes_subject(subject: str, start: str) -> bool:
    """Whether ``subject`` holds ``start``, as that of a reply, a forward or a bounce does."""
    return start.casefold() in subject.casefold()


def token_line(token: str) -> str:
    """The line carrying the token in the body of an approval request."""
    return f"Ref: {token}"


def contains_token(subject: str, body_text: str, token: str) -> bool:
    """Whether the known token of a pending request appears, whole, in the subject or body.

    The token is matched, never extracted: text written by the sender or the model may
    contain a token-like string, but only the one stored with the request counts.
    """
    if not token:
        return False
    whole = re.compile(rf"(?<![{_URLSAFE_ALPHABET}]){re.escape(token)}(?![{_URLSAFE_ALPHABET}])")
    return any(whole.search(text) for text in (subject, body_text))


def is_authentic_manager_reply(
    email: Email, signals: Signals, *, manager_address: str, manager_is_inbox: bool
) -> bool:
    """Whether a reply really comes from the manager, judged by Gmail's facts, not its text.

    When the manager uses the assistant's own inbox, the reply was sent from it and so
    carries the SENT label, which inbound mail cannot have. Otherwise the sender domain's
    DMARC must pass: SPF or DKIM alone do not prove the From address.
    """
    manager = manager_address.strip().lower()
    if not manager or email.from_address.strip().lower() != manager:
        return False
    if manager_is_inbox:
        return SYS_SENT in email.label_ids
    return signals.dmarc is AuthResult.PASS


def render_approval_request(
    request: ApprovalRequest,
    email: Email,
    decision: Decision,
    proposal: SlotProposal | None,
    *,
    timezone: str,
) -> tuple[str, str]:
    """The (subject, body) of the plain-text approval request sent to the manager.

    Raises PermanentError when the request is inconsistent (nothing to approve, a calendar
    action without its event, a reply without its text) or the time zone is unknown.
    """
    zone = _zone(timezone)
    gated = [action for action in request.actions if action.mode is ApprovalMode.APPROVAL]
    if not gated:
        raise PermanentError(f"approval request {request.request_id} has nothing to approve")

    links = _links_for(decision)
    lines = ["An email needs your approval before the assistant acts on it.", *_warning(decision)]
    lines += ["", *_about(email, links)]
    lines.append(f"Labels: {', '.join(label_names(decision))}")
    lines.append(_field("Summary", decision.summary, links=links))
    lines += ["", "On approval the assistant will:"]
    for action in gated:
        lines += _describe(action, request, email, zone, links)
    if proposal is not None:
        lines += _alternatives(proposal, zone)
        if proposal.notes:
            lines += ["", *(_field("Note", note, links=links) for note in proposal.notes)]
    if request.draft_body is not None:
        lines += ["", "Draft reply:"]
        if request.draft_subject is not None:
            lines.append(_field("Reply subject", request.draft_subject))
        lines += [f"| {single_line(line)}" for line in request.draft_body.splitlines()]
    lines += [
        "",
        _INSTRUCTION,
        f"This request expires on {_moment(request.expires_at, zone)}.",
        token_line(request.token),
    ]
    return approval_subject(request.token, email.subject), "\n".join(lines)


def render_manager_notification(email: Email, decision: Decision) -> tuple[str, str]:
    """The (subject, body) of the note telling the manager an urgent email arrived."""
    shown = single_line(email.subject)
    shown = _LEADING_URGENT.sub("", shown) or shown  # the prefix below already says it
    subject = f"{URGENT_SUBJECT_START} {shown}".rstrip()
    links = _links_for(decision)
    lines = [
        "An urgent email arrived. The assistant has starred it in your inbox.",
        *_warning(decision),
        "If there is a drafted reply, it comes as a separate approval request: answer that one. "
        "Answers to this message are not read.",
        "",
        *_about(email, links),
        _field("Summary", decision.summary, links=links),
    ]
    return subject, "\n".join(lines)


def _warning(decision: Decision) -> list[str]:
    """The phishing warning, written by code before any outside text, or nothing."""
    words = [text for reason, text in _SECURITY_WORDS.items() if reason in decision.block_reasons]
    if not words:
        return []
    return [
        f"Warning: this message shows signs of phishing ({', '.join(words)}). "
        "Do not open links in it or reply to it."
    ]


def _links_for(decision: Decision) -> _Links:
    return "strict" if SECURITY_REASONS.intersection(decision.block_reasons) else "defang"


def _field(label: str, value: str, *, links: _Links = "exact") -> str:
    """A labelled line holding outside text, which therefore can never start a line."""
    return f"{label}: {_shown(value, links)}".rstrip()


def _shown(text: str, links: _Links = "exact") -> str:
    """Outside text as the manager sees it: one line, links as asked, at most 300 characters.

    Defanging comes before the cut, so the cut can never revive a link.
    """
    clean = single_line(text)
    if links != "exact":
        clean = defang_links(clean, strict=links == "strict")
    if len(clean) <= _FIELD_MAX_CHARS:
        return clean
    return clean[: _FIELD_MAX_CHARS - 1] + "\u2026"


def _about(email: Email, links: _Links) -> list[str]:
    lines = [_field("From", email.from_address)]
    if single_line(email.from_name or ""):
        lines.append(_field("Sender name", email.from_name or "", links=links))
    lines.append(_field("Subject", email.subject, links=links))
    return lines


def _describe(
    action: Action, request: ApprovalRequest, email: Email, zone: ZoneInfo, links: _Links
) -> list[str]:
    """One gated action in words; PermanentError when the request lacks what it needs."""
    recipient = _shown(email.from_address)
    match action.type:
        case ActionType.CREATE_CALENDAR_EVENT:
            if request.event is None:
                raise PermanentError(f"approval request {request.request_id} has no event")
            return _describe_event(request.event, zone, links)
        case ActionType.SEND_DRAFTED_REPLY:
            _require_draft(request)
            purpose = _PURPOSE_WORDS[action.draft_purpose] if action.draft_purpose else ""
            return [f"- Send the reply below to {recipient}{purpose}."]
        case ActionType.SEND_TEMPLATE_REPLY:
            if action.template is None:
                raise PermanentError(f"approval request {request.request_id}: no template")
            _require_draft(request)
            words = _TEMPLATE_WORDS[action.template]
            return [f"- Send the standard {words} below to {recipient}."]
        case _:
            raise PermanentError(f"{action.type} is never approval-gated")


def _describe_event(event: CalendarEvent, zone: ZoneInfo, links: _Links) -> list[str]:
    lines = [
        "- Create this calendar event:",
        "  " + _field("Title", event.summary, links=links),
        f"  When: {_span(event.start, event.end, zone)}",
    ]
    if event.location:
        lines.append("  " + _field("Location", event.location, links=links))
    # Each address is capped on its own: the manager sees every person who gets invited.
    attendees = ", ".join(_shown(address) for address in event.attendees)
    lines.append(f"  Attendees: {attendees.strip() or 'none'}")
    return lines


def _alternatives(proposal: SlotProposal, zone: ZoneInfo) -> list[str]:
    """For a counter-proposal, the free times the slot finder found, one line each.

    Written by code, so the manager can check them against the times in the model's draft.
    """
    if proposal.status is not SlotStatus.COUNTER_PROPOSAL or not proposal.alternatives:
        return []
    lines = ["", "None of the proposed times is free. Free times found in your calendar:"]
    for number, slot in enumerate(proposal.alternatives, start=1):
        lines.append(f"Alternative {number}: {_span(slot.start, slot.end, zone)}")
    return lines


def _require_draft(request: ApprovalRequest) -> None:
    if request.draft_body is None or not request.draft_body.strip():
        raise PermanentError(f"approval request {request.request_id} has no draft reply text")


def _zone(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError) as err:
        raise PermanentError(f"unknown time zone {name!r}") from err


def _local(moment: datetime, zone: ZoneInfo) -> datetime:
    return moment.astimezone(zone)


def _moment(moment: datetime, zone: ZoneInfo) -> str:
    """For example "Thursday, 7 January 2027, 10:30 (UTC+01:00), Europe/Berlin"."""
    local = _local(moment, zone)
    return f"{_day(local)}, {_clock(local)} ({_offset(local)}), {zone.key}"


def _span(start: datetime, end: datetime, zone: ZoneInfo) -> str:
    """A time range in the zone, with the UTC offset so that clock changes stay unambiguous.

    For example "Tuesday, 12 January 2027, 14:00 to 14:30 (UTC+01:00), Europe/Berlin", or
    with an offset per end when they differ: "... 02:30 (UTC+02:00) to 02:30 (UTC+01:00), ...".
    The end date is repeated only when it differs from the start date.
    """
    first = _local(start, zone)
    last = _local(end, zone)
    end_text = _clock(last) if last.date() == first.date() else f"{_day(last)}, {_clock(last)}"
    if _offset(first) == _offset(last):
        return f"{_day(first)}, {_clock(first)} to {end_text} ({_offset(first)}), {zone.key}"
    return (
        f"{_day(first)}, {_clock(first)} ({_offset(first)}) "
        f"to {end_text} ({_offset(last)}), {zone.key}"
    )


def _day(local: datetime) -> str:
    return f"{WEEKDAY_NAMES[local.weekday()]}, {local.day} {_MONTHS[local.month - 1]} {local.year}"


def _clock(local: datetime) -> str:
    return f"{local.hour:02d}:{local.minute:02d}"


def _offset(local: datetime) -> str:
    """The UTC offset as "UTC+01:00", "UTC-05:00" or "UTC+05:45"."""
    offset = local.utcoffset() or timedelta()  # never None after _local
    minutes = int(offset.total_seconds()) // 60
    sign = "+" if minutes >= 0 else "-"
    hours, rest = divmod(abs(minutes), 60)
    return f"UTC{sign}{hours:02d}:{rest:02d}"
