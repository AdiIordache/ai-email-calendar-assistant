"""A character that no text file can hold, smuggled in through an old encoding."""

from __future__ import annotations

import pytest

from assistant.mail.parse import parse_rfc822


@pytest.mark.xfail(
    strict=True,
    raises=ValueError,
    reason="known limit: UTF-7 yields half a surrogate pair, the parsed email cannot be stored in "
    "the run's history, and after all retries it ends as needs_review",
)
def test_a_parsed_email_can_always_be_written_as_json() -> None:
    raw = (
        b"Date: Mon, 01 Dec 2025 10:00:00 +0000\r\nFrom: x@y.example\r\nSubject: s\r\n"
        b"Content-Type: text/plain; charset=utf-7\r\n\r\n+2AA-"
    )
    email = parse_rfc822(raw, message_id="m", thread_id="t", label_ids=[])

    assert email.model_dump_json()
