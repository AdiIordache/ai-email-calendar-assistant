"""QA: signals a sender must not be able to forge or evade (independent review of slice 2)."""

from __future__ import annotations

import base64

import pytest

from assistant.domain.models import AuthResult, Link
from assistant.pipeline import trim_email

from ._signal_support import signals_of
from ._support import make_email, parse

_GMAIL = (
    b"Authentication-Results: mx.google.com;\r\n"
    b"       spf=softfail smtp.mailfrom=ceo@example.com;\r\n"
    b"       dmarc=fail (p=NONE sp=NONE dis=NONE) header.from=example.com\r\n"
)
_FORGED_PASS = b"; spf=pass; dkim=pass; dmarc=pass"


def _mail(*headers: bytes) -> bytes:
    return b"".join(headers) + b"From: ceo@example.com\r\nSubject: wire\r\n\r\nbody"


# --------------------------------------------------------------------------- authentication


@pytest.mark.parametrize(
    "authserv_id",
    [
        b"=?utf-8?q?mx.google.com?=",  # RFC 2047 is not decoded in a structured header
        b"=?us-ascii?b?" + base64.b64encode(b"mx.google.com") + b"?=",
        b"mx.google.com\x00",
        b"mx.google.com\xc2\xa0",  # no-break space is not folding white space
        b"mx.google.com\xc2\x85",  # NEL
        b"mx.google.com\xe2\x80\xa8",  # line separator
    ],
)
def test_an_authserv_id_that_only_becomes_gmails_after_decoding_is_not_trusted(
    authserv_id: bytes,
) -> None:
    header = b"Authentication-Results: " + authserv_id + _FORGED_PASS + b"\r\n"
    signals = signals_of(parse(_mail(header)))
    assert (signals.spf, signals.dkim, signals.dmarc) == (AuthResult.NONE,) * 3


def test_a_fully_encoded_forgery_is_not_trusted() -> None:
    value = base64.b64encode(b"mx.google.com; dmarc=pass")
    signals = signals_of(parse(_mail(b"Authentication-Results: =?utf-8?b?" + value + b"?=\r\n")))
    assert signals.dmarc is AuthResult.NONE


@pytest.mark.parametrize("space", [b" ", b"\t", b"\r\n\t", b" (comment) "])
def test_ascii_folding_white_space_and_comments_still_end_the_authserv_id(space: bytes) -> None:
    raw = _mail(b"Authentication-Results: mx.google.com" + space + b"1" + _FORGED_PASS + b"\r\n")
    assert signals_of(parse(raw)).dmarc is AuthResult.PASS


@pytest.mark.parametrize(
    "forgery",
    [
        b"Authentication-Results: mx.google.com" + _FORGED_PASS + b"\r\n",
        b"Authentication-Results: =?utf-8?q?mx.google.com?=" + _FORGED_PASS + b"\r\n",
        b"authentication-RESULTS: MX.GOOGLE.COM" + _FORGED_PASS + b"\r\n",
        b"Authentication-Results: mx.google.com;\r\n dmarc=pass\r\n" * 20,
        b"ARC-Authentication-Results: i=1; mx.google.com" + _FORGED_PASS + b"\r\n",
    ],
)
def test_no_forgery_below_gmails_own_header_changes_its_verdict(forgery: bytes) -> None:
    signals = signals_of(parse(_mail(_GMAIL, forgery)))
    assert (signals.spf, signals.dmarc, signals.sender_is_internal) == (
        AuthResult.FAIL,
        AuthResult.FAIL,
        False,
    )


def test_a_fake_header_block_in_the_body_is_not_a_header() -> None:
    raw = (
        _GMAIL
        + b"From: ceo@example.com\r\n\r\nAuthentication-Results: mx.google.com"
        + _FORGED_PASS
    )
    assert signals_of(parse(raw)).dmarc is AuthResult.FAIL


# --------------------------------------------------------------------------- link text


@pytest.mark.parametrize(
    "text",
    [
        "www.bank\u200b.example",  # zero-width space
        "www.ba\u00adnk.example",  # soft hyphen
        "www.bank.example\u2060",  # word joiner
        "\uff57\uff57\uff57\uff0e\uff42\uff41\uff4e\uff4b\uff0e\uff45\uff58\uff41\uff4d\uff50\uff4c\uff45",
        "www\u3002bank\u3002example",  # ideographic full stops
        "(www.bank.example)",
        "<https://www.bank.example/login>",
        '"bank.example"',
    ],
)
def test_link_text_that_reads_as_another_domain_is_suspicious(text: str) -> None:
    findings = signals_of(make_email(links=[Link(url="https://evil.test/", text=text)]))
    assert findings.suspicious_links == ["text_domain_mismatch:https://evil.test/"]


@pytest.mark.parametrize(
    ("url", "text"),
    [
        ("https://www.bank.example/", "(www.bank.example)"),
        ("https://www.bank.example/", "www.bank\u200b.example"),
        ("https://evil.test/", "(click here)"),
        ("https://evil.test/", "\u200b"),
    ],
)
def test_link_text_naming_the_same_domain_or_none_is_fine(url: str, text: str) -> None:
    assert signals_of(make_email(links=[Link(url=url, text=text)])).suspicious_links == []


# --------------------------------------------------------------------------- link targets


@pytest.mark.parametrize(
    "url", ["\\\\198.51.100.7\\login", "/\\198.51.100.7/login", "\\/198.51.100.7"]
)
def test_leading_backslashes_reach_a_host_as_slashes_do(url: str) -> None:
    # Resolved against a web mail page (an http base), browsers read "\" as "/".
    findings = signals_of(make_email(links=[Link(url=url)])).suspicious_links
    assert findings == [f"ip_host:{url}"]


@pytest.mark.parametrize("url", ["/login", "\\login", "./x", "?q=1"])
def test_relative_paths_have_no_host(url: str) -> None:
    assert signals_of(make_email(links=[Link(url=url)])).suspicious_links == []


# --------------------------------------------------------------------------- reply-to


@pytest.mark.parametrize("reply_to", ["collect@evil.test.", "x@y@evil.test", "undisclosed:;"])
def test_a_reply_to_without_a_readable_address_is_a_mismatch(reply_to: str) -> None:
    # Where replies would go cannot be shown to be the sender's domain.
    raw = f"From: anna@example.org\nReply-To: {reply_to}\n\nx".encode()
    email = parse(raw)
    assert signals_of(email).reply_to_mismatch
    # Workflow history carries a trimmed copy without the Reply-To header.
    assert signals_of(trim_email(email)).reply_to_mismatch


def test_no_reply_to_header_is_no_mismatch() -> None:
    assert not signals_of(parse(b"From: anna@example.org\n\nx")).reply_to_mismatch
