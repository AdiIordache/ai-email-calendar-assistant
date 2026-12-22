"""A message is routed once: its finished ledger row says so, and is written last."""

from __future__ import annotations

import pytest
from temporalio.exceptions import ApplicationError

from assistant.domain.models import SYS_SENT, LedgerState
from assistant.ports import TransientError
from assistant.workflows.poller import PollerActivities
from tests.workflow.support import MESSAGE_ID, World


async def test_a_routed_message_is_not_read_again() -> None:
    world = World()
    world.deliver(label_ids=[SYS_SENT])  # needs no Temporal client: it is ignored
    route = PollerActivities(world.deps).route_message
    first = await world.env.run(route, MESSAGE_ID)
    world.gmail.calls.clear()

    assert await world.env.run(route, MESSAGE_ID) == first
    assert world.gmail.calls == []


async def test_a_message_not_yet_marked_as_seen_does_not_count_as_routed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = World()
    world.deliver(label_ids=[SYS_SENT])
    route = PollerActivities(world.deps).route_message

    async def fail(message_id: str) -> bool:
        raise TransientError("the database is down")

    with monkeypatch.context() as patch:
        patch.setattr(world.store, "mark_processed", fail)
        with pytest.raises(ApplicationError):
            await world.env.run(route, MESSAGE_ID)

    entry = await world.store.ledger_get(f"{MESSAGE_ID}:route")
    assert entry is not None
    assert entry.state is LedgerState.IN_FLIGHT
