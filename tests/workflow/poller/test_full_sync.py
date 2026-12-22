"""After a long stop Gmail no longer knows the stored cursor: what the poll then lists."""

from __future__ import annotations

import io
import json
import logging
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from temporalio.testing import WorkflowEnvironment

from assistant.logging_setup import configure_logging
from assistant.ports import TransientError
from assistant.workflows import poller
from tests.unit.pipeline.support import RECEIVED_AT
from tests.workflow.support import ManualClock

from .harness import Inbox, started_inbox
from .test_poll_new_mail import task_llm

pytestmark = [pytest.mark.workflow, pytest.mark.asyncio(loop_scope="session")]

LONG_AGO = RECEIVED_AT - timedelta(days=90)


async def _inbox(
    temporal: WorkflowEnvironment, *, first_start: datetime = LONG_AGO, **settings: Any
) -> tuple[Inbox, ManualClock]:
    """An inbox polled since ``first_start``, at a time the test sets."""
    clock = ManualClock(first_start)
    inbox = await started_inbox(temporal, llm=task_llm(), **settings)
    inbox.store._first_times.clear()  # type: ignore[attr-defined]
    inbox.rebuild(clock=clock)
    await inbox.world.env.run(inbox.poller.list_new)
    clock.now = RECEIVED_AT
    return inbox, clock


