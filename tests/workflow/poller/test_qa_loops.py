"""Review of loop prevention: machines that answer whatever the assistant sends, without the
headers that would give them away, in the same thread or in a new one each time."""

from __future__ import annotations

import pytest
from temporalio.testing import WorkflowEnvironment

from assistant.domain.models import Outcome
from tests.unit.pipeline.support import make_classification
from tests.workflow.support import MANAGER, OWN, dmarc_pass

from .harness import Inbox, LabelLLM, meeting, started_inbox

pytestmark = [pytest.mark.workflow, pytest.mark.asyncio(loop_scope="session")]

ROUNDS = 6


def model() -> LabelLLM:
    """Labels by the marks in the subject, which every answer quotes."""
    return LabelLLM(
        {
            "SALES": make_classification(primary_label="SALES_OUTREACH"),
            "THANKS": make_classification(primary_label="INFO_ONLY", reply_kind="thank_you"),
            "MEETING": meeting(),
            "URGENT": make_classification(primary_label="TASK", urgent=True),
        }
    )


class Machine:
    """Answers every mail the assistant sent to ``address``, once each."""

    def __init__(
        self, inbox: Inbox, address: str, *, new_thread: bool, body: str, proven: bool = True
    ) -> None:
        self.inbox, self.address, self.new_thread, self.body = inbox, address, new_thread, body
        self.headers = dmarc_pass(address.partition("@")[2]) if proven else {}
        self.answered = 0

    def answer(self) -> int:
        mails = [
            m
            for m in self.inbox.gmail.messages.values()
            if "x-assistant-key" in m.headers and m.to == [self.address]
        ]
        for mail in mails[self.answered :]:
            self.inbox.deliver(
                subject=f"Automatic reply: {mail.subject}",
                from_address=self.address,
                headers=self.headers,
                thread_id="" if self.new_thread else mail.thread_id,
                body_text=self.body,
            )
        new, self.answered = len(mails) - self.answered, len(mails)
        return new


async def _settled(inbox: Inbox) -> None:
    for message_id in list(inbox.gmail.messages):
        if await inbox.store.ledger_get(f"{message_id}:route") is None:
            continue
        entry = await inbox.store.ledger_get(f"{message_id}:route")
        if entry is not None and entry.result and entry.result.get("kind") == "started":
            await inbox.handled(
                message_id,
                Outcome.COMPLETED,
                Outcome.NEEDS_REVIEW,
                Outcome.FAILED,
                Outcome.AWAITING_APPROVAL,
            )


async def _growth(inbox: Inbox, machine: Machine) -> list[int]:
    """The number of sent mails after each round of polling and answering."""
    counts = []
    async with inbox.worker():
        for _ in range(ROUNDS):
            await inbox.poll()
            await _settled(inbox)
            counts.append(len(inbox.gmail.sent))
            machine.answer()
    return counts


@pytest.mark.parametrize("new_thread", [False, True])
@pytest.mark.parametrize("mark", ["SALES", "THANKS"])
async def test_a_senders_machine(
    temporal: WorkflowEnvironment, mark: str, new_thread: bool
) -> None:
    """One automatic reply per thread; in new threads the daily limit per sender is the stop."""
    sender = "rep@one.example"
    inbox = await started_inbox(temporal, llm=model(), auto_reply_daily_limit=3)
    inbox.deliver(subject=f"[{mark}] x", from_address=sender, headers=dmarc_pass("one.example"))
    counts = await _growth(inbox, Machine(inbox, sender, new_thread=new_thread, body="Away."))
    assert counts == ([1, 2, 3, 3, 3, 3] if new_thread else [1] * ROUNDS)


@pytest.mark.parametrize("new_thread", [False, True])
async def test_the_managers_machine_answers_the_urgent_notification(
    temporal: WorkflowEnvironment, new_thread: bool
) -> None:
    inbox = await started_inbox(temporal, llm=model())
    inbox.deliver(
        subject="[URGENT] outage",
        from_address="ops@three.example",
        headers=dmarc_pass("three.example"),
    )
    counts = await _growth(inbox, Machine(inbox, MANAGER, new_thread=new_thread, body="Away."))
    assert counts == [1] * ROUNDS


@pytest.mark.parametrize("new_thread", [False, True])
async def test_the_managers_machine_answers_the_approval_request(
    temporal: WorkflowEnvironment, new_thread: bool
) -> None:
    inbox = await started_inbox(temporal, llm=model())
    inbox.deliver(subject="[MEETING] call")
    counts = await _growth(inbox, Machine(inbox, MANAGER, new_thread=new_thread, body="Away."))
    assert counts[-1] == counts[-2]  # in the thread, three questions and then silence
    assert counts[-1] <= 4


