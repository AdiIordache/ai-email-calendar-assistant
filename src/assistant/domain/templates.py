"""Fixed reply texts, the only replies the system sends without the manager reading them.

The wording is fixed in code. The only text taken from the incoming email is the sender's
name in the greeting, reduced to letters so it can carry neither a link nor an address.
"""

from __future__ import annotations

import re
import unicodedata

from assistant.domain.characters import CONTROL_FORMAT_AND_SURROGATE
from assistant.domain.models import Language, TemplateId

# Fillers that render blank but are not whitespace: Hangul fillers and the blank braille cell.
_BLANK_LOOKING = frozenset("\u115f\u1160\u2800\u3164\uffa0")
# Re:, Re[2]:, AW: (German), Antw:/Antwort: (Dutch, German), SV: (Nordic) and the
# full-width "Re" with a full-width colon (East Asian clients); any case, spaces allowed
# before the colon.
_REPLY_PREFIX = re.compile(
    r"(?:re(?:\[\d+\])?|aw|antw(?:ort)?|sv|\uff52\uff45)\s*[:\uff1a]", re.IGNORECASE
)
_NAME_MAX_CHARS = 64
_NAME_PUNCTUATION = "'-\u2019"

# Defanging: written so that applying it twice changes nothing.
_HTTP_SCHEME = re.compile(r"http(s?)://", re.IGNORECASE)
_WWW = re.compile(r"(www)\.", re.IGNORECASE)
# A dot (or an IDNA full stop) between two letters, digits or hyphens: every dot inside a
# host name or path, so nothing that reads as "label.label" stays clickable.
_HOST_DOT = re.compile(r"(?<=[^\W_]|-)[.\u3002\uff0e\uff61](?=[^\W_]|-)")

_GREETING = {Language.EN: "Hello", Language.DE: "Guten Tag"}
_CLOSING = {Language.EN: "Best regards,", Language.DE: "Freundliche Grüße"}
_SIGNATURE = {
    Language.EN: "The automated assistant",
    Language.DE: "Der automatische Assistent",
}
_OF = {Language.EN: "of", Language.DE: "von"}
_AUTOMATED = {
    Language.EN: "This is an automated reply.",
    Language.DE: "Dies ist eine automatische Antwort.",
}
# The German texts start in lower case: the greeting before them ends with a comma.
_TEXT = {
    (TemplateId.SALES_DECLINE, Language.EN): (
        "Thank you for reaching out and for your interest. Your offer is not a fit for us "
        "at the moment. If that changes, we will get in touch with you."
    ),
    (TemplateId.SALES_DECLINE, Language.DE): (
        "vielen Dank für Ihre Nachricht und Ihr Interesse. Ihr Angebot passt im Moment "
        "nicht zu uns. Sollte sich das ändern, melden wir uns bei Ihnen."
    ),
    (TemplateId.ACKNOWLEDGE, Language.EN): (
        "Thank you for your message. This is a short confirmation that we have received it."
    ),
    (TemplateId.ACKNOWLEDGE, Language.DE): (
        "vielen Dank für Ihre Nachricht. Hiermit bestätigen wir, dass sie bei uns eingegangen ist."
    ),
    (TemplateId.THANK_YOU, Language.EN): (
        "Thank you for your message and for keeping us informed."
    ),
    (TemplateId.THANK_YOU, Language.DE): (
        "vielen Dank für Ihre Nachricht und dafür, dass Sie uns auf dem Laufenden halten."
    ),
}


def single_line(text: str) -> str:
    """The text on one line: whitespace runs become one space, invisible characters go.

    Used wherever outside text is shown inside our own text, so it can never start a
    line of its own or hide characters from the reader.
    """
    kept = (" " if ch.isspace() else ch for ch in text if ch.isspace() or not _is_invisible(ch))
    return " ".join("".join(kept).split())


def capped_line(text: str, limit: int) -> str:
    """Outside text on one line, invisible characters removed, at most ``limit`` long."""
    flat = single_line(text)
    return flat if len(flat) <= limit else flat[: limit - 1].rstrip() + "\u2026"


def _is_invisible(ch: str) -> bool:
    return unicodedata.category(ch) in CONTROL_FORMAT_AND_SURROGATE or ch in _BLANK_LOOKING


def defang_links(text: str, *, strict: bool) -> str:
    """The text with its links made unclickable for mail clients that linkify plain text.

    Always: "http://" becomes "hxxp[:]//", "https://" becomes "hxxps[:]//", any other
    "://" becomes "[:]//", and "www." becomes "www[.]". With ``strict`` (the message shows
    phishing signs) every dot between two letters, digits or hyphens also becomes "[.]",
    so bare host names such as "evil.example/login" are defanged as well.
    """
    text = _HTTP_SCHEME.sub(r"hxxp\1://", text).replace("://", "[:]//")
    text = _WWW.sub(r"\1[.]", text)
    return _HOST_DOT.sub("[.]", text) if strict else text


def reply_subject(original_subject: str) -> str:
    """The subject of a reply, on one line.

    Kept as it is when it already starts with a reply prefix, otherwise with "Re: " in front.
    Forward prefixes (Fwd:, WG:) do not count.
    """
    subject = single_line(original_subject)
    if _REPLY_PREFIX.match(subject):
        return subject
    return f"Re: {subject}".rstrip()


def render_template(
    template: TemplateId,
    language: Language,
    *,
    sender_name: str | None,
    manager_name: str,
    original_subject: str,
) -> tuple[str, str]:
    """The (subject, body) of a template reply. Languages other than German get English."""
    lang = Language.DE if language is Language.DE else Language.EN
    name = _greeting_name(sender_name)
    greeting = f"{_GREETING[lang]} {name}," if name else f"{_GREETING[lang]},"
    manager = single_line(manager_name)
    signature = f"{_SIGNATURE[lang]} {_OF[lang]} {manager}" if manager else _SIGNATURE[lang]
    body = "\n".join(
        [
            greeting,
            "",
            _TEXT[template, lang],
            "",
            _CLOSING[lang],
            signature,
            "",
            _AUTOMATED[lang],
        ]
    )
    return reply_subject(original_subject), body


def _greeting_name(sender_name: str | None) -> str | None:
    """The sender's display name reduced to letters, spaces, apostrophes and hyphens.

    Dots, slashes, digits and symbols become spaces, so a name like "evil.example/login"
    cannot turn into a link in the reply. A name holding an address is not used at all.
    """
    if sender_name is None or "@" in sender_name:
        return None
    letters = "".join(ch if _is_name_char(ch) else " " for ch in sender_name)
    name = " ".join(letters.split())[:_NAME_MAX_CHARS].strip(" " + _NAME_PUNCTUATION)
    return name if any(ch.isalpha() for ch in name) else None


def _is_name_char(ch: str) -> bool:
    return ch.isalpha() or unicodedata.category(ch).startswith("M") or ch in _NAME_PUNCTUATION
