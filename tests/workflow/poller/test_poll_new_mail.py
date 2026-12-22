"""Polling new mail: one workflow per message, whatever crashes or repeats."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta

import pytest
from temporalio.testing import WorkflowEnvironment

from assistant.domain.ids import workflow_id
from assistant.domain.models import Email, LedgerState, NewMessages, Outcome
from assistant.ports import EndpointUnavailableError, PermanentError, TransientError
from assistant.resilience.circuit import CircuitOpenError
from assistant.workflows import poller
from assistant.workflows.poller import PollOutcome
from tests.builders import RECEIVED_AT, make_classification
from tests.workflow.support import RoleLLM

from .harness import new_inbox, poll_lines, started_inbox

pytestmark = [pytest.mark.workflow, pytest.mark.asyncio(loop_scope="session")]


def task_llm() -> RoleLLM:
    return RoleLLM(make_classification(primary_label="TASK"))


async def test_the_first_poll_starts_from_now(temporal: WorkflowEnvironment) -> None:
    inbox = await new_inbox(temporal, llm=task_llm())
    inbox.deliver()
    async with inbox.worker():
        first = await inbox.poll()
        second = await inbox.poll()

    assert (first.listed, second.listed) == (0, 0)
    assert await inbox.store.get_cursor() is not None
    assert inbox.audited() == set()


async def test_new_mail_starts_one_workflow(temporal: WorkflowEnvironment) -> None:
    inbox = await started_inbox(temporal, llm=task_llm())
    message_id = inbox.deliver()
    async with inbox.worker():
        first = await inbox.poll()
        await inbox.finished(message_id)
        second = await inbox.poll()

    assert (first.outcome, first.listed, first.started) == (PollOutcome.OK, 1, 1)
    assert (second.listed, second.started) == (0, 0)
    assert "TASK" in inbox.gmail.labels_of(message_id)


async def test_a_crash_before_the_cursor_is_saved_repeats_nothing(
    temporal: WorkflowEnvironment,
) -> None:
    inbox = await started_inbox(temporal, llm=task_llm())
    cursor = await inbox.store.get_cursor()
    message_id = inbox.deliver()
    async with inbox.worker():
        await inbox.poll()
        await inbox.finished(message_id)
        # As if the run had died after routing: the store never saw the new cursor.
        inbox.store._cursor = cursor  # type: ignore[attr-defined]
        again = await inbox.poll()

    assert (again.listed, again.started) == (0, 0)  # known, so not even listed
    assert len(inbox.world.llm.requests) == 1  # type: ignore[attr-defined]
    assert await inbox.store.get_cursor() != cursor


async def test_a_crash_after_the_start_routes_again_without_a_second_run(
    temporal: WorkflowEnvironment,
) -> None:
    inbox = await started_inbox(temporal, llm=task_llm())
    message_id = inbox.deliver()
    inbox.store.fail_next_complete = TransientError("the database went away")
    async with inbox.worker():
        summary = await inbox.poll()
        await inbox.finished(message_id)

    assert summary.started == 1
    assert len(inbox.world.llm.requests) == 1  # type: ignore[attr-defined]


async def test_an_expired_cursor_does_not_process_handled_mail_again(
    temporal: WorkflowEnvironment,
) -> None:
    inbox = await started_inbox(temporal, llm=task_llm())
    handled = inbox.deliver()
    async with inbox.worker():
        await inbox.poll()
        await inbox.finished(handled)
        inbox.gmail.expire_cursor()
        missed = inbox.deliver(date=RECEIVED_AT + timedelta(hours=1))
        summary = await inbox.poll()
        await inbox.finished(missed)

    assert (summary.listed, summary.started) == (1, 1)
    assert len(inbox.world.llm.requests) == 2  # type: ignore[attr-defined]


async def test_mail_deleted_before_it_is_routed_is_skipped(
    temporal: WorkflowEnvironment, monkeypatch: pytest.MonkeyPatch
) -> None:
    inbox = await started_inbox(temporal, llm=task_llm())
    gone, kept = inbox.deliver(), inbox.deliver()
    del inbox.gmail._mailbox[gone]

    async def list_both(cursor: str | None) -> NewMessages:
        return NewMessages(message_ids=[gone, kept], cursor="5000")

    monkeypatch.setattr(inbox.gmail, "list_new_messages", list_both)
    async with inbox.worker():
        summary = await inbox.poll()
        await inbox.finished(kept)

    assert (summary.listed, summary.started, summary.ignored) == (2, 1, 1)
    assert summary.ignored_reasons == {"deleted": 1}
    assert await inbox.store.get_audit(gone) is None


async def test_a_large_batch_is_spread_over_runs_and_the_cursor_waits(
    temporal: WorkflowEnvironment, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(poller, "MAX_BATCH", 2)
    inbox = await started_inbox(temporal, llm=task_llm())
    cursor = await inbox.store.get_cursor()
    ids = [inbox.deliver() for _ in range(5)]
    async with inbox.worker():
        first = await inbox.poll()
        assert await inbox.store.get_cursor() == cursor
        second = await inbox.poll()
        assert await inbox.store.get_cursor() == cursor
        third = await inbox.poll()
        for message_id in ids:
            await inbox.finished(message_id)

    assert [(s.listed, s.more) for s in (first, second, third)] == [
        (2, True),
        (2, True),
        (1, False),
    ]
    assert await inbox.store.get_cursor() != cursor
    assert len(inbox.world.llm.requests) == 5  # type: ignore[attr-defined]


# --------------------------------------------------------------------------- failures


async def test_a_poison_message_is_recorded_and_does_not_block_the_batch(
    temporal: WorkflowEnvironment,
) -> None:
    inbox = await started_inbox(temporal, llm=task_llm())
    poison, good = inbox.deliver(), inbox.deliver()
    inbox.gmail.fail_next("get_message", PermanentError("undecodable raw message"))
    async with inbox.worker():
        summary = await inbox.poll()
        await inbox.finished(good)
        again = await inbox.poll()

    assert (summary.outcome, summary.failed, summary.started) == (PollOutcome.OK, 1, 1)
    entry = await inbox.store.get_audit(poison)
    assert entry is not None
    assert entry.outcome is Outcome.NEEDS_REVIEW
    assert entry.error is not None
    assert "undecodable raw message" in entry.error
    assert entry.labels == ["NeedsReview"]
    assert "NeedsReview" in inbox.gmail.labels_of(poison)
    assert again.listed == 0


async def test_a_poison_message_that_cannot_be_labelled_is_still_recorded(
    temporal: WorkflowEnvironment,
) -> None:
    inbox = await started_inbox(temporal, llm=task_llm())
    poison = inbox.deliver()
    inbox.gmail.fail_next("get_message", PermanentError("undecodable"))
    inbox.gmail.fail_next("modify_labels", TransientError("down"))
    async with inbox.worker():
        summary = await inbox.poll()

    entry = await inbox.store.get_audit(poison)
    assert summary.failed == 1
    assert entry is not None
    assert entry.outcome is Outcome.FAILED
    assert entry.labels == []


async def test_an_unexpected_error_is_given_up_on_after_a_few_attempts(
    temporal: WorkflowEnvironment,
) -> None:
    """A bug fails every time: it must not hold up the inbox for the whole retry budget."""
    inbox = await started_inbox(temporal, llm=task_llm())
    poison, good = inbox.deliver(), inbox.deliver()
    inbox.gmail.fail_next("get_message", KeyError("secret text"), times=poller.BUG_ATTEMPTS)
    async with inbox.worker():
        summary = await inbox.poll()
        await inbox.finished(good)

    assert (summary.failed, summary.started) == (1, 1)
    entry = await inbox.store.get_audit(poison)
    assert entry is not None
    assert "unexpected KeyError" in str(entry.error)
    assert "secret text" not in str(entry.error)


async def test_the_record_of_a_failure_never_replaces_the_email_workflows_entry(
    temporal: WorkflowEnvironment,
) -> None:
    inbox = await started_inbox(temporal, llm=task_llm())
    message_id = inbox.deliver()
    async with inbox.worker():
        await inbox.poll()
        await inbox.finished(message_id)
    before = await inbox.store.get_audit(message_id)

    await inbox.world.env.run(inbox.poller.record_failure, message_id, "route_message failed")

    assert await inbox.store.get_audit(message_id) == before


async def test_a_message_the_store_cannot_hold_never_blocks_the_inbox(
    temporal: WorkflowEnvironment,
) -> None:
    inbox = await started_inbox(temporal, llm=task_llm())
    good = inbox.deliver()
    inbox.deliver(thread_id="t" * 1001)  # refused by the approval lookup
    inbox.deliver(message_id="m" * 1001)  # refused everywhere
    async with inbox.worker():
        summary = await inbox.poll()
        await inbox.finished(good)
        after = await inbox.poll()

    assert (summary.outcome, summary.started, summary.failed) == (PollOutcome.OK, 1, 2)
    assert after.listed == 0


# --------------------------------------------------------------------------- outages


async def test_an_open_circuit_ends_the_run_quietly(temporal: WorkflowEnvironment) -> None:
    inbox = await started_inbox(temporal, llm=task_llm())
    message_id = inbox.deliver()
    inbox.gmail.fail_next("list_new_messages", CircuitOpenError("gmail", 60))
    async with inbox.worker():
        skipped = await inbox.poll()
        after = await inbox.poll()
        await inbox.finished(message_id)

    assert skipped.outcome is PollOutcome.SKIPPED_OPEN_CIRCUIT
    assert skipped.listed == 0
    assert after.started == 1


async def test_a_circuit_that_opens_during_the_batch_loses_no_mail(
    temporal: WorkflowEnvironment,
) -> None:
    inbox = await started_inbox(temporal, llm=task_llm())
    cursor = await inbox.store.get_cursor()
    first, second = inbox.deliver(), inbox.deliver()
    async with inbox.worker():
        inbox.gmail.fail_next("get_message", CircuitOpenError("gmail", 60))
        stopped = await inbox.poll()
        assert await inbox.store.get_cursor() == cursor
        after = await inbox.poll()
        await inbox.finished(first)
        await inbox.finished(second)

    assert stopped.outcome is PollOutcome.SKIPPED_OPEN_CIRCUIT
    assert (stopped.started, stopped.failed) == (0, 0)
    assert after.started == 2


async def test_a_message_that_opens_the_circuit_every_time_is_given_up_on(
    temporal: WorkflowEnvironment,
) -> None:
    inbox = await started_inbox(temporal, llm=task_llm())
    poison, good = inbox.deliver(), inbox.deliver()
    async with inbox.worker():
        for _ in range(poller.MAX_STOPS):
            inbox.gmail.fail_next("get_message", CircuitOpenError("gmail", 60))
            stopped = await inbox.poll()
            assert stopped.outcome is PollOutcome.SKIPPED_OPEN_CIRCUIT
        inbox.gmail.fail_next("get_message", CircuitOpenError("gmail", 60))
        summary = await inbox.poll()
        await inbox.finished(good)

    assert (summary.outcome, summary.failed, summary.started) == (PollOutcome.OK, 1, 1)
    assert await inbox.store.get_audit(poison) is not None


async def test_running_out_of_time_does_not_count_against_the_message(
    temporal: WorkflowEnvironment, monkeypatch: pytest.MonkeyPatch
) -> None:
    """As when no worker ran for longer than the budget: nothing says the mail is at fault."""
    inbox = await started_inbox(temporal, llm=task_llm(), retry_budget_seconds=2)
    message_id = inbox.deliver()
    reading = asyncio.Event()

    async def never(_: str) -> Email:
        reading.set()
        return await asyncio.Future()

    async with inbox.worker():
        with monkeypatch.context() as patch:
            patch.setattr(inbox.gmail, "get_message", never)
            handle = await inbox.start_poll()
            await reading.wait()
            stopped = await handle.result()
        after = await inbox.poll()
        await inbox.finished(message_id)

    assert (stopped.outcome, stopped.failed) == (PollOutcome.FAILED, 0)
    assert after.started == 1


async def test_a_transient_failure_of_the_list_is_retried(temporal: WorkflowEnvironment) -> None:
    inbox = await started_inbox(temporal, llm=task_llm())
    message_id = inbox.deliver()
    inbox.gmail.fail_next("list_new_messages", TransientError("503"), times=2)
    async with inbox.worker():
        summary = await inbox.poll()
        await inbox.finished(message_id)

    assert (summary.outcome, summary.started) == (PollOutcome.OK, 1)


async def test_a_list_that_keeps_failing_ends_the_run_as_failed(
    temporal: WorkflowEnvironment,
) -> None:
    inbox = await started_inbox(temporal, llm=task_llm(), retry_max_attempts=2)
    error = EndpointUnavailableError("Google refused the stored sign-in")
    inbox.gmail.fail_next("list_new_messages", error, times=2)
    async with inbox.worker():
        summary = await inbox.poll()

    assert summary.outcome is PollOutcome.FAILED
    assert summary.error is not None
    assert "list_new failed: EndpointUnavailable" in summary.error


# --------------------------------------------------------------------------- the log line


async def test_every_run_logs_one_poll_completed_line(
    temporal: WorkflowEnvironment, caplog: pytest.LogCaptureFixture
) -> None:
    inbox = await started_inbox(temporal, llm=task_llm())
    message_id = inbox.deliver()
    inbox.deliver(label_ids=["SPAM"])
    caplog.clear()
    caplog.set_level(logging.INFO)
    async with inbox.worker():
        await inbox.poll()
        await inbox.finished(message_id)
        [line] = poll_lines(caplog)
        caplog.clear()
        inbox.gmail.fail_next("list_new_messages", CircuitOpenError("gmail", 60))
        await inbox.poll()
        [skipped] = poll_lines(caplog)

    assert line.pop("duration_ms") >= 0
    assert line == {
        "event": "poll_completed",
        "outcome": "ok",
        "listed": 2,
        "started": 1,
        "signalled": 0,
        "unclear": 0,
        "late": 0,
        "ignored": 1,
        "ignored_reasons": {"filed_as_spam": 1},
        "failed": 0,
        "more": False,
        "error": None,
    }
    assert skipped.keys() == line.keys() | {"duration_ms"}
    assert skipped["outcome"] == "skipped_open_circuit"
    assert [s.outcome for s in inbox.summaries[-2:]] == ["ok", "skipped_open_circuit"]


async def test_the_routed_message_is_remembered(temporal: WorkflowEnvironment) -> None:
    inbox = await started_inbox(temporal, llm=task_llm())
    message_id = inbox.deliver()
    async with inbox.worker():
        await inbox.poll()
        await inbox.finished(message_id)

    entry = await inbox.store.ledger_get(f"{message_id}:route")
    assert entry is not None
    assert entry.state is LedgerState.DONE
    assert not await inbox.store.mark_processed(message_id)
    handle = temporal.client.get_workflow_handle(workflow_id(message_id))
    assert (await handle.describe()).task_queue == inbox.task_queue


async def test_an_email_counts_as_unfinished_until_its_run_has_written_its_entry(
    temporal: WorkflowEnvironment,
) -> None:
    """The store reads this from the row that routing leaves behind."""
    inbox = await started_inbox(temporal, llm=task_llm())
    message_id = inbox.deliver()
    inbox.deliver(from_address=inbox.settings.gmail_address, labels=["SENT"])  # ignored
    async with inbox.worker():
        await inbox.poll()
        await inbox.finished(message_id)

    since = datetime.now(UTC) - timedelta(hours=1)
    assert await inbox.store.unfinished_since(since, 10) == []
    del inbox.store._audit[message_id]  # as before the run wrote it
    assert len(await inbox.store.unfinished_since(since, 10)) == 1
