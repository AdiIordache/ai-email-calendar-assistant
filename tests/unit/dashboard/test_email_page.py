"""The detail page of one email: every audit field, its approvals and its Temporal trace."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from assistant.domain.models import (
    ActionRecord,
    ActionStatus,
    ActionType,
    ApprovalMode,
    ApprovalRequest,
    ApprovalStatus,
    Outcome,
)
from assistant.store.memory import MemoryStore
from tests.unit.dashboard.client import html, make_client, seed
from tests.unit.dashboard.pages import body_rows, field, find, text
from tests.unit.monitoring.builders import NOW, approval, audit_entry, usage


def test_the_page_says_why_a_reply_was_held_back() -> None:
    store = MemoryStore()
    reasons = ["bulk mail", "automatic reply limit reached"]
    seed(store, [audit_entry("held", block_reasons=reasons), audit_entry("sent")])
    client = make_client(store)

    held = html(client.get("/emails/held"))
    assert text(field(held, "Held back because")) == "bulk mail; automatic reply limit reached"
    assert "Held back" not in client.get("/emails/sent").text


def test_the_page_says_which_steps_needed_a_second_retry_budget() -> None:
    store = MemoryStore()
    seed(store, [audit_entry("slow", retried_steps=["classify", "draft"]), audit_entry("quick")])
    client = make_client(store)

    slow = html(client.get("/emails/slow"))
    assert text(field(slow, "Needed a second retry budget")) == "classify, draft"
    assert "retry budget" not in client.get("/emails/quick").text


def test_the_page_says_what_the_guardrails_changed() -> None:
    store = MemoryStore()
    changes = ["primary_label TASK -> SPAM: <b>DMARC</b> fail", "urgent cleared"]
    seed(store, [audit_entry("forged", overrides=changes), audit_entry("plain")])
    client = make_client(store)

    page = client.get("/emails/forged")
    shown = text(field(html(page), "Changed by the guardrails"))
    assert shown == "primary_label TASK -> SPAM: <b>DMARC</b> fail; urgent cleared"
    assert "<b>DMARC" not in page.text
    assert "guardrails" not in client.get("/emails/plain").text


def test_every_field_of_the_audit_entry_is_shown() -> None:
    entry = audit_entry(
        "msg-1",
        thread_id="thread-77",
        workflow_id="email-msg-1",
        from_address="dana@example.com",
        subject="Q2 plan",
        received_at=datetime(2026, 7, 1, 7, 0, tzinfo=UTC),
        updated_at=datetime(2026, 7, 1, 7, 2, tzinfo=UTC),
        labels=["MEETING_REQUEST"],
        outcome=Outcome.FAILED,
        summary="Dana asks to meet about the Q2 plan.",
        error="calendar unavailable after 8 attempts",
        actions=[
            ActionRecord(
                type=ActionType.APPLY_LABELS, mode=ApprovalMode.AUTO, status=ActionStatus.DONE
            ),
            ActionRecord(
                type=ActionType.CREATE_CALENDAR_EVENT,
                mode=ApprovalMode.APPROVAL,
                status=ActionStatus.FAILED,
                detail="slot taken meanwhile",
            ),
        ],
        model_usage=[
            usage(),
            usage(
                purpose="draft",
                provider="openai",
                model="gpt-small",
                prompt_version="draft-v2",
                input_tokens=1500,
                output_tokens=300,
                latency_ms=2100,
            ),
        ],
    )
    store = MemoryStore()
    seed(store, [entry])

    response = make_client(store).get("/emails/msg-1")

    page = html(response)
    assert response.status_code == 200
    assert text(find(page, "h1")) == "Q2 plan"
    assert text(find(page, "title")) == "Q2 plan · Email assistant"
    assert text(field(page, "From")) == "dana@example.com"
    assert text(field(page, "Received")) == "2026-07-01 09:00 CEST"
    assert text(field(page, "Last updated")) == "2026-07-01 09:02 CEST"
    assert text(field(page, "Labels")) == "MEETING_REQUEST"
    assert text(field(page, "Urgent")) == "no"
    assert text(field(page, "Outcome")) == "failed"
    assert text(field(page, "Summary")) == "Dana asks to meet about the Q2 plan."
    assert text(field(page, "Error")) == "calendar unavailable after 8 attempts"
    assert text(field(page, "Message id")) == "msg-1"
    assert text(field(page, "Thread id")) == "thread-77"
    assert text(field(page, "Workflow id")) == "email-msg-1"
    assert body_rows(find(page, "#actions")) == [
        ["labels", "auto", "done", "none"],
        ["calendar event", "approval", "failed", "slot taken meanwhile"],
    ]
    assert body_rows(find(page, "#model-calls")) == [
        ["classify", "anthropic", "model-small", "classify-v3", "900", "120", "850"],
        ["draft", "openai", "gpt-small", "draft-v2", "1500", "300", "2100"],
    ]


def test_the_trace_link_points_at_the_run_in_the_temporal_ui() -> None:
    store = MemoryStore()
    seed(store, [audit_entry("msg-1", workflow_id="email-18c2f0a1b2c3d4e5")])

    page = html(
        make_client(
            store, temporal_ui_url="http://localhost:8080", temporal_namespace="default"
        ).get("/emails/msg-1")
    )

    trace = find(page, ".trace a")
    expected = "http://localhost:8080/namespaces/default/workflows/email-18c2f0a1b2c3d4e5"
    assert trace["href"] == expected
    assert trace["rel"] == ["noreferrer"]


def test_without_a_usable_temporal_address_there_is_no_trace_link() -> None:
    store = MemoryStore()
    seed(store, [audit_entry("msg-1")])

    page = html(make_client(store, temporal_ui_url="").get("/emails/msg-1"))

    assert page.select_one(".trace a") is None
    assert "No Temporal UI address is configured." in text(find(page, ".trace"))


def test_the_approval_requests_of_this_email_are_listed_without_their_token() -> None:
    store = MemoryStore()
    seed(
        store,
        [audit_entry("msg-1"), audit_entry("msg-2")],
        [
            approval(
                "req-old",
                message_id="msg-1",
                token="tok-old-secret-4f1a",
                status=ApprovalStatus.EXPIRED,
                created_at=datetime(2026, 3, 1, 8, 0, tzinfo=UTC),
                expires_at=datetime(2026, 3, 4, 8, 0, tzinfo=UTC),
                decided_at=datetime(2026, 3, 4, 8, 1, tzinfo=UTC),
            ),
            approval(
                "req-new",
                message_id="msg-1",
                token="tok-new-secret-9b2c",
                created_at=datetime(2026, 3, 4, 9, 0, tzinfo=UTC),
                expires_at=datetime(2026, 3, 7, 9, 0, tzinfo=UTC),
            ),
            approval("req-other", message_id="msg-2", token="tok-other-secret-77"),
        ],
    )

    response = make_client(store).get("/emails/msg-1")

    page = html(response)
    assert body_rows(find(page, "#approval-requests")) == [
        ["pending", "2026-03-04 10:00 CET", "2026-03-07 10:00 CET", "not yet"],
        ["expired", "2026-03-01 09:00 CET", "2026-03-04 09:00 CET", "2026-03-04 09:01 CET"],
    ]
    assert "secret" not in response.text


def test_the_page_reads_the_requests_of_its_own_email_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every request ever made would be a longer read each day."""
    store = MemoryStore()
    seed(store, [audit_entry("msg-1")], [approval("req-1", message_id="msg-1")])

    async def everything(*_: object, **__: object) -> list[ApprovalRequest]:
        raise AssertionError("the page must not list all requests")

    monkeypatch.setattr(store, "list_approvals", everything)

    page = html(make_client(store).get("/emails/msg-1"))
    assert len(body_rows(find(page, "#approval-requests"))) == 1


