"""Every side effect happens once, whatever a retry finds in the ledger."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import Any

import pytest
from temporalio.exceptions import ApplicationError

from assistant.domain import ids
from assistant.domain.guardrails import apply_guardrails
from assistant.domain.models import (
    NEEDS_REVIEW_LABEL,
    SYS_INBOX,
    SYS_STARRED,
    Action,
    ActionType,
    Email,
    LedgerState,
    OutgoingEmail,
    SentMessage,
    TemplateId,
)
from assistant.ports import PermanentError, TransientError
from assistant.workflows.side_effects import OutdatedError, SideEffects
from tests.builders import make_classification, make_email, make_signals

from .support import MANAGER, MESSAGE_ID, SENDER, World

LABELS = Action(type=ActionType.APPLY_LABELS, add_labels=["TASK"])
Effect = Callable[[], Awaitable[Any]]


async def _template_reply(world: World, email: Email) -> Effect:
    sales = make_classification(primary_label="SALES_OUTREACH")
    decided = await world.env.run(world.activities.decide, email, make_signals(), sales)
    return lambda: world.env.run(
        world.activities.send_template_reply, email, decided.decision, TemplateId.SALES_DECLINE
    )


async def _notification(world: World, email: Email) -> Effect:
    urgent = make_classification(urgent=True)
    decided = await world.env.run(world.activities.decide, email, make_signals(), urgent)
    return lambda: world.env.run(world.activities.notify_manager, email, decided.decision)


SENDS = [
    pytest.param(_template_reply, SENDER, "template_reply", id="template reply"),
    pytest.param(_notification, MANAGER, "notify_manager", id="manager notification"),
]
EachSend = pytest.mark.parametrize(("build", "recipient", "action"), SENDS)
Build = Callable[[World, Email], Awaitable[Effect]]


async def _state(world: World, action: str) -> LedgerState | None:
    entry = await world.store.ledger_get(ids.ledger_key(MESSAGE_ID, action))
    return None if entry is None else entry.state


# --------------------------------------------------------------------------- labels


async def test_labels_are_applied_and_recorded() -> None:
    world = World()
    world.deliver()

    await world.env.run(world.activities.change_labels, MESSAGE_ID, LABELS)

    assert "TASK" in world.gmail.labels_of(MESSAGE_ID)
    assert await _state(world, "apply_labels") is LedgerState.DONE


async def test_recorded_labels_are_not_applied_again() -> None:
    world = World()
    world.deliver()
    await world.env.run(world.activities.change_labels, MESSAGE_ID, LABELS)
    await world.gmail.modify_labels(MESSAGE_ID, [], ["TASK"])  # the manager removes it
    world.gmail.calls.clear()

    await world.env.run(world.activities.change_labels, MESSAGE_ID, LABELS)

    assert world.gmail.calls == []


async def test_labels_in_flight_are_applied_again() -> None:
    world = World()
    world.deliver()
    world.gmail.fail_next("modify_labels", TransientError("503"))
    with pytest.raises(ApplicationError):
        await world.env.run(world.activities.change_labels, MESSAGE_ID, LABELS)
    assert await _state(world, "apply_labels") is LedgerState.IN_FLIGHT

    await world.env.run(world.activities.change_labels, MESSAGE_ID, LABELS)

    assert "TASK" in world.gmail.labels_of(MESSAGE_ID)


async def test_star_and_archive_are_recorded_apart() -> None:
    world = World()
    world.deliver()
    star = Action(type=ActionType.STAR, add_labels=[SYS_STARRED])
    archive = Action(type=ActionType.ARCHIVE, remove_labels=[SYS_INBOX])

    await world.env.run(world.activities.change_labels, MESSAGE_ID, star)
    await world.env.run(world.activities.change_labels, MESSAGE_ID, archive)

    assert world.gmail.labels_of(MESSAGE_ID) == {SYS_STARRED}


async def test_the_review_label_carries_the_configured_prefix() -> None:
    world = World(label_prefix="AI/")
    world.deliver()

    await world.env.run(world.activities.mark_needs_review, MESSAGE_ID)

    assert f"AI/{NEEDS_REVIEW_LABEL}" in world.gmail.labels_of(MESSAGE_ID)


# --------------------------------------------------------------------------- sends


@EachSend
async def test_a_new_send_goes_out_and_is_recorded(
    build: Build, recipient: str, action: str
) -> None:
    world = World()
    effect = await build(world, world.deliver())

    await effect()

    assert [mail.to for mail in world.gmail.sent] == [recipient]
    assert await _state(world, action) is LedgerState.DONE
    assert "find_sent" not in world.gmail.calls


@EachSend
async def test_a_recorded_send_is_not_repeated(build: Build, recipient: str, action: str) -> None:
    world = World()
    effect = await build(world, world.deliver())
    await effect()
    world.gmail.calls.clear()

    await effect()

    assert world.gmail.calls == []


@EachSend
async def test_a_send_whose_answer_was_lost_is_found_and_not_repeated(
    build: Build, recipient: str, action: str
) -> None:
    world = World()
    effect = await build(world, world.deliver())
    world.gmail.fail_after_send(TransientError("timed out"))
    with pytest.raises(ApplicationError):
        await effect()

    await effect()

    assert len(world.gmail.send_keys) == 1
    assert await _state(world, action) is LedgerState.DONE


@EachSend
async def test_a_crash_before_the_send_is_recorded_does_not_repeat_it(
    build: Build, recipient: str, action: str
) -> None:
    world = World()
    effect = await build(world, world.deliver())
    world.store.fail_next_complete = TransientError("database gone")
    with pytest.raises(ApplicationError):
        await effect()

    await effect()

    assert len(world.gmail.send_keys) == 1
    assert await _state(world, action) is LedgerState.DONE


@EachSend
async def test_every_repeated_send_first_waits_for_one_more_look(
    build: Build, recipient: str, action: str
) -> None:
    world = World()
    effect = await build(world, world.deliver())
    world.gmail.fail_next("send", TransientError("503"), times=2)

    outcomes = []
    for _ in range(5):
        before = len(world.gmail.send_keys)
        try:
            await effect()
            outcome = "sent"
        except ApplicationError as error:
            delay = error.next_retry_delay
            outcome = "failed" if delay is None else f"wait {delay.total_seconds():.0f}"
        outcomes.append((outcome, len(world.gmail.send_keys) - before))

    assert outcomes == [("failed", 1), ("wait 30", 0), ("failed", 1), ("wait 30", 0), ("sent", 1)]
    assert [mail.to for mail in world.gmail.sent] == [recipient]


@EachSend
async def test_a_mail_that_shows_up_during_the_wait_is_not_sent_again(
    build: Build, recipient: str, action: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = World()
    effect = await build(world, world.deliver())
    world.gmail.fail_after_send(TransientError("timed out"))
    with pytest.raises(ApplicationError):
        await effect()

    async def not_yet(key: str, *, thread_id: str | None = None) -> None:
        return None

    with monkeypatch.context() as patch:
        patch.setattr(world.gmail, "find_sent", not_yet)
        with pytest.raises(ApplicationError, match="not in the sent mail"):
            await effect()
    await effect()

    assert len(world.gmail.send_keys) == 1


async def test_the_look_for_an_earlier_send_names_the_thread(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without it only the newest sent mail is searched, and an older one would go out again."""
    world = World()
    email = world.deliver()
    effect = await _template_reply(world, email)
    world.gmail.fail_after_send(TransientError("timed out"))
    with pytest.raises(ApplicationError):
        await effect()
    looked_in: list[str | None] = []
    find_sent = world.gmail.find_sent

    async def look(key: str, *, thread_id: str | None = None) -> SentMessage | None:
        looked_in.append(thread_id)
        return await find_sent(key, thread_id=thread_id)

    monkeypatch.setattr(world.gmail, "find_sent", look)
    await effect()

    assert looked_in == [email.thread_id]


