"""Read the headers of a message, however broken or hostile they are."""

from __future__ import annotations

import re
from collections.abc import Callable
from datetime import UTC, datetime
from email.errors import MessageError
from email.header import decode_header, make_header
from email.message import EmailMessage, Message
from email.policy import EmailPolicy
from email.utils import getaddresses, parsedate_to_datetime
from typing import Any, cast

from assistant.mail.urls import domain_of, registrable_domain

# Size limits. The stdlib's header parsing is not linear, so anything longer is cut first. No
# honest mail comes near them.
_MAX_HEADER = 16 * 1024
_MAX_STRUCTURED = 2 * 1024  # what the stdlib's quadratic structured parser may be given
# How many headers of one message get the stdlib's full parser for the header map.
_MAX_PARSED_HEADERS = 100
# MIME headers, which the stdlib reads several times per part. Longer ones are left as text:
# it then reads their parameters with its older, linear parser.
_MIME_HEADERS = frozenset(
    {"content-type", "content-transfer-encoding", "content-disposition", "mime-version"}
)
_MAX_MIME_PARSED = 256
# What separates the entries of a header that must not end in half an entry: half an address
# is another address, and half a DMARC result lacks the domain that was checked.
_ENTRY_SEPARATORS = {
    "from": ",", "to": ",", "cc": ",", "reply-to": ",", "authentication-results": ";",
}  # fmt: skip

_FOLD = re.compile(r"\r?\n")
# Everything str.splitlines() breaks on. Kept out of header values so the "\n"-joined
# header map has exactly one line per header occurrence.
_LINE_BREAKS = re.compile(r"[\n\r\v\f\x1c\x1d\x1e\x85\u2028\u2029]+")
# Halves of a surrogate pair, which some charsets can spell (UTF-7) and UTF-8 and JSON cannot hold.
# The parser also uses some of them for the bytes it could not decode (surrogate escapes).
_SURROGATE = re.compile("[\ud800-\udfff]")
_NO_ESCAPED_BYTE = re.compile("[\ud800-\udc7f\udd00-\udfff]")
_MESSAGE_ID = re.compile(r"<[^<>\s]+>")
# Structured headers the signals trust by their exact tokens. They are kept as written:
# decoding RFC 2047 words, dropping NUL or turning line separators into spaces would let
# text that is no token to the receiving server become one here.
_VERBATIM_HEADERS = frozenset({"authentication-results"})
# How the parser spells an address it rejects.
_UNREADABLE = "<>"


# --------------------------------------------------------------------------- for the stdlib


class _MailPolicy(EmailPolicy):
    """The stdlib's default policy with two changes for hostile mail. They live here because
    the stdlib reads the MIME headers of every part on its own account.

    A header its parser cannot read (nested comments exhaust the recursion limit) or would
    read too slowly is returned as text, and header values are cut to a maximum size."""

    def header_source_parse(self, sourcelines: list[str]) -> tuple[str, str]:
        name, value = super().header_source_parse(sourcelines)
        if name.lower() not in _ENTRY_SEPARATORS:  # those are cut where they are read
            value = value[:_MAX_HEADER]
        return name, value

    def header_fetch_parse(self, name: str, value: str) -> Any:
        if name.lower() in _MIME_HEADERS and len(value) > _MAX_MIME_PARSED:
            return _FOLD.sub("", str(value))
        try:
            return super().header_fetch_parse(name, value)
        except Exception:  # the stdlib header parser raises assorted error types
            return _FOLD.sub("", str(value))


MAIL_POLICY = cast("EmailPolicy[EmailMessage]", _MailPolicy())


def read_safely[T](read: Callable[[], T], fallback: T) -> T:
    """Call a stdlib accessor that parses headers, which raises on some hostile input."""
    try:
        return read()
    except Exception:  # the stdlib header parser raises assorted error types
        return fallback


# --------------------------------------------------------------------------- one header


def subject(msg: Message) -> str:
    """The decoded subject on one line, or ""."""
    return _decoded("Subject", _first(msg, "Subject")).strip()


def rfc822_message_id(msg: Message) -> str | None:
    """The Message-ID the sender's side gave the mail, not Gmail's id of it."""
    return one_line(_first(msg, "Message-ID")).strip() or None


def references(msg: Message) -> list[str]:
    """The message ids this mail answers, oldest first; In-Reply-To when there is no References."""
    for name in ("References", "In-Reply-To"):
        value = one_line(_first(msg, name))
        ids = _MESSAGE_ID.findall(value) or value.split()
        if ids:
            return ids
    return []


def header_date(msg: Message) -> datetime | None:
    """The Date header, in UTC when it names no zone; None when it is missing or unreadable."""
    value = _first(msg, "Date").strip()
    if not value:
        return None
    try:
        parsed = parsedate_to_datetime(value)
    except (ValueError, TypeError, OverflowError, IndexError):
        return None
    return parsed if parsed.utcoffset() is not None else parsed.replace(tzinfo=UTC)


def addresses(msg: Message, name: str) -> list[tuple[str, str]]:
    """(display name, lower-cased address) for each address in every ``name`` header.
    Addresses the parser rejects are left out; it spells them "<>"."""
    return [pair for pair in _all_addresses(msg, name) if pair[1] != _UNREADABLE]


