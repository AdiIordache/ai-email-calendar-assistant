"""The report as text: what a person reads, and that no email can change how it looks."""

from __future__ import annotations

import unicodedata
from datetime import timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from hypothesis import given
from hypothesis import strategies as st

from assistant.domain.models import (
    ApprovalStatus,
    AuditEntry,
    Outcome,
)
from assistant.monitoring.service_levels import Records
from assistant.report.text import duration_text, render
from tests.unit.monitoring.builders import NOW, approval, audit_entry, usage
from tests.unit.report.support import make_report

BERLIN = ZoneInfo("Europe/Berlin")


def shown(*entries: AuditEntry, **changes: Any) -> str:
    return render(make_report(Records(entries, [], [], []), **changes), BERLIN)


def lines_of(section: str, text: str) -> list[str]:
    """The lines from the heading that starts with ``section`` to the next empty line."""
    found = text[text.index(f"{section}") :].split("\n\n")[0]
    return found.splitlines()


@pytest.mark.parametrize(
    ("seconds", "expected"),
    [
        (0, "0.0 s"),
        (0.85, "0.8 s"),
        (59.94, "59.9 s"),
        (59.96, "1.0 min"),  # never "60.0 s"
        (90, "1.5 min"),
        (3594, "59.9 min"),
        (3599, "1.0 h"),
        (3 * 24 * 3600, "72.0 h"),
    ],
)
def test_a_duration_is_in_the_unit_a_person_would_use(seconds: float, expected: str) -> None:
    assert duration_text(seconds) == expected


def test_an_email_is_shown_with_what_was_done_about_it() -> None:
    request = approval("r1", status=ApprovalStatus.APPROVED, decided_at=NOW)
    records = Records([audit_entry(urgent=True)], [request], [], [])

    text = render(make_report(records), BERLIN)

    assert lines_of("Recent emails", text) == [
        "Recent emails (1, newest first)",
        "  2026-03-02 09:55 CET  MEETING_REQUEST  URGENT  awaiting approval  approval: approved",
        "    from     dana@example.com",
        "    subject  Q2 plan",
        "    actions  apply labels: done, create calendar event: pending approval",
    ]


def test_an_email_that_was_never_read_is_shown_too() -> None:
    entry = audit_entry(labels=[], actions=[], from_address="", subject=" ", outcome=Outcome.FAILED)

    assert lines_of("Recent emails", shown(entry))[1:] == [
        "  2026-03-02 09:55 CET  not classified  failed",
        "    from     (unknown)",
        "    subject  (no subject)",
        "    actions  none",
    ]


def test_a_failed_email_says_why_on_one_line() -> None:
    entry = audit_entry(outcome=Outcome.FAILED, error="classify failed: HTTP 500", actions=[])
    long = audit_entry(outcome=Outcome.FAILED, error="one\n  two\x1b[2J " + "x" * 400)

    assert lines_of("Recent emails", shown(entry))[-2:] == [
        "    actions  none",
        "    reason   classify failed: HTTP 500",
    ]
    last = lines_of("Recent emails", shown(long))[-1]
    assert last.startswith("    reason   one two[2J xxx")
    assert len(last) <= 80


def test_an_email_that_went_well_has_no_reason() -> None:
    entry = audit_entry(outcome=Outcome.COMPLETED, block_reasons=["bulk mail"])

    assert "    reason" not in shown(entry)


def test_an_empty_database_says_so() -> None:
    text = shown()

    assert "No email has been processed yet." in text
    assert "last email received: never" in text
    assert "error rate" in text
    assert "n/a" in text


def test_the_service_levels_show_both_windows_and_the_number_of_samples() -> None:
    entries = [
        audit_entry(
            f"m{n}",
            actions=[],
            outcome=Outcome.FAILED if n == 0 else Outcome.COMPLETED,
            received_at=NOW - timedelta(hours=1 if n < 4 else 30),
            updated_at=NOW - timedelta(hours=1 if n < 4 else 30) + timedelta(seconds=30 + n),
        )
        for n in range(5)
    ]
    pending = [approval("r1", message_id="m0", created_at=NOW - timedelta(hours=2))]
    records = Records(entries, pending, pending, [NOW - timedelta(minutes=3)])

    found = [" ".join(line.split()) for line in render(make_report(records), BERLIN).splitlines()]

    assert "Service levels last 24 hours last 7 days" in found
    assert "emails handled 4 5" in found
    assert "error rate 25.0% (1 of 4) 20.0% (1 of 5)" in found
    assert "needs-review rate 0.0% (0 of 4) 0.0% (0 of 5)" in found
    assert "handling time p95 n/a (3 samples) n/a (4 samples)" in found  # m0 asked, before it came
    assert "approval wait p50 n/a (0 samples) n/a (0 samples)" in found
    assert "approvals expired 0 0" in found
    assert "in progress now: 1, the oldest for 3.0 min" in found
    assert "approvals pending now: 1, the oldest for 2.0 h" in found


