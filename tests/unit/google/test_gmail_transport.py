"""The Gmail transport never sends a write twice by itself.

httplib2 re-sends a request when the connection drops before the response arrives. For
messages.send that is a second email the side-effect ledger never hears about. These tests
run the real discovery client over the real transport against a server on 127.0.0.1 (no
Google, no credentials: the access token is a fixed test value, so nothing is refreshed).
"""

from __future__ import annotations

import json
import socket
import threading
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from typing import Any

import google_auth_httplib2
import pytest
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build

from assistant.config import Settings
from assistant.domain.models import Email, OutgoingEmail, SentMessage
from assistant.google import auth
from assistant.google.gmail import GmailAdapter
from assistant.google.transport import NoRepeatWriteHttp, authorized_http
from assistant.ports import TransientError

# What the server does with the n-th request it reads (counted over all connections):
# "drop" closes the connection without answering, anything else is a JSON body to return.
Script = Callable[[int, bytes], str | dict[str, Any]]


@dataclass
class LocalServer:
    """A tiny HTTP/1.1 server on 127.0.0.1 that records request lines and connections."""

    script: Script
    requests: list[tuple[int, bytes]] = field(default_factory=list)  # (connection, line)
    connections: int = 0
    _socket: socket.socket = field(default_factory=socket.socket)

    def start(self) -> int:
        self._socket.bind(("127.0.0.1", 0))
        self._socket.listen(8)
        threading.Thread(target=self._accept, daemon=True).start()
        return int(self._socket.getsockname()[1])

    def stop(self) -> None:
        self._socket.close()

    def _accept(self) -> None:
        while True:
            try:
                conn, _ = self._socket.accept()
            except OSError:
                return
            self.connections += 1
            threading.Thread(
                target=self._serve, args=(conn, self.connections), daemon=True
            ).start()

    def _serve(self, conn: socket.socket, number: int) -> None:
        with conn:
            buffer = b""
            while True:
                line, buffer = self._read_request(conn, buffer)
                if line is None:
                    return
                self.requests.append((number, line))
                action = self.script(len(self.requests), line)
                if action == "drop":
                    return
                body = json.dumps(action).encode()
                conn.sendall(
                    b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                    b"Content-Length: %d\r\n\r\n%s" % (len(body), body)
                )

    @staticmethod
    def _read_request(conn: socket.socket, buffer: bytes) -> tuple[bytes | None, bytes]:
        while b"\r\n\r\n" not in buffer:
            chunk = conn.recv(65536)
            if not chunk:
                return None, b""
            buffer += chunk
        head, _, rest = buffer.partition(b"\r\n\r\n")
        length = 0
        for header in head.split(b"\r\n")[1:]:
            name, _, value = header.partition(b":")
            if name.strip().lower() == b"content-length":
                length = int(value)
        while len(rest) < length:
            chunk = conn.recv(65536)
            if not chunk:
                return None, b""
            rest += chunk
        return head.split(b"\r\n")[0], rest[length:]


@pytest.fixture(autouse=True)
def only_localhost(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail the test if anything tries to resolve a host other than 127.0.0.1."""
    resolve = socket.getaddrinfo

    def guarded(host: Any, *args: Any, **kwargs: Any) -> Any:
        if host != "127.0.0.1":
            raise AssertionError(f"network access to {host!r} attempted")
        return resolve(host, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", guarded)


@pytest.fixture
def serve() -> Iterator[Callable[[Script], tuple[GmailAdapter, LocalServer]]]:
    servers: list[LocalServer] = []

    def start(script: Script) -> tuple[GmailAdapter, LocalServer]:
        server = LocalServer(script)
        port = server.start()
        servers.append(server)
        credentials = Credentials(token="test-access-token")  # type: ignore[no-untyped-call]
        service = build(
            "gmail",
            "v1",
            http=authorized_http(credentials, timeout=10),
            cache_discovery=False,
            static_discovery=True,
            client_options={"api_endpoint": f"http://127.0.0.1:{port}"},
        )
        return GmailAdapter(service, parser=_no_parser), server

    yield start
    for server in servers:
        server.stop()


def _no_parser(raw: bytes, **meta: Any) -> Email:
    raise AssertionError("not used")


MAIL = OutgoingEmail(
    to="bob@example.com",
    subject="Re: hello",
    body_text="Thanks.",
    message_id="<assistant.0123abcd@example.com>",
)
PROFILE = {"emailAddress": "assistant@example.com", "historyId": "900"}
SENT = {"id": "s1", "threadId": "t1"}


def _posts(server: LocalServer) -> list[bytes]:
    return [line for _, line in server.requests if line.startswith(b"POST ")]


async def test_a_send_whose_connection_drops_after_sending_goes_out_once_and_is_transient(
    serve: Callable[[Script], tuple[GmailAdapter, LocalServer]],
) -> None:
    # The server read the whole request (it may have sent the mail) and then the connection
    # dropped. httplib2 by itself would send it again; the ledger must decide instead.
    adapter, server = serve(lambda n, line: "drop" if n == 1 else SENT)

    with pytest.raises(TransientError):
        await adapter.send(MAIL)

    assert _posts(server) == [b"POST /gmail/v1/users/me/messages/send?alt=json HTTP/1.1"]


async def test_label_changes_and_label_creation_are_not_repeated_either(
    serve: Callable[[Script], tuple[GmailAdapter, LocalServer]],
) -> None:
    labels = {"labels": [{"id": "INBOX", "name": "INBOX"}]}
    adapter, server = serve(lambda n, line: labels if n == 1 else "drop")

    with pytest.raises(TransientError):
        await adapter.modify_labels("m1", ["Finance"], [])

    assert len(_posts(server)) == 1  # the labels.create, once


async def test_reads_keep_the_retry_on_a_dropped_connection(
    serve: Callable[[Script], tuple[GmailAdapter, LocalServer]],
) -> None:
    adapter, server = serve(lambda n, line: "drop" if n == 1 else PROFILE)

    assert await adapter.get_profile_address() == "assistant@example.com"
    assert [line.split(b"?")[0] for _, line in server.requests] == [
        b"GET /gmail/v1/users/me/profile",
        b"GET /gmail/v1/users/me/profile",
    ]


async def test_a_write_after_a_read_goes_out_on_a_fresh_connection(
    serve: Callable[[Script], tuple[GmailAdapter, LocalServer]],
) -> None:
    # A kept-alive connection can be stale by the time a send is made; a write that fails
    # on it would not be repeated, so it never uses one.
    adapter, server = serve(lambda n, line: PROFILE if n == 1 else SENT)

    await adapter.get_profile_address()
    sent = await adapter.send(MAIL)

    assert sent == SentMessage(message_id="s1", thread_id="t1")
    (read_connection, _), (write_connection, _) = server.requests
    assert write_connection != read_connection


def test_the_gmail_service_is_built_on_the_no_repeat_transport() -> None:
    settings = Settings(  # type: ignore[call-arg]
        _env_file=None,
        google_client_id="test-client-id",
        google_client_secret="test-client-secret",
        google_refresh_token="test-refresh-token",
    )

    service = auth.build_gmail_service(settings)

    assert isinstance(service._http, google_auth_httplib2.AuthorizedHttp)
    assert isinstance(service._http.http, NoRepeatWriteHttp)
    assert service._http.credentials.refresh_token == "test-refresh-token"
    assert service._http.http.timeout == 60
