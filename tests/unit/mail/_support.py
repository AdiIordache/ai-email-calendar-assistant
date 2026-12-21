"""Helpers shared by the mail tests."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from assistant.domain.models import Email, Link
from assistant.mail.parse import parse_rfc822

FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "mail"
RECEIVED_AT = datetime(2024, 12, 5, 12, 0, tzinfo=UTC)


def fixture_bytes(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


def parse(raw: bytes, *, internal_date: datetime | None = RECEIVED_AT) -> Email:
    return parse_rfc822(
        raw,
        message_id="msg-1",
        thread_id="thr-1",
        label_ids=["INBOX"],
        internal_date=internal_date,
    )


def parse_fixture(name: str, *, internal_date: datetime | None = RECEIVED_AT) -> Email:
    return parse(fixture_bytes(name), internal_date=internal_date)


def make_email(
    *,
    from_address: str = "sender@example.org",
    reply_to: str | None = None,
    headers: dict[str, str] | None = None,
    links: list[Link] | None = None,
) -> Email:
    return Email(
        message_id="msg-1",
        thread_id="thr-1",
        from_address=from_address,
        reply_to=reply_to,
        date=RECEIVED_AT,
        headers=headers or {},
        links=links or [],
    )
