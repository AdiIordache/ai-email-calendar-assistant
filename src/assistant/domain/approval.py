"""Approval by email: the request the manager reads, and reading the manager's answer.

Text from the incoming email or from the model is only ever shown as data inside a
labelled line, so it can never pose as an instruction or as the manager's verdict.
"""

from __future__ import annotations

import re

from assistant.domain.models import ApprovalVerdict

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
