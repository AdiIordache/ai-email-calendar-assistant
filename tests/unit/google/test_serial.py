"""One blocking Google call at a time, and what happens when its caller is cancelled: the rule
itself on ``SerialCalls``, then that each adapter follows it."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Awaitable, Callable, Iterator
from typing import Any

import pytest

from assistant.google.calendar import CalendarAdapter
from assistant.google.gmail import GmailAdapter
from assistant.google.serial import SerialCalls
from tests.unit.google.test_calendar_edge_cases import WINDOW, Service
from tests.unit.google.test_gmail import FakeGmailService, RecordingParser


class Gate:
    """A blocking call that waits in its thread until the test opens the gate."""

    def __init__(self) -> None:
        self.started = threading.Event()
        self.opened = threading.Event()

    def __call__(self) -> str:
        self.started.set()
        assert self.opened.wait(timeout=10)
        return "done"

    async def reached(self) -> None:
        assert await asyncio.to_thread(self.started.wait, 10)


@pytest.fixture
def gate() -> Iterator[Gate]:
    gate = Gate()
    yield gate
    gate.opened.set()  # never leave a thread behind, also when the test failed


async def _let_other_tasks_run() -> None:
    for _ in range(10):
        await asyncio.sleep(0)


# --------------------------------------------------------------------------- the rule


async def test_the_result_and_the_error_of_a_call_are_passed_on() -> None:
    calls = SerialCalls()
    bug = KeyError("bug")

    def fail() -> None:
        raise bug

    assert await calls.run(threading.get_ident) != threading.get_ident()
    with pytest.raises(KeyError) as caught:
        await calls.run(fail)
    assert caught.value is bug
    assert await calls.run(lambda: "next") == "next"


async def test_calls_run_one_at_a_time_in_the_order_they_were_made(gate: Gate) -> None:
    calls = SerialCalls()
    order: list[str] = []

    first = asyncio.create_task(calls.run(gate))
    await gate.reached()
    others = [
        asyncio.create_task(calls.run(lambda name=name: order.append(name)))  # type: ignore[misc]
        for name in ("second", "third")
    ]
    await _let_other_tasks_run()
    assert order == []
    gate.opened.set()
    await asyncio.gather(first, *others)

    assert order == ["second", "third"]


async def test_a_call_cancelled_while_it_waits_its_turn_never_starts(gate: Gate) -> None:
    calls = SerialCalls()
    ran: list[str] = []

    first = asyncio.create_task(calls.run(gate))
    await gate.reached()
    queued = asyncio.create_task(calls.run(lambda: ran.append("queued")))
    await _let_other_tasks_run()
    queued.cancel()
    with pytest.raises(asyncio.CancelledError):  # at once: nothing of it is running
        await queued
    gate.opened.set()
    await first
    await calls.run(lambda: ran.append("next"))

    assert ran == ["next"]


async def test_the_failure_of_a_cancelled_call_is_not_reported_as_unhandled(gate: Gate) -> None:
    calls = SerialCalls()
    unhandled: list[dict[str, Any]] = []
    asyncio.get_running_loop().set_exception_handler(lambda _, context: unhandled.append(context))

    def fail() -> None:
        gate()
        raise RuntimeError("lost")

    call = asyncio.create_task(calls.run(fail))
    await gate.reached()
    call.cancel()
    await _let_other_tasks_run()
    gate.opened.set()
    with pytest.raises(asyncio.CancelledError):
        await call
    del call
    await _let_other_tasks_run()

    assert unhandled == []


# --------------------------------------------------------------------------- both adapters


def _gmail_call(gate: Gate) -> Callable[[], Awaitable[object]]:
    service = FakeGmailService()
    service.during_execute = gate
    service.respond("getProfile", *[{"emailAddress": "a@example.com"}] * 2)
    return GmailAdapter(service, parser=RecordingParser()).get_profile_address


def _calendar_call(gate: Gate) -> Callable[[], Awaitable[object]]:
    service = Service(lists=[{"items": []}] * 2, gate=gate.opened)
    service.started = gate.started
    adapter = CalendarAdapter(service)
    return lambda: adapter.list_events(*WINDOW)


@pytest.mark.parametrize("build", [_gmail_call, _calendar_call], ids=["gmail", "calendar"])
@pytest.mark.parametrize("times", [1, 2], ids=["cancelled once", "cancelled twice"])
async def test_a_cancelled_call_ends_only_when_its_request_has_ended(
    build: Callable[[Gate], Callable[[], Awaitable[object]]], times: int, gate: Gate
) -> None:
    # Whoever waits for the call may give back a lock, or tell Temporal to start the next
    # attempt: neither may happen while the request can still change something at Google.
    call = build(gate)

    running = asyncio.ensure_future(call())
    await gate.reached()
    for _ in range(times):
        running.cancel()
        await _let_other_tasks_run()
    assert not running.done()
    gate.opened.set()

    with pytest.raises(asyncio.CancelledError):
        await running
    await call()  # the connection is free again
