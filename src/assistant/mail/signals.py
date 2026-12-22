"""Deterministic facts about an email, computed before any model call.

Pure functions of the parsed ``Email`` and the configuration. Everything here treats the
message as attacker-controlled: only what the receiving server vouches for is trusted.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from urllib.parse import unquote, urljoin

from assistant.domain.models import AuthResult, Email, Link, Signals


def compute_signals(
    email: Email,
    *,
    internal_domains: list[str],
    own_address: str,
    auth_serv_id: str = "mx.google.com",
) -> Signals:
    """Signals for one email.

    ``auth_serv_id`` names the receiving server whose Authentication-Results header is
    trusted; every other instance may have been written by the sender.
    """
    headers = email.headers
    sender_domain = domain_of(email.from_address)
    spf, dkim, dmarc = _authentication(
        headers.get("authentication-results", ""), auth_serv_id, sender_domain
    )
    own = own_address.strip().lower()
    return Signals(
        sender_domain=sender_domain,
        # Internal trust is earned, not assumed: the receiving server must have verified
        # this very domain. A domain without a DMARC record, or a lookup that failed,
        # reads NONE, and anyone can write such a From.
        sender_is_internal=dmarc is AuthResult.PASS
        and _is_internal(sender_domain, internal_domains),
        sender_is_noreply=_NO_REPLY.search(email.from_address.rpartition("@")[0]) is not None,
        is_from_self=bool(own) and email.from_address == own,
        is_bulk=_is_bulk(headers),
        is_auto_submitted=_is_auto_submitted(headers),
        spf=spf,
        dkim=dkim,
        dmarc=dmarc,
        suspicious_links=_suspicious_links(email.links),
        reply_to_mismatch=bool(email.reply_to)
        and registrable_domain(domain_of(email.reply_to or ""))
        != registrable_domain(sender_domain),
    )


# --------------------------------------------------------------------------- sender

# A no-reply style name as the whole local part or one of its separated words.
_NO_REPLY = re.compile(
    r"(?:^|[-_.+])"
    r"(?:no[-_.]?reply|do[-_.]?not[-_.]?reply|mailer[-_.]?daemon|postmaster|bounces?|notifications?)"
    r"(?:$|[-_.+])",
    re.IGNORECASE,
)
_BULK_PRECEDENCE = frozenset({"bulk", "list", "junk"})
_AUTO_REPLY_HEADERS = ("x-auto-response-suppress", "x-autoreply", "x-autorespond")
# Auto-Submitted's keyword is its first token; parameters and comments may follow.
_KEYWORD_END = re.compile(r"[\s;(]")


def domain_of(address: str) -> str:
    """The part after the last "@", or "" for text without one."""
    return address.rpartition("@")[2] if "@" in address else ""


def _is_internal(domain: str, internal_domains: list[str]) -> bool:
    """Whether the domain is an internal one or a subdomain of one."""
    domain = domain.lower().rstrip(".")
    for internal in internal_domains:
        parent = internal.strip().lower().strip(".")
        if parent and (domain == parent or domain.endswith(f".{parent}")):
            return True
    return False


def _is_bulk(headers: dict[str, str]) -> bool:
    if "list-unsubscribe" in headers or "list-id" in headers:
        return True
    values = headers.get("precedence", "").split("\n")
    return any(value.strip().lower() in _BULK_PRECEDENCE for value in values)


def _is_auto_submitted(headers: dict[str, str]) -> bool:
    """Whether a program sent the mail. "Auto-Submitted: no" means a person did (RFC 3834)."""
    if any(name in headers for name in _AUTO_REPLY_HEADERS):
        return True
    if "auto-submitted" not in headers:
        return False
    keywords = (
        _KEYWORD_END.split(value.strip(), maxsplit=1)[0]
        for value in headers["auto-submitted"].split("\n")
    )
    return any(keyword.lower() != "no" for keyword in keywords)


# --------------------------------------------------------------------------- links

_SHORTENERS = frozenset({
    "bit.ly", "bitly.com", "tinyurl.com", "t.co", "goo.gl", "ow.ly", "is.gd", "v.gd",
    "buff.ly", "rebrand.ly", "cutt.ly", "shorturl.at", "rb.gy", "t.ly", "tiny.cc", "bl.ink",
    "lnkd.in", "s.id", "qrco.de", "shorte.st", "adf.ly", "bit.do", "tr.im", "x.co",
})  # fmt: skip
# Second labels under which country domains register names one level deeper: shop.co.uk and
# shop.com.ar are organisations, co.uk and com.ar are not. Reading a real two-label domain
# as such a suffix only makes a comparison stricter.
_SECOND_LEVEL = frozenset({
    "ac", "co", "com", "edu", "go", "gob", "gov", "gouv", "mil", "ne", "net", "or", "org",
})  # fmt: skip
# Link text ending like a file name names a file, not a domain ("invoice-2024.pdf").
_FILE_EXTENSIONS = frozenset({
    "pdf", "doc", "docx", "xls", "xlsx", "ppt", "pptx", "csv", "txt", "rtf", "odt", "ods",
    "png", "jpg", "jpeg", "gif", "svg", "zip", "rar", "gz", "ics", "eml", "msg", "htm", "html",
})  # fmt: skip
# Schemes for which browsers treat "\" like "/" and do not require the "//".
_SPECIAL_SCHEMES = frozenset({"http", "https", "ftp", "ws", "wss"})
# Targets that run code, show a page the sender wrote, or open the reader's own files.
_DANGEROUS_SCHEMES = frozenset({"javascript", "vbscript", "data", "file"})
_SCHEME = re.compile(r"([a-z][a-z0-9+.-]*):", re.IGNORECASE)
_HTTP_SCHEME = re.compile(r"https?://", re.IGNORECASE)
_PROTOCOL_RELATIVE = re.compile(r"[/\\]{2}")
_AUTHORITY_END = re.compile(r"[/\\?#]")
_URL_NOISE = re.compile(r"[\t\n\r]")
_C0_AND_SPACE = "".join(chr(code) for code in range(0x21))
# A last label browsers read as a number, so the host is an IPv4 address in decimal, hex
# or octal spelling (http://3405803777/, http://0xcb007101/).
_NUMERIC_LABEL = re.compile(r"[0-9]+|0x[0-9a-f]*")
_IDEOGRAPHIC_STOPS = str.maketrans({"\u3002": ".", "\uff61": "."})
_ENCLOSING = "()[]{}<>\"'\u00ab\u00bb\u201c\u201d\u2018\u2019"
_DOMAIN_TEXT = re.compile(
    r"(?:[^\W_](?:[\w-]*[^\W_])?\.)+[^\W\d_]{2,63}\.?(?::[0-9]+)?(?:[/?#]\S*)?"
)


@dataclass(frozen=True)
class _Target:
    """Where a browser would go."""

    host: str  # lower-case, IDNA (ASCII) form, without brackets or trailing dot
    userinfo: bool  # "user@" before the host


def _suspicious_links(links: list[Link]) -> list[str]:
    """Findings as "<reason>:<url>", without repeats; one link can have several."""
    findings: list[str] = []
    for link in links:
        scheme = _SCHEME.match(_as_browser_reads(link.url))
        if scheme and scheme.group(1).lower() in _DANGEROUS_SCHEMES:
            findings.append(f"dangerous_scheme:{link.url}")
        target = _target(link.url)
        if target is not None:
            findings.extend(f"{reason}:{link.url}" for reason in _reasons(target, link.text))
    return list(dict.fromkeys(findings))


def _reasons(target: _Target, text: str) -> list[str]:
    ip = _looks_like_ip(target.host)
    labels = target.host.split(".")
    checks = [
        ("ip_host", ip),
        ("punycode", not ip and any(_is_idn(label) for label in labels)),
        ("shortener", target.host.removeprefix("www.") in _SHORTENERS),
        ("userinfo", target.userinfo),
        ("text_domain_mismatch", _text_names_another_domain(text, target)),
    ]
    return [reason for reason, found in checks if found]


def _as_browser_reads(url: str) -> str:
    """The URL without the characters browsers ignore in it."""
    return _URL_NOISE.sub("", url).strip(_C0_AND_SPACE)


def resolve_link(url: str, base: str) -> str:
    """Where ``url`` leads in a page whose <base href> is ``base``; ``url`` itself when it
    names its own host or scheme, or when the base names no host."""
    base, relative = _as_browser_reads(base), _as_browser_reads(url)
    if _target(base) is None or _PROTOCOL_RELATIVE.match(relative):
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


def _target(url: str) -> _Target | None:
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
    host = _ascii_host(host)
    return _Target(host=host, userinfo=bool(at)) if host else None


def _ascii_host(host: str) -> str:
    """The host as a browser sends it: lower-case, non-ASCII labels in IDNA form."""
    labels = []
    for label in host.strip().lower().rstrip(".").split("."):
        try:
            labels.append(label if label.isascii() else label.encode("idna").decode("ascii"))
        except UnicodeError:  # not encodable: keep it, it still counts as internationalised
            labels.append(label)
    return ".".join(labels)


def _looks_like_ip(host: str) -> bool:
    return ":" in host or _NUMERIC_LABEL.fullmatch(host.rpartition(".")[2]) is not None


def _is_idn(label: str) -> bool:
    return label.startswith("xn--") or not label.isascii()


def _text_names_another_domain(text: str, target: _Target) -> bool:
    shown = _text_host(text)
    return shown is not None and registrable_domain(shown) != registrable_domain(target.host)


def _text_host(text: str) -> str | None:
    """The host named by link text that itself looks like a URL or a domain name."""
    text = _as_read(text)
    if not text or any(char.isspace() for char in text):
        return None
    if _HTTP_SCHEME.match(text):
        shown = _target(text)
        return shown.host if shown else None
    if "@" in text or not _DOMAIN_TEXT.fullmatch(text):  # an e-mail address, or no domain
        return None
    shown = _target(f"http://{text}")
    if shown is None or shown.host.rpartition(".")[2] in _FILE_EXTENSIONS:
        return None
    return shown.host


def _as_read(text: str) -> str:
    """Link text as a reader takes it in: compatibility forms folded (fullwidth letters and
    dots), invisible format characters such as zero-width spaces and soft hyphens removed,
    ideographic full stops read as dots, and enclosing brackets or quotes dropped."""
    folded = unicodedata.normalize("NFKC", text).translate(_IDEOGRAPHIC_STOPS)
    visible = "".join(char for char in folded if unicodedata.category(char) != "Cf")
    return visible.strip().strip(_ENCLOSING).strip()


def registrable_domain(host: str) -> str:
    """The registrable domain by a small heuristic: the last two labels, or three under a
    known second-level suffix such as co.uk. An IP address stands for itself."""
    host = _ascii_host(host.strip("[]"))
    if _looks_like_ip(host):
        return host
    labels = host.split(".")
    country = len(labels) > 1 and len(labels[-1]) == 2
    keep = 3 if country and labels[-2] in _SECOND_LEVEL else 2
    return ".".join(labels[-keep:])


# --------------------------------------------------------------------------- authentication

_FOLDING_SPACE = re.compile(r"[ \t]+")
_METHOD_RESULT = re.compile(r"([a-z0-9_-]+)(?:/[0-9]+)?\s*=\s*([a-z0-9_-]+)", re.IGNORECASE)
_FAILURES = frozenset({"fail", "softfail", "permerror"})


def _authentication(
    header: str, auth_serv_id: str, sender_domain: str
) -> tuple[AuthResult, AuthResult, AuthResult]:
    """(spf, dkim, dmarc) from the first Authentication-Results instance whose authserv-id
    is ``auth_serv_id``. The receiving server adds its header on top, so the first trusted
    instance is the real one; later ones claiming the same id are forgeries.

    A DMARC pass counts only when it was given for ``sender_domain``: a From header with
    two addresses can make us read one sender while the server checked the other."""
    for instance in header.split("\n"):
        segments = _segments(instance)
        # Only ASCII space and tab separate tokens here (RFC 8601 CFWS); a split on
        # Unicode white space would turn "mx.google.com<NBSP>" into the trusted id.
        authserv = _FOLDING_SPACE.split(segments[0].strip(" \t"))
        if authserv[0].lower() == auth_serv_id.lower():
            return _results(segments[1:], sender_domain)
    return AuthResult.NONE, AuthResult.NONE, AuthResult.NONE


def _segments(value: str) -> list[str]:
    """Split on ";" outside quoted strings, dropping (comments). Comments carry text such
    as ARC's "dmarc=pass" that must not be read as a result."""
    segments: list[str] = []
    current: list[str] = []
    depth = 0  # comment nesting
    quoted = escaped = False
    for char in value:
        if escaped:
            escaped = False
            if not depth:
                current.append(char)
        elif char == "\\" and (quoted or depth):
            escaped = True
            if not depth:
                current.append(char)
        elif quoted:
            current.append(char)
            quoted = char != '"'
        elif depth:
            depth += {"(": 1, ")": -1}.get(char, 0)
        elif char == "(":
            depth = 1
            current.append(" ")
        elif char == ";":
            segments.append("".join(current))
            current = []
        else:
            current.append(char)
            quoted = char == '"'
    segments.append("".join(current))
    return segments


