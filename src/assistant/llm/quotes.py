"""Tell the new text of an email from the earlier messages quoted in it."""

from __future__ import annotations

import re

# What mail programs put above a quoted message, in English and German: "On ... wrote:", a
# separator line, or Outlook's block of headers (From, then Sent, Date or To).
_QUOTE_HEADERS = (
    re.compile(r"(?i)^\s*on\b.{0,300}\bwrote:\s*$"),
    re.compile(r"(?i)^\s*am\b.{0,300}\bschrieb\b.{0,300}:\s*$"),
    re.compile(
        r"(?i)^\s*-{2,}\s*(original message|ursprüngliche nachricht|forwarded message|"
        r"weitergeleitete nachricht)\s*-{2,}\s*$"
    ),
)
_OUTLOOK_FROM = re.compile(r"(?i)^\s*(from|von):\s")
_OUTLOOK_NEXT = re.compile(r"(?i)^\s*(sent|gesendet|date|datum|to|an):\s")


def split_quoted(text: str) -> tuple[str, str]:
    """(new text, quoted earlier messages): everything from the first quote header on, plus
    any line starting with ">" before it, counts as quoted."""
    lines = text.split("\n")
    cut = next((i for i in range(len(lines)) if _is_quote_header(lines, i)), len(lines))
    head = lines[:cut]
    new = [line for line in head if not line.lstrip().startswith(">")]
    quoted = [line for line in head if line.lstrip().startswith(">")] + lines[cut:]
    return "\n".join(new).strip(), "\n".join(quoted).strip()


def _is_quote_header(lines: list[str], i: int) -> bool:
    line = lines[i]
    following = lines[i + 1] if i + 1 < len(lines) else ""
    candidates = (line, f"{line} {following}")  # a quote header can wrap onto a second line
    if any(p.match(c) for p in _QUOTE_HEADERS for c in candidates):
        return True
    return bool(_OUTLOOK_FROM.match(line) and _OUTLOOK_NEXT.match(following))
