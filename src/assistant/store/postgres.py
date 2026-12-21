"""The application store on PostgreSQL (psycopg 3, async)."""

from __future__ import annotations

import psycopg

from assistant.ports import PermanentError, TransientError


def database_error(exc: psycopg.Error, operation: str) -> TransientError | PermanentError:
    """Classify a driver error: OperationalError is transient, anything else permanent.

    The message keeps the primary text only. The DETAIL part can quote row values, such
    as an approval token, so raise the result ``from None`` to keep it out of logs too.
    """
    primary = exc.diag.message_primary or str(exc).partition("\n")[0]
    message = f"{operation} failed: {type(exc).__name__}: {primary}"
    if isinstance(exc, psycopg.OperationalError):
        return TransientError(message)
    return PermanentError(message)