def _utc(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat()


def _full_syncs(caplog: pytest.LogCaptureFixture) -> list[dict[str, Any]]:
    lines = [json.loads(r.message) for r in caplog.records if r.message.startswith("{")]
    return [line for line in lines if line["event"] == "full_sync"]


async def test_every_message_of_a_large_full_sync_is_routed_once(
    temporal: WorkflowEnvironment, caplog: pytest.LogCaptureFixture
) -> None:
    inbox, _ = await _inbox(temporal)
    handled = [inbox.deliver(date=RECEIVED_AT - timedelta(days=4)) for _ in range(3)]
    async with inbox.worker():
        assert (await inbox.poll()).started == len(handled)
        for message_id in handled:
            await inbox.finished(message_id)
        cursor = await inbox.store.get_cursor()
        inbox.gmail.expire_cursor()
        oldest = RECEIVED_AT - timedelta(days=3)
        missed = [inbox.deliver(date=oldest + timedelta(minutes=n)) for n in range(250)]

        caplog.clear()
        polls = [await inbox.poll(), await inbox.poll()]
        assert await inbox.store.get_cursor() == cursor  # not before everything is routed
        missed.append(inbox.deliver(date=RECEIVED_AT))  # arrives in the middle of it
        polls += [await inbox.poll(), await inbox.poll()]
        for message_id in missed:
            await inbox.finished(message_id)

    assert [(p.listed, p.started, p.more) for p in polls] == [
        (100, 100, True),
        (100, 100, True),
        (51, 51, False),
        (0, 0, False),
    ]
    assert len(inbox.world.llm.requests) == len(handled) + len(missed)  # type: ignore[attr-defined]
    assert inbox.audited() == {*handled, *missed}
    assert await inbox.store.get_cursor() != cursor
    assert [line["listed"] for line in _full_syncs(caplog)] == [253, 253, 254]


async def test_the_window_does_not_move_on_while_its_mail_is_waiting(
    temporal: WorkflowEnvironment, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An outage in the middle of the catching up: what the first listing saw is still taken."""
    monkeypatch.setattr(poller, "MAX_BATCH", 1)
    inbox, clock = await _inbox(temporal)
    inbox.gmail.expire_cursor()
    edge = RECEIVED_AT - timedelta(days=7)
    ids = [inbox.deliver(date=edge + timedelta(minutes=n)) for n in (1, 2)]
    async with inbox.worker():
        first = await inbox.poll()
        clock.advance(hours=6)
        second = await inbox.poll()
        for message_id in ids:
            await inbox.finished(message_id)

    assert (first.listed, first.more) == (1, True)
    assert (second.listed, second.more) == (1, False)


async def test_a_message_that_fails_for_now_is_listed_again_after_the_window_passed_it(
    temporal: WorkflowEnvironment,
) -> None:
    inbox, clock = await _inbox(temporal, retry_budget_seconds=1, retry_max_attempts=1)
    inbox.gmail.expire_cursor()
    message_id = inbox.deliver(date=RECEIVED_AT - timedelta(days=7) + timedelta(minutes=1))
    inbox.gmail.fail_next("get_message", TransientError("HTTP 500"))
    async with inbox.worker():
        first = await inbox.poll()
        clock.advance(hours=6)
        second = await inbox.poll()
        await inbox.finished(message_id)

    assert (first.started, first.more) == (0, True)
    assert (second.started, second.more) == (1, False)


async def test_the_next_long_stop_has_a_window_of_its_own(
    temporal: WorkflowEnvironment, caplog: pytest.LogCaptureFixture
) -> None:
    inbox, clock = await _inbox(temporal)
    async with inbox.worker():
        inbox.gmail.expire_cursor()
        await inbox.poll()
        clock.advance(days=20)
        inbox.gmail.expire_cursor()
        await inbox.poll()

    assert [line["since"] for line in _full_syncs(caplog)] == [
        _utc(RECEIVED_AT - timedelta(days=7)),
        _utc(RECEIVED_AT + timedelta(days=13)),
    ]


async def test_mail_older_than_the_configured_window_is_not_listed(
    temporal: WorkflowEnvironment,
) -> None:
    inbox, _ = await _inbox(temporal, full_sync_days=10)
    inbox.gmail.expire_cursor()
    inbox.deliver(date=RECEIVED_AT - timedelta(days=10, minutes=1))
    inside = inbox.deliver(date=RECEIVED_AT - timedelta(days=10) + timedelta(minutes=1))

    listed = await inbox.world.env.run(inbox.poller.list_new)

    assert listed.message_ids == [inside]


async def test_mail_from_before_the_first_start_stays_untouched(
    temporal: WorkflowEnvironment, caplog: pytest.LogCaptureFixture
) -> None:
    first_start = RECEIVED_AT - timedelta(days=2)
    inbox, _ = await _inbox(temporal, first_start=first_start)
    inbox.gmail.expire_cursor()
    inbox.deliver(date=first_start - timedelta(minutes=1))
    after = inbox.deliver(date=first_start + timedelta(minutes=1))

    listed = await inbox.world.env.run(inbox.poller.list_new)

    assert listed.message_ids == [after]
    [line] = _full_syncs(caplog)
    assert (line["window_days"], line["since"]) == (7, _utc(first_start))


async def test_an_installation_without_a_first_start_gets_the_time_of_its_next_poll(
    temporal: WorkflowEnvironment,
) -> None:
    """It was installed before that time was kept."""
    inbox, clock = await _inbox(temporal)
    inbox.store._first_times.clear()  # type: ignore[attr-defined]
    await inbox.world.env.run(inbox.poller.list_new)
    inbox.gmail.expire_cursor()
    inbox.deliver(date=RECEIVED_AT - timedelta(minutes=1))
    after = inbox.deliver(date=RECEIVED_AT + timedelta(minutes=1))
    clock.advance(days=1)

    listed = await inbox.world.env.run(inbox.poller.list_new)

    assert listed.message_ids == [after]


async def test_a_first_poll_that_fails_does_not_count_as_the_first_start(
    temporal: WorkflowEnvironment,
) -> None:
    """The sign-in was repaired days later: the mail of those days is from before the start."""
    inbox, clock = await _inbox(temporal)
    inbox.store._first_times.clear()  # type: ignore[attr-defined]
    inbox.store._cursor = None  # type: ignore[attr-defined]
    inbox.gmail.fail_next("list_new_messages", TransientError("503"))
    with pytest.raises(Exception, match="503"):
        await inbox.world.env.run(inbox.poller.list_new)
    clock.advance(days=3)
    await inbox.world.env.run(inbox.poller.list_new)

    assert await inbox.store.first_time(poller.FIRST_START, LONG_AGO) == clock.now


async def test_a_full_sync_writes_one_json_line_without_mail_content(
    temporal: WorkflowEnvironment, monkeypatch: pytest.MonkeyPatch
) -> None:
    inbox, _ = await _inbox(temporal)
    inbox.gmail.expire_cursor()
    for _ in range(2):
        inbox.deliver(date=RECEIVED_AT - timedelta(days=1))
    root, ours = logging.getLogger(), logging.getLogger("assistant")
    monkeypatch.setattr(root, "handlers", [])
    monkeypatch.setattr(root, "level", root.level)
    monkeypatch.setattr(ours, "level", ours.level)
    stream = io.StringIO()
    configure_logging(inbox.settings, stream=stream)

    await inbox.world.env.run(inbox.poller.list_new)

    [line] = [
        e for e in map(json.loads, stream.getvalue().splitlines()) if e["event"] == "full_sync"
    ]
    assert line["level"] == "WARNING"
    assert (
        line.items()
        >= {
            "window_days": 7,
            "since": _utc(RECEIVED_AT - timedelta(days=7)),
            "listed": 2,
            "truncated": False,
        }.items()
    )
    assert set(line) - {"timestamp", "level", "logger", "workflow_id"} == {
        "event", "window_days", "since", "listed", "truncated",
    }  # fmt: skip


async def test_an_ordinary_poll_writes_no_full_sync_line(
    temporal: WorkflowEnvironment, caplog: pytest.LogCaptureFixture
) -> None:
    inbox, _ = await _inbox(temporal)
    inbox.deliver()

    await inbox.world.env.run(inbox.poller.list_new)

    assert _full_syncs(caplog) == []
