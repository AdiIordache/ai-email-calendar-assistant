"""A character that no text file can hold, smuggled in through an old encoding.

UTF-7 can spell half a surrogate pair (``+2AA-``). Text with one cannot be written as JSON, so a
run could not keep the parsed email in its history."""

from __future__ import annotations

import pytest
from hypothesis import given
from hypothesis import strategies as st

from assistant.domain.models import Email
from assistant.mail.parse import parse_rfc822

LINK = b"<a href='https://x.example/+2AA-'>pay+2AA-</a>"


def _parse(headers: bytes, body: bytes = b"") -> Email:
    raw = b"Date: Mon, 01 Dec 2025 10:00:00 +0000\r\n" + headers + b"\r\n\r\n" + body
    return parse_rfc822(raw, message_id="m", thread_id="t", label_ids=[])


@pytest.mark.parametrize("half", [b"+2AA-", b"+3AA-"])
def test_half_a_pair_in_a_body_becomes_the_replacement_character(half: bytes) -> None:
    email = _parse(b"Content-Type: text/plain; charset=utf-7", b"a" + half + b"b")

    assert email.body_text == "a\ufffdb"
    assert email.model_dump_json()


def test_half_a_pair_in_html_reaches_neither_the_text_nor_a_link() -> None:
    email = _parse(b"Content-Type: text/html; charset=utf-7", LINK)

    assert email.body_text == "pay\ufffd"
    assert [(link.url, link.text) for link in email.links] == [
        ("https://x.example/\ufffd", "pay\ufffd")
    ]
    assert email.model_dump_json()


def test_half_a_pair_in_a_header_becomes_the_replacement_character() -> None:
    email = _parse(
        b"Subject: =?utf-7?q?s+2AA-?=\r\nFrom: =?utf-7?q?n+2AA-?= <a@b.example>\r\n"
        b"X-Other: =?utf-7?q?o+2AA-?=\r\n"
        b"Content-Type: application/pdf; name*=utf-7''f%2B2AA-.pdf"
    )

    assert (email.subject, email.from_name) == ("s\ufffd", "n\ufffd")
    assert email.headers["x-other"] == "o\ufffd"
    assert email.attachment_names == ["f\ufffd.pdf"]
    assert email.model_dump_json()


def test_a_whole_pair_stays_the_character_it_is() -> None:
    email = _parse(b"Content-Type: text/plain; charset=utf-7", b"+2D3eAA-")

    assert email.body_text == "\U0001f600"


@given(
    charset=st.sampled_from(["utf-7", "utf-8", "utf-16", "utf-16-le", "utf-32", "latin-1"]),
    kind=st.sampled_from(["plain", "html"]),
    body=st.binary(max_size=200)
    | st.from_regex(rb"(\+(2AA|3AA|2D3eAA|[A-Za-z0-9/]{1,6})-?|&#xD800;){1,5}", fullmatch=True),
)
def test_a_parsed_email_can_always_be_written_as_json(charset: str, kind: str, body: bytes) -> None:
    email = _parse(f"Content-Type: text/{kind}; charset={charset}".encode(), body)

    assert email.model_dump_json()
