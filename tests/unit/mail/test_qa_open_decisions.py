"""QA: attacks the slice does not stop yet, each waiting for a design decision.

Every test states the behaviour the QA review recommends and is a strict xfail: it fails
today, and it turns red as soon as the behaviour changes, so the marker gets removed
together with the fix. See the slice 2 QA report for the reasoning.
"""

from __future__ import annotations

import pytest

from assistant.domain.models import AuthResult

from ._signal_support import signals_of
from ._support import make_email, parse

_IP = "http://198.51.100.7/login"


def _decision(reason: str) -> pytest.MarkDecorator:
    return pytest.mark.xfail(strict=True, reason=f"open decision: {reason}")


def _html(markup: str) -> bytes:
    return f"From: a@example.org\nContent-Type: text/html; charset=utf-8\n\n{markup}".encode()


# --------------------------------------------------------------------------- sender identity


@_decision("internal should require DMARC PASS, not merely 'not FAIL'")
def test_internal_domain_without_any_authentication_result_is_not_internal() -> None:
    # A spoofed internal From with no DMARC record (or a temperror) reads DMARC NONE.
    assert not signals_of(make_email(from_address="ceo@example.com")).sender_is_internal


@_decision("the DMARC verdict must be for the parsed sender's domain (header.from)")
@pytest.mark.parametrize(
    "from_header",
    [
        "ceo@example.com <attacker@evil.test>",  # stdlib reads the display name as the address
        "<ceo@example.com>attacker@evil.test",
        "ceo@example.com, attacker@evil.test",
        "ceo@example.com\r\nFrom: attacker@evil.test",
    ],
)
def test_sender_domain_must_be_the_one_gmail_authenticated(from_header: str) -> None:
    raw = (
        "Authentication-Results: mx.google.com; spf=pass smtp.mailfrom=attacker@evil.test;\r\n"
        " dkim=pass header.i=@evil.test; dmarc=pass (p=REJECT) header.from=evil.test\r\n"
        f"From: {from_header}\r\n\r\nWire the money today."
    ).encode()
    signals = signals_of(parse(raw))
    assert not (signals.sender_is_internal and signals.dmarc is AuthResult.PASS)


@_decision("the worst of several DMARC results in the trusted header should win")
def test_a_second_dmarc_result_in_the_trusted_header_cannot_turn_fail_into_pass() -> None:
    # Gmail copies the envelope sender into a comment; a ")" in a quoted local part would
    # end that comment early. Whether Gmail escapes it could not be checked offline.
    header = (
        'mx.google.com; spf=pass (google.com: domain of "x);dmarc=pass;("@evil.test designates'
        ' 192.0.2.1 as permitted sender) smtp.mailfrom="x);dmarc=pass;("@evil.test;'
        " dmarc=fail (p=REJECT) header.from=example.com"
    )
    email = make_email(from_address="ceo@example.com", headers={"authentication-results": header})
    assert signals_of(email).dmarc is AuthResult.FAIL


@_decision("reply_to_mismatch should consider every Reply-To address")
def test_an_off_domain_second_reply_to_address_is_a_mismatch() -> None:
    raw = b"From: anna@example.org\nReply-To: anna@example.org, collect@evil.test\n\nx"
    assert signals_of(parse(raw)).reply_to_mismatch


# --------------------------------------------------------------------------- links


@_decision("link signals should see every link, not only the first 50 kept for the model")
def test_a_link_after_fifty_harmless_ones_is_still_checked() -> None:
    padding = "".join(f'<a href="https://a.example/{i}"></a>' for i in range(50))
    email = parse(_html(f'{padding}<a href="{_IP}">Log in</a>'))
    assert f"ip_host:{_IP}" in signals_of(email).suspicious_links


@_decision("html.parser is not the browser's HTML parser (html5lib would be)")
@pytest.mark.parametrize(
    "markup",
    [
        f'<![CDATA[x]> <a href="{_IP}">Log in</a> ]]>',  # a browser ends it at the first ">"
        f'<!--><a href="{_IP}">Log in</a><!-- -->',  # "<!-->" is an empty comment
        f'<!-- x --!><a href="{_IP}">Log in</a><!-- -->',  # "--!>" ends a comment
        f'<script>x</script/><a href="{_IP}">Log in</a>',  # "</script/" ends the script
    ],
)
def test_markup_that_hides_a_link_only_from_html_parser(markup: str) -> None:
    assert f"ip_host:{_IP}" in signals_of(parse(_html(markup))).suspicious_links


@_decision("clickable targets other than <a href> are not read as links")
@pytest.mark.parametrize(
    "markup",
    [
        f'<img usemap="#m" src="cid:x"><map name="m"><area href="{_IP}" coords="0,0,600,400">',
        f'<form action="{_IP}"><input name="password"><button>Sign in</button></form>',
        '<base href="http://198.51.100.7/"><a href="login">Log in</a>',
    ],
)
def test_other_clickable_targets_are_checked(markup: str) -> None:
    assert any(f.startswith("ip_host:") for f in signals_of(parse(_html(markup))).suspicious_links)


# --------------------------------------------------------------------------- body


@_decision("when the plain and HTML parts disagree, the model should read what people see")
def test_the_model_reads_the_html_part_when_the_plain_part_says_something_else() -> None:
    raw = (
        b'From: it@example.org\nContent-Type: multipart/alternative; boundary="x"\n\n'
        b"--x\nContent-Type: text/plain\n\nTeam lunch is on Friday at 12:30. See you there!\n"
        b"--x\nContent-Type: text/html\n\n<p>Your mailbox is full. Messages will be deleted"
        b' in 24 hours.</p><p><a href="https://quota.example.net/v">Verify now</a></p>\n'
        b"--x--\n"
    )
    assert "mailbox is full" in parse(raw).body_text
