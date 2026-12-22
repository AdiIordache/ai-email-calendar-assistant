"""Waiting for an answer that may never come, without waiting for its clean-up as well."""

from __future__ import annotations

import asyncio
from collections.abc import Coroutine
from typing import Any

from assistant.ports import TransientError

# The work under way. The event loop keeps only a weak reference to a task, and one that was
# given up on may need a while to end.
_running: set[asyncio.Task[Any]] = set()


async def answer_in_time[T](work: Coroutine[Any, Any, T], seconds: float, *, too_late: str) -> T:
    """The result of ``work``, or ``TransientError(too_late)`` after ``seconds``.

    Work that is given up on, also because the caller was cancelled, is cancelled and left behind
    to clean up by itself. Not ``asyncio.timeout``: that waits until the cancelled work has ended,
    and psycopg gives a silent server 10 more seconds to confirm the cancellation of a query.
    """
    task = asyncio.create_task(work)
    _running.add(task)
    task.add_done_callback(_ended)
    try:
        await asyncio.wait({task}, timeout=seconds)
        if not task.done():
            raise TransientError(too_late)
        return task.result()
    finally:
        task.cancel()  # does nothing once it is done


def _ended(task: asyncio.Task[Any]) -> None:
    _running.discard(task)
    if not task.cancelled():
        task.exception()  # read it, or asyncio logs it as never retrieved
