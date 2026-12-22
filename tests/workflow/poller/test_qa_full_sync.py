"""A crash in the first poll, and what a later full sync then still finds."""

from __future__ import annotations

import json
from datetime import datetime, timedelta

import pytest
from temporalio.testing import WorkflowEnvironment

from assistant.google import fake_gmail
from assistant.ports import TransientError
from tests.unit.pipeline.support import RECEIVED_AT
from tests.workflow.support import ManualClock, ObservedStore

from .harness import new_inbox

pytestmark = [pytest.mark.workflow, pytest.mark.asyncio(loop_scope="session")]


class _LosesTheFirstTime(ObservedStore):
    """The database goes away at the moment the first start is to be stored."""

    lost = False

    async def first_time(self, name: str, at: datetime) -> datetime:
        if not self.lost:
            self.lost = True
            raise TransientError("the database is down")
        return await super().first_time(name, at)


async def test_a_stored_cursor_always_has_a_first_start(temporal: WorkflowEnvironment) -> None:
    """Otherwise a long stop right after that crash takes its own end for the first start, and
    all mail of the stop is skipped."""
    clock = ManualClock(RECEIVED_AT)
    inbox = await new_inbox(temporal, store=_LosesTheFirstTime())
    inbox.rebuild(clock=clock)
    with pytest.raises(Exception, match="the database is down"):
        await inbox.world.env.run(inbox.poller.list_new)

    assert await inbox.store.get_cursor() is None  # nothing is promised yet: the next poll starts
    await inbox.world.env.run(inbox.poller.list_new)
    clock.advance(days=5)
    during = inbox.deliver(date=clock.now)
    clock.advance(days=5)
    inbox.gmail.expire_cursor()
    listed = await inbox.world.env.run(inbox.poller.list_new)

    assert listed.message_ids == [during]


async def test_a_cursor_that_cannot_be_stored_leaves_the_start_open(
    temporal: WorkflowEnvironment, monkeypatch: pytest.MonkeyPatch
) -> None:
    inbox = await new_inbox(temporal)
    store_cursor = inbox.store.set_cursor

    async def fail(cursor: str) -> None:
        raise TransientError("the database is down")

    monkeypatch.setattr(inbox.store, "set_cursor", fail)
    with pytest.raises(Exception, match="the database is down"):
        await inbox.world.env.run(inbox.poller.list_new)
    monkeypatch.setattr(inbox.store, "set_cursor", store_cursor)
    inbox.deliver(date=RECEIVED_AT - timedelta(minutes=1))

    listed = await inbox.world.env.run(inbox.poller.list_new)

    assert listed.message_ids == []


async def test_the_log_line_says_when_mail_was_cut_off(
    temporal: WorkflowEnvironment,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(fake_gmail, "FULL_SYNC_MAX", 2)
    inbox = await new_inbox(temporal)
    inbox.rebuild(clock=ManualClock(RECEIVED_AT))
    await inbox.world.env.run(inbox.poller.list_new)
    inbox.gmail.expire_cursor()
    ids = [inbox.deliver(date=RECEIVED_AT + timedelta(minutes=n)) for n in range(3)]

    listed = await inbox.world.env.run(inbox.poller.list_new)

    assert listed.message_ids == ids[1:]
    lines = [json.loads(r.message) for r in caplog.records if '"full_sync"' in r.message]
    assert [(line["listed"], line["truncated"]) for line in lines] == [(2, True)]
