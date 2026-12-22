"""The HTTP transport of the Gmail client: httplib2 without its silent re-send of writes.

httplib2 sends a request again by itself when the connection drops before the response
arrives (it takes that for a stale kept-alive connection). For a read that is harmless; for
``messages.send`` it is a second email that the side-effect ledger never hears about. Here
every request other than GET and HEAD goes out on a fresh connection and at most once: when
the connection drops after the request was sent, the caller gets RequestNotRepeated (the
adapter maps it to TransientError) and the ledger reconciles with ``find_sent`` before any
new attempt. A request that could not be sent completely may still be sent again.
"""

from __future__ import annotations

from typing import Any, Final

# Neither library ships type information, so their classes are Any to mypy (the ignores below).
import google_auth_httplib2  # type: ignore[import-untyped]
import httplib2  # type: ignore[import-untyped]

DEFAULT_TIMEOUT_SECONDS: Final = 60  # googleapiclient's own default
_SAFE_METHODS: Final = frozenset({"GET", "HEAD"})


class RequestNotRepeated(httplib2.HttpLib2Error):  # type: ignore[misc]
    """The connection dropped after a write was sent. It may have been processed, so it was
    not sent again."""


class NoRepeatWriteHttp(httplib2.Http):  # type: ignore[misc]
    """``httplib2.Http`` that never repeats a request other than GET or HEAD by itself.

    httplib2 has no setting for this, so the class overrides its private ``_conn_request``,
    the method that holds the retry loop: check it when httplib2 is upgraded.
    """

    def _conn_request(
        self, conn: Any, request_uri: str, method: str, body: Any, headers: Any
    ) -> Any:
        if method.upper() in _SAFE_METHODS:
            return super()._conn_request(conn, request_uri, method, body, headers)
        if conn.sock is not None:
            conn.close()  # a kept-alive connection may be stale: a write gets a fresh one
        send = conn.request
        sent = False

        def send_once(*args: Any, **kwargs: Any) -> None:
            nonlocal sent
            if sent:
                raise RequestNotRepeated(
                    f"the connection dropped after {method} {request_uri} was sent; "
                    "it may have been processed and is not sent again"
                )
            send(*args, **kwargs)
            sent = True  # only a request handed over completely counts as sent

        conn.request = send_once
        try:
            return super()._conn_request(conn, request_uri, method, body, headers)
        except RequestNotRepeated:
            conn.close()
            raise
        finally:
            del conn.request  # back to the class's own method


def authorized_http(credentials: Any, *, timeout: float = DEFAULT_TIMEOUT_SECONDS) -> Any:
    """An authorised ``NoRepeatWriteHttp``, set up like googleapiclient's ``build_http``."""
    http = NoRepeatWriteHttp(timeout=timeout)
    # As googleapiclient does: some Google APIs use 308 for resumable uploads, not redirects.
    http.redirect_codes = http.redirect_codes - {308}
    return google_auth_httplib2.AuthorizedHttp(credentials, http=http)
