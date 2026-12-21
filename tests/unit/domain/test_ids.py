"""Deterministic identifiers."""

from __future__ import annotations

import re

import pytest
from hypothesis import given
from hypothesis import strategies as st

from assistant.domain.ids import (
    calendar_event_id,
    ledger_key,
    new_approval_token,
    outgoing_message_id,
    workflow_id,
)

_MESSAGE_ID = re.compile(r"<assistant\.[0-9a-f]{64}@example\.com>")
_EVENT_ID = re.compile(r"[a-v0-9]{5,1024}")
_TOKEN = re.compile(r"[A-Za-z0-9_-]{32}")


def test_workflow_id_prefixes_the_message_id() -> None:
    assert workflow_id("18c2f0a1") == "email-18c2f0a1"


def test_ledger_key_joins_message_id_and_action() -> None:
    assert ledger_key("18c2f0a1", "send_template_reply") == "18c2f0a1:send_template_reply"


def test_outgoing_message_id_has_rfc5322_shape_with_angle_brackets() -> None:
    result = outgoing_message_id("18c2f0a1", "send_template_reply", "example.com")
    assert _MESSAGE_ID.fullmatch(result)


def test_outgoing_message_id_is_deterministic() -> None:
    first = outgoing_message_id("18c2f0a1", "notify_manager", "example.com")
    second = outgoing_message_id("18c2f0a1", "notify_manager", "example.com")
    assert first == second


def test_outgoing_message_id_differs_per_action() -> None:
    reply = outgoing_message_id("18c2f0a1", "send_template_reply", "example.com")
    notify = outgoing_message_id("18c2f0a1", "notify_manager", "example.com")
    assert reply != notify


def test_outgoing_message_id_encoding_is_unambiguous() -> None:
    assert outgoing_message_id("a:b", "c", "example.com") != outgoing_message_id(
        "a", "b:c", "example.com"
    )


@pytest.mark.parametrize("domain", ["", "exa mple.com", "example.com>", "a@b.com", "x\r\nBcc: y"])
def test_outgoing_message_id_rejects_a_domain_that_would_break_the_header(domain: str) -> None:
    with pytest.raises(ValueError, match="domain"):
        outgoing_message_id("18c2f0a1", "notify_manager", domain)


@given(
    st.tuples(st.text(), st.text()),
    st.tuples(st.text(), st.text()),
)
def test_outgoing_message_id_differs_for_different_inputs(
    left: tuple[str, str], right: tuple[str, str]
) -> None:
    if left != right:
        assert outgoing_message_id(*left, "example.com") != outgoing_message_id(
            *right, "example.com"
        )


def test_calendar_event_id_is_deterministic() -> None:
    assert calendar_event_id("18c2f0a1:create_calendar_event") == calendar_event_id(
        "18c2f0a1:create_calendar_event"
    )


def test_calendar_event_id_differs_per_key() -> None:
    assert calendar_event_id("a") != calendar_event_id("b")


@given(st.text())
def test_calendar_event_id_uses_only_base32hex_characters_within_google_limits(key: str) -> None:
    assert _EVENT_ID.fullmatch(calendar_event_id(key))


def test_new_approval_token_is_url_safe_and_long_enough() -> None:
    assert _TOKEN.fullmatch(new_approval_token())


def test_new_approval_token_is_random() -> None:
    assert len({new_approval_token() for _ in range(20)}) == 20
