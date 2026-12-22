"""QA: identifiers under hostile or unusual input."""

from __future__ import annotations

import re

import pytest
from hypothesis import given
from hypothesis import strategies as st

from assistant.domain.ids import calendar_event_id, outgoing_message_id

STRICT_MESSAGE_ID = re.compile(r"<assistant\.[0-9a-f]{64}@example\.com>")


@given(st.text(), st.text())
def test_hostile_message_and_action_never_leak_into_the_message_id(
    source: str, action: str
) -> None:
    assert STRICT_MESSAGE_ID.fullmatch(outgoing_message_id(source, action, "example.com"))


@pytest.mark.parametrize(
    "domain",
    ["example.com\n", "example.com\r\n", "ex\u00e4mple.com", ".example.com", "example..com", " "],
)
def test_more_domains_that_would_break_the_header_are_rejected(domain: str) -> None:
    with pytest.raises(ValueError, match="domain"):
        outgoing_message_id("18c2f0a1", "notify_manager", domain)


@given(st.text())
def test_event_ids_have_a_fixed_length_and_alphabet(key: str) -> None:
    result = calendar_event_id(key)

    assert len(result) == 52
    assert set(result) <= set("0123456789abcdefghijklmnopqrstuv")


def test_event_ids_accept_lone_surrogates_and_tell_them_apart() -> None:
    assert calendar_event_id("\ud800") != calendar_event_id("\udc00")


def test_event_ids_differ_for_keys_that_only_differ_in_case_or_normalisation() -> None:
    keys = ["msg:create_calendar_event", "MSG:create_calendar_event", "e\u0301", "\u00e9"]

    assert len({calendar_event_id(key) for key in keys}) == len(keys)