def reply_to(msg: Message, sender: str) -> str | None:
    """The first Reply-To address outside the sender's organisation, because a reply goes to
    all of them, else the first one. "<>" when nothing is outside but something cannot be
    read, so that it does not pass for a harmless or missing Reply-To."""
    size = sum(len(str(value)) for key, value in msg.raw_items() if key.lower() == "reply-to")
    if size > _MAX_HEADER:
        return _UNREADABLE  # the part that would be cut may hold the address that matters
    given = [address for _, address in _all_addresses(msg, "Reply-To")]
    if not given:
        present = any(value.strip() for value in _raw_values(msg, "Reply-To"))
        return _UNREADABLE if present else None
    home = registrable_domain(domain_of(sender))
    readable = [address for address in given if address != _UNREADABLE]
    outside = [a for a in readable if registrable_domain(domain_of(a)) != home]
    if outside:
        return outside[0]
    return given[0] if len(readable) == len(given) else _UNREADABLE


# --------------------------------------------------------------------------- all headers


def header_map(msg: Message) -> dict[str, str]:
    """Every header by lower-cased name; repeated ones joined by "\\n", in order."""
    grouped: dict[str, list[str]] = {}
    for index, (name, value) in enumerate(msg.raw_items()):
        key = name.lower()
        unfolded = _cut(key, _FOLD.sub("", str(value)), _MAX_HEADER)
        if key in _VERBATIM_HEADERS:
            text = _verbatim(unfolded)
        elif index < _MAX_PARSED_HEADERS and len(unfolded) <= _MAX_STRUCTURED:
            text = _decoded(name, unfolded)
        else:
            text = one_line(_decode_words(unfolded))
        grouped.setdefault(key, []).append(text)
    return {name: "\n".join(values) for name, values in grouped.items()}


def _verbatim(raw: str) -> str:
    """A header value on one line, otherwise as written; unreadable bytes and control
    characters that could end the line become U+FFFD."""
    return _LINE_BREAKS.sub("\ufffd", _clean(raw.replace("\x00", "\ufffd")))


# --------------------------------------------------------------------------- raw values and text


def _raw_values(msg: Message, name: str) -> list[str]:
    """Unfolded, undecoded values of every ``name`` header, in order of appearance."""
    wanted = name.lower()
    return [
        _cut(wanted, _FOLD.sub("", str(value)), _MAX_HEADER)
        for key, value in msg.raw_items()
        if key.lower() == wanted
    ]


def _first(msg: Message, name: str) -> str:
    values = _raw_values(msg, name)
    return values[0] if values else ""


def _cut(name: str, value: str, limit: int) -> str:
    """``value`` within ``limit`` characters, without a partial last entry."""
    if len(value) <= limit:
        return value
    kept, separator = value[:limit], _ENTRY_SEPARATORS.get(name)
    if separator is None:
        return kept
    whole, found, _ = kept.rpartition(separator)
    if found:
        return whole
    # The server's own Authentication-Results keeps its id and its place on top, so that
    # no forged one below it is taken for the server's.
    return kept if separator == ";" else ""


def _all_addresses(msg: Message, name: str) -> list[tuple[str, str]]:
    """As ``addresses``, with "<>" for each address the parser rejects."""
    pairs: list[tuple[str, str]] = []
    size = 0
    for raw in _raw_values(msg, name):
        size += len(raw) + 1
        if size > _MAX_HEADER + 1:  # the limit holds for all of them together
            break
        for display_name, address in _header_addresses(name, raw):
            if cleaned := one_line(address).strip().lower():
                pairs.append((one_line(display_name).strip(), cleaned))
    return pairs


def _header_addresses(name: str, raw: str) -> list[tuple[str, str]]:
    """Addresses as the stdlib parser reads them; the legacy parser when that one fails
    or would take too long."""
    parsed: list[tuple[str, str]] | None = None
    if len(raw) <= _MAX_STRUCTURED:
        parsed = read_safely(
            lambda: [
                (a.display_name, a.addr_spec)
                for a in MAIL_POLICY.header_factory(name, raw).addresses
            ],
            None,
        )
    if parsed is None:
        # The legacy parser recurses once per nested comment: deep nesting raises.
        return read_safely(
            lambda: [(_decode_words(display_name), a) for display_name, a in getaddresses([raw])],
            [],
        )
    return parsed


def _decoded(name: str, raw: str) -> str:
    """A header value as text on one line, with RFC 2047 encoded words decoded."""
    value = read_safely(lambda: str(MAIL_POLICY.header_factory(name, raw)), None)
    return one_line(_decode_words(raw) if value is None else value)


def _decode_words(raw: str) -> str:
    """Fallback RFC 2047 decoding; the raw text when even that fails."""
    try:
        return str(make_header(decode_header(raw)))
    except (MessageError, LookupError, ValueError):  # MessageError: a bad header or charset name
        return raw


def whole_characters(text: str) -> str:
    """Decoded text with U+FFFD for every half of a surrogate pair."""
    return _SURROGATE.sub("\ufffd", text)


def one_line(text: str) -> str:
    """Text from the parser as proper text on one line."""
    return _LINE_BREAKS.sub(" ", _clean(text))


def _clean(text: str) -> str:
    """Proper text from parser output: undecodable bytes (kept by the parser as surrogate
    escapes) are read as UTF-8 with replacement, and NUL characters are dropped."""
    data = _NO_ESCAPED_BYTE.sub("\ufffd", text).encode("utf-8", "surrogateescape")
    return data.decode("utf-8", "replace").replace("\x00", "")