def test_an_email_without_approvals_errors_actions_or_model_calls_says_so() -> None:
    store = MemoryStore()
    seed(store, [audit_entry("msg-1", actions=[], model_usage=[], error=None, summary="")])

    page = html(make_client(store).get("/emails/msg-1"))

    assert text(field(page, "Error")) == "none"
    assert text(field(page, "Summary")) == "none"
    assert "No actions were planned for this email." in text(page)
    assert "No model calls were made for this email." in text(page)
    assert "This email has no approval request." in text(page)


def test_an_urgent_email_is_marked() -> None:
    store = MemoryStore()
    seed(store, [audit_entry("msg-1", labels=["TASK", "URGENT"], urgent=True)])

    page = html(make_client(store).get("/emails/msg-1"))

    assert text(field(page, "Urgent")) == "yes"
    assert text(find(field(page, "Labels"), ".chip.urgent")) == "URGENT"


@pytest.mark.parametrize(
    "path",
    [
        "/emails/unknown",
        "/emails/",
        "/emails/%00",
        "/emails/a%00b",
        "/emails/" + "x" * 1001,  # longer than any id the store keeps
        "/emails/" + "%C3%A4" * 501,  # 1002 bytes in 501 characters
    ],
)
def test_an_unknown_email_gets_a_404_page(path: str) -> None:
    store = MemoryStore()
    seed(store, [audit_entry("msg-1")])

    response = make_client(store).get(path)

    assert response.status_code == 404
    assert "No email with this id has been processed." in text(html(response))


def test_the_detail_page_shows_the_newest_update_time_across_a_clock_change() -> None:
    store = MemoryStore()
    seed(
        store,
        [
            audit_entry(
                "msg-1",
                received_at=datetime(2026, 10, 25, 0, 30, tzinfo=UTC),
                updated_at=datetime(2026, 10, 25, 1, 30, tzinfo=UTC),
            )
        ],
    )

    page = html(make_client(store).get("/emails/msg-1"))

    assert text(field(page, "Received")) == "2026-10-25 02:30 CEST"
    assert text(field(page, "Last updated")) == "2026-10-25 02:30 CET"


def test_message_ids_with_reserved_characters_reach_their_page() -> None:
    # No "%" in the id: Starlette's TestClient decodes the path twice (uvicorn decodes it
    # once), so "%25" would arrive as "%" here.
    store = MemoryStore()
    odd = "a/b?c#d e"
    seed(store, [audit_entry(odd, subject="odd id", updated_at=NOW)])
    client = make_client(store)

    (href,) = [str(a["href"]) for a in html(client.get("/emails")).select("a.details")]
    response = client.get(href)

    assert href == "/emails/a%2Fb%3Fc%23d%20e"
    assert response.status_code == 200
    assert text(field(html(response), "Message id")) == odd
