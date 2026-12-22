"""Two real worker processes, a real Temporal server with its schedule, a real PostgreSQL."""

from __future__ import annotations

import asyncio
import json
import os
import signal
import sys
import uuid
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager, suppress
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from temporalio.client import Client
from temporalio.contrib.pydantic import pydantic_data_converter

from assistant.domain.models import ApprovalStatus, Classification, Link, Outcome
from assistant.store.postgres import Pool, PostgresStore
from tests.builders import (
    make_classification,
    make_email,
    make_meeting,
    proposed,
)
from tests.unit.store.support import fetch
from tests.workflow.poller.harness import LabelLLM, UniqueGmail
from tests.workflow.support import MANAGER, OWN, ObservedCalendar, dmarc_pass
from tests.workflow.test_deps import COMPLETE

from .worker_process import Shared

pytestmark = [
    pytest.mark.postgres,
    pytest.mark.workflow,
    pytest.mark.asyncio(loop_scope="session"),
]

PLAIN = ["TASK", "INFO_ONLY", "SALES_OUTREACH", "MARKETING", "SPAM"]
SECRET_SUBJECT = "Plutonium-ledger"


def _meeting_in(number: int) -> Classification:
    """At ten on the ``number``-th working day from three days on: these processes use the
    real clock."""
    days = (datetime.now(UTC) + timedelta(days=3 + ahead) for ahead in range(7))
    day = [day for day in days if day.weekday() < 5][number - 1]
    return make_classification(
        primary_label="MEETING_REQUEST",
        meeting=make_meeting(proposed(f"{day:%Y-%m-%d}T10:00", f"{day.day} {day:%B}")),
    )


class Process:
    def __init__(self, process: asyncio.subprocess.Process) -> None:
        self.process = process
        self.output = b""
        self._reading = asyncio.create_task(self._read())

    async def _read(self) -> None:
        assert self.process.stdout is not None
        while chunk := await self.process.stdout.read(65536):
            self.output += chunk

    async def end(self, number: signal.Signals) -> int:
        if self.process.returncode is None:
            self.process.send_signal(number)
        code = await asyncio.wait_for(self.process.wait(), 40)
        await self._reading
        return code

    @property
    def lines(self) -> list[dict[str, Any]]:
        return [json.loads(line) for line in self.output.splitlines()]


