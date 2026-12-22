"""``audit_entry``: the log line of every audit entry that was stored."""

from __future__ import annotations

import json
import logging
from typing import Any

import pytest
from temporalio.exceptions import ApplicationError

from assistant.domain.models import (
    ActionRecord,
    ActionStatus,
    ActionType,
    ApprovalMode,
    AuditEntry,
    Outcome,
)
from assistant.logging_setup import JsonFormatter
from assistant.pipeline.audit import AuditInput
from assistant.ports import TransientError
from assistant.workflows.poller import PollerActivities
from tests.builders import make_classification, make_meeting, make_signals

from .support import MESSAGE_ID, World


@pytest.fixture(autouse=True)
def _every_line(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)


def _printed(caplog: pytest.LogCaptureFixture, event: str) -> list[dict[str, Any]]:
    """The lines of this event as the worker prints them, without what every line carries."""
    lines = [json.loads(JsonFormatter([]).format(record)) for record in caplog.records]
    common = {"timestamp", "level", "logger"}
    return [
        {name: value for name, value in line.items() if name not in common}
        for line in lines
        if line["event"] == event
    ]


async def test_it_says_label_actions_and_the_outcome_of_the_email(
    caplog: pytest.LogCaptureFixture,
) -> None:
    world = World()
    email = world.deliver(subject="Private subject", body_text="Private body")
    meeting = make_classification(
        primary_label="MEETING_REQUEST", urgent=True, meeting=make_meeting()
    )
    decided = await world.env.run(world.activities.decide, email, make_signals(), meeting)
    actions = [
        ActionRecord(
            type=ActionType.APPLY_LABELS, mode=ApprovalMode.AUTO, status=ActionStatus.DONE
        ),
        ActionRecord(
            type=ActionType.CREATE_CALENDAR_EVENT,
            mode=ApprovalMode.APPROVAL,
            status=ActionStatus.PENDING_APPROVAL,
        ),
    ]
    entry = AuditInput(
        message_id=MESSAGE_ID,
        email=email,
        decided=decided,
        actions=actions,
        outcome=Outcome.AWAITING_APPROVAL,
    )

    await world.env.run(world.activities.write_audit, entry)

    [line] = _printed(caplog, "audit_entry")
    assert line == {
        "event": "audit_entry",
        "message_id": MESSAGE_ID,
        "label": "MEETING_REQUEST",
        "labels": ["MEETING_REQUEST", "URGENT"],
        "urgent": True,
        "actions": {"apply_labels": "done", "create_calendar_event": "pending_approval"},
        "outcome": "awaiting_approval",
    }
    text = json.dumps(line)
    assert "Private" not in text
    assert email.from_address not in text
    [step] = _printed(caplog, "write_audit")
    assert (step["outcome"], step["result"]) == ("ok", "awaiting_approval")


async def test_a_failure_before_a_label_shows_its_cleaned_error(
    caplog: pytest.LogCaptureFixture,
) -> None:
    world = World()
    error = "classify failed: refused for sophie.laurent@fernhill.example\npassword=hunter2hunter2"
    entry = AuditInput(message_id=MESSAGE_ID, outcome=Outcome.FAILED, error=error)

    await world.env.run(world.activities.write_audit, entry)

    [line] = _printed(caplog, "audit_entry")
    assert (line["label"], line["labels"], line["actions"]) == (None, [], {})
    assert line["outcome"] == "failed"
    assert line["error"].startswith("classify failed: refused for ***@fernhill.example password=")
    assert "hunter2" not in line["error"]


async def test_an_entry_the_store_did_not_take_has_no_line(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = World()

    async def refuse(_: AuditEntry) -> None:
        raise TransientError("database unavailable")

    monkeypatch.setattr(world.store, "upsert_audit", refuse)
    with pytest.raises(ApplicationError):
        await world.env.run(
            world.activities.write_audit,
            AuditInput(message_id=MESSAGE_ID, outcome=Outcome.COMPLETED),
        )

    assert _printed(caplog, "audit_entry") == []
    assert len(_printed(caplog, "write_audit")) == 1


async def test_a_message_the_poll_gave_up_on_has_one_too(
    caplog: pytest.LogCaptureFixture,
) -> None:
    world = World()
    world.deliver()

    await world.env.run(PollerActivities(world.deps).record_failure, MESSAGE_ID, "HTTP 500")

    [line] = _printed(caplog, "audit_entry")
    assert line == {
        "event": "audit_entry",
        "message_id": MESSAGE_ID,
        "label": None,
        "labels": ["NeedsReview"],
        "urgent": False,
        "actions": {},
        "outcome": "needs_review",
        "error": "HTTP 500",
    }


async def test_mail_that_gmail_filed_as_spam_has_one_too(
    caplog: pytest.LogCaptureFixture,
) -> None:
    world = World()
    world.deliver(label_ids=["SPAM", "UNREAD"])

    await world.env.run(PollerActivities(world.deps).route_message, MESSAGE_ID)

    [line] = _printed(caplog, "audit_entry")
    assert (line["label"], line["outcome"]) == ("SPAM", "completed")
    assert line["actions"] == {"move_to_spam": "skipped"}
