"""A real worker process on a mailbox, calendar and model that live in the test's process.

``python -m tests.integration.stack.worker_process`` is ``python -m assistant.worker`` with the
three adapters replaced by calls to ``Shared`` over a local socket, and shorter time limits, so
that a step of a killed process is repeated within seconds.
"""

from __future__ import annotations

import asyncio
import os
import pickle
import struct
import sys
from collections.abc import Callable
from typing import Any

from assistant.worker import process, schedule
from assistant.workflows import activities, deps, poll_workflow, side_effects

_LENGTH = struct.Struct("!I")
METHODS = {
    "gmail": (
        "get_profile_address",
        "list_new_messages",
        "list_messages_since",
        "get_message",
        "modify_labels",
        "send",
        "find_sent",
    ),
    "calendar": ("list_events", "create_event", "event_exists"),
    "llm": ("complete",),
}


async def _read(reader: asyncio.StreamReader) -> Any:
    size = _LENGTH.unpack(await reader.readexactly(_LENGTH.size))[0]
    return pickle.loads(await reader.readexactly(size))  # noqa: S301 (the test's own data)


async def _write(writer: asyncio.StreamWriter, value: Any) -> None:
    data = pickle.dumps(value)
    writer.write(_LENGTH.pack(len(data)) + data)
    await writer.drain()


class Shared:
    """Serves the fakes to the processes. ``hold`` may keep an answer back after the call."""

    def __init__(self, **targets: Any) -> None:
        self.targets = targets
        self.hold: Callable[[int, str, tuple[Any, ...]], asyncio.Event | None] = lambda *_: None
        self.callers: set[int] = set()

    async def serve(self) -> asyncio.Server:
        return await asyncio.start_server(self._answer, "127.0.0.1", 0)

    async def _answer(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            pid, target, method, args, kwargs = await _read(reader)
            self.callers.add(pid)
            try:
                result = (True, await getattr(self.targets[target], method)(*args, **kwargs))
            except Exception as error:
                result = (False, error)
            held = self.hold(pid, method, args)
            if held is not None:
                await held.wait()
            await _write(writer, result)
        except (ConnectionError, asyncio.IncompleteReadError):
            pass  # the process was killed
        finally:
            writer.close()


def _remote(target: str, port: int) -> Any:
    def method(name: str) -> Any:
        async def call(_: Any, *args: Any, **kwargs: Any) -> Any:
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            try:
                await _write(writer, (os.getpid(), target, name, args, kwargs))
                ok, result = await _read(reader)
            finally:
                writer.close()
            if ok:
                return result
            raise result

        return call

    return type(target, (), {name: method(name) for name in METHODS[target]})()


def main() -> int:
    port = int(os.environ["QA_PORT"])
    patches: list[tuple[Any, str, Any]] = [
        (schedule, "POLL_SCHEDULE_ID", os.environ["TEMPORAL_TASK_QUEUE"]),
        (activities, "GOOGLE_CALL_TIMEOUT_SECONDS", 3),
        (activities, "_TIMEOUT_MARGIN_SECONDS", 1),
        (side_effects, "RESEND_WAIT_SECONDS", 1.0),
        (poll_workflow, "GOOGLE_CALL_TIMEOUT_SECONDS", 3),
        (deps, "GmailAdapter", lambda *_, **__: _remote("gmail", port)),
        (deps, "CalendarAdapter", lambda *_, **__: _remote("calendar", port)),
        (deps, "build_llm_client", lambda *_, **__: _remote("llm", port)),
    ]
    for module, name, value in patches:
        setattr(module, name, value)
    return process.main([])


if __name__ == "__main__":
    sys.exit(main())
