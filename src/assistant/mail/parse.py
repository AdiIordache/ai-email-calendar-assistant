"""Turn a raw RFC 822 message into the ``Email`` snapshot the rest of the system uses.

Pure and deterministic: no I/O, no clock. Broken or hostile mail degrades to whatever
could be read; the only error is a message without any usable date.
"""

from __future__ import annotations

import codecs
import email
import re
from dataclasses import dataclass
from datetime import datetime
from email.message import EmailMessage
from email.parser import BytesParser

from assistant.domain.models import Email, Link
from assistant.mail.headers import (
    MAIL_POLICY,
    addresses,
    header_date,
    header_map,
    one_line,
    read_safely,
    references,
    reply_to,
    rfc822_message_id,
    subject,
)
from assistant.mail.html import read_html
from assistant.mail.quotes import strip_quoted_reply as strip_quoted_reply  # for the workflows
from assistant.mail.urls import bare_urls, resolve_link, without_urls
from assistant.ports import PermanentError

# Text codecs Python accepts as a charset that no mail client decodes. Decoding them
# would show the model other text than the reader sees, and punycode is quadratic.
_NOT_MAIL_CHARSETS = frozenset({"punycode", "idna", "unicode-escape", "raw-unicode-escape"})
_WORD = re.compile(r"\w+")
# The share of one part's words the other may lack: a signature or footer is often in one only.
_MAX_MISSING_SHARE = 0.3
# trim_email makes the short list for the model; the signals should see every link.
_MAX_LINKS = 1000


def parse_rfc822(
    raw: bytes,
    *,
    message_id: str,
    thread_id: str,
    label_ids: list[str],
    internal_date: datetime | None = None,
) -> Email:
    """Parse a raw message (Gmail ``format=raw``) into an Email.

    ``internal_date`` (Gmail's receive time) becomes the date of the Email. The sender writes
    the Date header, and could shift what "tomorrow" means with it, so it is only used
    without an internal date; with neither, PermanentError is raised. Nothing else raises.
    """
    if internal_date is not None and internal_date.utcoffset() is None:
        raise ValueError("internal_date must be timezone-aware")
    msg = _parse_message(raw)
    date = internal_date or header_date(msg)
    if date is None:
        raise PermanentError("message has no usable Date header and no internal date")
    senders = addresses(msg, "From")
    from_name, from_address = senders[0] if senders else ("", "")
    body = _read_body(msg)
    return Email(
        message_id=message_id,
        thread_id=thread_id,
        rfc822_message_id=rfc822_message_id(msg),
        references=references(msg),
        from_name=from_name or None,
        from_address=from_address,
        reply_to=reply_to(msg, from_address),
        to=[address for _, address in addresses(msg, "To")],
        cc=[address for _, address in addresses(msg, "Cc")],
        subject=subject(msg),
        date=date,
        body_text=body.text,
        links=body.links,
        attachment_names=body.attachment_names,
        headers=header_map(msg),
        label_ids=list(label_ids),
    )


def _parse_message(raw: bytes) -> EmailMessage:
    try:
        return email.message_from_bytes(raw, policy=MAIL_POLICY)
    except RecursionError:
        # MIME nesting deeper than the stdlib parser can follow: read the headers only.
        return BytesParser(policy=MAIL_POLICY).parsebytes(raw, headersonly=True)


# --------------------------------------------------------------------------- body


@dataclass(frozen=True)
class _Body:
    text: str
    links: list[Link]
    attachment_names: list[str]


def _read_body(msg: EmailMessage) -> _Body:
    """Text, links and attachment names of the message.

    The text is the text/plain body, or the readable text of the HTML body when there is no
    plain text or it says something else: people see the HTML part. Links are the HTML
    targets plus the bare URLs of both parts, whichever one is read. Attachments contribute
    their filenames only.
    """
    leaves = _leaf_parts(msg)
    plain = _text_part(leaves, "text/plain")
    html = _text_part(leaves, "text/html")
    text = _normalise_plain(_part_text(plain)) if plain is not None else ""
    clickable: list[Link] = []
    base = ""
    written = bare_urls(text)
    if html is not None:
        seen = read_html(_part_text(html))
        clickable, base = seen.links, seen.base
        written += seen.unlinked_urls
        if not text or _disagree(text, seen.text):
            text = seen.text
    names = [
        name
        for part in leaves
        if part is not plain and part is not html and (name := _filename(part))
    ]
    links = _unique([*clickable, *(Link(url=url) for url in written)])[:_MAX_LINKS]
    if base:
        links = [Link(url=resolve_link(link.url, base), text=link.text) for link in links]
    return _Body(text=text, links=links, attachment_names=names)


