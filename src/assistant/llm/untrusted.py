"""Make text taken from an email safe to put into a prompt.

Invisible and control characters are removed, link targets are reduced to their host, single-line
fields are kept on one line, and every angle bracket is replaced, so that nothing in an email can
open or close a block of the prompt. What comes out is sent to the model: a change here needs a new
``llm.prompts.PROMPT_VERSION``.
"""

from __future__ import annotations

import re
import unicodedata
from urllib.parse import urlsplit

from assistant.domain.characters import CONTROL_FORMAT_AND_SURROGATE

# Angle brackets in untrusted text become single guillemets, and so do the characters that
# read as one (fullwidth and small forms, CJK, technical and mathematical angle brackets,
# ornaments, modifier arrowheads), so no look-alike can forge one of our tags.
LEFT_MARK = "\u2039"
RIGHT_MARK = "\u203a"
_LEFT_LOOK_ALIKES = "<\uff1c\ufe64\u2329\u3008\u27e8\u29fc\u2770\u276e\u02c2"
_RIGHT_LOOK_ALIKES = ">\uff1e\ufe65\u232a\u3009\u27e9\u29fd\u2771\u276f\u02c3"
_BRACKETS = str.maketrans(
    {c: LEFT_MARK for c in _LEFT_LOOK_ALIKES} | {c: RIGHT_MARK for c in _RIGHT_LOOK_ALIKES}
)
# Inside a quoted value (link text, attachment name) every double-quote look-alike becomes '.
_QUOTES = str.maketrans(dict.fromkeys('"\u201c\u201d\u201e\u201f\u2033\u2036\uff02', "'"))
_LINE_BREAKS = re.compile("\r\n|[\r\u0085\u2028\u2029]")
_VARIATION_SELECTORS = re.compile("[\ufe00-\ufe0f\U000e0100-\U000e01ef]")
NON_LATIN_HOST_NOTE = "(the host name uses non-Latin or look-alike letters)"
_URL = re.compile(r"(?i)\b(?:https?://|www\.)[^\s<>\"']+")
MAX_LINE_CHARS = 300


def clean_text(text: str) -> str:
    """Text of several lines with "\\n" line ends and without invisible characters.

    Not safe for a prompt yet: pass each part to ``untrusted_block``."""
    return _strip_invisible(_unify_newlines(text))


def untrusted_block(text: str) -> str:
    """Text of several lines that is safe inside the email block of a prompt."""
    return _neutralise(replace_urls(text))


def prompt_line(text: str, *, limit: int = MAX_LINE_CHARS) -> str:
    """One line of untrusted text: no line breaks, no invisible characters, bounded length."""
    flat = " ".join(_strip_invisible(text).split())
    clipped = flat if len(flat) <= limit else flat[: limit - 1] + "…"
    return _neutralise(clipped)


def in_quotes(text: str) -> str:
    """``text``, a line from ``prompt_line``, in double quotes; quote marks inside it become ' so
    it cannot close them."""
    return f'"{text.translate(_QUOTES)}"'


def replace_urls(text: str) -> str:
    """The text with only the host of every URL in it."""
    return _URL.sub(lambda m: f"[link: {host_of(m.group(0))}]", text)


def host_of(url: str) -> str:
    """The host a browser would open for ``url``, the only part of a link the model sees."""
    # Browsers read a backslash in a web URL as a slash: "https://evil.example\@paypal.com"
    # opens evil.example, while urlsplit would report paypal.com.
    candidate = url.strip().replace("\\", "/")
    if "://" not in candidate:
        candidate = f"http://{candidate}"
    try:
        host = urlsplit(candidate).hostname
    except ValueError:
        host = None
    if not host:
        return "(unreadable link)"
    shown = host if host.isascii() else _punycode(host)
    if not host.isascii() or any(label.startswith("xn--") for label in shown.split(".")):
        return f"{prompt_line(shown)} {NON_LATIN_HOST_NOTE}"
    return prompt_line(shown)


def _punycode(host: str) -> str:
    """The ASCII form a browser resolves (IDNA, which also folds fullwidth letters)."""
    try:
        return host.encode("idna").decode("ascii")
    except UnicodeError:
        return ".".join(
            label if label.isascii() else "xn--" + label.encode("punycode").decode("ascii")
            for label in host.split(".")
        )


def _unify_newlines(text: str) -> str:
    """CR LF, CR and the Unicode line breaks (NEL, line and paragraph separators) become LF."""
    return _LINE_BREAKS.sub("\n", text)


def _strip_invisible(text: str) -> str:
    """Remove control and format characters (zero-width, bidi overrides, BOM), variation
    selectors (which can carry hidden data) and lone surrogates (which UTF-8 cannot encode,
    so no request holding one could be sent); keep \\n and \\t."""
    return "".join(
        c
        for c in _VARIATION_SELECTORS.sub("", text)
        if c in "\n\t" or unicodedata.category(c) not in CONTROL_FORMAT_AND_SURROGATE
    )


def _neutralise(text: str) -> str:
    """No tag from the email can open or close one of our blocks, not even a look-alike."""
    return text.translate(_BRACKETS)
