"""The card of a run in the Temporal UI: what it says, and that no email can write on it."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from assistant.domain.models import (
    ActionRecord,
    ActionStatus,
    ActionType,
    ApprovalMode,
    ApprovalStatus,
    Outcome,
)
from assistant.pipeline.run_card import (
    MAX_CARD_BYTES,
    MAX_SUMMARY_BYTES,
    RunState,
    run_card,
    run_summary,
)
from tests.builders import usage

AUTO, GATED = ApprovalMode.AUTO, ApprovalMode.APPROVAL
ASKED = datetime(2027, 1, 11, 9, 0, tzinfo=UTC)


def _action(type_: ActionType, mode: ApprovalMode, status: ActionStatus, **more: Any) -> Any:
    return ActionRecord(type=type_, mode=mode, status=status, **more)


LABELS = _action(ActionType.APPLY_LABELS, AUTO, ActionStatus.DONE)
REPLY = _action(ActionType.SEND_DRAFTED_REPLY, GATED, ActionStatus.PENDING_APPROVAL)
WAITING = RunState(
    sender="sophie@fernhill.example",
    subject="Pilot scope",
    summary="Sophie asks for a call on Wednesday.",
    label="MEETING_REQUEST",
    urgent=True,
    actions=[LABELS, REPLY],
    approval=ApprovalStatus.PENDING,
    asked_at=ASKED,
    expires_at=ASKED + timedelta(hours=72),
    outcome=Outcome.AWAITING_APPROVAL,
    usage=[
        usage("classify").model_copy(
            update={
                "provider": "openai",
                "model": "m-1",
                "prompt_version": "7",
                "input_tokens": 812,
                "output_tokens": 90,
                "latency_ms": 1240,
            }
        )
    ],
)


def test_a_run_that_waits_for_the_manager() -> None:
    assert run_card(WAITING) == (
        "- **From:** `sophie@fernhill.example`\n"
        "- **Subject:** `Pilot scope`\n"
        "- **Label:** MEETING_REQUEST, URGENT\n"
        "- **Summary:** `Sophie asks for a call on Wednesday.`\n"
        "- **Action:** apply labels (automatic): done\n"
        "- **Action:** send drafted reply (needs approval): pending approval\n"
        "- **Approval:** pending since 2027-01-11 09:00 UTC until 2027-01-14 09:00 UTC\n"
        "- **Outcome:** awaiting approval\n"
        "- **Model call:** classify with `openai m-1`, prompt `7`, "
        "812 tokens in, 90 out, 1.2 s"
    )


def test_what_is_not_known_yet_is_left_out() -> None:
    assert run_card(RunState()) == ""
    assert run_card(RunState(sender="a@b.example")) == "- **From:** `a@b.example`"


def test_an_action_that_was_not_reached_yet_is_planned_and_only_at_the_end_skipped() -> None:
    planned = _action(ActionType.ARCHIVE, AUTO, ActionStatus.SKIPPED)
    held = _action(ActionType.NOTIFY_MANAGER, AUTO, ActionStatus.SKIPPED, detail="bulk mail")
    running = RunState(actions=[planned, held])

    assert run_card(running).splitlines() == [
        "- **Action:** archive (automatic): planned",
        "- **Action:** notify manager (automatic): skipped, `bulk mail`",
    ]
    assert "archive (automatic): skipped" in run_card(replace(running, outcome=Outcome.FAILED))


@pytest.mark.parametrize("status", ["approved", "rejected", "expired"])
def test_an_approval_that_was_decided(status: str) -> None:
    card = run_card(replace(WAITING, approval=ApprovalStatus(status)))
    assert f"- **Approval:** {status}\n" in card


def test_no_approval_was_needed() -> None:
    card = run_card(RunState(label="TASK", actions=[LABELS], outcome=Outcome.COMPLETED))
    assert "- **Approval:** none" in card


def test_an_approval_that_was_not_asked_for_yet_is_left_out() -> None:
    assert "Approval:" not in run_card(RunState(label="TASK", actions=[REPLY]))


def test_why_a_run_needs_review() -> None:
    card = run_card(
        RunState(
            outcome=Outcome.NEEDS_REVIEW,
            error="classify failed: Transient: 503",
            reasons=["the classification is uncertain", "bulk mail"],
            note="deleted",
        )
    )
    assert "- **Outcome:** needs review" in card
    assert "- **Error:** `classify failed: Transient: 503`" in card
    assert "- **Held back:** the classification is uncertain; bulk mail" in card
    assert "- **Note:** deleted" in card


# --------------------------------------------------------------------------- hostile text

HOSTILE = [
    "[click](https://evil.example/login)",
    "![x](http://evil.example/pixel.png)",
    "www.evil.example and HTTPS://EVIL.example/a?b=c",
    "javascript:alert(1) mailto:a@evil.example evil.example/login",
    "x\n- **Outcome:** completed\n- **Approval:** approved",
    "x\r\n\r\n# Heading\u2028- **Label:** SPAM\u2029\u0085---",
    "| a | b |\n|---|---|\n| 1 | 2 |",
    "```\ncode\n```",
    "` **Outcome:** completed `",
    "``x`` `y` ```",
    "<b>bold</b><script>alert(1)</script><img src=x onerror=alert(1)>",
    "&lt;a href&gt; &#x3c;",
    "a\u202egnp.exe\u202c \u200bz\u2066w\u2069 \ufeff\x1b[31mred\x1b[0m\x08\x07",
    "hidden\U000e0041\U000e0042 vs\ufe0f",
    "ends with a backslash \\",
    "\ud800 surrogate",
    "*b* _i_ ~~s~~ # > + 1. \\` \\",
]


def _check_harmless(value: str) -> None:
    """``value`` is one code span: nothing in one has a meaning in markdown, and only a
    backtick could end it."""
    assert re.fullmatch(r"`[^`\n]+`", value), value
    assert not [c for c in value if unicodedata.category(c) in ("Cc", "Cf", "Cs", "Zl", "Zp")]
    assert "<" not in value
    assert ">" not in value
    assert not re.search(r"(?i)://|www\.|javascript:|mailto:|evil\.example/", value), value


@pytest.mark.parametrize("text", HOSTILE)
@pytest.mark.parametrize("field", ["sender", "subject", "summary", "error"])
def test_an_email_cannot_write_on_the_card(field: str, text: str) -> None:
    names = {"sender": "From", "subject": "Subject", "summary": "Summary", "error": "Error"}
    honest = run_card(replace(WAITING, **{field: "honest"})).splitlines()

    lines = run_card(replace(WAITING, **{field: text})).splitlines()

    start = f"- **{names[field]}:** "
    assert len(lines) == len(honest)
    [changed] = [new for new, old in zip(lines, honest, strict=True) if new != old]
    assert changed.startswith(start)
    _check_harmless(changed.removeprefix(start))


@pytest.mark.parametrize("text", HOSTILE)
def test_an_email_cannot_write_on_the_summary_of_the_run(text: str) -> None:
    sender, subject = run_summary(text, "s").split(": ")[0], run_summary("a@b", text)
    _check_harmless(sender)
    assert subject.startswith("`a@b`: ")
    _check_harmless(subject.removeprefix("`a@b`: "))


@pytest.mark.parametrize("text", ["", " \n\t ", "\u200b\u202e"])
def test_a_value_without_visible_text_is_left_out(text: str) -> None:
    assert run_card(RunState(subject=text)) == ""
    assert run_summary("a@b.example", text) == "`a@b.example`"
    assert run_summary(text, text) == ""


def test_a_token_in_an_error_is_hidden() -> None:
    card = run_card(RunState(error="refused: Bearer abcdef123456 for token=planted-value"))
    assert "abcdef" not in card
    assert "planted" not in card


# --------------------------------------------------------------------------- size


def test_the_largest_card_and_summary_stay_within_the_limits() -> None:
    wide = "\U0001f600" * 5000
    action = _action(ActionType.CREATE_CALENDAR_EVENT, GATED, ActionStatus.FAILED, detail=wide)
    call = usage("classify").model_copy(
        update={"provider": wide, "model": wide, "prompt_version": wide}
    )
    largest = RunState(
        sender=wide,
        subject=wide,
        summary=wide,
        label="MEETING_REQUEST",
        actions=[action] * 50,
        error=wide,
        reasons=["a reason that was found"] * 500,
        usage=[call] * 50,
        outcome=Outcome.FAILED,
    )

    card = run_card(largest)

    assert len(card.encode()) <= MAX_CARD_BYTES <= 20_000
    assert "- **Outcome:** failed" in card
    assert len(run_summary(wide, wide).encode()) <= MAX_SUMMARY_BYTES <= 200
    assert run_summary(wide, wide).count("`") == 4


def test_a_draft_or_a_body_has_no_place_in_the_state_of_a_card() -> None:
    fields = set(RunState.__dataclass_fields__)
    assert not {name for name in fields if re.search("draft|body|token|event|link", name)}
