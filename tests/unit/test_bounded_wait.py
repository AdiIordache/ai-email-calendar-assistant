"""Waiting for a database that may never answer."""

from __future__ import annotations

import asyncio
import gc
from typing import Any

import pytest

from assistant.bounded_wait import answer_in_time
from assistant.ports import TransientError


class SlowToEnd:
    """Work that never answers and, once cancelled, takes until ``release`` to clean up."""

    def __init__(self) -> None:
        self.started, self.cancelled = asyncio.Event(), asyncio.Event()
        self.release, self.ended = asyncio.Event(), asyncio.Event()

    async def work(self) -> None:
        self.started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.cancelled.set()
            await self.release.wait()
            raise RuntimeError("the connection broke while it was cleaned up") from None
        finally:
            self.ended.set()


async def _value() -> str:
    return "answer"


async def _error() -> str:
    raise ValueError("broken")


async def test_an_answer_or_an_error_is_handed_on() -> None:
    assert await answer_in_time(_value(), 5, too_late="late") == "answer"
    with pytest.raises(ValueError, match="broken"):
        await answer_in_time(_error(), 5, too_late="late")


async def test_work_that_is_late_is_cancelled_and_not_waited_for() -> None:
    slow = SlowToEnd()
    async with asyncio.timeout(5):
        with pytest.raises(TransientError, match="late"):
            await answer_in_time(slow.work(), 0.01, too_late="late")
        await slow.cancelled.wait()
    assert not slow.ended.is_set()
    slow.release.set()
    await slow.ended.wait()


async def test_a_cancelled_caller_leaves_at_once_and_its_work_is_cancelled() -> None:
    slow = SlowToEnd()
    caller = asyncio.create_task(answer_in_time(slow.work(), 60, too_late="late"))
    await slow.started.wait()
    caller.cancel()
    async with asyncio.timeout(5):
        with pytest.raises(asyncio.CancelledError):
            await caller
        await slow.cancelled.wait()
    assert not slow.ended.is_set()
    slow.release.set()
    await slow.ended.wait()


async def test_the_error_of_abandoned_work_is_not_reported_as_forgotten() -> None:
    reported: list[dict[str, Any]] = []
    asyncio.get_running_loop().set_exception_handler(lambda _, context: reported.append(context))
    slow = SlowToEnd()
    with pytest.raises(TransientError):
        await answer_in_time(slow.work(), 0.01, too_late="late")
    slow.release.set()
    await slow.ended.wait()
    await asyncio.sleep(0)
    gc.collect()
    assert reported == []
