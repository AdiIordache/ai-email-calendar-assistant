"""strip_quoted_reply keeps only the new text of a reply."""

from __future__ import annotations

import pytest
from hypothesis import given
from hypothesis import strategies as st

from assistant.mail.quotes import strip_quoted_reply

from ._support import parse_fixture


def test_reply_fixture_keeps_only_the_new_text() -> None:
    body = parse_fixture("reply_quoted.eml").body_text
    assert strip_quoted_reply(body) == "Monday works for me, see you at 10."


def test_text_without_a_quote_is_returned_unchanged() -> None:
    text = "Hello,\n\nsee you tomorrow.\n\n"
    assert strip_quoted_reply(text) == text


def test_english_attribution_line_starts_the_quote() -> None:
    text = (
        "Monday works for me.\n\n"
        "On Tue, Dec 3, 2024 at 9:00 AM Manager <manager@example.com> wrote:\n"
        "> Shall we start on Monday?\n"
    )
    assert strip_quoted_reply(text) == "Monday works for me."


def test_attribution_wrapped_over_two_lines_starts_the_quote() -> None:
    text = (
        "Yes.\n\n"
        "On Tue, Dec 3, 2024 at 9:00 AM A Rather Long Display Name <\n"
        "manager@example.com> wrote:\n\n"
        "quoted text without markers\n"
    )
    assert strip_quoted_reply(text) == "Yes."


def test_german_attribution_line_starts_the_quote() -> None:
    text = (
        "Passt mir.\n\n"
        "Am Di., 3. Dez. 2024 um 09:00 Uhr schrieb Max Mustermann <max@example.com>:\n"
        "> Passt Dienstag?\n"
    )
    assert strip_quoted_reply(text) == "Passt mir."


@pytest.mark.parametrize(
    "separator",
    ["-----Original Message-----", "-----Ursprüngliche Nachricht-----"],
)
def test_outlook_separator_starts_the_quote(separator: str) -> None:
    text = f"APPROVE\r\n\r\n{separator}\r\nFrom: Assistant\r\nSubject: Approval\r\n"
    assert strip_quoted_reply(text) == "APPROVE"


def test_line_starting_with_angle_bracket_starts_the_quote() -> None:
    assert strip_quoted_reply("Agreed.\n> earlier text\nmore") == "Agreed."


def test_only_the_text_above_the_first_quote_is_kept() -> None:
    assert strip_quoted_reply("A\n> q1\nB\n> q2\n") == "A"


def test_quote_on_the_first_line_leaves_nothing() -> None:
    assert strip_quoted_reply("> only quoted\n") == ""


@pytest.mark.parametrize(
    "text",
    [
        "We met on Monday and he wrote: fine.\nThanks",
        "Once he wrote: fine.\n",
        "The total is 5 > 3.\n",
        "Am Montag passt es mir gut.\n",
    ],
)
def test_ordinary_sentences_are_not_quote_headers(text: str) -> None:
    assert strip_quoted_reply(text) == text


@given(st.text())
def test_result_is_always_a_prefix_of_the_input(text: str) -> None:
    assert text.startswith(strip_quoted_reply(text))
