"""Manager-facing mail under hostile content: field length caps."""

from __future__ import annotations

import re

import pytest

from assistant.domain.approval import render_approval_request, render_manager_notification

from .builders import decision, email
from .test_approval_render import PROPOSAL, TZ, event, request

LIMIT = 300
UNTRUSTED_LABELS = (
    "From",
    "Sender name",
    "Subject",
    "Summary",
    "Title",
    "Location",
    "Attendees",
    "Note",
    "Reply subject",
)
_FIELD = re.compile(rf"^ *({'|'.join(UNTRUSTED_LABELS)}): ?(.*)$")


def fields(body: str) -> dict[str, list[str]]:
    """The values of the labelled lines that carry outside text, by label."""
    found: dict[str, list[str]] = {}
    for line in body.splitlines():
        match = _FIELD.match(line)
        if match:
            found.setdefault(match.group(1), []).append(match.group(2))
    return found


def render_all(
    text: str, *, address: str = "jane@example.com", reasons: tuple[str, ...] = ()
) -> str:
    """An approval request whose every untrusted field (and the draft) holds ``text``."""
    approval = request(
        draft_subject=text,
        draft_body=f"Hello,\n{text}",
        event=event(summary=text, location=text, attendees=[text]),
    )
    mail = email(subject=text, from_name=text, from_address=address)
    facts = decision(summary=text, block_reasons=list(reasons), replies_blocked=bool(reasons))
    proposal = PROPOSAL.model_copy(update={"notes": [text]})
    _, body = render_approval_request(approval, mail, facts, proposal, timezone=TZ)
    return body


def render_notification(
    text: str, *, address: str = "jane@example.com", reasons: tuple[str, ...] = ()
) -> str:
    facts = decision(
        urgent=True, summary=text, block_reasons=list(reasons), replies_blocked=bool(reasons)
    )
    _, body = render_manager_notification(
        email(subject=text, from_name=text, from_address=address), facts
    )
    return body


# --------------------------------------------------------------------------- length caps


def test_every_untrusted_field_of_the_request_is_capped() -> None:
    found = fields(render_all("x" * 1000, address="a" * 1000))

    assert set(found) == set(UNTRUSTED_LABELS)
    for label, values in found.items():
        assert values == ["x" * (LIMIT - 1) + "…"] or label == "From", label
    assert found["From"] == ["a" * (LIMIT - 1) + "…"]


def test_the_recipient_in_the_action_line_is_capped_too() -> None:
    body = render_all("x", address="a" * 1000)

    expected = f"- Send the reply below to {'a' * (LIMIT - 1)}…, confirming the meeting."
    assert expected in body.splitlines()


def test_a_field_at_the_limit_is_not_cut() -> None:
    found = fields(render_all("y" * LIMIT))

    assert found["Summary"] == ["y" * LIMIT]


def test_the_draft_body_is_never_capped() -> None:
    body = render_all("z" * 1000)

    assert f"| {'z' * 1000}" in body.splitlines()


@pytest.mark.parametrize("label", ["From", "Sender name", "Subject", "Summary"])
def test_notification_fields_are_capped(label: str) -> None:
    found = fields(render_notification("x" * 1000, address="x" * 1000))

    assert found[label] == ["x" * (LIMIT - 1) + "…"]