async def test_the_check_runs_again_before_a_repeated_send() -> None:
    """What was true at the first attempt, such as a free time, may not be true at the next."""
    world = World()
    mail = OutgoingEmail(to=SENDER, subject="s", body_text="b", message_id="<k@northwind.example>")
    effects = SideEffects(world.store, world.gmail)
    problems = iter([None, "taken"])

    async def check() -> str | None:
        return next(problems)

    world.gmail.fail_next("send", TransientError("503"))
    for _ in range(2):  # the failed send, then the first look
        with pytest.raises(TransientError):
            await effects.send(MESSAGE_ID, "drafted_reply", mail, check=check)
    with pytest.raises(OutdatedError, match="taken"):
        await effects.send(MESSAGE_ID, "drafted_reply", mail, check=check)

    assert world.gmail.sent == []


async def test_the_place_of_an_automatic_reply_is_closed_once_it_went_out() -> None:
    world = World()
    email = world.deliver()

    await (await _template_reply(world, email))()

    entry = await world.store.ledger_get(ids.auto_reply_key(email.thread_id))
    assert entry is not None
    assert entry.state is LedgerState.DONE


async def test_a_refused_send_is_permanent() -> None:
    world = World()
    effect = await _template_reply(world, world.deliver())
    world.gmail.fail_next("send", PermanentError("400"))

    with pytest.raises(ApplicationError) as caught:
        await effect()
    assert caught.value.non_retryable


