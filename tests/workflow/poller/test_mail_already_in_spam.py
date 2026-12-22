"""Mail that Gmail filed as spam before the assistant saw it is recorded, and nothing else."""

from __future__ import annotations

import pytest
from temporalio.testing import WorkflowEnvironment

from assistant.domain.models import ActionStatus, ActionType, Outcome, PrimaryLabel
from tests.unit.pipeline.support import make_classification

from .harness import LabelLLM, started_inbox
from .test_poll_new_mail import task_llm

pytestmark = [pytest.mark.workflow, pytest.mark.asyncio(loop_scope="session")]


async def test_it_gets_an_audit_entry_and_no_action(temporal: WorkflowEnvironment) -> None:
    llm = task_llm()
    inbox = await started_inbox(temporal, llm=llm)
    message_id = inbox.deliver(subject="You won", label_ids=["SPAM", "UNREAD"])
    before = inbox.gmail.labels_of(message_id)
    async with inbox.worker():
        first = await inbox.poll()
        await inbox.poll()

    entry = await inbox.store.get_audit(message_id)
    assert entry is not None
    assert (entry.labels, entry.outcome, entry.subject) == (["SPAM"], Outcome.COMPLETED, "You won")
    assert (entry.model_usage, entry.error, entry.workflow_id) == ([], None, "")
    [action] = entry.actions
    assert (action.type, action.status) == (ActionType.MOVE_TO_SPAM, ActionStatus.SKIPPED)
    assert action.detail == "Gmail had already filed it as spam"
    assert first.ignored_reasons == {"filed_as_spam": 1}
    assert len([e for e in inbox.store.audits if e.message_id == message_id]) == 1
    assert llm.requests == []
    assert inbox.gmail.sent == []
    assert inbox.gmail.labels_of(message_id) == before


async def test_a_crash_does_not_replace_the_entry_of_spam_the_assistant_moved(
    temporal: WorkflowEnvironment,
) -> None:
    """The worker dies after the start; when the message is routed again it is in Spam."""
    inbox = await started_inbox(
        temporal, llm=LabelLLM({"X": make_classification(primary_label="SPAM")})
    )
    cursor = await inbox.store.get_cursor()
    message_id = inbox.deliver(subject="[X] offer")
    async with inbox.worker():
        await inbox.poll()
        entry = await inbox.finished(message_id)
        del inbox.store._ledger[f"{message_id}:route"]  # type: ignore[attr-defined]
        inbox.store._cursor = cursor  # type: ignore[attr-defined]
        again = await inbox.poll()

    assert again.ignored_reasons == {"filed_as_spam": 1}
    assert entry.labels == [PrimaryLabel.SPAM]
    assert await inbox.store.get_audit(message_id) == entry
