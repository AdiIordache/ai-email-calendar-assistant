"""Nothing the assistant sent is ever classified or answered, and the mail stops growing."""

from __future__ import annotations

import pytest
from temporalio.testing import WorkflowEnvironment

from assistant.domain.models import Outcome
from tests.unit.pipeline.support import make_classification
from tests.workflow.support import MANAGER, OWN, dmarc_pass

from .harness import Inbox, LabelLLM, meeting, started_inbox

pytestmark = [pytest.mark.workflow, pytest.mark.asyncio(loop_scope="session")]


def every_kind_of_mail() -> LabelLLM:
    return LabelLLM(
        {
            "SALES": make_classification(primary_label="SALES_OUTREACH"),
            "MEETING": meeting(),
            "URGENT": make_classification(primary_label="TASK", urgent=True),
            "THANKS": make_classification(primary_label="INFO_ONLY", reply_kind="thank_you"),
        }
    )


async def _quiet(inbox: Inbox) -> None:
    """Three more polls: nothing is started, answered or sent."""
    sent, audited = len(inbox.gmail.sent), inbox.audited()
    for _ in range(3):
        summary = await inbox.poll()
        assert (summary.started, summary.signalled, summary.unclear, summary.late) == (0, 0, 0, 0)
    assert len(inbox.gmail.sent) == sent
    assert inbox.audited() == audited


@pytest.mark.parametrize("manager", [OWN, MANAGER])
async def test_the_assistants_own_mail_never_comes_back(
    temporal: WorkflowEnvironment, manager: str
) -> None:
    inbox = await started_inbox(temporal, llm=every_kind_of_mail(), manager_email=manager)
    sales = inbox.deliver(
        subject="[SALES] offer", from_address="rep@one.example", headers=dmarc_pass("one.example")
    )
    thanks = inbox.deliver(
        subject="[THANKS] done", from_address="kim@two.example", headers=dmarc_pass("two.example")
    )
    urgent = inbox.deliver(
        subject="[URGENT] outage",
        from_address="ops@three.example",
        headers=dmarc_pass("three.example"),
    )
    call = inbox.deliver(subject="[MEETING] call")
    delivered = {sales, thanks, urgent, call}
    async with inbox.worker():
        assert (await inbox.poll()).started == 4
        for message_id in (sales, thanks, urgent):
            await inbox.finished(message_id)
        await inbox.handled(call, Outcome.AWAITING_APPROVAL)
        # Two template replies, the notification and the approval request.
        assert len(inbox.gmail.sent) == 4
        await _quiet(inbox)

        await inbox.expired(call)  # the reminder and the expiry notice go out
        assert len(inbox.gmail.sent) == 6
        await _quiet(inbox)

    assert inbox.audited() == delivered
    classified = [r for r in inbox.world.llm.requests if r.purpose == "classify"]  # type: ignore[attr-defined]
    assert len(classified) == 4


async def test_the_managers_answering_machine_gets_no_answer(
    temporal: WorkflowEnvironment,
) -> None:
    inbox = await started_inbox(temporal)
    call = inbox.deliver()
    away = dmarc_pass("northwind.example") | {"auto-submitted": "auto-replied"}
    async with inbox.worker():
        await inbox.poll()
        await inbox.asked(call)
        await inbox.manager_replies("I am out of office.", headers=away)
        summary = await inbox.poll()
        await _quiet(inbox)

    assert summary.ignored_reasons["automatic_reply"] == 1
    assert len(inbox.gmail.sent) == 1
