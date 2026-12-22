"""Live smoke check of the Gmail adapter against the real inbox. Never run by the tests.

    uv run python scripts/gmail_smoke.py --yes

With the credentials in the environment or .env (GOOGLE_CLIENT_ID, GOOGLE_CLIENT_SECRET,
GOOGLE_REFRESH_TOKEN), it sends two mails from the inbox to itself and checks what the
assistant relies on:

- the X-Assistant-Key header (the idempotency key) and Auto-Submitted survive the send;
- Gmail gives the mail a Message-ID of its own, and mail to the inbox itself lands in
  INBOX as well as SENT;
- ``find_sent`` finds the mail by its key, with and without the thread id (retried for
  up to 60 s; the time each lookup took is printed);
- a reply sent with threadId, In-Reply-To, References and the subject with "Re: " lands
  in the same thread, and ``find_sent`` finds it too.

Each mail is printed in full before it is sent. Nothing is deleted or relabelled: the two
mails stay in the inbox. Prints PASS or FAIL per check; the exit code is 0 only when every
check passed. Without ``--yes`` it sends nothing and does not connect.
"""

from __future__ import annotations

import argparse
import asyncio
import secrets
import sys
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Final

from assistant.domain.models import OutgoingEmail, SentMessage
from assistant.ports import GmailPort, PermanentError, TransientError

CHECKS: Final = (
    "first mail sent",
    "X-Assistant-Key kept",
    "Auto-Submitted kept",
    "Message-ID set by Gmail",
    "mail to itself is in INBOX and SENT",
    "find_sent with the thread id",
    "find_sent without a thread id",
    "reply sent",
    "reply joins the thread",
    "find_sent finds the reply",
)
FIND_TIMEOUT_SECONDS: Final = 60.0
POLL_SECONDS: Final = 2.0
_READ_HEADERS: Final = ("X-Assistant-Key", "Auto-Submitted", "Message-ID", "Subject")
_SUBJECT: Final = "Assistant smoke check"
_BODY: Final = (
    "Automated smoke check of the AI email assistant's Gmail adapter, sent by\n"
    "scripts/gmail_smoke.py from this inbox to itself. No action is needed.\n"
)


@dataclass(frozen=True)
class Stored:
    """What the check reads back of a sent message: header names lower-cased."""

    headers: dict[str, str]
    labels: frozenset[str]

    def header(self, name: str) -> str:
        return self.headers.get(name, "").strip()


@dataclass(frozen=True)
class Check:
    name: str
    passed: bool
    detail: str

    def __str__(self) -> str:
        return f"{'PASS' if self.passed else 'FAIL'}  {self.name}: {self.detail}"


ReadMessage = Callable[[str], Awaitable[Stored]]
Connect = Callable[[], tuple[GmailPort, ReadMessage]]
Out = Callable[[str], None]


def new_run_id() -> str:
    """A run id unique enough that a key from an earlier run never matches."""
    return f"{datetime.now(UTC):%Y%m%dT%H%M%S}-{secrets.token_hex(4)}"


def first_mail(address: str, run_id: str) -> OutgoingEmail:
    domain = address.rpartition("@")[2]
    return OutgoingEmail(
        to=address,
        subject=f"{_SUBJECT} {run_id}",
        body_text=_BODY,
        message_id=f"<assistant-smoke.{run_id}.first@{domain}>",
        auto_submitted=True,
    )


def reply_mail(first: OutgoingEmail, sent: SentMessage, gmail_message_id: str) -> OutgoingEmail:
    domain = first.to.rpartition("@")[2]
    run_id = first.subject.removeprefix(f"{_SUBJECT} ")
    return OutgoingEmail(
        to=first.to,
        subject=f"Re: {first.subject}",
        body_text=_BODY,
        message_id=f"<assistant-smoke.{run_id}.reply@{domain}>",
        thread_id=sent.thread_id,
        in_reply_to=gmail_message_id,
        references=[gmail_message_id],
        auto_submitted=True,
    )


