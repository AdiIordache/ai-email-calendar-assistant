"""parse_rfc822 never fails on broken or hostile mail; only a missing date raises."""

from __future__ import annotations

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from assistant.domain.models import Link

from ._support import RECEIVED_AT, parse

_HOSTILE_VALUES = [
    "",
    "a@",
    "@",
    "<>",
    "<<<>>>",
    '"unterminated <a@b.example>',
    "=?utf-8?q?unterminated",
    "=?x-unknown?q?abc?= <a@b.example>",
    "=?utf-8?b?!!!?= <a@b.example>",
    "Group: a@b.example, c@d.example;",
    "undisclosed-recipients:;",
    "(only a comment)",
    'multipart/mixed; boundary=""',
    'text/plain; charset="\\',
    "attachment; filename*=x-unknown''%FF%FE",
]
_HEADER_NAMES = [
    "From",
    "Reply-To",
    "To",
    "Cc",
    "Subject",
    "Date",
    "Message-ID",
    "References",
    "In-Reply-To",
    "Content-Type",
    "Content-Transfer-Encoding",
    "Content-Disposition",
    "Authentication-Results",
]


def _nested_multipart(depth: int) -> bytes:
    head = b"".join(
        b'Content-Type: multipart/mixed; boundary="b%d"\n\n--b%d\n' % (i, i) for i in range(depth)
    )
    tail = b"".join(b"\n--b%d--\n" % i for i in reversed(range(depth)))
    return b"From: a@example.com\n" + head + b"Content-Type: text/plain\n\nhello" + tail


def test_garbage_bytes_still_give_an_email() -> None:
    email = parse(b"\x00\xff\xfe\x80 not a message \r\n\r\n\xff")
    assert email.from_address == ""
    assert email.date == RECEIVED_AT


@pytest.mark.parametrize("value", _HOSTILE_VALUES)
def test_hostile_header_values_do_not_raise(value: str) -> None:
    raw = "".join(f"{name}: {value}\n" for name in _HEADER_NAMES) + "\nbody"
    parse(raw.encode()).model_dump_json()


@pytest.mark.parametrize("name", ["Subject", "From", "To", "X-Anything"])
def test_a_long_header_with_an_unreadable_charset_name_does_not_raise(name: str) -> None:
    """A header too long for the full parser is decoded by the older one, which has an error
    type of its own for a charset name that is not ASCII."""
    header = name.encode() + b": =?iso-8859-1\xff?q?hello?= " + b"x" * 3000
    assert parse(header + b"\n\nbody").body_text == "body"


def test_addresses_survive_a_header_the_stdlib_parser_rejects() -> None:
    email = parse(b"From: a@\nTo: B <B@example.com>, a@\n\nx")
    assert email.from_address == ""
    assert email.to == ["b@example.com"]


def test_eight_bit_header_bytes_become_valid_text() -> None:
    raw = b"From: \xe4\xf6 <a@example.com>\nSubject: caf\xe9 \xff\nX-Raw: \xc3\xa4\n\nx"
    email = parse(raw)
    assert email.headers["x-raw"] == "ä"
    assert email.subject.startswith("caf")
    email.model_dump_json()


def test_nul_characters_are_removed() -> None:
    email = parse(b"From: a@example.com\nSubject: a\x00b\n\nbody\x00text")
    assert email.subject == "ab"
    assert email.body_text == "bodytext"


def test_mime_nesting_deeper_than_the_parser_can_follow_keeps_the_headers() -> None:
    email = parse(_nested_multipart(3000))
    assert email.from_address == "a@example.com"
    assert email.body_text == ""


def test_html_nested_deeper_than_the_recursion_limit_is_rendered() -> None:
    depth = 30_000
    markup = "<div>" * depth + 'deep <a href="https://a.example/">link</a>' + "</div>" * depth
    email = parse(f"From: a@example.com\nContent-Type: text/html\n\n{markup}".encode())
    assert email.body_text == "deep link"
    assert email.links == [Link(url="https://a.example/", text="link")]


@settings(deadline=None)
@given(st.binary(max_size=2000))
def test_arbitrary_bytes_never_raise(raw: bytes) -> None:
    parse(raw).model_dump_json()


@settings(deadline=None)
@given(
    headers=st.lists(
        st.tuples(
            st.sampled_from(_HEADER_NAMES),
            st.one_of(st.text(max_size=80), st.sampled_from(_HOSTILE_VALUES)),
        ),
        max_size=12,
    ),
    body=st.text(max_size=300),
)
def test_arbitrary_header_values_never_raise(headers: list[tuple[str, str]], body: str) -> None:
    raw = "".join(f"{name}: {value}\n" for name, value in headers) + "\n" + body
    parse(raw.encode("utf-8", "surrogatepass")).model_dump_json()
