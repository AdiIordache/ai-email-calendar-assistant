"""The email list: columns, newest first, 50 per page, filters by outcome and label."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from assistant.dashboard.query import MAX_PAGE, PAGE_SIZE
from assistant.domain.models import URGENT_LABEL, AuditEntry, Outcome
from assistant.store.memory import MemoryStore
from tests.unit.dashboard.client import html, make_client, seed
from tests.unit.dashboard.pages import detail_links, email_rows, find, link, text
from tests.unit.monitoring.builders import NOW, audit_entry


def _store_with(count: int, **changes: object) -> MemoryStore:
    """``count`` entries msg-0000 (oldest) to msg-<count-1> (newest)."""
    store = MemoryStore()
    seed(
        store,
        [
            audit_entry(f"msg-{n:04}", updated_at=NOW + timedelta(seconds=n), **changes)
            for n in range(count)
        ],
    )
    return store


def _ids(links: list[str]) -> list[int]:
    return [int(href.removeprefix("/emails/msg-")) for href in links]


def test_a_fresh_database_shows_a_friendly_empty_list() -> None:
    response = make_client().get("/emails")

    page = html(response)
    assert response.status_code == 200
    assert "No emails have been processed yet." in text(page)
    assert email_rows(page) == []
    assert link(page, "prev") is None
    assert link(page, "next") is None


def test_each_row_shows_the_columns_of_one_email() -> None:
    store = MemoryStore()
    seed(
        store,
        [
            audit_entry(
                "msg-1",
                from_address="dana@example.com",
                subject="Q2 plan",
                labels=["TASK", URGENT_LABEL],
                urgent=True,
                received_at=datetime(2026, 1, 15, 8, 5, tzinfo=UTC),
            )
        ],
    )

    page = html(make_client(store).get("/emails"))

    headers = [text(th) for th in page.select("table.emails thead th")]
    assert headers == [
        "Received (Europe/Berlin)",
        "From",
        "Subject",
        "Labels",
        "Actions",
        "Outcome",
        "Details",
    ]
    (row,) = email_rows(page)
    cells = row.find_all("td")
    assert text(cells[0]) == "2026-01-15 09:05 CET"
    assert find(cells[0], "time")["datetime"] == "2026-01-15T08:05:00+00:00"
    assert text(cells[1]) == "dana@example.com"
    assert text(cells[2]) == "Q2 plan"
    assert text(find(cells[3], ".chip.urgent")) == "URGENT"
    assert [text(chip) for chip in cells[3].select(".chip")] == ["URGENT", "TASK"]
    assert [text(chip) for chip in cells[4].select(".chip")] == [
        "labels: done",
        "calendar event: pending approval",
    ]
    assert "tone-wait" in cells[4].select(".chip")[1]["class"]
    assert text(cells[5]) == "awaiting approval"
    assert find(cells[6], "a")["href"] == "/emails/msg-1"


def test_an_email_without_subject_labels_or_actions_says_so() -> None:
    store = MemoryStore()
    seed(store, [audit_entry("msg-1", subject="", labels=[], actions=[])])

    (row,) = email_rows(html(make_client(store).get("/emails")))

    cells = row.find_all("td")
    assert text(cells[2]) == "(no subject)"
    assert text(cells[3]) == "none"
    assert text(cells[4]) == "none"


def test_the_first_page_holds_the_50_newest() -> None:
    page = html(make_client(_store_with(120)).get("/emails"))

    assert _ids(detail_links(page)) == list(range(119, 69, -1))
    assert link(page, "prev") is None
    assert link(page, "next") == "/emails?page=2"
    assert "Page 1" in text(find(page, ".pager"))


def test_a_middle_page_links_both_ways() -> None:
    page = html(make_client(_store_with(120)).get("/emails?page=2"))

    assert _ids(detail_links(page)) == list(range(69, 19, -1))
    assert link(page, "prev") == "/emails"
    assert link(page, "next") == "/emails?page=3"


def test_the_last_page_holds_the_rest_and_has_no_older_link() -> None:
    page = html(make_client(_store_with(120)).get("/emails?page=3"))

    assert _ids(detail_links(page)) == list(range(19, -1, -1))
    assert link(page, "prev") == "/emails?page=2"
    assert link(page, "next") is None


def test_a_list_of_exactly_two_pages_has_no_third() -> None:
    client = make_client(_store_with(2 * PAGE_SIZE))

    second = html(client.get("/emails?page=2"))

    assert len(detail_links(second)) == PAGE_SIZE
    assert link(second, "next") is None


def test_a_page_past_the_end_is_empty_with_a_way_back() -> None:
    response = make_client(_store_with(3)).get("/emails?page=7")

    page = html(response)
    assert response.status_code == 200
    assert email_rows(page) == []
    assert "past the end of the list" in text(page)
    assert find(page, ".empty a")["href"] == "/emails"


class _EndlessStore(MemoryStore):
    """Always has more entries than a page holds, to reach the deepest page cheaply."""

    async def list_audit(self, limit: int = 100, offset: int = 0) -> list[AuditEntry]:
        return [audit_entry(f"msg-{offset + n}") for n in range(limit)]


def test_the_deepest_page_has_no_older_link() -> None:
    client = make_client(_EndlessStore())

    assert link(html(client.get(f"/emails?page={MAX_PAGE - 1}")), "next") == (
        f"/emails?page={MAX_PAGE}"
    )
    assert link(html(client.get(f"/emails?page={MAX_PAGE}")), "next") is None


@pytest.mark.parametrize(
    ("query", "parameter"),
    [
        ("page=0", "page"),
        ("page=-3", "page"),
        ("page=two", "page"),
        (f"page={MAX_PAGE + 1}", "page"),
        ("page=%3Cscript%3Ealert(1)%3C/script%3E", "page"),
        ("outcome=FAILED", "outcome"),
        ("outcome=%3Cscript%3Ealert(1)%3C/script%3E", "outcome"),
        ("label=meeting_request", "label"),
        ("label=%22%3E%3Cscript%3Ealert(1)%3C/script%3E", "label"),
    ],
)
def test_an_invalid_parameter_gets_a_400_page_that_does_not_echo_it(
    query: str, parameter: str
) -> None:
    response = make_client(_store_with(3)).get(f"/emails?{query}")

    page = html(response)
    assert response.status_code == 400
    assert text(find(page, ".lead")).startswith(f"{parameter} must be")
    assert page.find("script") is None
    assert "alert(1)" not in response.text
    assert "two" not in text(find(page, "main"))


def test_filter_by_outcome() -> None:
    store = MemoryStore()
    seed(
        store,
        [
            audit_entry("ok-1", outcome=Outcome.COMPLETED),
            audit_entry("bad-1", outcome=Outcome.FAILED),
            audit_entry("bad-2", outcome=Outcome.FAILED),
        ],
    )

    page = html(make_client(store).get("/emails?outcome=failed"))

    assert sorted(detail_links(page)) == ["/emails/bad-1", "/emails/bad-2"]


def test_filter_by_label_and_by_urgent() -> None:
    store = MemoryStore()
    seed(
        store,
        [
            audit_entry("spam", labels=["SPAM"]),
            audit_entry("task", labels=["TASK"]),
            audit_entry("urgent-task", labels=["TASK", URGENT_LABEL], urgent=True),
        ],
    )
    client = make_client(store)

    tasks = detail_links(html(client.get("/emails?label=TASK")))
    urgent = detail_links(html(client.get("/emails?label=URGENT")))

    assert sorted(tasks) == ["/emails/task", "/emails/urgent-task"]
    assert urgent == ["/emails/urgent-task"]


def test_both_filters_together_and_an_empty_result() -> None:
    store = MemoryStore()
    seed(
        store,
        [
            audit_entry("a", labels=["TASK"], outcome=Outcome.FAILED),
            audit_entry("b", labels=["TASK"], outcome=Outcome.COMPLETED),
            audit_entry("c", labels=["SPAM"], outcome=Outcome.FAILED),
        ],
    )
    client = make_client(store)

    both = html(client.get("/emails?outcome=failed&label=TASK"))
    none = html(client.get("/emails?outcome=needs_review&label=SPAM"))

    assert detail_links(both) == ["/emails/a"]
    assert detail_links(none) == []
    assert "No emails match these filters." in text(none)


def test_filtered_paging_reads_past_one_store_chunk() -> None:
    # 1,100 entries, every tenth failed: 110 matches spread over three store chunks.
    store = MemoryStore()
    seed(
        store,
        [
            audit_entry(
                f"msg-{n:04}",
                outcome=Outcome.FAILED if n % 10 == 0 else Outcome.COMPLETED,
                updated_at=NOW + timedelta(seconds=n),
            )
            for n in range(1100)
        ],
    )
    client = make_client(store)

    first = html(client.get("/emails?outcome=failed"))
    third = html(client.get("/emails?outcome=failed&page=3"))

    assert _ids(detail_links(first)) == list(range(1090, 590, -10))
    assert link(first, "next") == "/emails?page=2&outcome=failed"
    assert _ids(detail_links(third)) == list(range(90, -10, -10))
    assert link(third, "next") is None
    assert link(third, "prev") == "/emails?page=2&outcome=failed"


def test_the_active_filters_are_marked_and_links_keep_the_other_filter() -> None:
    page = html(make_client().get("/emails?outcome=failed&label=SPAM&page=2"))

    current = [text(a) for a in page.select('.filters a[aria-current="true"]')]
    assert current == ["failed", "SPAM"]
    hrefs = {text(a): str(a["href"]) for a in page.select(".filters a")}
    assert hrefs["completed"] == "/emails?outcome=completed&label=SPAM"
    assert hrefs["TASK"] == "/emails?outcome=failed&label=TASK"
    assert hrefs["URGENT"] == "/emails?outcome=failed&label=URGENT"


@pytest.mark.parametrize(
    ("zone", "first", "second"),
    [
        ("Europe/Berlin", "2026-03-29 01:30 CET", "2026-03-29 03:30 CEST"),
        ("America/New_York", "2026-03-28 20:30 EDT", "2026-03-28 21:30 EDT"),
    ],
)
def test_times_are_shown_in_the_managers_zone_across_a_clock_change(
    zone: str, first: str, second: str
) -> None:
    store = MemoryStore()
    seed(
        store,
        [
            audit_entry("before", received_at=datetime(2026, 3, 29, 0, 30, tzinfo=UTC)),
            audit_entry(
                "after",
                received_at=datetime(2026, 3, 29, 1, 30, tzinfo=UTC),
                updated_at=NOW + timedelta(seconds=1),
            ),
        ],
    )

    page = html(make_client(store, manager_timezone=zone).get("/emails"))

    shown = [text(row.find_all("td")[0]) for row in email_rows(page)]
    assert shown == [second, first]
    assert text(find(page, "table.emails thead th")) == f"Received ({zone})"
