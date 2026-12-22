"""Pure display helpers: untrusted text, local times and links."""

from __future__ import annotations

from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import pytest

from assistant.dashboard.present import (
    action_name,
    clean,
    display,
    email_href,
    local_time,
    status_text,
    temporal_href,
    tone,
)
from assistant.domain.models import ActionStatus, ActionType, ApprovalStatus, Outcome

BERLIN = ZoneInfo("Europe/Berlin")


# --------------------------------------------------------------------------- text


def test_clean_leaves_ordinary_text_alone_including_right_to_left_scripts() -> None:
    text = "Grüße aus Köln, שלום, مرحبا <b>&amp;</b>"
    assert clean(text) == text


@pytest.mark.parametrize(
    ("raw", "shown"),
    [
        ("invoice\u202efdp.exe", "invoice[U+202E]fdp.exe"),
        ("\u2066isolate\u2069", "[U+2066]isolate[U+2069]"),
        ("mark\u200fhere\u200e", "mark[U+200F]here[U+200E]"),
        ("arabic\u061cmark", "arabic[U+061C]mark"),
    ],
)
def test_clean_shows_direction_controls_as_visible_markers(raw: str, shown: str) -> None:
    assert clean(raw) == shown


def test_clean_shows_control_characters_but_keeps_tab_and_line_breaks() -> None:
    assert clean("a\x07b\x1bc\x85d\te\nf\r\n") == "a[U+0007]b[U+001B]c[U+0085]d\te\nf\r\n"


def test_display_keeps_a_value_within_the_limit() -> None:
    assert display("Q2 plan", 7) == "Q2 plan"


def test_display_cuts_a_long_value_to_the_limit_with_an_ellipsis() -> None:
    shown = display("abcdefghij", 5)
    assert shown == "abcd…"
    assert len(shown) == 5


def test_display_cuts_before_marking_so_a_marker_is_never_split() -> None:
    assert display("ab\u202ecdef", 4) == "ab[U+202E]…"


def test_display_without_a_limit_shows_the_whole_cleaned_value() -> None:
    assert display("x" * 5000 + "\u202e") == "x" * 5000 + "[U+202E]"


# --------------------------------------------------------------------------- times


def test_local_time_names_the_zone_across_the_spring_change() -> None:
    before = datetime(2026, 3, 29, 0, 30, tzinfo=UTC)
    after = datetime(2026, 3, 29, 1, 30, tzinfo=UTC)
    assert local_time(before, BERLIN) == "2026-03-29 01:30 CET"
    assert local_time(after, BERLIN) == "2026-03-29 03:30 CEST"


def test_local_time_tells_the_repeated_autumn_hour_apart_by_its_zone() -> None:
    first = datetime(2026, 10, 25, 0, 30, tzinfo=UTC)
    second = datetime(2026, 10, 25, 1, 30, tzinfo=UTC)
    assert local_time(first, BERLIN) == "2026-10-25 02:30 CEST"
    assert local_time(second, BERLIN) == "2026-10-25 02:30 CET"


def test_local_time_converts_from_any_offset() -> None:
    new_york = datetime(2026, 1, 5, 4, 0, tzinfo=ZoneInfo("America/New_York"))
    assert local_time(new_york, BERLIN) == "2026-01-05 10:00 CET"


# --------------------------------------------------------------------------- links


def test_email_href_for_an_ordinary_gmail_id() -> None:
    assert email_href("18c2f0a1b2c3d4e5") == "/emails/18c2f0a1b2c3d4e5"


def test_email_href_encodes_every_character_that_could_change_the_url() -> None:
    assert email_href('a/b?c#d e"<x>') == "/emails/a%2Fb%3Fc%23d%20e%22%3Cx%3E"
    assert email_href("javascript:alert(1)") == "/emails/javascript%3Aalert%281%29"


def test_temporal_href_has_exactly_the_specified_shape() -> None:
    href = temporal_href("http://localhost:8080", "default", "email-18c2f0a1b2c3d4e5")
    assert href == "http://localhost:8080/namespaces/default/workflows/email-18c2f0a1b2c3d4e5"


def test_temporal_href_encodes_the_namespace_and_the_workflow_id() -> None:
    href = temporal_href("https://ui.example", "team ns", "email-a/b?c#d\u202e")
    assert href == "https://ui.example/namespaces/team%20ns/workflows/email-a%2Fb%3Fc%23d%E2%80%AE"


def test_temporal_href_does_not_double_a_trailing_slash_of_the_base() -> None:
    href = temporal_href("http://localhost:8080/", "default", "email-1")
    assert href == "http://localhost:8080/namespaces/default/workflows/email-1"


@pytest.mark.parametrize(
    "base", ["", "javascript:alert(1)//", "data:text/html,x", "//evil.example", "localhost:8080"]
)
def test_temporal_href_is_withheld_for_a_base_that_is_not_an_http_url(base: str) -> None:
    assert temporal_href(base, "default", "email-1") is None


def test_temporal_href_is_withheld_for_an_email_without_a_run() -> None:
    assert temporal_href("http://localhost:8080", "default", "") is None


# --------------------------------------------------------------------------- names and tones


def test_every_action_type_has_a_short_name() -> None:
    names = {action_name(kind) for kind in ActionType}
    assert len(names) == len(ActionType)
    assert action_name(ActionType.CREATE_CALENDAR_EVENT) == "calendar event"


def test_status_text_reads_as_words() -> None:
    assert status_text(ActionStatus.PENDING_APPROVAL) == "pending approval"
    assert status_text(Outcome.NEEDS_REVIEW) == "needs review"
    assert status_text(ApprovalStatus.EXPIRED) == "expired"


def test_every_status_has_a_tone() -> None:
    for status in [*ActionStatus, *Outcome, *ApprovalStatus]:
        assert tone(status) in {"ok", "wait", "attention", "bad", "muted"}
    assert tone(Outcome.FAILED) == "bad"
    assert tone(ActionStatus.DONE) == "ok"
    assert tone(ApprovalStatus.PENDING) == "wait"
