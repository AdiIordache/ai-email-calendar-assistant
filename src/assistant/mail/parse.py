"""Turn a raw RFC 822 message into the ``Email`` snapshot the rest of the system uses.

Pure and deterministic: no I/O, no clock. Broken or hostile mail degrades to whatever
could be read; the only error is a message without any usable date.
"""

from __future__ import annotations

import codecs
import email
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from email.errors import HeaderParseError
from email.header import decode_header, make_header
from email.message import EmailMessage, Message
from email.parser import BytesParser
from email.policy import EmailPolicy
from email.utils import getaddresses, parsedate_to_datetime
from typing import Any, cast

from bs4 import BeautifulSoup, NavigableString, PageElement, Tag

from assistant.domain.models import Email, Link
from assistant.mail.signals import domain_of, registrable_domain, resolve_link
from assistant.ports import PermanentError

# Size limits. Parsing is not linear in the stdlib and html.parser, so anything longer is cut
# first. No honest mail comes near them; Gmail itself clips a message at about 100 KB of HTML.
_MAX_HEADER = 16 * 1024
_MAX_STRUCTURED = 2 * 1024  # what the stdlib's quadratic structured parser may be given
_MAX_HTML = 1_000_000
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


_POLICY = cast("EmailPolicy[EmailMessage]", _MailPolicy())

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

    ``internal_date`` (Gmail's receive time) becomes the date of the Email. The sender writes
    the Date header, and could shift what "tomorrow" means with it, so it is only used
    without an internal date; with neither, PermanentError is raised. Nothing else raises.
    """
    if internal_date is not None and internal_date.utcoffset() is None:
        raise ValueError("internal_date must be timezone-aware")
    msg = _parse_message(raw)
    date = internal_date or _header_date(msg)
    if date is None:
        raise PermanentError("message has no usable Date header and no internal date")
    senders = _addresses(msg, "From")
    from_name, from_address = senders[0] if senders else ("", "")
    body = _read_body(msg)
    return Email(
        message_id=message_id,
        thread_id=thread_id,
        rfc822_message_id=_one_line(_first(msg, "Message-ID")).strip() or None,
        references=_references(msg),
        from_name=from_name or None,
        from_address=from_address,
        reply_to=_reply_to(msg, from_address),
        to=[address for _, address in _addresses(msg, "To")],
        cc=[address for _, address in _addresses(msg, "Cc")],
        subject=_decoded("Subject", _first(msg, "Subject")).strip(),
        date=date,
        body_text=body.text,
        links=body.links,
        attachment_names=body.attachment_names,
        headers=_header_map(msg),
        label_ids=list(label_ids),
    )


def _parse_message(raw: bytes) -> EmailMessage:
    try:
        return email.message_from_bytes(raw, policy=_POLICY)
    except RecursionError:
        # MIME nesting deeper than the stdlib parser can follow: read the headers only.
        return BytesParser(policy=_POLICY).parsebytes(raw, headersonly=True)


def _safely[T](read: Callable[[], T], fallback: T) -> T:
    """Call a stdlib accessor that parses headers, which raises on some hostile input."""
    try:
        return read()
    except Exception:  # the stdlib header parser raises assorted error types
        return fallback


# --------------------------------------------------------------------------- headers

# Structured headers the signals trust by their exact tokens. They are kept as written:
# decoding RFC 2047 words, dropping NUL or turning line separators into spaces would let
# text that is no token to the receiving server become one here.
_VERBATIM_HEADERS = frozenset({"authentication-results"})
# How the parser spells an address it rejects.
_UNREADABLE = "<>"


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


def _header_map(msg: Message) -> dict[str, str]:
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
            text = _one_line(_decode_words(unfolded))
        grouped.setdefault(key, []).append(text)
    return {name: "\n".join(values) for name, values in grouped.items()}


def _verbatim(raw: str) -> str:
    """A header value on one line, otherwise as written; unreadable bytes and control
    characters that could end the line become U+FFFD."""
    return _LINE_BREAKS.sub("\ufffd", _clean(raw.replace("\x00", "\ufffd")))


def _decoded(name: str, raw: str) -> str:
    """A header value as text on one line, with RFC 2047 encoded words decoded."""
    value = _safely(lambda: str(_POLICY.header_factory(name, raw)), None)
    return _one_line(_decode_words(raw) if value is None else value)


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
    """(display name, lower-cased address) for each address in every ``name`` header.
    Addresses the parser rejects are left out; it spells them "<>"."""
    return [pair for pair in _all_addresses(msg, name) if pair[1] != _UNREADABLE]


def _all_addresses(msg: Message, name: str) -> list[tuple[str, str]]:
    """As _addresses, with "<>" for each address the parser rejects."""
    pairs: list[tuple[str, str]] = []
    size = 0
    for raw in _raw_values(msg, name):
        size += len(raw) + 1
        if size > _MAX_HEADER + 1:  # the limit holds for all of them together
            break
        for display_name, address in _header_addresses(name, raw):
            if cleaned := _one_line(address).strip().lower():
                pairs.append((_one_line(display_name).strip(), cleaned))
    return pairs


def _reply_to(msg: Message, sender: str) -> str | None:
    """The first Reply-To address outside the sender's organisation, because a reply goes to
    all of them, else the first one. "<>" when nothing is outside but something cannot be
    read, so that it does not pass for a harmless or missing Reply-To."""
    size = sum(len(str(value)) for key, value in msg.raw_items() if key.lower() == "reply-to")
    if size > _MAX_HEADER:
        return _UNREADABLE  # the part that would be cut may hold the address that matters
    addresses = [address for _, address in _all_addresses(msg, "Reply-To")]
    if not addresses:
        present = any(value.strip() for value in _raw_values(msg, "Reply-To"))
        return _UNREADABLE if present else None
    home = registrable_domain(domain_of(sender))
    readable = [address for address in addresses if address != _UNREADABLE]
    outside = [a for a in readable if registrable_domain(domain_of(a)) != home]
    if outside:
        return outside[0]
    return addresses[0] if len(readable) == len(addresses) else _UNREADABLE


def _header_addresses(name: str, raw: str) -> list[tuple[str, str]]:
    """Addresses as the stdlib parser reads them; the legacy parser when that one fails
    or would take too long."""
    parsed: list[tuple[str, str]] | None = None
    if len(raw) <= _MAX_STRUCTURED:
        parsed = _safely(
            lambda: [
                (a.display_name, a.addr_spec) for a in _POLICY.header_factory(name, raw).addresses
            ],
            None,
        )
    if parsed is None:
        # The legacy parser recurses once per nested comment: deep nesting raises.
        return _safely(
            lambda: [(_decode_words(display_name), a) for display_name, a in getaddresses([raw])],
            [],
        )
    return parsed


def _references(msg: Message) -> list[str]:
    """The message ids this mail answers, oldest first; In-Reply-To when there is no References."""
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


# --------------------------------------------------------------------------- body

# Text codecs Python accepts as a charset that no mail client decodes. Decoding them
# would show the model other text than the reader sees, and punycode is quadratic.
_NOT_MAIL_CHARSETS = frozenset({"punycode", "idna", "unicode-escape", "raw-unicode-escape"})
_WORD = re.compile(r"\w+")
# The share of one part's words the other may lack: a signature or footer is often in one only.
_MAX_MISSING_SHARE = 0.3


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
    anchors: list[Link] = []
    base = ""
    bare_urls = _bare_urls(text)
    if html is not None:
        markup = _part_text(html).replace("\x00", "")
        soup = _soup(_cut_html(markup))
        base = _base_href(soup)
        _drop_invisible(soup)
        rendering = _render(soup)
        anchors = rendering.anchors
        if len(base) > _MAX_BASE:
            anchors, base = [Link(url=base), *anchors], ""
        bare_urls += rendering.unlinked_urls + _bare_urls(markup[_MAX_HTML:])
        if not text or _disagree(text, rendering.text):
            text = rendering.text
    names = [
        name
        for part in leaves
        if part is not plain and part is not html and (name := _filename(part))
    ]
    links = _unique([*anchors, *(Link(url=url) for url in bare_urls)])[:_MAX_LINKS]
    if base:
        links = [Link(url=resolve_link(link.url, base), text=link.text) for link in links]
    return _Body(text=text, links=links, attachment_names=names)


def _disagree(plain: str, html: str) -> bool:
    """Whether the text/plain part tells the model something else than the HTML part tells
    the reader: too many words are in one part only, or the numbers (times, dates, amounts)
    differ in value or order. URLs are left out, since HTML hides them behind link text. An
    HTML part without text disagrees with nothing."""
    plain_words, html_words = (
        _WORD.findall(_BARE_URL.sub(" ", text).casefold()) for text in (plain, html)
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
    return _safely(part.get_content_type, "application/octet-stream")


def _text_part(leaves: list[EmailMessage], content_type: str) -> EmailMessage | None:
    """The first inline part of this type; text attachments are never the body."""
    for part in leaves:
        if _content_type(part) == content_type and not _safely(part.is_attachment, True):
            return part
    return None


def _part_text(part: EmailMessage) -> str:
    payload = _safely(lambda: part.get_payload(decode=True), None)
    if not isinstance(payload, bytes):
        return ""
    return _decode_bytes(payload, _safely(part.get_content_charset, None))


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
    name = _safely(part.get_filename, None)
    return _one_line(name).strip() if name else ""


# --------------------------------------------------------------------------- links

# trim_email makes the short list for the model; the signals should see every link.
_MAX_LINKS = 1000
# A longer <base href> is reported as a link of its own instead of being copied into each.
_MAX_BASE = 2000
_BARE_URL = re.compile(r"https?://[^\s<>\"'`]+", re.IGNORECASE)
_SENTENCE_PUNCTUATION = ".,;:!?"
_OPENERS = {")": "(", "]": "["}


def _bare_urls(text: str) -> list[str]:
    """The http(s) URLs written out in the text, as a mail client would link them."""
    urls = []
    for match in _BARE_URL.finditer(text):
        url = _trim_url(match.group())
        if url.partition("://")[2]:
            urls.append(url)
    return urls


def _trim_url(url: str) -> str:
    """Drop punctuation that ends the sentence rather than the URL; a closing bracket stays
    when the URL also contains its opener, as in .../Foo_(bar). Linear in the length."""
    closers = {closer: url.count(closer) for closer in _OPENERS}
    openers = {closer: url.count(opener) for closer, opener in _OPENERS.items()}
    end = len(url)
    while end:
        last = url[end - 1]
        if last in _OPENERS and closers[last] > openers[last]:
            closers[last] -= 1
        elif last not in _SENTENCE_PUNCTUATION:
            break
        end -= 1
    return url[:end]


def _unique(links: list[Link]) -> list[Link]:
    """Links without repeats of the same (url, text), in first-seen order."""
    seen: set[tuple[str, str]] = set()
    unique = []
    for link in links:
        if (link.url, link.text) not in seen:
            seen.add((link.url, link.text))
            unique.append(link)
    return unique


# --------------------------------------------------------------------------- html

# Never rendered as text.
_DROPPED_TAGS = ["head", "script", "style", "template", "title"]
# Rendered on their own lines.
_BLOCK_TAGS = [
    "address", "article", "aside", "blockquote", "dd", "div", "dl", "dt", "fieldset",
    "figcaption", "figure", "footer", "form", "h1", "h2", "h3", "h4", "h5", "h6", "header",
    "hr", "li", "main", "nav", "ol", "p", "pre", "section", "table", "td", "th", "tr", "ul",
]  # fmt: skip
# Inline styles: a zero opacity or font size hides, as do display:none and
# visibility:hidden. Values are compared lower-cased and stripped; an invalid value (a
# unit on an opacity, an unknown unit) is ignored by browsers and hides nothing.
_ZERO = r"(?:0+(?:\.0*)?|\.0+)"
_ZERO_OPACITY = re.compile(rf"{_ZERO}%?")
_ZERO_SIZE = re.compile(rf"{_ZERO}(?:%|px|pt|pc|em|rem|ex|ch|in|cm|mm|q|vw|vh|vmin|vmax)?")
_CSS_COMMENT = re.compile(r"/\*.*?(?:\*/|$)", re.DOTALL)
_CSS_NAME = re.compile(r"-?[a-z_][a-z0-9_-]*")
_IMPORTANT = re.compile(r"\s*!\s*important$")
_WHITESPACE = re.compile(r"\s+")


def _cut_html(html: str) -> str:
    """The HTML within the size limit. A comment or tag the cut would leave open goes too,
    because the parser would show its inside as text."""
    if len(html) <= _MAX_HTML:
        return html
    html = html[:_MAX_HTML]
    for opener, closer in (("<!--", "-->"), ("<", ">")):
        unclosed = html.find(opener, html.rfind(closer) + 1)
        if unclosed >= 0:
            html = html[:unclosed]
    return html


def _soup(html: str) -> BeautifulSoup:
    """Parsed HTML. A repeated attribute keeps its first value, as in browsers: otherwise a
    second href or style would decide what the model sees while the first decides what the
    reader sees."""
    return BeautifulSoup(html, "html.parser", on_duplicate_attribute="ignore")


def _base_href(soup: BeautifulSoup) -> str:
    """The address relative links start from: the first <base> that has an href."""
    base = soup.find("base", href=True)
    href = base.get("href") if isinstance(base, Tag) else None
    return href.strip() if isinstance(href, str) else ""


def _drop_invisible(soup: BeautifulSoup) -> None:
    """Remove what a reader never sees: scripts, styles, the head and hidden elements.
    Hidden text is a common way to smuggle instructions to a model."""
    for tag in [*soup.find_all(_DROPPED_TAGS), *soup.find_all(_is_hidden)]:
        if not tag.decomposed:
            tag.decompose()


def _is_hidden(tag: Tag) -> bool:
    style = tag.get("style")
    declared = _declarations(style) if isinstance(style, str) else {}
    display = declared.get("display")
    # The hidden attribute is only a default style: an inline display overrides it.
    if tag.has_attr("hidden") and display in (None, "none"):
        return True
    return (
        display == "none"
        or declared.get("visibility") == "hidden"
        or _ZERO_OPACITY.fullmatch(declared.get("opacity", "1")) is not None
        or _ZERO_SIZE.fullmatch(declared.get("font-size", "1")) is not None
    )


def _declarations(style: str) -> dict[str, str]:
    """The value each property of an inline style ends up with, as in the CSS cascade:
    the last declaration wins and an !important one beats every normal one."""
    normal: dict[str, str] = {}
    important: dict[str, str] = {}
    for declaration in _CSS_COMMENT.sub(" ", style).lower().split(";"):
        name, colon, value = (part.strip() for part in declaration.partition(":"))
        if not colon or not _CSS_NAME.fullmatch(name):  # "dis play" is no property
            continue
        value, flagged = _IMPORTANT.subn("", value)
        (important if flagged else normal)[name] = value
    return normal | important


@dataclass(frozen=True)
class _Rendering:
    """What a reader of an HTML body sees."""

    text: str
    anchors: list[Link]
    unlinked_urls: list[str]  # URLs written as text outside anchors; mail clients link them


def _render(soup: BeautifulSoup) -> _Rendering:
    """Text, anchors and unlinked URLs of the HTML, in one pass over the tree.

    One line per block element or <br>; whitespace in the source, line breaks included,
    collapses to a space. An anchor's text runs until it ends or the next anchor starts,
    because browsers never nest anchors. Iterative and linear on purpose: hostile mail can
    nest elements far deeper than the recursion limit.
    """
    chunks: list[str] = []
    anchors: list[Link] = []
    urls: list[str] = []
    open_anchor: tuple[Tag, str, int] | None = None  # element, href, index of its first chunk
    stack: list[tuple[PageElement, bool]] = [(soup, False)]
    while stack:
        node, leaving = stack.pop()
        if isinstance(node, Tag):
            if node.name in _BLOCK_TAGS or node.name == "br":
                chunks.append("\n")
            if node.name == "a" and open_anchor and (not leaving or open_anchor[0] is node):
                _, href, start = open_anchor
                anchors.extend(_anchor_link(href, chunks[start:]))
                open_anchor = None
            if not leaving:
                target = node.get("href") if node.name == "a" else None
                if isinstance(target, str):
                    open_anchor = (node, target, len(chunks))
                anchors.extend(_other_target(node))
                stack.append((node, True))
                stack.extend((child, False) for child in reversed(node.contents))
        elif type(node) is NavigableString:  # not comments, doctypes or CDATA
            chunks.append(_WHITESPACE.sub(" ", node))
            if open_anchor is None:
                urls.extend(_bare_urls(node))
    lines = (line.strip() for line in "".join(chunks).split("\n"))
    return _Rendering(
        text="\n".join(line for line in lines if line), anchors=anchors, unlinked_urls=urls
    )


# Clickable targets besides <a href>: the element, its attribute and the text it shows.
_OTHER_TARGETS = {
    "area": ("href", "alt"),
    "form": ("action", None),
    "button": ("formaction", None),
    "input": ("formaction", None),
}


def _other_target(tag: Tag) -> list[Link]:
    """The link of a clickable element other than <a>, or nothing."""
    attribute, label = _OTHER_TARGETS.get(tag.name, (None, None))
    target = tag.get(attribute) if attribute else None
    text = tag.get(label) if label else None
    if not isinstance(target, str):
        return []
    return _anchor_link(target, [text] if isinstance(text, str) else [])


def _anchor_link(href: str, chunks: list[str]) -> list[Link]:
    """The target as a link, or nothing for an empty or mailto: target."""
    url = href.strip()
    if not url or url.lower().startswith("mailto:"):
        return []
    return [Link(url=url, text=" ".join("".join(chunks).split()))]


# --------------------------------------------------------------------------- quoted replies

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