async def test_an_automatic_reply_is_counted_once_and_before_it_is_sent() -> None:
    """A reply that may have gone out counts, so a lost answer cannot lift the limit."""
    world = World()
    effect = await _template_reply(world, world.deliver())
    world.gmail.fail_after_send(TransientError("timed out"))
    with pytest.raises(ApplicationError):
        await effect()
    since = world.clock() - timedelta(days=1)
    assert await world.store.count_auto_replies(SENDER, since) == 1

    await effect()
    await effect()

    assert await world.store.count_auto_replies(SENDER, since) == 1
    assert len(world.gmail.sent) == 1


async def _decline(world: World, message_id: str, thread_id: str) -> str | None:
    """The send step alone: every plan was made before any of the replies went out."""
    email = world.deliver(message_id=message_id, thread_id=thread_id)
    sales = make_classification(primary_label="SALES_OUTREACH")
    decision = apply_guardrails(sales, make_signals(), recently_auto_replied=False)
    return await world.env.run(
        world.activities.send_template_reply, email, decision, TemplateId.SALES_DECLINE
    )


async def test_mails_handled_together_cannot_exceed_the_daily_limit() -> None:
    world = World(auto_reply_daily_limit=2)

    held = await asyncio.gather(*(_decline(world, f"m{n}", f"t{n}") for n in range(5)))

    assert held.count(None) == len(world.gmail.sent) == 2
    assert held.count("automatic reply limit reached") == 3


async def test_mails_of_one_thread_handled_together_get_one_automatic_reply() -> None:
    world = World()

    held = await asyncio.gather(*(_decline(world, f"m{n}", "thread") for n in range(3)))

    assert held.count(None) == len(world.gmail.sent) == 1
    assert held.count("one automatic reply per thread") == 2


async def test_a_notification_to_the_manager_is_not_an_auto_reply() -> None:
    world = World()
    await (await _notification(world, world.deliver()))()

    yesterday = world.clock() - timedelta(days=1)
    assert await world.store.count_auto_replies(MANAGER, yesterday) == 0
    assert await world.store.count_auto_replies(SENDER, yesterday) == 0


async def test_urgent_notices_stop_at_the_daily_limit_of_the_sender() -> None:
    world = World(notify_daily_limit=2)
    urgent = make_classification(urgent=True)

    async def notify(number: int, sender: str) -> str | None:
        email = make_email(message_id=f"n{number}", thread_id=f"n{number}", from_address=sender)
        decided = await world.env.run(world.activities.decide, email, make_signals(), urgent)
        return await world.env.run(world.activities.notify_manager, email, decided.decision)

    held = await asyncio.gather(*(notify(number, SENDER) for number in range(5)))
    assert held.count(None) == len(world.gmail.sent) == 2
    assert held.count("urgent notice limit reached") == 3
    assert await notify(held.index(None), SENDER) is None  # a repeated step stays allowed
    assert len(world.gmail.sent) == 2

    assert await notify(8, "someone@else.example") is None
    assert await notify(9, "a" * 1001 + "@x.example") == "the sender's address is too long"
    assert len(world.gmail.sent) == 3
