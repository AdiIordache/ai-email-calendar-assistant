"""The audit entry a run writes."""

from __future__ import annotations

import pytest

from assistant.domain.models import (
    ActionRecord,
    ActionStatus,
    ActionType,
    ApprovalMode,
    Email,
    ModelUsage,
    Outcome,
)
from assistant.pipeline.audit import AuditInput
from tests.builders import make_classification, make_meeting, make_signals, usage

from .support import MESSAGE_ID, World


def _audit(email: Email | None = None, **values: object) -> AuditInput:
    base = {"message_id": MESSAGE_ID, "email": email, "outcome": Outcome.COMPLETED}
    return AuditInput.model_validate(base | values)


async def test_the_audit_entry_holds_the_decision_and_every_action() -> None:
    world = World()
    email = world.deliver()
    meeting = make_classification(primary_label="MEETING_REQUEST", meeting=make_meeting())
    decided = await world.env.run(world.activities.decide, email, make_signals(), meeting)
    record = ActionRecord(
        type=ActionType.APPLY_LABELS, mode=ApprovalMode.AUTO, status=ActionStatus.DONE
    )
    used: list[ModelUsage] = [usage("classify")]

    await world.env.run(
        world.activities.write_audit,
        _audit(email, decided=decided, actions=[record], usage=used),
    )

    entry = await world.store.get_audit(MESSAGE_ID)
    assert entry is not None
    assert entry.labels == ["MEETING_REQUEST"]
    assert entry.actions == [record]
    assert entry.model_usage == used
    assert entry.workflow_id == f"email-{MESSAGE_ID}"
    assert entry.received_at == email.date


async def test_audit_entries_of_one_message_never_share_a_timestamp() -> None:
    world = World()
    email = world.deliver()
    for _ in range(3):
        await world.env.run(world.activities.write_audit, _audit(email))

    stamps = [entry.updated_at for entry in world.store.audits]
    assert stamps == sorted(set(stamps))


async def test_a_failure_is_recorded_with_the_review_label() -> None:
    world = World()
    email = world.deliver()
    values = {"outcome": Outcome.NEEDS_REVIEW, "error": "line one\nline two", "marked": True}

    await world.env.run(world.activities.write_audit, _audit(email, **values))

    entry = await world.store.get_audit(MESSAGE_ID)
    assert entry is not None
    assert entry.error == "line one line two"
    assert entry.labels == ["NeedsReview"]


async def test_a_message_that_could_not_be_read_still_gets_an_entry() -> None:
    world = World()

    await world.env.run(world.activities.write_audit, _audit(note="It was deleted."))

    entry = await world.store.get_audit(MESSAGE_ID)
    assert entry is not None
    assert (entry.summary, entry.received_at) == ("It was deleted.", world.clock())


@pytest.mark.parametrize("date", ["9999-12-31T23:59:00+00:00", "0001-01-01T00:00:00+14:00"])
async def test_a_date_the_database_cannot_hold_does_not_cost_the_entry(date: str) -> None:
    world = World()
    email = world.deliver(date=date)

    await world.env.run(world.activities.write_audit, _audit(email))

    entry = await world.store.get_audit(MESSAGE_ID)
    assert entry is not None
    assert entry.received_at == world.clock()
