"""QA: real-world shapes of mail and replies, and fuzzing of the fixture mails."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from assistant.mail.parse import strip_quoted_reply
from assistant.ports import PermanentError

from ._signal_support import signals_of
from ._support import FIXTURES, parse

# --------------------------------------------------------------------------- approval replies


@pytest.mark.parametrize(
    ("reply", "kept"),
    [
        (  # Gmail web and mobile; Gmail puts U+202F before AM/PM
            "APPROVE\r\n\r\nOn Tue, Dec 3, 2024 at 9:00\u202fAM Assistant <a@example.com> wrote:"
            "\r\n\r\n> Reply APPROVE or REJECT\r\n",
            "APPROVE",
        ),
        (  # Gmail in German, attribution wrapped over two lines
            "REJECT\r\n\r\nAm Di., 3. Dez. 2024 um 09:00 Uhr schrieb Assistant <\r\n"
            "a@example.com>:\r\n\r\n> Antworten Sie\r\n",
            "REJECT",
        ),
        (  # iOS Mail quotes the attribution itself
            "APPROVE\n\nSent from my iPhone\n\n> On 3. Dec 2024, at 09:00, Assistant"
            " <a@example.com> wrote:\n> \n> Reply APPROVE\n",
            "APPROVE\n\nSent from my iPhone",
        ),
        ("REJECT\n\n> Am 03.12.2024 um 09:00 schrieb Assistant <a@example.com>:\n> x\n", "REJECT"),
        ("APPROVE\n\nOn 03/12/2024 09:00, Assistant wrote:\n> x\n", "APPROVE"),  # Thunderbird
        ("APPROVE\n\nAm 03.12.24 um 09:00 schrieb Assistant:\n> x\n", "APPROVE"),
        ("APPROVE\r\n\r\n-----Original Message-----\r\nFrom: Assistant\r\n", "APPROVE"),
        (
            "APPROVE\n\n-- \nJane Doe\n\nOn Tue, Dec 3, 2024 at 9:00 AM A <a@example.com> wrote:"
            "\n> x",
            "APPROVE\n\n-- \nJane Doe",
        ),
    ],
)
def test_common_clients_replies_keep_only_the_new_text(reply: str, kept: str) -> None:
    assert strip_quoted_reply(reply) == kept


def test_an_inline_reply_below_a_quote_keeps_nothing_so_the_answer_is_unclear() -> None:
    # Safe direction: the approval reader asks again instead of guessing.
    assert strip_quoted_reply("> Reply APPROVE or REJECT\nAPPROVE\n> more\n") == ""


def test_outlook_header_block_is_not_recognised_but_the_first_line_still_decides() -> None:
    # Not required by the brief. The approval reader uses the first non-empty line, which
    # is still the manager's own text.
    reply = (
        "APPROVE\r\n\r\n________________________________\r\nFrom: Assistant <a@example.com>\r\n"
        "Sent: Tuesday, December 3, 2024 9:00 AM\r\nSubject: [Approval]\r\n\r\nREJECT\r\n"
    )
    assert strip_quoted_reply(reply).splitlines()[0] == "APPROVE"


# --------------------------------------------------------------------------- bodies


def test_calendar_invite_reads_the_text_and_lists_the_ics_attachment() -> None:
    raw = (
        b"From: a@example.org\nDate: Tue, 03 Dec 2024 09:00:00 +0100\n"
        b'Content-Type: multipart/mixed; boundary="m"\n\n'
        b'--m\nContent-Type: multipart/alternative; boundary="a"\n\n'
        b"--a\nContent-Type: text/plain; charset=UTF-8\n\nKick-off, Tue 10:00-10:30 CET\n"
        b"--a\nContent-Type: text/html; charset=UTF-8\n\n<p>Kick-off, <b>Tue</b> 10:00-10:30 CET</p>\n"
        b"--a\nContent-Type: text/calendar; charset=UTF-8; method=REQUEST\n\n"
        b"BEGIN:VCALENDAR\nMETHOD:REQUEST\nEND:VCALENDAR\n"
        b"--a--\n"
        b'--m\nContent-Type: application/ics; name="invite.ics"\n'
        b'Content-Disposition: attachment; filename="invite.ics"\n'
        b"Content-Transfer-Encoding: base64\n\nQkVHSU46VkNBTEVOREFS\n"
        b"--m--\n"
    )
    email = parse(raw)
    assert email.body_text == "Kick-off, Tue 10:00-10:30 CET"
    assert email.attachment_names == ["invite.ics"]


def test_windows_1252_body_is_decoded() -> None:
    raw = b"From: a@example.org\nContent-Type: text/plain; charset=windows-1252\n\n"
    raw += b"\x80 100 \x93ok\x94"
    assert parse(raw).body_text == "\u20ac 100 \u201cok\u201d"


def test_iso_2022_jp_body_is_decoded() -> None:
    body = "\u4f1a\u8b70\u306f\u660e\u65e5\u3067\u3059".encode("iso-2022-jp")
    raw = b"From: a@example.org\nContent-Type: text/plain; charset=iso-2022-jp\n\n" + body
    assert parse(raw).body_text == "\u4f1a\u8b70\u306f\u660e\u65e5\u3067\u3059"


def test_zero_byte_message_gives_an_empty_email_with_the_internal_date() -> None:
    email = parse(b"")
    assert (email.from_address, email.body_text, email.headers) == ("", "", {})
    assert email.date.utcoffset() is not None


@pytest.mark.parametrize(
    "date",
    [
        b"Tue, 03 Dec 2024 18:12:40 -0000",
        b"Tue, 03 Dec 2024 18:12:40",
        b"03 Dec 24 18:12 EST",
        b"Tue, 03 Dec 2024 18:12:40 +2359",
        b"Tue, 03 Dec 2024 18:12:40 GMT (comment)",
    ],
)
def test_every_parsed_date_is_timezone_aware(date: bytes) -> None:
    email = parse(b"From: a@example.org\nDate: " + date + b"\n\nx", internal_date=None)
    assert email.date.utcoffset() is not None


def test_dates_far_from_the_receive_time_are_taken_as_written() -> None:
    # The sender writes the Date header; see the QA report on using the internal date as
    # the reference for "in the future" checks.
    email = parse(b"From: a@example.org\nDate: Mon, 01 Jan 2035 00:00:00 +0000\n\nx")
    assert email.date == datetime(2035, 1, 1, tzinfo=UTC)


# --------------------------------------------------------------------------- fuzzing

_FIXTURES = [path.read_bytes() for path in sorted(FIXTURES.glob("*.eml"))]
_TOKENS = [
    b"\r\n", b"\n", b"\r", b"\r\n\r\n", b"--", b"=?utf-8?q?", b"?=", b"(", b")", b"<", b">",
    b'"', b"\\", b"@", b",", b";", b":", b"\x00", b"\xff", b"\xc2\x85", b"\x0c", b"\t", b"=",
    b'Content-Type: multipart/mixed; boundary="x"\r\n', b"--x\r\n", b"--x--",
    b"Content-Transfer-Encoding: base64\r\n", b"Content-Transfer-Encoding: quoted-printable\r\n",
    b"charset=punycode", b"<a href=", b"<!--", b"-->", b"<![CDATA[", b"<script>", b"</script>",
    b'style="display:none"', b"Authentication-Results: mx.google.com; dmarc=pass\r\n",
    b"From: ", b"Date: ", b"filename*=utf-8''%ff", b"message/rfc822", b"\xe2\x80\xa8",
]  # fmt: skip


@st.composite
def _mutated_fixture(draw: st.DrawFn) -> bytes:
    data = bytearray(draw(st.sampled_from(_FIXTURES)))
    for _ in range(draw(st.integers(1, 10))):
        at = draw(st.integers(0, len(data)))
        match draw(st.integers(0, 2)):
            case 0:
                data[at:at] = draw(st.sampled_from(_TOKENS)) * draw(st.integers(1, 30))
            case 1:
                del data[at : at + draw(st.integers(1, 30))]
            case _:
                data[at:at] = draw(st.binary(max_size=20))
    return bytes(data)


@settings(max_examples=300, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(_mutated_fixture(), st.booleans())
def test_mutated_fixtures_parse_into_a_consistent_email(raw: bytes, with_date: bool) -> None:
    received = datetime(2024, 12, 5, 12, 0, tzinfo=UTC) if with_date else None
    try:
        email = parse(raw, internal_date=received)
    except PermanentError:
        assert received is None
        return
    assert email.date.utcoffset() is not None
    assert all(name == name.lower() for name in email.headers)
    assert len(email.links) <= 1000
    assert "\x00" not in email.body_text + email.subject
    email.model_dump_json()
    strip_quoted_reply(email.body_text)
    signals = signals_of(email)
    assert all(":" in finding for finding in signals.suspicious_links)
