"""parse_rfc822: addresses, subject, ids, date and the raw header map."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone

import pytest

from assistant.mail.parse import parse_rfc822
from assistant.ports import PermanentError

from ._support import RECEIVED_AT, fixture_bytes, parse, parse_fixture


def test_sender_name_is_kept_and_address_lower_cased() -> None:
    email = parse_fixture("plain_personal.eml")
    assert email.from_name == "Anna Schmidt"
    assert email.from_address == "anna.schmidt@example.org"


def test_to_and_cc_are_lists_of_lower_cased_addresses() -> None:
    email = parse_fixture("plain_personal.eml")
    assert email.to == ["manager@example.com"]
    assert email.cc == ["lead@example.com", "ops@example.com"]


def test_repeated_to_headers_are_combined() -> None:
    email = parse(b"From: a@example.com\nTo: b@example.com\nTo: C <c@Example.com>\n\nx")
    assert email.to == ["b@example.com", "c@example.com"]


def test_sender_without_display_name_has_no_name() -> None:
    email = parse_fixture("missing_date.eml")
    assert email.from_name is None
    assert email.from_address == "alerts@monitoring.example"


def test_gmail_ids_and_labels_are_copied() -> None:
    labels = ["INBOX", "UNREAD"]
    email = parse_rfc822(
        fixture_bytes("plain_personal.eml"),
        message_id="18c1",
        thread_id="18c0",
        label_ids=labels,
    )
    labels.append("STARRED")
    assert email.message_id == "18c1"
    assert email.thread_id == "18c0"
    assert email.label_ids == ["INBOX", "UNREAD"]


def test_message_id_keeps_its_angle_brackets() -> None:
    email = parse_fixture("plain_personal.eml")
    assert email.rfc822_message_id == "<CAF1234.personal@mail.example.org>"


def test_missing_message_id_is_none() -> None:
    assert parse(b"From: a@example.com\n\nx").rfc822_message_id is None


def test_references_are_listed_in_order() -> None:
    email = parse_fixture("reply_quoted.eml")
    assert email.references == ["<kickoff-1@example.com>", "<kickoff-2@example.com>"]


def test_in_reply_to_is_used_when_references_is_missing() -> None:
    email = parse(b"From: a@example.com\nIn-Reply-To: <parent@example.com>\n\nx")
    assert email.references == ["<parent@example.com>"]


def test_no_references_gives_an_empty_list() -> None:
    assert parse_fixture("plain_personal.eml").references == []


def test_reply_to_is_lower_cased() -> None:
    assert parse_fixture("reply_quoted.eml").reply_to == "ben@example.org"


def test_missing_reply_to_is_none() -> None:
    assert parse_fixture("plain_personal.eml").reply_to is None


def test_encoded_subject_and_sender_name_are_decoded() -> None:
    email = parse_fixture("german_qp_latin1.eml")
    assert email.subject == "Besprechung nächste Woche über die Auftragsgröße"
    assert email.from_name == "Jürgen Müller"


def test_raw_utf8_subject_is_decoded() -> None:
    email = parse("From: a@example.com\nSubject: Grüße aus Köln\n\nx".encode())
    assert email.subject == "Grüße aus Köln"


def test_missing_subject_becomes_empty() -> None:
    assert parse(b"From: a@example.com\n\nx").subject == ""


def test_date_header_is_timezone_aware() -> None:
    email = parse_fixture("plain_personal.eml", internal_date=None)
    assert email.date == datetime(2024, 12, 3, 18, 12, 40, tzinfo=timezone(timedelta(hours=1)))
    assert email.date.utcoffset() == timedelta(hours=1)


def test_date_with_unknown_zone_is_taken_as_utc() -> None:
    email = parse(
        b"From: a@example.com\nDate: Tue, 03 Dec 2024 18:12:40 -0000\n\nx", internal_date=None
    )
    assert email.date == datetime(2024, 12, 3, 18, 12, 40, tzinfo=UTC)


@pytest.mark.parametrize(
    "date", [b"Tue, 03 Dec 2024 18:12:40 +0100", b"Mon, 01 Jan 2035 00:00:00 +0000", b"nonsense"]
)
def test_the_receive_time_counts_and_not_the_date_the_sender_wrote(date: bytes) -> None:
    # "Tomorrow" and the past or future checks are resolved against Email.date.
    email = parse(b"From: a@example.com\nDate: " + date + b"\n\nx", internal_date=RECEIVED_AT)
    assert email.date == RECEIVED_AT


def test_missing_date_leaves_the_internal_date() -> None:
    assert parse_fixture("missing_date.eml", internal_date=RECEIVED_AT).date == RECEIVED_AT


@pytest.mark.parametrize(
    "date", [b"next Tuesday", b"Mon, 32 Dec 2024 10:00:00 +0000", b"Tue, 03 Dec 2024 10:00 +2500"]
)
def test_unparseable_date_without_an_internal_date_is_a_permanent_error(date: bytes) -> None:
    with pytest.raises(PermanentError):
        parse(b"From: a@example.com\nDate: " + date + b"\n\nx", internal_date=None)


def test_no_date_at_all_is_a_permanent_error() -> None:
    with pytest.raises(PermanentError):
        parse_fixture("missing_date.eml", internal_date=None)


def test_naive_internal_date_is_rejected() -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        parse_fixture("missing_date.eml", internal_date=datetime(2024, 12, 5, 12, 0))


def test_headers_are_keyed_by_lower_cased_name() -> None:
    headers = parse_fixture("plain_personal.eml").headers
    assert headers["subject"] == "Dinner on Friday?"
    assert headers["message-id"] == "<CAF1234.personal@mail.example.org>"
    assert all(name == name.lower() for name in headers)


def test_repeated_headers_are_joined_with_newlines_in_order() -> None:
    received = parse_fixture("plain_personal.eml").headers["received"].split("\n")
    assert len(received) == 2
    assert received[0].startswith("from mail.example.org (mail.example.org [192.0.2.10])")
    assert received[1].startswith("from laptop.example.org by mail.example.org")


def test_folded_header_is_unfolded_into_one_line() -> None:
    value = parse_fixture("plain_personal.eml").headers["authentication-results"]
    assert "\n" not in value
    assert value.startswith("mx.google.com;")
    assert "dmarc=pass" in value


def test_encoded_line_break_cannot_add_a_line_to_a_header_value() -> None:
    raw = b"From: a@example.com\nX-Note: =?utf-8?q?first=0Amx.google.com;_dmarc=3Dpass?=\n\nx"
    assert "\n" not in parse(raw).headers["x-note"]
