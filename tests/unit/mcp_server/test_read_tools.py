"""The four tools that read what the assistant did, called over the protocol."""

from __future__ import annotations

from datetime import timedelta

import pytest

from assistant.domain import action_names, ids
from assistant.domain.models import ApprovalStatus, Outcome
from assistant.mcp_server.tools import MAX_SCAN
from assistant.pipeline.outgoing import NoticeKind
from assistant.resilience.rules import CIRCUITS, BreakerPolicy, FailureKind
from assistant.store.breakers import MemoryBreakerStore
from tests.unit.mcp_server.support import call, error_text, make_tools, seeded
from tests.unit.monitoring.builders import NOW, approval, audit_entry, settings

# --------------------------------------------------------------------------- list_emails


async def test_list_emails_tells_what_was_done_newest_first() -> None:
    store = await seeded(
        [
            audit_entry("old", updated_at=NOW - timedelta(hours=1), labels=["TASK"], actions=[]),
            audit_entry("new", urgent=True, labels=["MEETING_REQUEST", "URGENT"]),
        ],
        [approval("r1", message_id="new")],
    )

    page = await call(make_tools(store), "list_emails")

    newest, oldest = page["emails"]
    assert (newest["message_id"], oldest["message_id"]) == ("new", "old")
    assert newest["received_at"] == "2026-03-02T08:55:00Z"
    assert newest["sender"] == "dana@example.com"
    assert newest["subject"] == "Q2 plan"
    assert newest["label"] == "MEETING_REQUEST"
    assert newest["urgent"] is True
    assert newest["outcome"] == "awaiting_approval"
    assert newest["approval"] == "pending"
    assert [(a["type"], a["mode"], a["status"]) for a in newest["actions"]] == [
        ("apply_labels", "auto", "done"),
        ("create_calendar_event", "approval", "pending_approval"),
    ]
    assert (oldest["label"], oldest["urgent"], oldest["approval"]) == ("TASK", False, None)
    assert page["next_offset"] is None


async def test_the_approval_of_an_email_is_its_newest_request() -> None:
    first = approval("r1", message_id="m", created_at=NOW - timedelta(hours=2))
    second = approval("r2", message_id="m", created_at=NOW)
    store = await seeded([audit_entry("m")], [first, second])
    await store.set_approval_status("r2", ApprovalStatus.REJECTED, NOW)

    page = await call(make_tools(store), "list_emails")

    assert page["emails"][0]["approval"] == "rejected"


@pytest.mark.parametrize(
    ("filters", "expected"),
    [
        ({"label": "TASK"}, ["task", "urgent-task"]),
        ({"label": "URGENT"}, ["urgent-task"]),
        ({"outcome": "failed"}, ["broken"]),
        ({"label": "TASK", "outcome": "failed"}, []),
    ],
)
async def test_list_emails_filters_by_label_and_outcome(
    filters: dict[str, str], expected: list[str]
) -> None:
    done = Outcome.COMPLETED
    store = await seeded(
        [
            audit_entry("task", labels=["TASK"], outcome=done),
            audit_entry(
                "urgent-task",
                labels=["TASK", "URGENT"],
                outcome=done,
                updated_at=NOW - timedelta(1),
            ),
            audit_entry("broken", labels=[], outcome=Outcome.FAILED),
        ]
    )
    page = await call(make_tools(store), "list_emails", **filters)
    assert [email["message_id"] for email in page["emails"]] == expected


