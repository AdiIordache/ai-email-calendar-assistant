"""parse_rfc822: links with their visible text, and attachment names."""

from __future__ import annotations

import pytest

from assistant.domain.models import Email, Link

from ._support import parse, parse_fixture


def _single(content_type: str, body: str) -> Email:
    return parse(f"From: a@example.com\nContent-Type: {content_type}\n\n{body}".encode())


def _plain(text: str) -> Email:
    return _single("text/plain; charset=utf-8", text)


def _html(markup: str) -> Email:
    return _single("text/html; charset=utf-8", markup)


def _mixed(*parts: str) -> bytes:
    body = "".join(f"--b\n{part}\n" for part in parts)
    head = 'From: a@example.com\nContent-Type: multipart/mixed; boundary="b"\n\n'
    return f"{head}{body}--b--\n".encode()


# --------------------------------------------------------------------------- links


def test_html_anchors_become_links_with_their_visible_text() -> None:
    assert parse_fixture("newsletter_html_only.eml").links == [
        Link(url="https://shop.example/sale?utm=nl", text="Shop the sale"),
        Link(url="https://shop.example/unsubscribe?u=123", text="Unsubscribe"),
    ]


def test_bare_urls_in_plain_text_become_links_without_text() -> None:
    assert parse_fixture("plain_personal.eml").links == [
        Link(url="https://restaurant.example.net/menu", text="")
    ]


def test_alternative_message_takes_anchors_from_html_and_urls_from_plain_text() -> None:
    assert parse_fixture("multipart_alternative.eml").links == [
        Link(url="https://docs.partner.example/q4-draft", text="ready"),
        Link(url="https://docs.partner.example/q4-draft", text=""),
    ]


def test_hidden_anchor_is_not_a_link() -> None:
    assert parse_fixture("html_hidden_text.eml").links == []


@pytest.mark.parametrize(
    ("text", "url"),
    [
        ("see https://a.example/x.", "https://a.example/x"),
        ("(https://a.example/x)", "https://a.example/x"),
        ("https://a.example/wiki/Foo_(bar)", "https://a.example/wiki/Foo_(bar)"),
        ("<https://a.example/x>", "https://a.example/x"),
        ('"https://a.example/x"', "https://a.example/x"),
        ("HTTP://A.example/Path?q=1, then", "HTTP://A.example/Path?q=1"),
    ],
)
def test_bare_url_ends_before_surrounding_punctuation(text: str, url: str) -> None:
    assert _plain(text).links == [Link(url=url)]


def test_only_http_and_https_urls_are_taken_from_plain_text() -> None:
    assert _plain("ftp://a.example/x and www.a.example and https:// alone").links == []


def test_unlinked_url_in_html_text_is_a_link() -> None:
    assert _html("<p>Visit https://x.example/a today</p>").links == [
        Link(url="https://x.example/a")
    ]


def test_url_shown_as_anchor_text_is_listed_once() -> None:
    markup = '<a href="https://evil.test/login">https://bank.example/login</a>'
    assert _html(markup).links == [
        Link(url="https://evil.test/login", text="https://bank.example/login")
    ]


def test_mailto_and_anchors_without_href_are_ignored() -> None:
    markup = (
        '<a href="MAILTO:x@example.com">mail</a><a name="top">Top</a>'
        '<a href="  ">blank</a><a href=" https://a.example/ ">\n  A \n</a>'
    )
    assert _html(markup).links == [Link(url="https://a.example/", text="A")]


def test_a_nested_anchor_closes_the_open_one_as_browsers_do() -> None:
    markup = '<a href="https://a.example/1">one <a href="https://a.example/2">two</a> three</a>'
    email = _html(markup)
    assert email.links == [
        Link(url="https://a.example/1", text="one"),
        Link(url="https://a.example/2", text="two"),
    ]
    assert email.body_text == "one two three"


def test_deeply_nested_anchors_are_read() -> None:
    depth = 30_000
    links = _html('<a href="https://a.example/">x' * depth + "</a>" * depth).links
    assert links == [Link(url="https://a.example/", text="x")]


def test_links_are_deduplicated_in_order() -> None:
    markup = '<a href="https://a.example/2">two</a><a href="https://a.example/1">one</a>' * 3
    assert _html(markup).links == [
        Link(url="https://a.example/2", text="two"),
        Link(url="https://a.example/1", text="one"),
    ]


def test_links_are_capped_at_a_thousand() -> None:
    links = _html("".join(f'<a href="https://a.example/{i}">{i}</a>' for i in range(1010))).links
    assert len(links) == 1000
    assert links[-1] == Link(url="https://a.example/999", text="999")


def test_attachment_content_is_never_searched_for_links() -> None:
    raw = _mixed(
        "Content-Type: text/plain\n\nSee the attachments.",
        'Content-Type: text/plain\nContent-Disposition: attachment; filename="a.txt"\n\n'
        "https://attached.example/x",
        'Content-Type: text/html\nContent-Disposition: attachment; filename="a.html"\n\n'
        '<a href="https://attached.example/y">y</a>',
    )
    assert parse(raw).links == []


# --------------------------------------------------------------------------- attachments


def test_attachment_names_are_decoded() -> None:
    assert parse_fixture("with_attachment.eml").attachment_names == [
        "Rechnung 2024-117 Übersicht.pdf",
        "notes.txt",
        "logo_grün.png",
    ]


def test_message_without_attachments_has_no_names() -> None:
    assert parse_fixture("plain_personal.eml").attachment_names == []


def test_attachment_without_a_filename_is_not_listed() -> None:
    raw = _mixed(
        "Content-Type: text/plain\n\nHello",
        "Content-Type: application/octet-stream\nContent-Disposition: attachment\n\nAAAA",
    )
    assert parse(raw).attachment_names == []


def test_attached_message_is_listed_but_not_opened() -> None:
    raw = _mixed(
        "Content-Type: text/plain\n\nForwarding this.",
        'Content-Type: message/rfc822\nContent-Disposition: attachment; filename="fwd.eml"\n\n'
        'From: b@example.org\nContent-Type: multipart/mixed; boundary="c"\n\n'
        "--c\nContent-Type: text/plain\n\nInner text https://inner.example/\n"
        '--c\nContent-Type: application/pdf\nContent-Disposition: attachment; filename="inner.pdf"'
        "\n\nAAAA\n--c--",
    )
    email = parse(raw)
    assert email.attachment_names == ["fwd.eml"]
    assert email.body_text == "Forwarding this."
    assert email.links == []
