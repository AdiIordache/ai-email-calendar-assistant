"""Reading APPROVE or REJECT from the manager's reply."""

from __future__ import annotations

import time
from random import Random

import pytest
from hypothesis import given
from hypothesis import strategies as st

from assistant.domain.approval import parse_verdict
from assistant.domain.models import ApprovalVerdict

APPROVE = ApprovalVerdict.APPROVE
REJECT = ApprovalVerdict.REJECT
UNCLEAR = ApprovalVerdict.UNCLEAR

GMAIL_HEADER = "On Mon, 4 Jan 2027 at 10:30, Assistant <assistant@example.org> wrote:"
GERMAN_HEADER = "Am Mo., 4. Jan. 2027 um 10:30 Uhr schrieb Assistant <assistant@example.org>:"
REQUEST_QUOTE = "> Reply APPROVE to proceed or REJECT to cancel.\n> Ref: abc"


@pytest.mark.parametrize(
    ("body", "verdict"),
    [
        ("APPROVE", APPROVE),
        ("approve", APPROVE),
        ("Approve.", APPROVE),
        ("APPROVE!", APPROVE),
        ("approve,", APPROVE),
        ("Approve :", APPROVE),
        ("REJECT", REJECT),
        ("reject;", REJECT),
        ("Reject!!", REJECT),
        ("   APPROVE   ", APPROVE),
        ("APPROVE\u00a0", APPROVE),
    ],
)
def test_a_bare_verdict_is_read(body: str, verdict: ApprovalVerdict) -> None:
    assert parse_verdict(body) is verdict


@pytest.mark.parametrize(
    "body",
    [
        "",
        "  \n\n \t ",
        "Approve?",
        "approve the first one",
        "approved",
        "I approve",
        "APPROVE REJECT",
        "yes",
        "\u0410PPROVE",  # Cyrillic A
        "\uff21\uff30\uff30\uff32\uff2f\uff36\uff25",  # full-width letters
        "APPROVE\u00adX",
    ],
)
def test_anything_else_is_unclear(body: str) -> None:
    assert parse_verdict(body) is UNCLEAR


def test_the_first_non_empty_line_decides() -> None:
    assert parse_verdict("\n\n  \nAPPROVE\nThanks, go ahead.") is APPROVE
    assert parse_verdict("Thanks!\nAPPROVE") is UNCLEAR


def test_a_verdict_above_the_quoted_request_is_read() -> None:
    body = f"REJECT\r\n\r\n{GMAIL_HEADER}\r\n{REQUEST_QUOTE}\r\n"

    assert parse_verdict(body) is REJECT


def test_a_verdict_below_quoted_lines_is_read() -> None:
    assert parse_verdict(f"{REQUEST_QUOTE}\n\nREJECT") is REJECT


def test_an_approve_only_inside_quoted_text_is_unclear() -> None:
    assert parse_verdict("> APPROVE") is UNCLEAR
    assert parse_verdict("  > APPROVE\n>> APPROVE") is UNCLEAR


@pytest.mark.parametrize(
    "header",
    [
        GMAIL_HEADER,
        GERMAN_HEADER,
        "Am 04.01.2027 um 10:30 schrieb Assistant <assistant@example.org>:",
        "-----Original Message-----",
        "-----Ursprüngliche Nachricht-----",
        "From: Assistant <assistant@example.org>",
        "Von: Assistant <assistant@example.org>",
    ],
)
def test_nothing_after_a_quote_header_counts(header: str) -> None:
    assert parse_verdict(f"{header}\nAPPROVE") is UNCLEAR
    assert parse_verdict(f"\n{header}\n\nAPPROVE\n") is UNCLEAR


def test_zero_width_characters_and_a_byte_order_mark_are_ignored() -> None:
    assert parse_verdict("\ufeffAPPROVE") is APPROVE
    assert parse_verdict("AP\u200bPRO\u200c\u200dVE\u2060") is APPROVE
    assert parse_verdict("\u200b\n\ufeff\nREJECT") is REJECT


@pytest.mark.parametrize(
    "body",
    [
        "\u200eAPPROVE",  # left-to-right mark
        "\u200fAPPROVE\u200e",  # right-to-left mark
        "AP\u00adPROVE",  # soft hyphen
        "\u2061APPROVE\u2064",  # invisible operators
        "\u2068APPROVE\u2069",  # bidi isolates
        "\U000e0041APPROVE",  # tag character
    ],
)
def test_every_invisible_format_character_is_ignored(body: str) -> None:
    assert parse_verdict(body) is APPROVE


def test_a_format_character_does_not_hide_a_quote_mark() -> None:
    assert parse_verdict("\u200e> APPROVE") is UNCLEAR


@given(st.lists(st.characters(categories=["Cf"]), max_size=10), st.randoms())
def test_format_characters_anywhere_in_the_word_are_ignored(
    invisible: list[str], rng: Random
) -> None:
    letters = list("Reject")
    for ch in invisible:
        letters.insert(rng.randint(0, len(letters)), ch)

    assert parse_verdict("".join(letters)) is REJECT


@pytest.mark.parametrize(
    "line",
    [
        "Am " + " schrieb" * 125_000,
        "On " + " wrote" * 170_000,
        "-" * 1_000_000,
        "From:" + "x" * 1_000_000,
        "\u200e" * 1_000_000 + "APPROVE",
        "APPROVE" + "!" * 1_000_000,
    ],
)
def test_a_one_megabyte_hostile_line_is_read_in_linear_time(line: str) -> None:
    started = time.perf_counter()

    parse_verdict(f"{line}\nAPPROVE")

    assert time.perf_counter() - started < 1.0


@given(st.text())
def test_any_text_gives_a_verdict(body: str) -> None:
    assert parse_verdict(body) in set(ApprovalVerdict)


@given(st.lists(st.text(alphabet=st.characters(exclude_characters="\n\r")), max_size=5))
def test_fully_quoted_text_is_always_unclear(lines: list[str]) -> None:
    quoted = "\n".join(f"> {line}" for line in [*lines, "APPROVE"])

    assert parse_verdict(quoted) is UNCLEAR