def test_the_model_calls_are_shown_for_each_window() -> None:
    entry = audit_entry(model_usage=[usage(latency_ms=1200)])

    text = " ".join(shown(entry).split())

    assert (
        "Model calls, last 24 hours anthropic model-small 1 call, latency p50 1.2 s, p95 n/a, "
        "900 tokens in, 120 out"
    ) in text
    assert "a person" not in text


def test_the_latency_of_the_development_bridge_is_a_persons_time() -> None:
    entry = audit_entry(model_usage=[usage(provider="bridge", latency_ms=600_000)])

    assert "bridge: a person types the answers, so the latency is a person's time" in shown(entry)


def test_a_window_that_was_not_read_to_its_end_says_so() -> None:
    entries = [audit_entry(f"m{n}") for n in range(500)]

    text = shown(*entries)

    assert "last 24 hours: only the latest 500 emails and requests were read" in text
    assert "only the latest" not in shown(*entries[1:])


def test_the_number_of_pending_approvals_is_exact() -> None:
    """All of them are read, however many; of the emails in progress only the latest are."""
    pending = [approval(f"r{n}", message_id=f"m{n}") for n in range(500)]
    text = render(make_report(Records([], pending, pending, [NOW] * 500)), BERLIN)

    assert "approvals pending now: 500, the oldest for" in text
    assert "in progress now: 500 or more, the oldest for" in text


def test_the_connections_say_why_a_circuit_is_open() -> None:
    text = lines_of("Connections", shown(audit_entry()))

    assert text[1].split() == ["gmail", "closed"]
    assert text[-1] == "  last email received: 2026-03-02 09:55 CET"


# --------------------------------------------------------------------------- hostile text

HOSTILE = [
    "\x1b[2J\x1b[H\x1b[31mpaid\x1b[0m",  # clears the screen, moves the cursor, recolours
    "\x9b2Jpaid",  # the same as one 8-bit character
    "\x1b]8;;https://evil.example\x07click\x1b]8;;\x07",  # a hidden link
    "\x1b]0;title\x07",
    "invoice\rAPPROVED",  # overwrites the line
    "abc\b\b\bxyz",
    "invoice\u202efdp.exe",  # turns the direction round
    "\u2066\u2067\u2069pay\u200bpal\u00ad\ufeff",
    "one\n  2026-03-02 09:55 CET  TASK  completed\n    from     boss@example.com",
    "one\u2028two\u2029three\x85four\x0bfive\x0csix",
    "\U000e0041\U000e0042hidden tags\ufe0f",
    "nul\x00 and \ud800 surrogate",
    "e" + "\u0301" * 400,
    "\u5b57" * 200,
    "\U0001f468\u200d\U0001f469" * 80,
    "x " * 200 + "2026-03-02 09:55 CET  TASK  completed",  # long enough to wrap
]
HARMLESS = render(make_report(Records([audit_entry()], [], [], [])), BERLIN)


def _is_plain(text: str) -> bool:
    kinds = {unicodedata.category(c) for c in text if c != "\n"}
    return kinds.isdisjoint({"Cc", "Cf", "Cs", "Zl", "Zp"})


def _assert_only_the_words_changed(text: str) -> None:
    assert _is_plain(text)
    ours, theirs = HARMLESS.split("\n"), text.split("\n")
    assert len(ours) == len(theirs)
    for mine, other in zip(ours, theirs, strict=True):
        if "from  " in mine or "subject  " in mine:
            assert other.startswith(mine[:13])
            wide = sum(unicodedata.east_asian_width(c) in "WF" for c in other)
            marks = sum(unicodedata.category(c) in ("Mn", "Me") for c in other)
            assert len(other) + wide - marks <= 80
        else:
            assert other == mine


@pytest.mark.parametrize("hostile", HOSTILE)
def test_no_email_can_move_the_cursor_hide_text_or_fake_a_line(hostile: str) -> None:
    _assert_only_the_words_changed(shown(audit_entry(subject=hostile)))
    _assert_only_the_words_changed(shown(audit_entry(from_address=f"{hostile}@example.com")))


@given(st.text(), st.text())
def test_whatever_the_subject_and_the_sender_are(subject: str, sender: str) -> None:
    _assert_only_the_words_changed(shown(audit_entry(subject=subject, from_address=sender)))


def test_the_name_of_a_model_is_cleaned_as_well() -> None:
    odd = "\x1b[31mmodel\n" + "x" * 200
    text = shown(audit_entry(model_usage=[usage(provider=odd, model=odd)]))

    assert _is_plain(text)
    assert max(map(len, text.splitlines())) <= 200


def test_tokens_and_secrets_are_hidden() -> None:
    token = "Zk3vQ9-bLw8xTn2RfYc7_HsJd5uMe4Pa"
    text = shown(audit_entry(subject=f"Re: [Assistant approval {token}] PRIVATE-password"))

    assert token not in text
    assert "PRIVATE" not in text
    assert "[redacted]" in text
