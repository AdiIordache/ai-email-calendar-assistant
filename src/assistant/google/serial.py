"""Runs the blocking calls of one Google client in worker threads, one at a time."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Callable
from typing import Any


class SerialCalls:
    """One per googleapiclient resource: its httplib2 connection is not thread-safe.

    A call has ended when ``run`` returns or raises, also when the caller was cancelled (an
    activity timeout, a stopping worker). Python cannot stop a thread, so ``run`` waits for it
    and only then raises CancelledError; the transport's timeout bounds each request. Two
    things rest on this:

    * The booking step holds a lock across all workers while it reads the calendar and inserts
      the event. Were the lock released while the insert still runs, another worker could find
      the same time free.
    * Temporal starts the next attempt when it hears that this one was cancelled. A send still
      running then could be missed by the next attempt's ``find_sent`` and go out twice.

    Calls run in the order they were made. One cancelled while it waits its turn never starts.
    """

    def __init__(self) -> None:
        self._lock = asyncio.Lock()

    async def run[T](self, work: Callable[[], T]) -> T:
        """The result or the error of ``work``."""
        async with self._lock:
            thread = asyncio.ensure_future(asyncio.to_thread(work))
            try:
                return await asyncio.shield(thread)
            except asyncio.CancelledError:
                await _finished(thread)
                raise


async def _finished(thread: asyncio.Future[Any]) -> None:
    """Wait for the thread, however often the caller is cancelled meanwhile."""
    while not thread.done():
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.wait([thread])
    if not thread.cancelled():
        thread.exception()  # retrieved here: the cancelled caller will not see it
