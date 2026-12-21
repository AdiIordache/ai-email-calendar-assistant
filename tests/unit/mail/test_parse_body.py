"""parse_rfc822: choosing, decoding and cleaning the text body."""

from __future__ import annotations

import base64

import pytest

from assistant.domain.models import Email

from ._support import parse, parse_fixture


def _text_mail(body: bytes, content_type: str, encoding: str = "8bit") -> bytes:
    head = (
        "From: a@example.com\n"
        f"Content-Type: {content_type}\n"
        f"Content-Transfer-Encoding: {encoding}\n\n"
    )
    return head.encode() + body


def _html(markup: str) -> Email:
    return parse(_text_mail(markup.encode(), "text/html; charset=utf-8"))


# --------------------------------------------------------------------------- choosing the part


def test_plain_text_body_is_read() -> None:
    assert parse_fixture("plain_personal.eml").body_text == (
        "Hi,\n\n"
        "are you free for dinner on Friday? The menu is at https://restaurant.example.net/menu.\n\n"
        "Anna"
    )


def test_plain_part_is_preferred_in_multipart_alternative() -> None:
    assert parse_fixture("multipart_alternative.eml").body_text == (
        "Hi,\n\n"
        "the draft of the quarterly report is ready: https://docs.partner.example/q4-draft\n\n"
        "Could you review it by Monday?\n\n"
        "Clara"
    )


def test_body_is_found_inside_nested_multiparts() -> None:
    assert parse_fixture("with_attachment.eml").body_text == (
        "Dear customer,\n\n"
        "please find attached invoice 2024-117 for December.\n\n"
        "Kind regards\n"
        "Supplier Accounts"
    )


def test_text_attachment_never_becomes_the_body() -> None:
    raw = (
        b'From: a@example.com\nContent-Type: multipart/mixed; boundary="b"\n\n'
        b'--b\nContent-Type: text/plain\nContent-Disposition: attachment; filename="a.txt"\n\n'
        b"attachment text\n"
        b"--b\nContent-Type: text/html\n\n<p>The real message</p>\n"
        b"--b--\n"
    )
    assert parse(raw).body_text == "The real message"


def test_empty_plain_alternative_falls_back_to_html() -> None:
    raw = (
        b'From: a@example.com\nContent-Type: multipart/alternative; boundary="b"\n\n'
        b"--b\nContent-Type: text/plain\n\n \n"
        b"--b\nContent-Type: text/html\n\n<p>Only here</p>\n"
        b"--b--\n"
    )
    assert parse(raw).body_text == "Only here"


def test_message_without_a_text_part_has_an_empty_body() -> None:
    raw = _text_mail(b"\x00\x01binary", "application/octet-stream")
    assert parse(raw).body_text == ""


def test_line_endings_are_normalised() -> None:
    assert parse(_text_mail(b"one\r\ntwo\r\n", "text/plain")).body_text == "one\ntwo"


# --------------------------------------------------------------------------- encodings


def test_quoted_printable_latin1_body_is_decoded() -> None:
    body = parse_fixture("german_qp_latin1.eml").body_text
    assert "können wir nächste Woche über die Größe des Auftrags sprechen?" in body
    assert body.endswith("Viele Grüße\nJürgen Müller")


def test_base64_body_is_decoded() -> None:
    raw = _text_mail(
        base64.encodebytes("Grüße aus Köln".encode()), "text/plain; charset=utf-8", "base64"
    )
    assert parse(raw).body_text == "Grüße aus Köln"


@pytest.mark.parametrize("charset", ["x-unknown-8bit", "zlib", "us-ascii", ""])
def test_unknown_or_ascii_charset_is_read_as_utf8(charset: str) -> None:
    raw = _text_mail("Grüße".encode(), f"text/plain; charset={charset}")
    assert parse(raw).body_text == "Grüße"


def test_wrong_charset_is_decoded_with_replacement() -> None:
    raw = _text_mail("Grüße".encode("latin-1"), "text/plain; charset=utf-8")
    assert parse(raw).body_text == "Gr\ufffd\ufffde"


def test_broken_base64_does_not_fail() -> None:
    raw = _text_mail(b"R3L!!!8=\n=", "text/plain; charset=utf-8", "base64")
    assert isinstance(parse(raw).body_text, str)


# --------------------------------------------------------------------------- html to text


def test_html_only_message_becomes_readable_text() -> None:
    assert parse_fixture("newsletter_html_only.eml").body_text == (
        "Winter sale \u2013 up to 50% off\n"
        "Dear customer,\n"
        "our winter sale starts today.\n"
        "Coats\n-50%\nBoots\n-30%\n"
        "Shop the sale\n"
        "Shop the sale\n"
        "Questions? Write to us\n"
        "Example Shop · Unsubscribe"
    )


def test_hidden_html_comments_and_scripts_are_dropped() -> None:
    assert parse_fixture("html_hidden_text.eml").body_text == (
        "Agenda for tomorrow\n"
        "Please find the agenda for tomorrow's meeting below.\n"
        "Budget review\n"
        "Hiring plan\n"
        "See you at 10:00 in room 2."
    )


@pytest.mark.parametrize(
    "style",
    [
        "display:none",
        "DISPLAY : NONE !important",
        "color: red; display: none",
        "visibility:hidden",
        "font-size:0",
        "font-size: 0px",
        "opacity:0",
        "opacity: 0.0",
    ],
)
def test_text_hidden_by_inline_style_is_dropped(style: str) -> None:
    email = _html(f'<p>Visible</p><div style="{style}">Hidden <b>text</b></div>')
    assert email.body_text == "Visible"


@pytest.mark.parametrize(
    "style", ["display:block", "visibility:visible", "opacity:0.5", "font-size:0.8em"]
)
def test_visible_styles_are_kept(style: str) -> None:
    email = _html(f'<p>Visible</p><div style="{style}">Also visible</div>')
    assert email.body_text == "Visible\nAlso visible"


def test_hidden_attribute_drops_the_element_and_its_children() -> None:
    assert _html("<p>Shown</p><section hidden><p>Not shown</p></section>").body_text == "Shown"


def test_block_elements_and_line_breaks_become_new_lines() -> None:
    markup = "<div>One<br>Two</div><p>Three <i>and</i>\n   four</p><ul><li>Five</li></ul>"
    assert _html(markup).body_text == "One\nTwo\nThree and four\nFive"


def test_entities_are_decoded_and_whitespace_collapsed() -> None:
    assert _html("<p>Fish&nbsp;&amp;&nbsp;chips &lt;3</p>").body_text == "Fish & chips <3"
