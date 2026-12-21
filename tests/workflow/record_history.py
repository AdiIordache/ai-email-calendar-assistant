"""Record the history the replay test uses (docs/workflow.md, "The replay test").

Run from the repository root, only after a deliberate change of the workflow's steps:
``uv run python -m tests.workflow.record_history``
"""

from __future__ import annotations

import asyncio
from datetime import timedelta
from pathlib import Path

from temporalio.contrib.pydantic import pydantic_data_converter
from temporalio.testing import WorkflowEnvironment

from assistant.domain.models import ApprovalVerdict

from .conftest import SERVER_DIR
from .test_workflow_approval import meeting_run

HISTORY = Path(__file__).parent / "histories" / "meeting_approved_after_reminder.json"


async def record() -> str:
    """The history, as JSON, of a meeting request approved after the reminder."""
    SERVER_DIR.mkdir(exist_ok=True)
    async with await WorkflowEnvironment.start_time_skipping(
        data_converter=pydantic_data_converter,
        download_dest_dir=str(SERVER_DIR),
        identity="recorder",  # the default is the user and host name
    ) as temporal:
        run = await meeting_run(temporal)
        async with run.worker():
            await run.start()
            await run.asked()
            await temporal.sleep(timedelta(hours=25))
            await run.world.gmail.wait_for_sent(2)
            await run.answer(ApprovalVerdict.APPROVE)
            await run.finish()
        return (await run.handle.fetch_history()).to_json()


if __name__ == "__main__":
    HISTORY.write_text(asyncio.run(record()) + "\n", encoding="utf-8")
    print(f"recorded {HISTORY}")