def _key(mail: OutgoingEmail) -> str:
    """The X-Assistant-Key the adapter sends with ``mail``: its message id without brackets."""
    return mail.message_id.removeprefix("<").removesuffix(">")


def describe(mail: OutgoingEmail) -> list[str]:
    """The mail as it will be sent, line by line."""
    lines = [
        "About to send:",
        f"  To: {mail.to}",
        f"  Subject: {mail.subject}",
        f"  X-Assistant-Key: {_key(mail)}",
        f"  Thread: {mail.thread_id or '(a new thread)'}",
    ]
    if mail.in_reply_to:
        lines.append(f"  In-Reply-To: {mail.in_reply_to}")
    if mail.references:
        lines.append(f"  References: {' '.join(mail.references)}")
    if mail.auto_submitted:
        lines.append("  Auto-Submitted: auto-replied")
    lines.append("  Body:")
    lines.extend(f"    {line}" for line in mail.body_text.splitlines())
    return lines


async def _find(
    gmail: GmailPort,
    key: str,
    thread_id: str | None,
    expected: SentMessage,
    *,
    clock: Callable[[], float],
    sleep: Callable[[float], Awaitable[None]],
) -> tuple[bool, str]:
    """Poll ``find_sent`` until it answers or FIND_TIMEOUT_SECONDS have passed."""
    start = clock()
    attempts = 0
    last_error = ""
    while True:
        attempts += 1
        try:
            found = await gmail.find_sent(key, thread_id=thread_id)
        except TransientError as exc:
            found, last_error = None, f"; last error: {exc}"
        except PermanentError as exc:
            return False, f"failed: {exc}"
        elapsed = clock() - start
        if found is not None:
            if found.message_id != expected.message_id:
                return False, f"found {found.message_id}, expected {expected.message_id}"
            return True, f"found after {elapsed:.1f} s, {attempts} attempts"
        if elapsed >= FIND_TIMEOUT_SECONDS:
            return False, f"not found within {elapsed:.1f} s, {attempts} attempts{last_error}"
        await sleep(min(POLL_SECONDS, FIND_TIMEOUT_SECONDS - elapsed))


async def _send(gmail: GmailPort, mail: OutgoingEmail, out: Out) -> tuple[SentMessage | None, str]:
    for line in describe(mail):
        out(line)
    try:
        sent = await gmail.send(mail)
    except (PermanentError, TransientError) as exc:
        return None, f"send failed: {exc}"
    out(f"Sent: message {sent.message_id} in thread {sent.thread_id}")
    return sent, f"message {sent.message_id}, thread {sent.thread_id}"


async def _read(read: ReadMessage, message_id: str) -> tuple[Stored | None, str]:
    try:
        return await read(message_id), ""
    except Exception as exc:  # report any failure as a FAIL line, the run goes on
        return None, f"reading the message back failed: {exc!r}"


def _stored_checks(stored: Stored, key: str, error: str) -> list[Check]:
    """What Gmail kept, added and labelled. ``error`` says why ``stored`` could not be read."""
    kept_key = stored.header("x-assistant-key")
    submitted = stored.header("auto-submitted")
    message_id = stored.header("message-id")
    return [
        Check("X-Assistant-Key kept", kept_key == key, error or f"read back {kept_key!r}"),
        Check(
            "Auto-Submitted kept",
            submitted == "auto-replied",
            error or f"read back {submitted!r}",
        ),
        Check(
            "Message-ID set by Gmail",
            bool(message_id),
            error or f"Gmail's Message-ID is {message_id or '(missing)'}",
        ),
        Check(
            "mail to itself is in INBOX and SENT",
            {"INBOX", "SENT"} <= stored.labels,
            error or f"labels {sorted(stored.labels)}",
        ),
    ]


