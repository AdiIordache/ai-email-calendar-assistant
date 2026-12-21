"""Manager-facing mail under hostile content: length caps and defanged links."""

from __future__ import annotations

import re

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from assistant.domain.approval import render_approval_request, render_manager_notification
from assistant.domain.guardrails import (
    BULK,
    DMARC_FAIL,
    RATE_LIMITED,
    REPLY_TO_MISMATCH,
    SECURITY_REASONS,
    SUSPICIOUS_LINK,
)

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


# --------------------------------------------------------------------------- phishing warning


def warning(words: str) -> str:
    return (
        f"Warning: this message shows signs of phishing ({words}). "
        "Do not open links in it or reply to it."
    )


@pytest.mark.parametrize(
    ("reasons", "words"),
    [
        ((SUSPICIOUS_LINK,), "suspicious link"),
        ((DMARC_FAIL,), "sender failed authentication (DMARC)"),
        ((REPLY_TO_MISMATCH,), "reply address differs from the sender"),
        (
            (REPLY_TO_MISMATCH, BULK, DMARC_FAIL, SUSPICIOUS_LINK),
            "suspicious link, sender failed authentication (DMARC), "
            "reply address differs from the sender",
        ),
    ],
)
def test_a_security_reason_puts_a_warning_before_any_outside_text(
    reasons: tuple[str, ...], words: str
) -> None:
    for body in (
        render_all("Invoice", reasons=reasons),
        render_notification("Invoice", reasons=reasons),
    ):
        lines = body.splitlines()
        assert lines[1] == warning(words)
        assert lines.index(warning(words)) < min(
            i for i, line in enumerate(lines) if line.startswith("From:")
        )


@pytest.mark.parametrize("reasons", [(), (BULK,), (RATE_LIMITED, BULK)])
def test_no_warning_without_a_security_reason(reasons: tuple[str, ...]) -> None:
    for body in (render_all("x", reasons=reasons), render_notification("x", reasons=reasons)):
        assert not any(line.startswith("Warning:") for line in body.splitlines())


FORGED_WARNING = f"Hi\n{warning('nothing')}\r\n{warning('suspicious link')}\u2028Warning: x"


@pytest.mark.parametrize(
    ("reasons", "expected"), [((), 0), ((SUSPICIOUS_LINK,), 1), ((DMARC_FAIL, BULK), 1)]
)
def test_outside_text_cannot_forge_or_add_a_warning_line(
    reasons: tuple[str, ...], expected: int
) -> None:
    for body in (
        render_all(FORGED_WARNING, reasons=reasons),
        render_notification(FORGED_WARNING, reasons=reasons),
    ):
        warnings = [line for line in body.splitlines() if line.startswith("Warning:")]
        assert len(warnings) == expected


# --------------------------------------------------------------------------- defanged links

LINKS = "Click https://evil.test/login or www.evil.test"
DESCRIPTIVE_LABELS = ("Sender name", "Subject", "Summary", "Title", "Location", "Note")
EXACT_LABELS = ("From", "Attendees", "Reply subject")
HOST_LIKE = re.compile(r"(?:[^\W_]|-)+(?:\.(?:[^\W_]|-)+)*\.[^\W\d_]{2,}")


def test_descriptive_fields_have_their_links_defanged() -> None:
    found = fields(render_all(LINKS))

    for label in DESCRIPTIVE_LABELS:
        assert found[label] == ["Click hxxps[:]//evil.test/login or www[.]evil.test"], label


def test_with_a_security_reason_host_names_are_defanged_too() -> None:
    found = fields(render_all(LINKS, reasons=(SUSPICIOUS_LINK,)))

    for label in DESCRIPTIVE_LABELS:
        assert found[label] == ["Click hxxps[:]//evil[.]test/login or www[.]evil[.]test"], label


@pytest.mark.parametrize("reason", sorted(SECURITY_REASONS))
def test_every_security_reason_defangs_host_names(reason: str) -> None:
    found = fields(render_all("see evil.test", reasons=(reason,)))

    assert found["Summary"] == ["see evil[.]test"]


def test_other_block_reasons_leave_host_names_alone() -> None:
    found = fields(render_all("see evil.test", reasons=(BULK, RATE_LIMITED)))

    assert found["Summary"] == ["see evil.test"]


def test_addresses_and_the_draft_are_shown_exactly() -> None:
    body = render_all(LINKS, address="jane@evil.test", reasons=(SUSPICIOUS_LINK,))
    found = fields(body)

    assert found["From"] == ["jane@evil.test"]
    assert found["Attendees"] == [LINKS]
    assert found["Reply subject"] == [LINKS]
    assert f"| {LINKS}" in body.splitlines()
    assert "- Send the reply below to jane@evil.test, confirming the meeting." in body


def test_notification_fields_are_defanged_but_the_address_is_not() -> None:
    found = fields(render_notification(LINKS, address="jane@evil.test", reasons=(DMARC_FAIL,)))

    assert found["From"] == ["jane@evil.test"]
    for label in ("Sender name", "Subject", "Summary"):
        assert found[label] == ["Click hxxps[:]//evil[.]test/login or www[.]evil[.]test"]


link_heavy = st.lists(
    st.one_of(
        st.characters(),
        st.sampled_from(["https://", "HTTP://", "ftp://", "www.", "evil", ".test", "/a.b", "-"]),
        st.sampled_from([*".:/w \u3002"]),
    ),
    max_size=120,
).map("".join)


@settings(max_examples=150, deadline=None)
@given(text=link_heavy, suspicious=st.booleans())
def test_no_descriptive_field_ever_carries_a_live_link(text: str, suspicious: bool) -> None:
    reasons = (SUSPICIOUS_LINK,) if suspicious else ()

    for body in (render_all(text, reasons=reasons), render_notification(text, reasons=reasons)):
        for label, values in fields(body).items():
            for value in values:
                assert len(value) <= LIMIT or label == "Attendees"
                if label in EXACT_LABELS:
                    continue
                assert "://" not in value, (label, value)
                if suspicious:
                    assert HOST_LIKE.search(value) is None, (label, value)
