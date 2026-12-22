"""URLs and host names, read the way browsers and mail clients read them.

The parser uses this to collect the links of a mail, the signals to judge them.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import unquote, urljoin

# Second labels under which country domains register names one level deeper: shop.co.uk and
# shop.com.ar are organisations, co.uk and com.ar are not. Reading a real two-label domain
# as such a suffix only makes a comparison stricter.
_SECOND_LEVEL = frozenset({
    "ac", "co", "com", "edu", "go", "gob", "gov", "gouv", "mil", "ne", "net", "or", "org",
})  # fmt: skip
# Schemes for which browsers treat "\" like "/" and do not require the "//".
_SPECIAL_SCHEMES = frozenset({"http", "https", "ftp", "ws", "wss"})
_SCHEME = re.compile(r"([a-z][a-z0-9+.-]*):", re.IGNORECASE)
_PROTOCOL_RELATIVE = re.compile(r"[/\\]{2}")
_AUTHORITY_END = re.compile(r"[/\\?#]")
_URL_NOISE = re.compile(r"[\t\n\r]")
_C0_AND_SPACE = "".join(chr(code) for code in range(0x21))
# A last label browsers read as a number, so the host is an IPv4 address in decimal, hex
# or octal spelling (http://3405803777/, http://0xcb007101/).
_NUMERIC_LABEL = re.compile(r"[0-9]+|0x[0-9a-f]*")
_BARE_URL = re.compile(r"https?://[^\s<>\"'`]+", re.IGNORECASE)
_SENTENCE_PUNCTUATION = ".,;:!?"
_OPENERS = {")": "(", "]": "["}


# --------------------------------------------------------------------------- hosts


def domain_of(address: str) -> str:
    """The part after the last "@", or "" for text without one."""
    return address.rpartition("@")[2] if "@" in address else ""


def registrable_domain(host: str) -> str:
    """The registrable domain by a small heuristic: the last two labels, or three under a
    known second-level suffix such as co.uk. An IP address stands for itself."""
    host = ascii_host(host.strip("[]"))
    if is_ip_host(host):
        return host
    labels = host.split(".")
    country = len(labels) > 1 and len(labels[-1]) == 2
    keep = 3 if country and labels[-2] in _SECOND_LEVEL else 2
    return ".".join(labels[-keep:])


def ascii_host(host: str) -> str:
    """The host as a browser sends it: lower-case, non-ASCII labels in IDNA form."""
    labels = []
    for label in host.strip().lower().rstrip(".").split("."):
        try:
            labels.append(label if label.isascii() else label.encode("idna").decode("ascii"))
        except UnicodeError:  # not encodable: keep it, it still counts as internationalised
            labels.append(label)
    return ".".join(labels)


def is_ip_host(host: str) -> bool:
    """Whether a browser reads the host as an IP address, in whatever spelling."""
    return ":" in host or _NUMERIC_LABEL.fullmatch(host.rpartition(".")[2]) is not None


# --------------------------------------------------------------------------- where a link leads


@dataclass(frozen=True)
class Target:
    """Where a browser would go."""

    host: str  # lower-case, IDNA (ASCII) form, without brackets or trailing dot
    userinfo: bool  # "user@" before the host


def link_scheme(url: str) -> str | None:
    """The lower-case scheme a browser reads in the URL; None for a URL without one."""
    scheme = _SCHEME.match(_as_browser_reads(url))
    return scheme.group(1).lower() if scheme else None


def link_target(url: str) -> Target | None:
    """Host and userinfo of an absolute or protocol-relative URL, read the way browsers
    read it; None for relative, mailto:, javascript: and similar links."""
    url = _as_browser_reads(url)
    scheme = _SCHEME.match(url)
    if scheme:
        rest = url[scheme.end() :]
        if scheme.group(1).lower() in _SPECIAL_SCHEMES:
            rest = rest.lstrip("/\\")
        elif rest.startswith("//"):
            rest = rest[2:]
        else:
            return None
    elif _PROTOCOL_RELATIVE.match(url):  # against a web mail page "\" is read as "/"
        rest = url.lstrip("/\\")
    else:
        return None
    authority = _AUTHORITY_END.split(rest, maxsplit=1)[0]
    _, at, hostport = authority.rpartition("@")
    if hostport.startswith("["):
        host = hostport[1:].partition("]")[0]
    else:
        host = unquote(hostport.partition(":")[0])
    host = ascii_host(host)
    return Target(host=host, userinfo=bool(at)) if host else None


def resolve_link(url: str, base: str) -> str:
    """Where ``url`` leads in a page whose <base href> is ``base``; ``url`` itself when it
    names its own host or scheme, or when the base names no host."""
    base, relative = _as_browser_reads(base), _as_browser_reads(url)
    if link_target(base) is None or _PROTOCOL_RELATIVE.match(relative):
        return url
    base = base.replace("\\", "/")
    base_scheme, scheme = _SCHEME.match(base), _SCHEME.match(relative)
    prefix = base_scheme.group() if base_scheme else ""
    if scheme:
        rest = relative[scheme.end() :]
        # "https:login" is relative in an https page: browsers ignore the repeated scheme.
        if scheme.group().lower() != prefix.lower() or rest.startswith(("/", "\\")):
            return url
        relative = rest
    try:
        # Browsers do not need the slashes after the scheme, urljoin does.
        joined = urljoin(f"//{base[len(prefix) :].lstrip('/')}", relative.replace("\\", "/"))
    except ValueError:  # brackets that hold no IPv6 address
        return url
    return prefix + joined


def _as_browser_reads(url: str) -> str:
    """The URL without the characters browsers ignore in it."""
    return _URL_NOISE.sub("", url).strip(_C0_AND_SPACE)


# --------------------------------------------------------------------------- URLs in text


def bare_urls(text: str) -> list[str]:
    """The http(s) URLs written out in the text, as a mail client would link them."""
    urls = []
    for match in _BARE_URL.finditer(text):
        url = _trim_url(match.group())
        if url.partition("://")[2]:
            urls.append(url)
    return urls


def without_urls(text: str) -> str:
    """The text with a space in place of every http(s) URL."""
    return _BARE_URL.sub(" ", text)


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
