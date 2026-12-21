"""Database connections on which no wait is unlimited.

A server can stop answering while its connections stay open: a paused container, a frozen
host, a network that drops packets. Its own ``statement_timeout`` cannot run then, and the
kernel may still acknowledge TCP keepalives, so the client needs a limit of its own:

- ``statement_timeout`` (server): a slow or blocked statement ends with a clear error.
- answer limit (client): an answer that has not come ``_ANSWER_GRACE`` seconds after the
  server would have cancelled the statement is not coming; the connection is dropped.
- TCP keepalives and ``tcp_user_timeout``: idle connections to a vanished host are noticed.

Every failure is a ``psycopg.OperationalError``, so the store reports it as transient.
"""

from __future__ import annotations

import math
from typing import Any

import psycopg
from psycopg import waiting
from psycopg.abc import PQGen
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from psycopg.pq import TransactionStatus

# Seconds the client waits beyond the server's statement_timeout, so that a server that
# still works gets to report the timeout itself and the connection survives.
_ANSWER_GRACE = 1.0

_WAIT_INTERVAL = 0.1  # psycopg's own interval between checks for interrupts


class BoundedConnection(psycopg.AsyncConnection[Any]):
    """An ``AsyncConnection`` that waits at most ``answer_limit`` seconds for each answer."""

    answer_limit: float | None = None

    async def wait[R](
        self,
        gen: PQGen[R],
        interval: float = _WAIT_INTERVAL,
        timeout: float | None = None,  # noqa: ASYNC109 (psycopg's signature)
    ) -> R:
        """Wait for one answer; drop the connection if the wait ends without it.

        This replaces psycopg's cancellation, which asks the server to cancel and waits up
        to ten seconds more for it. A dropped connection rolls its transaction back.
        """
        limit = self.answer_limit if timeout is None else timeout
        try:
            return await waiting.wait_async(
                gen, self.pgconn.socket, interval=interval, timeout=limit
            )
        except BaseException as exc:
            # Still active: the answer did not arrive (limit reached, or task cancelled).
            if self.pgconn.transaction_status != TransactionStatus.ACTIVE:
                raise
            self.pgconn.finish()
            if isinstance(exc, psycopg.OperationalError):
                raise psycopg.OperationalError(
                    f"no answer from the server within {limit} seconds"
                ) from None
            raise


def answer_limit(statement_timeout: float) -> float:
    """How long the client waits for an answer to a statement limited to that time."""
    return statement_timeout + _ANSWER_GRACE


def bounded_conninfo(dsn: str, *, statement_timeout: float, connect_timeout: float) -> str:
    """``dsn`` with limits on connecting, on statements and on dead TCP connections.

    Settings the DSN already has win. Raises ``psycopg.ProgrammingError`` for a bad DSN.
    """
    given = conninfo_to_dict(dsn)
    limits: dict[str, Any] = {
        "connect_timeout": max(2, math.ceil(connect_timeout)),  # libpq takes no less than 2
        "keepalives_idle": 5,
        "keepalives_interval": 2,
        "keepalives_count": 3,
        "tcp_user_timeout": round(answer_limit(statement_timeout) * 1000),
    }
    # The last -c of a setting wins, so the DSN's own options come after ours.
    options = f"-c statement_timeout={max(1, round(statement_timeout * 1000))}"
    if "options" in given:
        options += f" {given['options']}"
    return make_conninfo("", **{**limits, **given, "options": options})
