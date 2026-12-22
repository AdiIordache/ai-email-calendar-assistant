"""Labels and mail, once each: a repeated step can tell whether its effect already happened.

Temporal may run a step again after a crash or a timeout. So each effect has a ledger row: the
intent before the call, the result after it. What a new attempt finds there decides what it
does (docs/workflow.md, "Nothing happens twice").

The third effect, the calendar event, has its own ledger code in ``ApprovalActivities.book_event``
(``workflows.approval_steps``), under the calendar lock.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from assistant.domain import ids
from assistant.domain.models import LedgerState, OutgoingEmail, SentMessage
from assistant.ports import GmailPort, Store, TransientError

# How long a mail that may have gone out gets to show up in the sent mail before it is sent
# again (at most the retry policy's maximum interval).
RESEND_WAIT_SECONDS = 30.0


class OutdatedError(Exception):
    """An approved text is not true any more; the message says why, in fixed words."""


class SideEffects:
    """The effects on the mailbox, each named by the message it is about and its action."""

    def __init__(self, store: Store, gmail: GmailPort) -> None:
        self._store = store
        self._gmail = gmail

    async def change_labels(
        self, message_id: str, action: str, *, add: list[str], remove: list[str]
    ) -> None:
        """Change the labels unless that was recorded. In flight, they are changed again: that
        does no harm in Gmail."""
        key = ids.ledger_key(message_id, action)
        entry = await self._store.ledger_begin(key, "labels")
        if entry.state is LedgerState.DONE:
            return
        await self._gmail.modify_labels(message_id, add, remove)
        await self._store.ledger_complete(key, {"add": add, "remove": remove})

    async def send(
        self,
        message_id: str,
        action: str,
        mail: OutgoingEmail,
        *,
        check: Callable[[], Awaitable[str | None]] | None = None,
    ) -> SentMessage:
        """Send ``mail`` unless the ledger, or Gmail itself, shows that it already went out.
        ``check`` runs before each send; the problem it names is raised as ``OutdatedError``."""
        key = ids.ledger_key(message_id, action)
        entry = await self._store.ledger_begin(key, "send")
        if entry.state is LedgerState.DONE:
            return SentMessage.model_validate(entry.result)
        sent = None
        if entry.state is LedgerState.IN_FLIGHT:
            sent = await self._gmail.find_sent(mail.message_id, thread_id=mail.thread_id)
            if sent is None and not await self._may_resend(key):
                raise TransientError(
                    "an earlier attempt may have sent this mail and it is not in the sent mail "
                    "yet: looking once more before sending it again",
                    retry_after_seconds=RESEND_WAIT_SECONDS,
                )
        if sent is None:
            if check is not None and (problem := await check()) is not None:
                raise OutdatedError(problem)
            sent = await self._gmail.send(mail)
        await self._store.ledger_complete(key, sent.model_dump(mode="json"))
        return sent

    async def _may_resend(self, key: str) -> bool:
        """Whether an earlier attempt already found the mail missing since the last send.

        Each send that may have gone out needs its own second look. The looks and the
        repeated sends are ledger rows, so this holds across crashes and workers.
        """
        number = 0
        while True:
            number += 1
            look = await self._store.ledger_begin(f"{key}:absent:{number}", "absent")
            if look.state is LedgerState.NEW:
                return False
            resend = await self._store.ledger_begin(f"{key}:resend:{number}", "resend")
            if resend.state is LedgerState.NEW:
                return True

    async def sent(self, message_id: str, action: str) -> SentMessage | None:
        """The mail this action sent, or None when none was recorded."""
        entry = await self._store.ledger_get(ids.ledger_key(message_id, action))
        if entry is None or entry.result is None:
            return None
        return SentMessage.model_validate(entry.result)
