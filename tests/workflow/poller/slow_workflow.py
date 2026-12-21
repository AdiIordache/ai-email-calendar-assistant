"""A workflow of one activity that the test holds open."""

from __future__ import annotations

from datetime import timedelta

from temporalio import workflow


@workflow.defn
class SlowWorkflow:
    @workflow.run
    async def run(self) -> str:
        return await workflow.execute_activity(
            "slow", start_to_close_timeout=timedelta(minutes=1), result_type=str
        )
