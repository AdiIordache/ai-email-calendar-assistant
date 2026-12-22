"""Record the histories the replay tests use (docs/workflow.md, "The replay tests").

Run from the repository root, only after a deliberate change of that workflow's steps:
``uv run python -m tests.workflow.record_history email`` (or ``tagged``, or ``poll``)
"""

from __future__ import annotations

import argparse
import asyncio
import json
from datetime import timedelta
from pathlib import Path
from typing import Any

from temporalio.contrib.pydantic import pydantic_data_converter
from temporalio.testing import WorkflowEnvironment

from assistant.domain.models import ApprovalVerdict, Email
from assistant.ports import TransientError
from assistant.workflows.poller import MAX_STOPS
from tests.builders import make_classification

from .conftest import SERVER_DIR, register_attributes
from .poller.harness import started_inbox
from .support import RoleLLM
from .test_workflow_approval import meeting_run

HISTORIES = Path(__file__).parent / "histories"
HISTORY = HISTORIES / "meeting_approved_after_reminder.json"
TAGGED_HISTORY = HISTORIES / "meeting_approved_tagged.json"
POLL_HISTORY = HISTORIES / "poll_one_started_one_given_up.json"


async def record_email(temporal: WorkflowEnvironment) -> str:
    """The history, as JSON, of a meeting request approved after the reminder."""
    run = await meeting_run(temporal)
    async with run.worker():
        await run.start()
        await run.asked()
        await temporal.sleep(timedelta(hours=25))
        await run.world.gmail.wait_for_sent(2)
        await run.answer(ApprovalVerdict.APPROVE)
        await run.finish()
    return (await run.handle.fetch_history()).to_json()


async def record_tagged(temporal: WorkflowEnvironment) -> str:
    """The history, as JSON, of an approved meeting request whose run sets search attributes."""
    run = await meeting_run(temporal)
    run.tagged = True
    await run.answered(ApprovalVerdict.APPROVE)
    return (await run.handle.fetch_history()).to_json()


async def record_poll(temporal: WorkflowEnvironment) -> str:
    """The history, as JSON, of a poll of two messages: one gets its workflow, the other is one
    Gmail could not serve in so many polls that this one gives up on it."""
    llm = RoleLLM(make_classification(primary_label="TASK"))
    inbox = await started_inbox(temporal, llm=llm, retry_budget_seconds=1)
    good, broken = inbox.deliver(), inbox.deliver()
    for _ in range(MAX_STOPS):
        await inbox.world.env.run(inbox.poller.give_up_on, broken)
    read = inbox.gmail.get_message

    async def get_message(message_id: str) -> Email:
        if message_id == broken:
            raise TransientError("HTTP 500")
        return await read(message_id)

    inbox.gmail.get_message = get_message  # type: ignore[method-assign]
    async with inbox.worker():
        handle = await inbox.start_poll()
        with temporal.auto_time_skipping_disabled():
            await handle.result()
        await inbox.finished(good)
    return (await handle.fetch_history()).to_json()


RECORDINGS = {
    "email": (record_email, HISTORY),
    "tagged": (record_tagged, TAGGED_HISTORY),
    "poll": (record_poll, POLL_HISTORY),
}


def _without_stack_traces(value: Any) -> Any:
    """They hold paths of the machine that recorded, and a replay does not read them."""
    if isinstance(value, dict):
        return {k: _without_stack_traces(v) for k, v in value.items() if k != "stackTrace"}
    return [_without_stack_traces(item) for item in value] if isinstance(value, list) else value


async def main(name: str) -> None:
    record, path = RECORDINGS[name]
    SERVER_DIR.mkdir(exist_ok=True)
    async with await WorkflowEnvironment.start_time_skipping(
        data_converter=pydantic_data_converter,
        download_dest_dir=str(SERVER_DIR),
        identity="recorder",  # the default is the user and host name
    ) as temporal:
        await register_attributes(temporal)
        history = _without_stack_traces(json.loads(await record(temporal)))
    path.write_text(json.dumps(history, indent=2) + "\n", encoding="utf-8")
    print(f"recorded {path}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Record the history of one workflow.")
    parser.add_argument("workflow", choices=sorted(RECORDINGS))
    asyncio.run(main(parser.parse_args().workflow))
