"""Review of lost mail: whatever goes wrong, a delivered email is listed again."""

from __future__ import annotations

import pytest
from temporalio.testing import WorkflowEnvironment

from .harness import new_inbox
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
