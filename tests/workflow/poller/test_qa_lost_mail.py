"""Review of lost mail: whatever goes wrong, a delivered email is listed again."""

from __future__ import annotations

import pytest
from temporalio.testing import WorkflowEnvironment

from assistant.domain.models import Email
from assistant.ports import TransientError

from .harness import new_inbox, started_inbox
from .test_poll_new_mail import task_llm

pytestmark = [pytest.mark.workflow, pytest.mark.asyncio(loop_scope="session")]


async def test_mail_between_the_first_listing_and_its_repetition_is_not_lost(
    temporal: WorkflowEnvironment,
) -> None:
    """The very first poll reads "now" and dies before the cursor is saved. "Now" must not
    move when it is repeated, or the mail that came in between is never seen."""
    inbox = await new_inbox(temporal, llm=task_llm())
    run = inbox.world.env.run
    await run(inbox.poller.list_new)
    message_id = inbox.deliver()

    again = await run(inbox.poller.list_new)

    assert again.message_ids == [message_id]


async def test_one_message_gmail_cannot_serve_does_not_hold_up_the_others(
    temporal: WorkflowEnvironment,
) -> None:
    """Gmail answers 500 for one message while other calls work, so no circuit opens. The mail
    behind it must not wait for its whole retry budget, and it is not given up on yet."""
    inbox = await started_inbox(temporal, llm=task_llm(), retry_budget_seconds=1)
    cursor = await inbox.store.get_cursor()
    slow, good = inbox.deliver(), inbox.deliver()
    read, broken = inbox.gmail.get_message, [slow]

    async def get_message(message_id: str) -> Email:
        if message_id in broken:
            raise TransientError("HTTP 500")
        return await read(message_id)

    inbox.gmail.get_message = get_message  # type: ignore[method-assign]
    async with inbox.worker():
        first = await inbox.poll()
        await inbox.finished(good)
        assert (first.started, first.failed, first.more) == (1, 0, True)
        assert await inbox.store.get_cursor() == cursor
        broken.clear()
        second = await inbox.poll()
        await inbox.finished(slow)

    assert (second.listed, second.started) == (1, 1)
    assert await inbox.store.get_cursor() != cursor
    assert "NeedsReview" not in inbox.gmail.labels_of(slow)


async def test_routing_one_message_is_limited_to_minutes(temporal: WorkflowEnvironment) -> None:
    inbox = await started_inbox(temporal, llm=task_llm())
    inbox.deliver()
    async with inbox.worker():
        handle = await inbox.start_poll()
        with temporal.auto_time_skipping_disabled():
            await handle.result()
    limits = [
        event.activity_task_scheduled_event_attributes.schedule_to_close_timeout.ToSeconds()
        for event in (await handle.fetch_history()).events
        if event.activity_task_scheduled_event_attributes.activity_type.name == "route_message"
    ]
    assert limits == [120]