@pytest.mark.parametrize("filters", [{}, {"label": "TASK"}])
async def test_the_pages_hold_every_matching_email_once(
    filters: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("assistant.mcp_server.tools.SCAN_CHUNK", 3)
    monkeypatch.setattr("assistant.mcp_server.tools.MAX_SCAN", 6)
    entries = [
        audit_entry(
            f"m{n:02}",
            labels=["TASK" if n % 5 == 0 or not filters else "SPAM"],
            updated_at=NOW - timedelta(minutes=n),
        )
        for n in range(21)
    ]
    tools = make_tools(await seeded(entries))

    seen: list[str] = []
    offset: int | None = 0
    while offset is not None:
        page = await call(tools, "list_emails", limit=2, offset=offset, **filters)
        assert len(page["emails"]) <= 2
        seen += [email["message_id"] for email in page["emails"]]
        assert page["next_offset"] is None or page["next_offset"] > offset
        offset = page["next_offset"]

    assert seen == [e.message_id for e in entries if not filters or "TASK" in e.labels]


@pytest.mark.parametrize(
    "arguments",
    [
        {"limit": 0},
        {"limit": 101},
        {"offset": -1},
        {"offset": 10**30},
        {"label": "Q2"},
        {"outcome": "lost"},
    ],
)
async def test_arguments_outside_their_range_are_refused(arguments: dict[str, object]) -> None:
    text = await error_text(make_tools(), "list_emails", **arguments)
    assert next(iter(arguments)) in text


async def test_a_page_holds_twenty_emails_unless_asked_otherwise() -> None:
    tools = make_tools(await seeded([audit_entry(f"m{n}") for n in range(21)]))
    page = await call(tools, "list_emails")
    assert (len(page["emails"]), page["next_offset"]) == (20, 20)


async def test_a_search_without_a_match_stops_and_says_where_to_go_on() -> None:
    entries = [audit_entry(f"m{n}", labels=["SPAM"]) for n in range(MAX_SCAN + 1)]
    page = await call(make_tools(await seeded(entries)), "list_emails", label="TASK")
    assert page == {"emails": [], "next_offset": 5000}


# --------------------------------------------------------------------------- get_email


async def test_get_email_gives_the_whole_record() -> None:
    entry = audit_entry(
        "msg-1",
        block_reasons=["the message is automatic mail"],
        overrides=["urgent cleared: SPAM is never urgent"],
        retried_steps=["classify"],
        error="book_event failed: PermanentError: no access",
    )
    store = await seeded([entry], [approval("r1", message_id="msg-1")])

    email = await call(make_tools(store), "get_email", message_id="msg-1")

    listed = (await call(make_tools(store), "list_emails"))["emails"][0]
    assert email.items() >= listed.items()
    assert email["workflow_id"] == "email-msg-1"
    assert email["summary"] == "Dana asks to meet about the Q2 plan."
    assert email["held_back_because"] == ["the message is automatic mail"]
    assert email["guardrail_changes"] == ["urgent cleared: SPAM is never urgent"]
    assert email["retried_steps"] == ["classify"]
    assert email["error"] == "book_event failed: PermanentError: no access"
    assert email["model_calls"] == [entry.model_usage[0].model_dump()]


@pytest.mark.parametrize("message_id", ["nobody", "0"])
async def test_an_unknown_message_id_is_said_to_be_unknown(message_id: str) -> None:
    text = await error_text(make_tools(), "get_email", message_id=message_id)
    assert "no email with this id has been processed" in text


@pytest.mark.parametrize("message_id", ["", "a\x00b", "a b", "x" * 201])
async def test_a_message_id_that_cannot_exist_never_reaches_the_store(message_id: str) -> None:
    text = await error_text(make_tools(), "get_email", message_id=message_id)
    assert "message_id" in text


# --------------------------------------------------------------------------- list_pending_approvals


async def test_pending_approvals_say_what_waits_and_until_when() -> None:
    store = await seeded(
        [], [approval("r1", message_id="m1"), approval("r2", message_id="m2"), approval("r3")]
    )
    await store.set_approval_status("r3", ApprovalStatus.APPROVED, NOW)
    reminder = action_names.approval_notice(NoticeKind.REMINDER.value, "r2")
    await store.ledger_begin(ids.ledger_key("m2", reminder), "send")
    await store.ledger_complete(ids.ledger_key("m2", reminder), {"message_id": "x"})

    pending = (await call(make_tools(store), "list_pending_approvals"))["approvals"]

    by_message = {request["message_id"]: request for request in pending}
    assert set(by_message) == {"m1", "m2"}
    assert by_message["m1"] == {
        "message_id": "m1",
        "waiting": ["create_calendar_event", "send_drafted_reply"],
        "asked_at": "2026-03-02T08:56:00Z",
        "expires_at": "2026-03-05T08:00:00Z",
        "reminder_sent": False,
    }
    assert by_message["m2"]["reminder_sent"] is True


async def test_a_reminder_that_may_not_have_gone_out_does_not_count() -> None:
    store = await seeded([], [approval("r1", message_id="m1")])
    reminder = action_names.approval_notice(NoticeKind.REMINDER.value, "r1")
    await store.ledger_begin(ids.ledger_key("m1", reminder), "send")

    pending = (await call(make_tools(store), "list_pending_approvals"))["approvals"]

    assert pending[0]["reminder_sent"] is False


# --------------------------------------------------------------------------- get_status


async def test_status_counts_the_latest_emails_and_shows_every_circuit() -> None:
    breakers = MemoryBreakerStore()
    await breakers.record_failure(
        "llm",
        now=NOW,
        policy=BreakerPolicy.from_settings(settings(), call_timeout_seconds=60),
        trial_started_at=None,
        kind=FailureKind.ENDPOINT_ERROR,
        reason="authentication",
    )
    store = await seeded(
        [
            audit_entry("a"),
            audit_entry("b", labels=["TASK", "NeedsReview"], outcome=Outcome.NEEDS_REVIEW),
            audit_entry("c", labels=[], outcome=Outcome.FAILED),
        ],
        [approval("r1")],
    )

    status = await call(make_tools(store, breakers=breakers), "get_status")

    assert status["emails_counted"] == 3
    assert status["by_label"]["MEETING_REQUEST"] == status["by_label"]["none"] == 1
    assert status["by_label"]["SPAM"] == 0
    assert status["by_outcome"] == {
        "completed": 0,
        "awaiting_approval": 1,
        "needs_review": 1,
        "failed": 1,
    }
    assert (status["urgent"], status["pending_approvals"]) == (0, 1)
    assert status["last_email_received_at"] == "2026-03-02T08:55:00Z"
    circuits = {circuit["dependency"]: circuit for circuit in status["circuits"]}
    assert list(circuits) == list(CIRCUITS)
    assert circuits["gmail"]["state"] == "closed"
    assert (circuits["llm"]["state"], circuits["llm"]["reason"]) == ("open", "authentication")
    assert circuits["llm"]["retry_at"] is not None


async def test_the_status_of_a_new_installation_is_empty() -> None:
    status = await call(make_tools(), "get_status")
    assert (status["emails_counted"], status["last_email_received_at"]) == (0, None)
