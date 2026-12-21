"""create_pool against a server that is not there: needs no database."""

from __future__ import annotations

import socket

import pytest

from assistant.ports import TransientError
from assistant.store.postgres import create_pool


def unused_local_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port: int = probe.getsockname()[1]
        return port


async def test_an_unreachable_server_is_a_transient_error() -> None:
    dsn = f"postgresql://nobody@127.0.0.1:{unused_local_port()}/nothing"

    with pytest.raises(TransientError, match="create_pool"):
        await create_pool(dsn, timeout=0.5)
