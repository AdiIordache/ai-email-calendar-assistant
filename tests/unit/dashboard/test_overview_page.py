"""The overview page: totals over the last 500 emails, then the 20 newest."""

from __future__ import annotations

from datetime import timedelta

from assistant.domain.models import (
    NEEDS_REVIEW_LABEL,
    URGENT_LABEL,
    ApprovalStatus,
    Outcome,
)
from assistant.store.memory import MemoryStore
from tests.unit.dashboard.client import html, make_client, seed
from tests.unit.dashboard.pages import body_rows, detail_links, find, row_counts, text, tile
from tests.unit.monitoring.builders import NOW, approval, audit_entry, usage


def test_a_fresh_database_shows_a_friendly_empty_overview() -> None:
    response = make_client().get("/")

    page = html(response)
    assert response.status_code == 200
    assert "last 500 emails" in text(page)
    for name in ["emails", "urgent", "pending", "review", "failed"]:
        assert tile(page, name) == 0
    assert set(row_counts(page, "by-label").values()) == {0}
    assert "not classified" not in row_counts(page, "by-label")
    assert set(row_counts(page, "by-outcome").values()) == {0}
    assert "No model calls yet." in text(page)
    assert "No emails have been processed yet." in text(page)
    assert page.select_one("table.emails") is None


def test_totals_for_a_seeded_store() -> None:
    store = MemoryStore()
    seed(
        store,
        [
            audit_entry("m1", labels=["MEETING_REQUEST"], outcome=Outcome.AWAITING_APPROVAL),
            audit_entry("m2", labels=["MEETING_REQUEST"], outcome=Outcome.COMPLETED),
            audit_entry("s1", labels=["SPAM"], outcome=Outcome.COMPLETED, model_usage=[]),
            audit_entry(
                "t1",
                labels=["TASK", URGENT_LABEL],
                urgent=True,
                outcome=Outcome.FAILED,
                model_usage=[usage(provider="openai", model="gpt-small", input_tokens=40)],
            ),
            audit_entry("x1", labels=[], outcome=Outcome.FAILED, model_usage=[]),
            audit_entry(
                "i1", labels=["INFO_ONLY", NEEDS_REVIEW_LABEL], outcome=Outcome.NEEDS_REVIEW
            ),
        ],
        [
            approval("r1", message_id="m1"),
            approval("r2", message_id="t1"),
            approval("r3", message_id="m2", status=ApprovalStatus.APPROVED, decided_at=NOW),
        ],
    )

    page = html(make_client(store).get("/"))

    assert tile(page, "emails") == 6
    assert tile(page, "urgent") == 1
    assert tile(page, "pending") == 2
    assert tile(page, "review") == 1
    assert tile(page, "failed") == 2
    labels = row_counts(page, "by-label")
    assert labels["MEETING_REQUEST"] == 2
    assert labels["SPAM"] == 1
    assert labels["TASK"] == 1
    assert labels["INFO_ONLY"] == 1
    assert labels["MARKETING"] == 0
    assert labels["not classified"] == 1
    outcomes = row_counts(page, "by-outcome")
    assert outcomes == {
        "completed": 2,
        "awaiting approval": 1,
        "needs review": 1,
        "failed": 2,
    }
    assert body_rows(find(page, "#model-usage")) == [
        ["anthropic", "model-small", "3", "2700", "360"],
        ["openai", "gpt-small", "1", "40", "120"],
    ]


def test_counts_link_to_the_filtered_list() -> None:
    page = html(make_client().get("/"))

    assert find(page, "#tile-urgent a")["href"] == "/emails?label=URGENT"
    assert find(page, "#tile-failed a")["href"] == "/emails?outcome=failed"
    assert find(page, "#tile-pending a")["href"] == "/approvals"
    hrefs = {text(a): a["href"] for a in page.select("#by-label a, #by-outcome a")}
    assert hrefs["SALES_OUTREACH"] == "/emails?label=SALES_OUTREACH"
    assert hrefs["awaiting approval"] == "/emails?outcome=awaiting_approval"


def test_only_the_20_newest_emails_are_listed_newest_first() -> None:
    store = MemoryStore()
    seed(
        store,
        [audit_entry(f"msg-{n:02}", updated_at=NOW + timedelta(minutes=n)) for n in range(25)],
    )

    page = html(make_client(store).get("/"))

    assert detail_links(page) == [f"/emails/msg-{n:02}" for n in range(24, 4, -1)]
    assert tile(page, "emails") == 25


def test_totals_cover_only_the_last_500_emails() -> None:
    store = MemoryStore()
    oldest = audit_entry("old", outcome=Outcome.FAILED, updated_at=NOW - timedelta(days=30))
    recent = [
        audit_entry(f"msg-{n:03}", outcome=Outcome.COMPLETED, updated_at=NOW + timedelta(seconds=n))
        for n in range(500)
    ]
    seed(store, [oldest, *recent])

    page = html(make_client(store).get("/"))

    assert tile(page, "emails") == 500
    assert tile(page, "failed") == 0
    assert row_counts(page, "by-outcome")["completed"] == 500
    assert "so far" not in text(find(page, ".lead"))


def test_a_partial_window_says_how_many_emails_it_has() -> None:
    store = MemoryStore()
    seed(store, [audit_entry("a"), audit_entry("b")])

    page = html(make_client(store).get("/"))

    assert "Totals over the last 500 emails (2 so far)." in text(find(page, ".lead"))