async def test_a_bounce_of_the_notification(temporal: WorkflowEnvironment) -> None:
    """The manager's address is wrong: every notification comes back as a bounce, and the
    bounce, which quotes the urgent subject, must not cause the next notification."""
    inbox = await started_inbox(temporal, llm=model())
    inbox.deliver(
        subject="[URGENT] outage",
        from_address="ops@three.example",
        headers=dmarc_pass("three.example"),
    )
    counts = []
    bounced = 0
    async with inbox.worker():
        for _ in range(ROUNDS):
            await inbox.poll()
            await _settled(inbox)
            counts.append(len(inbox.gmail.sent))
            own = [m for m in inbox.gmail.messages.values() if "x-assistant-key" in m.headers]
            for mail in own[bounced:]:
                inbox.deliver(
                    subject=f"Delivery Status Notification (Failure): {mail.subject}",
                    from_address="mailer-daemon@googlemail.com",
                    headers=dmarc_pass("googlemail.com") | {"auto-submitted": "auto-replied"},
                    thread_id=mail.thread_id,  # as Gmail files a bounce
                    body_text="Address not found",
                )
            bounced = len(own)
    assert counts == [1] * ROUNDS


async def test_the_inbox_owner_answers_the_notification(temporal: WorkflowEnvironment) -> None:
    """The manager is the inbox: a note back to the assistant is no new urgent email."""
    inbox = await started_inbox(temporal, llm=model(), manager_email=OWN)
    inbox.deliver(
        subject="[URGENT] outage",
        from_address="ops@three.example",
        headers=dmarc_pass("three.example"),
    )
    async with inbox.worker():
        await inbox.poll()
        await _settled(inbox)
        [notification] = [
            m for m in inbox.gmail.messages.values() if "x-assistant-key" in m.headers
        ]
        inbox.gmail.reply_from(OWN, notification.thread_id, "ok", ["SENT", "INBOX"])
        summary = await inbox.poll()
        await _settled(inbox)

    assert summary.started == 0
    assert len(inbox.gmail.sent) == 1


async def test_the_managers_machine_without_dmarc_answers_in_new_threads(
    temporal: WorkflowEnvironment,
) -> None:
    """Its mail cannot be ignored for the subject alone, or anyone could hide a mail so. The
    daily limit of notifications per sender is the stop."""
    inbox = await started_inbox(temporal, llm=model(), notify_daily_limit=2)
    inbox.deliver(
        subject="[URGENT] outage",
        from_address="ops@three.example",
        headers=dmarc_pass("three.example"),
    )
    machine = Machine(inbox, MANAGER, new_thread=True, body="Away.", proven=False)
    counts = await _growth(inbox, machine)
    assert counts == [1, 2, 3, 3, 3, 3]
    [last] = [e for e in await inbox.store.list_audit(limit=1)]
    assert last.block_reasons == ["urgent notice limit reached"]


async def test_a_bounce_in_a_new_thread(temporal: WorkflowEnvironment) -> None:
    inbox = await started_inbox(temporal, llm=model())
    bounce = inbox.deliver(
        subject="[URGENT] Delivery Status Notification: [Assistant] URGENT: outage",
        from_address="mailer-daemon@googlemail.com",
        headers=dmarc_pass("googlemail.com"),
    )
    async with inbox.worker():
        await inbox.poll()
        entry = await inbox.finished(bounce)
    assert inbox.gmail.sent == []
    assert entry.urgent
    assert "no urgent notice for automatic mail" in entry.block_reasons


async def test_internal_alerts_notify_up_to_the_daily_limit(temporal: WorkflowEnvironment) -> None:
    inbox = await started_inbox(temporal, llm=model(), notify_daily_limit=2)
    async with inbox.worker():
        for _ in range(4):
            alert = inbox.deliver(
                subject="[URGENT] booking-api is down",
                from_address="alerts@northwind.example",
                headers=dmarc_pass("northwind.example") | {"auto-submitted": "auto-generated"},
            )
            await inbox.poll()
            entry = await inbox.finished(alert)
    assert len(inbox.gmail.sent_to(MANAGER)) == len(inbox.gmail.sent) == 2
    assert "urgent notice limit reached" in entry.block_reasons
