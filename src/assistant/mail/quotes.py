"""The manager's own words in an answer: a reply without the mail quoted below it."""

from __future__ import annotations

import re

# A line that opens quoted history: "On ... wrote:", "Am ... schrieb ...:" or an Outlook
# separator. "On" and "Am" are matched case-sensitively so ordinary sentences don't match.
# The atomic group settles on the first "schrieb": trying every later one as well made
# hostile lines quadratic, and the outcome is the same.
_QUOTE_HEADER = re.compile(
    r"(?:On\s.+\swrote:"
    r"|Am\s(?>.+?\sschrieb\b).*:"
    r"|-{2,}\s*(?i:original message|ursprüngliche nachricht)\s*-{2,})\s*"
)
# Mail clients wrap long attribution lines; such a line starts like this.
_ATTRIBUTION_START = re.compile(r"(?:On|Am)\s")


def strip_quoted_reply(body_text: str) -> str:
    """The text above the first quoted block, right-stripped; unchanged if nothing is quoted.

    Used to read the manager's answer to an approval request without the request quoted
    below it.
    """
    lines = body_text.splitlines(keepends=True)
    for index, line in enumerate(lines):
        following = lines[index + 1] if index + 1 < len(lines) else ""
        if _opens_quote(line, following):
            return "".join(lines[:index]).rstrip()
    return body_text


def _opens_quote(line: str, following: str) -> bool:
    if line.startswith(">"):
        return True
    text = line.strip()
    if _QUOTE_HEADER.fullmatch(text):
        return True
    return bool(
        _ATTRIBUTION_START.match(text) and _QUOTE_HEADER.fullmatch(f"{text} {following.strip()}")
    )