async def run(
    gmail: GmailPort,
    read: ReadMessage,
    address: str,
    run_id: str,
    *,
    out: Out,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> list[Check]:
    """Send the two mails and run every check; stops early only when a send fails."""
    checks: list[Check] = []
    first = first_mail(address, run_id)
    key = _key(first)

    sent, detail = await _send(gmail, first, out)
    checks.append(Check("first mail sent", sent is not None, detail))
    if sent is None:
        return checks

    stored, error = await _read(read, sent.message_id)
    if stored is None:
        stored = Stored(headers={}, labels=frozenset())
    checks += _stored_checks(stored, key, error)
    gmail_message_id = stored.header("message-id")

    passed, detail = await _find(gmail, key, sent.thread_id, sent, clock=clock, sleep=sleep)
    checks.append(Check("find_sent with the thread id", passed, detail))
    passed, detail = await _find(gmail, key, None, sent, clock=clock, sleep=sleep)
    checks.append(Check("find_sent without a thread id", passed, detail))

    if not gmail_message_id:
        checks.append(Check("reply sent", False, "no Message-ID to reply to"))
        return checks
    reply = reply_mail(first, sent, gmail_message_id)
    reply_sent, detail = await _send(gmail, reply, out)
    checks.append(Check("reply sent", reply_sent is not None, detail))
    if reply_sent is None:
        return checks
    checks.append(
        Check(
            "reply joins the thread",
            reply_sent.thread_id == sent.thread_id,
            f"reply thread {reply_sent.thread_id}, first mail's thread {sent.thread_id}",
        )
    )
    passed, detail = await _find(
        gmail, _key(reply), sent.thread_id, reply_sent, clock=clock, sleep=sleep
    )
    checks.append(Check("find_sent finds the reply", passed, detail))
    return checks


def _connect_live() -> tuple[GmailPort, ReadMessage]:
    """The real adapter and a metadata reader, from the credentials in the environment.

    The imports are here so that a refusal without ``--yes`` loads no Google library.
    """
    from assistant.config import get_settings
    from assistant.google.auth import build_gmail_service
    from assistant.google.gmail import GmailAdapter
    from assistant.mail.parse import parse_rfc822

    service = build_gmail_service(get_settings())
    adapter = GmailAdapter(service, parser=parse_rfc822)

    async def read(message_id: str) -> Stored:
        request = (
            service.users()
            .messages()
            .get(
                userId="me",
                id=message_id,
                format="metadata",
                metadataHeaders=list(_READ_HEADERS),
            )
        )
        message: dict[str, Any] = await asyncio.to_thread(request.execute)
        headers = {
            str(header["name"]).lower(): str(header["value"])
            for header in message.get("payload", {}).get("headers", [])
        }
        return Stored(headers=headers, labels=frozenset(message.get("labelIds", [])))

    return adapter, read


async def _main(
    connect: Connect,
    out: Out,
    clock: Callable[[], float],
    sleep: Callable[[float], Awaitable[None]],
) -> int:
    try:
        gmail, read = connect()
        address = await gmail.get_profile_address()
    except (PermanentError, TransientError) as exc:
        out(f"Cannot start the smoke check: {exc}")
        return 1
    run_id = new_run_id()
    out(f"Gmail smoke check {run_id} on {address}: two mails from the inbox to itself.")
    checks = await run(gmail, read, address, run_id, out=out, clock=clock, sleep=sleep)
    out("")
    for check in checks:
        out(str(check))
    # Fewer checks than CHECKS: the run stopped early.
    return 0 if len(checks) == len(CHECKS) and all(check.passed for check in checks) else 1


def main(
    argv: Sequence[str] | None = None,
    *,
    connect: Connect | None = None,
    out: Out = print,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> int:
    """The command line; the keyword arguments replace Gmail, the output and time in tests.

    Returns 0 when every check passed, 1 when one failed or Gmail could not be reached, and 2
    without ``--yes``.
    """
    parser = argparse.ArgumentParser(
        description="Send two mails from the Gmail inbox to itself and check what the "
        "assistant relies on. Deletes nothing.",
    )
    parser.add_argument("--yes", action="store_true", help="really send the two mails (required)")
    args = parser.parse_args(argv)
    if not args.yes:
        out(
            "Refusing to run: this sends two real mails from the inbox to itself. "
            "Re-run with --yes to send them."
        )
        return 2
    return asyncio.run(_main(connect or _connect_live, out, clock, sleep))


if __name__ == "__main__":
    sys.exit(main())
