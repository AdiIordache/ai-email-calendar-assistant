"""The approvals page: pending first, then decided; and no token anywhere."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from assistant.dashboard.app import APPROVALS_READ
from assistant.domain.models import ApprovalRequest, ApprovalStatus
from assistant.store.memory import MemoryStore
from tests.unit.dashboard.client import html, make_client, seed
from tests.unit.dashboard.pages import body_rows, find, text
from tests.unit.monitoring.builders import NOW, approval, audit_entry


def test_a_fresh_database_shows_friendly_empty_sections() -> None:
    response = make_client().get("/approvals")

    page = html(response)
    assert response.status_code == 200
    assert "No approval requests are waiting." in text(page)
    assert "No approval requests have been decided yet." in text(page)
    assert page.select_one("table") is None


def test_pending_requests_come_first_then_decided_ones() -> None:
    store = MemoryStore()
    seed(
        store,
        [
            audit_entry("msg-a", subject="Lunch next week?"),
            audit_entry("msg-b", subject="Invoice 42"),
        ],
        [
            approval(
                "req-1",
                message_id="msg-a",
                created_at=datetime(2026, 2, 2, 8, 0, tzinfo=UTC),
                expires_at=datetime(2026, 2, 5, 8, 0, tzinfo=UTC),
                status=ApprovalStatus.APPROVED,
                decided_at=datetime(2026, 2, 2, 9, 30, tzinfo=UTC),
            ),
            approval(
                "req-2",
                message_id="msg-b",
                created_at=datetime(2026, 2, 3, 8, 0, tzinfo=UTC),
                expires_at=datetime(2026, 2, 6, 8, 0, tzinfo=UTC),
            ),
            approval(
                "req-3",
                message_id="msg-gone",
                created_at=datetime(2026, 2, 1, 8, 0, tzinfo=UTC),
                expires_at=datetime(2026, 2, 4, 8, 0, tzinfo=UTC),
                status=ApprovalStatus.REJECTED,
                decided_at=datetime(2026, 2, 1, 10, 0, tzinfo=UTC),
            ),
        ],
    )

    page = html(make_client(store).get("/approvals"))

    headings = [text(h2) for h2 in page.select("main h2")]
    assert headings == ["Pending (1)", "Decided (2)"]
    assert body_rows(find(page, "#pending")) == [
        ["Invoice 42", "pending", "2026-02-03 09:00 CET", "2026-02-06 09:00 CET", "not yet"],
    ]
    assert body_rows(find(page, "#decided")) == [
        [
            "Lunch next week?",
            "approved",
            "2026-02-02 09:00 CET",
            "2026-02-05 09:00 CET",
            "2026-02-02 10:30 CET",
        ],
        [
            "msg-gone",
            "rejected",
            "2026-02-01 09:00 CET",
            "2026-02-04 09:00 CET",
            "2026-02-01 11:00 CET",
        ],
    ]
    links = [str(a["href"]) for a in page.select("td.subject a")]
    assert links == ["/emails/msg-b", "/emails/msg-a", "/emails/msg-gone"]


def _decided(count: int) -> list[ApprovalRequest]:
    """``req-0`` is the newest."""
    return [
        approval(
            f"req-{n}",
            message_id=f"msg-{n}",
            created_at=NOW - timedelta(minutes=n),
            status=ApprovalStatus.APPROVED,
            decided_at=NOW,
        )
        for n in range(count)
    ]


def test_older_decided_requests_are_left_out_and_the_page_says_so() -> None:
    store = MemoryStore()
    seed(store, [], _decided(APPROVALS_READ + 1))

    page = html(make_client(store).get("/approvals"))

    names = [row[0] for row in body_rows(find(page, "#decided"))]
    assert names == [f"msg-{n}" for n in range(APPROVALS_READ)]
    assert f"newest {APPROVALS_READ} requests" in text(find(page, ".cut"))


def test_a_list_that_just_fits_is_not_called_cut() -> None:
    store = MemoryStore()
    seed(store, [], _decided(APPROVALS_READ))

    page = html(make_client(store).get("/approvals"))

    assert len(body_rows(find(page, "#decided"))) == APPROVALS_READ
    assert page.select_one(".cut") is None


def test_a_request_that_still_waits_is_listed_however_old_it_is() -> None:
    store = MemoryStore()
    waiting = approval("req-old", message_id="msg-old", created_at=NOW - timedelta(days=9))
    seed(store, [], [*_decided(APPROVALS_READ + 1), waiting])

    page = html(make_client(store).get("/approvals"))

    assert [row[0] for row in body_rows(find(page, "#pending"))] == ["msg-old"]
    assert text(page.select("main h2")[0]) == "Pending (1)"


def test_only_waiting_requests_among_the_newest_do_not_read_as_none_ever_decided() -> None:
    store = MemoryStore()
    waiting = [
        approval(f"req-w{n}", message_id=f"msg-w{n}", created_at=NOW + timedelta(minutes=n))
        for n in range(APPROVALS_READ)
    ]
    seed(store, [], [*_decided(1), *waiting])

    page = html(make_client(store).get("/approvals"))

    assert len(body_rows(find(page, "#pending"))) == APPROVALS_READ
    assert "No approval requests have been decided yet." not in text(page)
    assert page.select_one(".cut") is not None


def test_the_page_has_no_control_that_could_decide_anything() -> None:
    store = MemoryStore()
    seed(store, [audit_entry("msg-1")], [approval("req-1")])

    page = html(make_client(store).get("/approvals"))

    assert page.find(["form", "button", "input", "script"]) is None
    assert "replying to the approval email" in text(find(page, ".lead"))


def test_an_approval_token_never_appears_in_any_response() -> None:
    tokens = ["tok-AAAA-1111-pending", "tok-BBBB-2222-approved", "tok-CCCC-3333-expired"]
    store = MemoryStore()
    seed(
        store,
        [audit_entry("msg-1"), audit_entry("msg-2")],
        [
            approval("req-1", token=tokens[0], message_id="msg-1"),
            approval(
                "req-2",
                token=tokens[1],
                message_id="msg-2",
                status=ApprovalStatus.APPROVED,
                decided_at=NOW,
            ),
            approval(
                "req-3",
                token=tokens[2],
                message_id="msg-1",
                status=ApprovalStatus.EXPIRED,
                decided_at=NOW + timedelta(hours=72),
            ),
        ],
    )
    client = make_client(store)
    paths = ["/", "/emails", "/emails/msg-1", "/emails/msg-2", "/approvals", "/metrics"]
    paths += ["/healthz", "/readyz", "/emails?label=MEETING_REQUEST", "/no-such-page"]

    for path in paths:
        response = client.get(path)
        assert response.status_code in {200, 404}
        for token in tokens:
            assert token not in response.text, path
            assert token not in str(response.headers), path