def _results(resinfos: list[str], sender_domain: str) -> tuple[AuthResult, AuthResult, AuthResult]:
    found: dict[str, list[str]] = {}
    dmarc: list[AuthResult] = []
    for resinfo in resinfos:
        match = _METHOD_RESULT.match(resinfo.strip())
        if not match:
            continue
        method, result = match.group(1).lower(), match.group(2).lower()
        if method == "dmarc":
            dmarc.append(_dmarc(result, resinfo, sender_domain))
        else:
            found.setdefault(method, []).append(result)
    spf = [_spf_or_dkim(result) for result in found.get("spf", [])]
    dkim = [_spf_or_dkim(result) for result in found.get("dkim", [])]
    return spf[0] if spf else AuthResult.NONE, _any_pass(dkim), _worst(dmarc)


def _spf_or_dkim(result: str) -> AuthResult:
    if result == "pass":
        return AuthResult.PASS
    return AuthResult.FAIL if result in _FAILURES else AuthResult.NONE


_HEADER_FROM = re.compile(r"\bheader\.from\s*=\s*([^\s;]+)", re.IGNORECASE)


def _dmarc(result: str, resinfo: str, sender_domain: str) -> AuthResult:
    """One DMARC result, a pass only when it was given for the sender's domain.

    Unlike for SPF and DKIM, permerror is no failure: it means the domain's DMARC record is
    broken, and a DMARC failure together with a suspicious link turns the mail into spam.
    """
    verdict = {"pass": AuthResult.PASS, "fail": AuthResult.FAIL}.get(result, AuthResult.NONE)
    if verdict is not AuthResult.PASS:
        return verdict
    # The server names the domain it checked: it must be the sender's own or a parent of it.
    # Comparing registrable domains is not enough, because that needs the full public suffix
    # list: two customers of com.ar or github.io would pass for one another.
    checked = [_ascii_host(domain.strip("\"'<>")) for domain in _HEADER_FROM.findall(resinfo)]
    sender = _ascii_host(sender_domain)
    fits = all(domain and f".{sender}".endswith(f".{domain}") for domain in checked)
    return verdict if fits else AuthResult.NONE


def _worst(results: list[AuthResult]) -> AuthResult:
    """Several DMARC results in one trusted header: FAIL beats NONE beats PASS, so text a
    sender manages to inject can never raise the verdict."""
    for wanted in (AuthResult.FAIL, AuthResult.NONE):
        if wanted in results:
            return wanted
    return AuthResult.PASS if results else AuthResult.NONE


def _any_pass(results: list[AuthResult]) -> AuthResult:
    """Several DKIM signatures: PASS if any passes, else FAIL if any fails, else NONE."""
    for wanted in (AuthResult.PASS, AuthResult.FAIL):
        if wanted in results:
            return wanted
    return AuthResult.NONE