class Office:
    """The mailbox of the test and the processes working on it."""

    def __init__(self, dsn: str, address: str, store: PostgresStore, client: Client) -> None:
        self.dsn, self.address, self.store, self.client = dsn, address, store, client
        self.gmail, self.calendar = UniqueGmail(OWN), ObservedCalendar()
        answers = {label: make_classification(primary_label=label) for label in PLAIN}
        answers |= {"M1": _meeting_in(1), "M2": _meeting_in(2)}
        answers |= {f"CLASH{number}": _meeting_in(number) for number in (3, 4, 5)}
        answers["URGENT"] = make_classification(primary_label="TASK", urgent=True)
        self.llm = LabelLLM(answers)
        self.shared = Shared(gmail=self.gmail, calendar=self.calendar, llm=self.llm)
        self.queue = f"test-{uuid.uuid4()}"
        self.port = 0
        self.processes: list[Process] = []

    async def start(self) -> Process:
        environment = {name.upper(): str(value) for name, value in COMPLETE.items()} | {
            "DATABASE_URL": self.dsn,
            "GMAIL_ADDRESS": OWN,
            "MANAGER_EMAIL": MANAGER,
            "INTERNAL_DOMAINS": "northwind.example",
            "TEMPORAL_ADDRESS": self.address,
            "TEMPORAL_NAMESPACE": self.client.namespace,
            "TEMPORAL_TASK_QUEUE": self.queue,
            "POLL_INTERVAL_SECONDS": "1",
            "WORKER_HEALTH_PORT": "0",
            "LLM_TIMEOUT_SECONDS": "2",
            "RETRY_INITIAL_SECONDS": "0.1",
            "QA_PORT": str(self.port),
        }
        process = Process(
            await asyncio.create_subprocess_exec(
                sys.executable,
                *("-m", "tests.integration.stack.worker_process"),
                env=os.environ | environment,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
        )
        self.processes.append(process)
        return process

    def deliver(self, mark: str) -> str:
        domain = f"{mark.lower().replace('_', '-')}-{uuid.uuid4().hex[:6]}.example"
        return self.gmail.deliver(
            make_email(
                message_id="",
                thread_id="",
                date=datetime.now(UTC),
                subject=f"[{mark}] {SECRET_SUBJECT}",
                from_address=f"sender@{domain}",
                headers=dmarc_pass(domain),
            )
        )

    async def outcome(self, message_id: str) -> Outcome | None:
        entry = await self.store.get_audit(message_id)
        return entry and entry.outcome

    async def all_have(self, ids: list[str], outcome: Outcome) -> None:
        async def reached() -> bool:
            return all([await self.outcome(message_id) is outcome for message_id in ids])

        await self.until(reached)

    async def answer(self, message_id: str, body: str) -> None:
        await self.all_have([message_id], Outcome.AWAITING_APPROVAL)
        [request] = [r for r in await self.store.list_approvals() if r.message_id == message_id]
        assert request.approval_thread_id is not None
        headers = dmarc_pass("northwind.example")
        self.gmail.reply_from(MANAGER, request.approval_thread_id, body, headers=headers)

    # A step whose process was killed is repeated only after its time limit, which for the routing
    # of a message is longer than a minute, and 90 s was once too short. A passing test never
    # comes near this limit.
    async def until(self, reached: Callable[[], Awaitable[bool]], seconds: float = 240) -> None:
        async with asyncio.timeout(seconds):
            while not await reached():  # noqa: ASYNC110 (the state is in other processes)
                await asyncio.sleep(0.1)


@pytest.fixture
def address() -> str:
    address = os.environ.get("TEST_TEMPORAL_ADDRESS", "")
    if not address:
        pytest.skip("TEST_TEMPORAL_ADDRESS is not set: the test server has no schedules")
    return address


@asynccontextmanager
async def open_office(pool: Pool, dsn: str, address: str) -> AsyncIterator[Office]:
    client = await Client.connect(address, data_converter=pydantic_data_converter)
    office = Office(dsn, address, PostgresStore(pool), client)
    async with await office.shared.serve() as server:
        office.port = server.sockets[0].getsockname()[1]
        try:
            await asyncio.gather(office.start(), office.start())  # both create the schedule

            async def polled() -> bool:
                assert all(p.process.returncode is None for p in office.processes)
                started = all(b"worker_started" in p.output for p in office.processes)
                return started and await office.store.get_cursor() is not None

            await office.until(polled)
            yield office
        finally:
            with suppress(Exception):
                await client.get_schedule_handle(office.queue).delete()
            for process in office.processes:
                if process.process.returncode is None:
                    process.process.kill()
                    await process.process.wait()


async def _assert_nothing_twice(office: Office, ids: list[str]) -> None:
    keys = [mail.message_id for mail in office.gmail.sent]
    assert office.gmail.send_keys == keys  # and no attempt at a second send was refused
    assert len(keys) == len(set(keys))
    classified = [r for r in office.llm.requests if r.purpose == "classify"]
    assert len(classified) == len(ids)  # one run per message, also counting its model calls
    assert {entry.message_id for entry in await office.store.list_audit()} == set(ids)
    assert await fetch(office.dsn, "SELECT key FROM ledger WHERE completed_at IS NULL") == []


def _assert_clean_logs(office: Office) -> None:
    for process in office.processes:
        assert process.lines  # every line is JSON
        assert SECRET_SUBJECT.encode() not in process.output
        assert b"test-refresh" not in process.output
        assert b"sender@" not in process.output


async def test_two_processes_share_a_batch_and_survive_a_kill(
    pool: Pool, dsn: str, address: str
) -> None:
    async with open_office(pool, dsn, address) as office:
        first = [office.deliver(mark) for mark in PLAIN * 2 + ["URGENT"]]
        m1, m2 = office.deliver("M1"), office.deliver("M2")
        await office.all_have(first, Outcome.COMPLETED)
        await office.answer(m1, "APPROVE")
        await office.answer(m2, "REJECT")
        await office.all_have([m1, m2], Outcome.COMPLETED)
        assert len(office.shared.callers) == 2  # both worked

        # The mail goes out, and its process is killed before it hears so.
        victims: list[int] = []
        never = asyncio.Event()

        def hold(pid: int, method: str, _: tuple[Any, ...]) -> asyncio.Event | None:
            if method == "send" and not victims:
                victims.append(pid)
                return never
            return None

        office.shared.hold = hold
        second = [office.deliver(mark) for mark in ("SALES_OUTREACH", "TASK", "MARKETING")]

        async def caught() -> bool:
            return bool(victims)

        await office.until(caught)
        await office.all_have(second[1:], Outcome.COMPLETED)
        [victim] = [p for p in office.processes if p.process.pid == victims[0]]
        assert await victim.end(signal.SIGKILL) == -signal.SIGKILL
        never.set()
        third = [office.deliver(mark) for mark in PLAIN]
        ids = [*first, m1, m2, *second, *third]
        await office.all_have(ids, Outcome.COMPLETED)

        # SIGTERM while a step is running: it is finished, and the process says goodbye.
        [survivor] = [p for p in office.processes if p is not victim]
        slow, reading = asyncio.Event(), asyncio.Event()

        def hold_reading(_: int, method: str, __: tuple[Any, ...]) -> asyncio.Event | None:
            if method != "modify_labels":
                return None
            reading.set()
            return slow

        office.shared.hold = hold_reading
        last = office.deliver("TASK")
        await asyncio.wait_for(reading.wait(), 30)
        ending = asyncio.create_task(survivor.end(signal.SIGTERM))
        await asyncio.sleep(1)
        assert not ending.done()
        slow.set()
        assert await ending == 0
        assert await office.store.ledger_get(f"{last}:apply_labels") is not None
        await office.start()  # a new process finishes the run
        await office.all_have([last], Outcome.COMPLETED)
        ids.append(last)

        await asyncio.sleep(3)  # a few more polls find nothing to do
        await _assert_nothing_twice(office, ids)
        await office.processes[-1].end(signal.SIGTERM)

    assert len(office.calendar.created) == office.calendar.create_attempts == 1
    statuses = {r.message_id: r.status for r in await office.store.list_approvals()}
    assert statuses == {m1: ApprovalStatus.APPROVED, m2: ApprovalStatus.REJECTED}
    _assert_clean_logs(office)
    events = Counter(line["event"] for p in office.processes for line in p.lines)
    assert events["worker_stopped"] == 2
    assert survivor.lines[-1]["event"] == "worker_stopped"


async def test_two_requests_for_one_time_are_booked_once(
    pool: Pool, dsn: str, address: str
) -> None:
    """Handled at the same moment by both processes and both approved: one gets the time, the
    other is offered different ones."""
    async with open_office(pool, dsn, address) as office:
        pairs = [
            (office.deliver(mark), office.deliver(mark)) for mark in ("CLASH3", "CLASH4", "CLASH5")
        ]
        ids = [message_id for pair in pairs for message_id in pair]
        await office.all_have(ids, Outcome.AWAITING_APPROVAL)
        events = {r.message_id: r.event for r in await office.store.list_approvals()}
        for message_id in ids:
            await office.answer(message_id, "APPROVE")
        await office.all_have(ids, Outcome.COMPLETED)
        assert len(office.shared.callers) == 2

    for pair in pairs:
        assert sum(events[message_id] is not None for message_id in pair) == 1
    starts = [event.start for event in office.calendar.created]
    assert len(starts) == len(set(starts)) == 3
    keys = [mail.message_id for mail in office.gmail.sent]
    assert len(keys) == len(set(keys)) == 6 + 6  # one request and one reply for each


async def test_a_huge_mail_and_a_huge_answer_pass_a_real_server(
    pool: Pool, dsn: str, address: str
) -> None:
    """The server refuses a payload over 2 MB: a poll must only ever hand over ids."""
    async with open_office(pool, dsn, address) as office:
        links = [Link(url=f"http://192.0.2.1/{n}/{'x' * 3000}", text="here") for n in range(1000)]
        huge = office.gmail.deliver(
            make_email(
                message_id="",
                thread_id="",
                date=datetime.now(UTC),
                subject="[TASK] " + "s" * 200_000,
                body_text="b" * 5_000_000,
                headers=dmarc_pass("big.example") | {"x-junk": "j" * 1_000_000},
                from_address="sender@big.example",
                links=links,
            )
        )
        asked = office.deliver("M1")
        await office.answer(asked, "what?\n" + "w" * 4_000_000)

        async def questioned() -> bool:
            return any("could not read your answer" in m.body_text for m in office.gmail.sent)

        await office.until(questioned)
        await office.answer(asked, "REJECT\n" + "w" * 4_000_000)
        await office.all_have([asked], Outcome.COMPLETED)

        async def ended() -> bool:
            return await office.outcome(huge) in (Outcome.COMPLETED, Outcome.NEEDS_REVIEW)

        await office.until(ended)
        entry = await office.store.get_audit(huge)
    assert entry is not None
    assert entry.error is None