def _disagree(plain: str, html: str) -> bool:
    """Whether the text/plain part tells the model something else than the HTML part tells
    the reader: too many words are in one part only, or the numbers (times, dates, amounts)
    differ in value or order. URLs are left out, since HTML hides them behind link text. An
    HTML part without text disagrees with nothing."""
    plain_words, html_words = (
        _WORD.findall(without_urls(text).casefold()) for text in (plain, html)
    )
    if not html_words:
        return False
    if _with_digits(plain_words) != _with_digits(html_words):
        return True
    in_plain, in_html = set(plain_words), set(html_words)
    return any(
        len(words - other) > _MAX_MISSING_SHARE * len(words)
        for words, other in ((in_plain, in_html), (in_html, in_plain))
    )


def _with_digits(words: list[str]) -> list[str]:
    return [word for word in words if any(char.isdigit() for char in word)]


def _leaf_parts(msg: EmailMessage) -> list[EmailMessage]:
    """Non-multipart parts in document order. Attached messages count as leaves: they are
    never opened."""
    leaves: list[EmailMessage] = []
    stack: list[EmailMessage] = [msg]
    while stack:
        part = stack.pop()
        # get_payload() is for multiparts only: on a leaf it decodes the text, with whatever
        # codec the sender names.
        if part.is_multipart() and _content_type(part).startswith("multipart/"):
            children = part.get_payload()
            stack.extend(reversed([child for child in children if isinstance(child, EmailMessage)]))
        else:
            leaves.append(part)
    return leaves


def _content_type(part: EmailMessage) -> str:
    return read_safely(part.get_content_type, "application/octet-stream")


def _text_part(leaves: list[EmailMessage], content_type: str) -> EmailMessage | None:
    """The first inline part of this type; text attachments are never the body."""
    for part in leaves:
        if _content_type(part) == content_type and not read_safely(part.is_attachment, True):
            return part
    return None


def _part_text(part: EmailMessage) -> str:
    payload = read_safely(lambda: part.get_payload(decode=True), None)
    if not isinstance(payload, bytes):
        return ""
    return _decode_bytes(payload, read_safely(part.get_content_charset, None))


def _decode_bytes(data: bytes, charset: str | None) -> str:
    """Decode with the declared charset; never fails.

    Unknown, missing and non-text charsets fall back to UTF-8, and so does ASCII, because
    UTF-8 mislabelled as ASCII is common and UTF-8 is a superset of it. So do Python's
    own codecs that are no mail charset: a mail client shows those bytes as they are.
    """
    try:
        codec = codecs.lookup(charset or "utf-8").name
        if codec == "ascii" or codec in _NOT_MAIL_CHARSETS:
            codec = "utf-8"
        return data.decode(codec, "replace")
    except (LookupError, ValueError):  # unknown or non-text codec, or one without "replace"
        return data.decode("utf-8", "replace")


def _normalise_plain(text: str) -> str:
    """The text with "\\n" line ends, without NUL and outer white space."""
    return text.replace("\r\n", "\n").replace("\r", "\n").replace("\x00", "").strip()


def _filename(part: EmailMessage) -> str:
    name = read_safely(part.get_filename, None)
    return one_line(name).strip() if name else ""


def _unique(links: list[Link]) -> list[Link]:
    """Links without repeats of the same (url, text), in first-seen order."""
    seen: set[tuple[str, str]] = set()
    unique = []
    for link in links:
        if (link.url, link.text) not in seen:
            seen.add((link.url, link.text))
            unique.append(link)
    return unique
