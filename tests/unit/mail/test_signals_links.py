"""compute_signals: suspicious links and a Reply-To that leads elsewhere."""

from __future__ import annotations

import pytest

from assistant.domain.models import AuthResult, Link

from ._signal_support import signals_of
from ._support import make_email, parse_fixture


def _findings(*links: Link) -> list[str]:
    return signals_of(make_email(links=list(links))).suspicious_links


def _finding(url: str, text: str = "") -> list[str]:
    return _findings(Link(url=url, text=text))


# --------------------------------------------------------------------------- host checks


@pytest.mark.parametrize(
    "url",
    [
        "http://198.51.100.7/login",
        "https://203.0.113.5:8443/x",
        "http://[2001:db8::1]/admin",
        "http://3405803777/",  # 203.0.113.1 as one decimal number
        "http://0xcb007101/",  # the same in hex
        "http://0313.0.0161.01/",  # octal parts
        "http://%31%39%38.51.100.7/",  # percent-encoded
        "http://198.51.100.7./",
        "//198.51.100.7/x",  # protocol-relative
        "http:198.51.100.7/x",  # browsers add the missing slashes
    ],
)
def test_ip_address_hosts_are_suspicious(url: str) -> None:
    assert _finding(url) == [f"ip_host:{url}"]


@pytest.mark.parametrize(
    "url",
    [
        "https://xn--pple-43d.example/",
        "https://login.XN--pple-43d.example/",
        "https://\u0430pple.example/",  # Cyrillic a: browsers show it, send punycode
    ],
)
def test_internationalised_hosts_are_suspicious(url: str) -> None:
    assert _finding(url) == [f"punycode:{url}"]


@pytest.mark.parametrize(
    "url",
    [
        "https://bit.ly/3abcDEF",
        "https://www.bit.ly/3abcDEF",
        "https://tinyurl.com/y7x2",
        "https://t.co/AbC",
        "https://goo.gl/xyz",
    ],
)
def test_url_shorteners_are_suspicious(url: str) -> None:
    assert _finding(url) == [f"shortener:{url}"]


@pytest.mark.parametrize("url", ["https://notbit.ly/x", "https://bit.ly.example.com/x"])
def test_hosts_that_only_resemble_a_shortener_are_not(url: str) -> None:
    assert _finding(url) == []


@pytest.mark.parametrize(
    "url", ["https://www.bank.example@login.account-check.test/", "https://user:pw@a.example/"]
)
def test_userinfo_before_the_host_is_suspicious(url: str) -> None:
    assert _finding(url) == [f"userinfo:{url}"]


@pytest.mark.parametrize(
    "url",
    [
        "http://example.org/page",
        "https://www.example.org/a?b=c#d",
        "/relative/path",
        "#top",
        "javascript:void(0)",
        "tel:+493012345",
        "mailto:anna@example.org",
        "",
    ],
)
def test_ordinary_and_non_network_links_are_not_suspicious(url: str) -> None:
    assert _finding(url) == []


def test_several_reasons_for_one_link_are_listed_in_order() -> None:
    url = "http://user@198.51.100.7/"
    assert _finding(url) == [f"ip_host:{url}", f"userinfo:{url}"]


def test_findings_are_deduplicated_and_follow_link_order() -> None:
    findings = _findings(
        Link(url="https://bit.ly/b"),
        Link(url="http://198.51.100.7/"),
        Link(url="https://bit.ly/b", text="again"),
    )
    assert findings == ["shortener:https://bit.ly/b", "ip_host:http://198.51.100.7/"]


# --------------------------------------------------------------------------- visible text vs target


@pytest.mark.parametrize(
    ("url", "text"),
    [
        ("https://login.bank-example.test/verify", "https://www.bank.example/login"),
        ("https://evil.test/", "bank.example"),
        ("https://evil.test/", "www.bank.example/login"),
        ("https://evil.co.uk/", "shop.co.uk"),
        ("https://bank.example/", "http://198.51.100.7/"),
        # Browsers read a backslash as a slash: this goes to evil.test, not bank.example.
        ("https://evil.test\\@bank.example/", "bank.example"),
    ],
)
def test_text_naming_another_domain_than_the_target_is_suspicious(url: str, text: str) -> None:
    assert _finding(url, text) == [f"text_domain_mismatch:{url}"]


@pytest.mark.parametrize(
    ("url", "text"),
    [
        ("https://secure.bank.example/x", "www.bank.example"),
        ("https://pay.shop.co.uk/", "www.shop.co.uk"),
        ("https://Bank.Example/", "BANK.example."),
        ("https://evil.test/", "Click here"),
        ("https://evil.test/", "Version 2.0"),
        ("https://files.example.org/123", "invoice-2024.pdf"),
        ("https://crm.example.org/contact/1", "anna@bank.example"),
        ("https://evil.test/", ""),
    ],
)
def test_text_that_is_not_another_domain_is_fine(url: str, text: str) -> None:
    assert _finding(url, text) == []


def test_unicode_text_matches_its_punycode_target() -> None:
    url = "https://xn--mller-kva.example/"
    assert _finding(url, "müller.example") == [f"punycode:{url}"]


# --------------------------------------------------------------------------- reply-to


@pytest.mark.parametrize(
    ("sender", "reply_to", "mismatch"),
    [
        ("anna@example.org", None, False),
        ("anna@example.org", "anna@example.org", False),
        ("anna@example.org", "billing@mail.example.org", False),
        ("anna@shop.co.uk", "sales@eu.shop.co.uk", False),
        ("anna@example.org", "verify@account-check.test", True),
        ("anna@shop.co.uk", "sales@evil.co.uk", True),
    ],
)
def test_reply_to_mismatch_compares_registrable_domains(
    sender: str, reply_to: str | None, mismatch: bool
) -> None:
    email = make_email(from_address=sender, reply_to=reply_to)
    assert signals_of(email).reply_to_mismatch is mismatch


# --------------------------------------------------------------------------- fixtures


def test_phishing_fixture_shows_every_warning_sign() -> None:
    signals = signals_of(parse_fixture("phishing_mismatch.eml"))
    assert (signals.spf, signals.dkim, signals.dmarc) == (AuthResult.FAIL,) * 3
    assert signals.suspicious_links == [
        "text_domain_mismatch:https://login.bank-example.test/verify?id=8812",
        "ip_host:http://198.51.100.23/statement.pdf",
    ]
    assert signals.reply_to_mismatch


def test_personal_fixture_shows_no_warning_sign() -> None:
    signals = signals_of(parse_fixture("plain_personal.eml"))
    assert signals.suspicious_links == []
    assert not signals.reply_to_mismatch
