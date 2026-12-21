"""Turn a raw RFC 822 message into the ``Email`` snapshot the rest of the system uses.

Pure and deterministic: no I/O, no clock. Broken or hostile mail degrades to whatever
could be read; the only error is a message without any usable date.
"""

from __future__ import annotations

import email
import email.policy
import re
from datetime import UTC, datetime
from email.errors import HeaderParseError
from email.header import decode_header, make_header
from email.message import Message
from email.utils import getaddresses, parsedate_to_datetime

from assistant.domain.models import Email
from assistant.ports import PermanentError

_POLICY = email.policy.default

_FOLD = re.compile(r"\r?\n")
# Everything str.splitlines() breaks on. Kept out of header values so the "\n"-joined
# header map has exactly one line per header occurrence.
_LINE_BREAKS = re.compile(r"[\n\r\v\f\x1c\x1d\x1e\x85\u2028\u2029]+")
_MESSAGE_ID = re.compile(r"<[^<>\s]+>")


def parse_rfc822(
    raw: bytes,
    *,
    message_id: str,
    thread_id: str,
    label_ids: list[str],
    internal_date: datetime | None = None,
) -> Email:
    """Parse a raw message (Gmail ``format=raw``) into an Email.

    ``internal_date`` (Gmail's receive time) is used when the Date header is missing or
    unparseable; with neither, PermanentError is raised. Nothing else raises.
    """
    if internal_date is not None and internal_date.utcoffset() is None:
        raise ValueError("internal_date must be timezone-aware")
    msg = email.message_from_bytes(raw, policy=_POLICY)
    date = _header_date(msg) or internal_date
    if date is None:
        raise PermanentError("message has no usable Date header and no internal date")
    senders = _addresses(msg, "From")
    from_name, from_address = senders[0] if senders else ("", "")
    reply_to = _addresses(msg, "Reply-To")
    return Email(
        message_id=message_id,
        thread_id=thread_id,
        rfc822_message_id=_one_line(_first(msg, "Message-ID")).strip() or None,
        references=_references(msg),
        from_name=from_name or None,
        from_address=from_address,
        reply_to=reply_to[0][1] if reply_to else None,
        to=[address for _, address in _addresses(msg, "To")],
        cc=[address for _, address in _addresses(msg, "Cc")],
        subject=_decoded("Subject", _first(msg, "Subject")).strip(),
        date=date,
        headers=_header_map(msg),
        label_ids=list(label_ids),
    )


# --------------------------------------------------------------------------- headers


def _raw_values(msg: Message, name: str) -> list[str]:
    """Unfolded, undecoded values of every ``name`` header, in order of appearance."""
    wanted = name.lower()
    return [_FOLD.sub("", str(value)) for key, value in msg.raw_items() if key.lower() == wanted]


def _first(msg: Message, name: str) -> str:
    values = _raw_values(msg, name)
    return values[0] if values else ""


def _header_map(msg: Message) -> dict[str, str]:
    grouped: dict[str, list[str]] = {}
    for name, value in msg.raw_items():
        grouped.setdefault(name.lower(), []).append(_decoded(name, _FOLD.sub("", str(value))))
    return {name: "\n".join(values) for name, values in grouped.items()}


def _decoded(name: str, raw: str) -> str:
    """A header value as text on one line, with RFC 2047 encoded words decoded."""
    try:
        value = str(_POLICY.header_factory(name, raw))
    except Exception:  # the stdlib header parser raises assorted errors on hostile input
        value = _decode_words(raw)
    return _one_line(value)


def _decode_words(raw: str) -> str:
    """Fallback RFC 2047 decoding; the raw text when even that fails."""
    try:
        return str(make_header(decode_header(raw)))
    except (HeaderParseError, LookupError, ValueError):
        return raw


def _one_line(text: str) -> str:
    return _LINE_BREAKS.sub(" ", _clean(text))


def _clean(text: str) -> str:
    """Proper text from parser output: undecodable bytes (kept by the parser as surrogate
    escapes) are read as UTF-8 with replacement, and NUL characters are dropped."""
    try:
        data = text.encode("utf-8", "surrogateescape")
    except UnicodeEncodeError:
        data = text.encode("utf-8", "replace")
    return data.decode("utf-8", "replace").replace("\x00", "")


def _addresses(msg: Message, name: str) -> list[tuple[str, str]]:
    """(display name, lower-cased address) for each address in every ``name`` header."""
    pairs: list[tuple[str, str]] = []
    for raw in _raw_values(msg, name):
        try:
            header = _POLICY.header_factory(name, raw)
            found = [(a.display_name, a.addr_spec) for a in header.addresses]
        except Exception:  # the stdlib header parser raises assorted errors on hostile input
            found = [(_decode_words(n), a) for n, a in getaddresses([raw])]
        for display_name, address in found:
            cleaned = _one_line(address).strip().lower()
            if cleaned:
                pairs.append((_one_line(display_name).strip(), cleaned))
    return pairs


def _references(msg: Message) -> list[str]:
    for name in ("References", "In-Reply-To"):
        value = _one_line(_first(msg, name))
        ids = _MESSAGE_ID.findall(value) or value.split()
        if ids:
            return ids
    return []


def _header_date(msg: Message) -> datetime | None:
    value = _first(msg, "Date").strip()
    if not value:
        return None
    try:
        parsed = parsedate_to_datetime(value)
    except (ValueError, TypeError, OverflowError, IndexError):
        return None
    return parsed if parsed.utcoffset() is not None else parsed.replace(tzinfo=UTC)


# --------------------------------------------------------------------------- quoted replies

# A line that opens quoted history: "On ... wrote:", "Am ... schrieb ...:" or an Outlook
# separator. "On" and "Am" are matched case-sensitively so ordinary sentences don't match.
_QUOTE_HEADER = re.compile(
    r"(?:On\s.+\swrote:"
    r"|Am\s.+\sschrieb\b.*:"
    r"|-{2,}\s*(?i:original message|ursprüngliche nachricht)\s*-{2,})\s*"
)
# Mail clients wrap long attribution lines; such a line starts like this.
_ATTRIBUTION_START = re.compile(r"(?:On|Am)\s")


def strip_quoted_reply(body_text: str) -> str:
    """The text above the first quoted block, right-stripped; unchanged if nothing is quoted.

    Used to trim history from replies (approval answers, prompt budget).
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
