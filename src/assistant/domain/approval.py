"""Approval by email: the request the manager reads, and reading the manager's answer.

Text from the incoming email or from the model is only ever shown as data inside a
labelled line, so it can never pose as an instruction or as the manager's verdict.
"""

from __future__ import annotations

import re

from assistant.domain.models import SYS_SENT, ApprovalVerdict, AuthResult, Email, Signals
from assistant.domain.templates import single_line

_URLSAFE_ALPHABET = "A-Za-z0-9_-"  # the alphabet of secrets.token_urlsafe
_ZERO_WIDTH = dict.fromkeys(map(ord, "\u200b\u200c\u200d\u2060\u180e\ufeff"))
_LINE_BREAK = re.compile(r"\r\n|\r|\n")
_VERDICT = re.compile(r"(approve|reject)[\s.!,;:]*", re.IGNORECASE | re.ASCII)
_QUOTE_HEADERS = [
    re.compile(r"on\s.*\swrote:", re.IGNORECASE),
    re.compile(r"am\s.*\sschrieb\s.*:", re.IGNORECASE),
    re.compile(r"-+\s*(?:original message|ursprüngliche nachricht)\s*-+", re.IGNORECASE),
    re.compile(r"(?:from|von):.*", re.IGNORECASE),
]


def parse_verdict(body_text: str) -> ApprovalVerdict:
    """The manager's verdict: the first non-empty line they wrote, if it is a bare word.

    Quoted lines are skipped and nothing after a quote header counts, so a verdict that
    only appears in quoted text (for example the request itself) is never read.
    """
    for raw in _LINE_BREAK.split(body_text.translate(_ZERO_WIDTH)):
        line = raw.strip()
        if any(header.fullmatch(line) for header in _QUOTE_HEADERS):
            return ApprovalVerdict.UNCLEAR
        if not line or line.startswith(">"):
            continue
        match = _VERDICT.fullmatch(line)
        if match is None:
            return ApprovalVerdict.UNCLEAR
        word = match.group(1).lower()
        return ApprovalVerdict.APPROVE if word == "approve" else ApprovalVerdict.REJECT
    return ApprovalVerdict.UNCLEAR


def approval_subject(token: str, original_subject: str) -> str:
    """The subject of an approval request. Replies keep the subject, and with it the token."""
    return f"[Assistant approval {token}] {single_line(original_subject)}".rstrip()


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
