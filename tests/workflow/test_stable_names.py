"""Names that live on outside the code and must never change by accident.

Temporal finds an activity of a waiting run by its name. The ledger and Gmail recognise an
effect that already happened by its key: with another key, a retry after a deployment would
send the mail a second time. So the names are written out here and not taken from the code.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from temporalio import activity
from temporalio.exceptions import ApplicationError

from assistant.domain import ids
from assistant.domain.models import (
    SYS_INBOX,
    SYS_SPAM,
    SYS_STARRED,
    Action,
    ActionType,
    ApprovalStatus,
    Email,
    TemplateId,
)
from assistant.pipeline.decisions import Decided, Drafted
from assistant.pipeline.outgoing import NoticeKind
from assistant.ports import TransientError
from assistant.workflows.manager_answers import MAX_CLARIFICATIONS
from assistant.workflows.poller import PollerActivities
from tests.builders import (
    make_classification,
    make_draft,
    make_meeting,
    make_signals,
    proposed,
    usage,
)

from .support import MANAGER, MESSAGE_ID, World, dmarc_pass

EMAIL_ACTIVITIES = [
    "load_options",
    "fetch_and_analyse",
    "classify",
    "decide",
    "draft",
    "change_labels",
    "mark_needs_review",
    "send_template_reply",
    "notify_manager",
    "prepare_approval",
    "send_approval_request",
    "record_decision",
    "book_event",
    "send_approved_reply",
    "send_notice",
    "write_audit",
]
POLL_ACTIVITIES = [
    "list_new",
    "route_message",
    "give_up_on",
    "record_failure",
    "save_cursor",
    "report_poll",
]
REQUEST = "req-1"
VERIFIED = dmarc_pass("northwind.example")


def test_the_registered_activity_names() -> None:
    def names(activities: list[object]) -> list[str | None]:
        found = [activity._Definition.from_callable(method) for method in activities]  # type: ignore[arg-type]
        return [definition.name for definition in found if definition is not None]

    world = World()

    assert names([*world.activities.all()]) == EMAIL_ACTIVITIES
    assert names([*PollerActivities(world.deps).all()]) == POLL_ACTIVITIES


def _keys(world: World) -> dict[str, str]:
    """The key and the kind of every ledger row."""
    ledger = world.store._ledger  # type: ignore[attr-defined]
    return {key: entry.kind for key, entry in ledger.items()}


def _mail_keys(*actions: str, about: str = MESSAGE_ID) -> list[str]:
    return [ids.outgoing_message_id(about, action, "northwind.example") for action in actions]


async def test_the_keys_of_the_automatic_actions() -> None:
    world = World()
    run, does = world.env.run, world.activities
    email = world.deliver()
    sales = make_classification(primary_label="SALES_OUTREACH", urgent=True)
    decision = (await run(does.decide, email, make_signals(), sales)).decision

    for action in (
        Action(type=ActionType.APPLY_LABELS, add_labels=["TASK"]),
        Action(type=ActionType.STAR, add_labels=[SYS_STARRED]),
        Action(type=ActionType.ARCHIVE, remove_labels=[SYS_INBOX]),
        Action(type=ActionType.MOVE_TO_SPAM, add_labels=[SYS_SPAM]),
    ):
        await run(does.change_labels, MESSAGE_ID, action)
    await run(does.send_template_reply, email, decision, TemplateId.SALES_DECLINE)
    await run(does.notify_manager, email, decision)

    assert _keys(world) == {
        f"{MESSAGE_ID}:apply_labels": "labels",
        f"{MESSAGE_ID}:star": "labels",
        f"{MESSAGE_ID}:archive": "labels",
        f"{MESSAGE_ID}:move_to_spam": "labels",
        f"thread:{MESSAGE_ID}:auto_reply": f"auto_reply:{MESSAGE_ID}",
        f"{MESSAGE_ID}:template_reply": "send",
        f"{MESSAGE_ID}:notify_manager": "send",
    }
    assert world.gmail.send_keys == _mail_keys("template_reply", "notify_manager")


async def test_the_keys_of_the_looks_before_a_repeated_send() -> None:
    world = World()
    email = world.deliver()
    urgent = make_classification(urgent=True)
    decided = await world.env.run(world.activities.decide, email, make_signals(), urgent)
    world.gmail.fail_next("send", TransientError("503"))

    for _ in range(2):  # the failed send, then the first look
        with pytest.raises(ApplicationError):
            await world.env.run(world.activities.notify_manager, email, decided.decision)
    await world.env.run(world.activities.notify_manager, email, decided.decision)

    assert _keys(world) == {
        f"{MESSAGE_ID}:notify_manager": "send",
        f"{MESSAGE_ID}:notify_manager:absent:1": "absent",
        f"{MESSAGE_ID}:notify_manager:resend:1": "resend",
    }


async def _asked(world: World) -> tuple[Email, Decided]:
    """A meeting request in the inbox whose approval request was mailed."""
    run, does = world.env.run, world.activities
    email = world.deliver()
    time = proposed("2027-01-13T10:00", "Wednesday 13 January at 10:00")
    meeting = make_classification(primary_label="MEETING_REQUEST", meeting=make_meeting(time))
    decided = await run(does.decide, email, make_signals(), meeting)
    drafted = Drafted(draft=make_draft(), usage=usage("draft"))
    request = await run(does.prepare_approval, email, decided, drafted, REQUEST)
    await run(does.send_approval_request, request, email, decided)
    return email, decided


async def test_the_keys_of_an_approval() -> None:
    world = World()
    email, decided = await _asked(world)
    run, does = world.env.run, world.activities
    await run(does.record_decision, REQUEST, ApprovalStatus.APPROVED, world.clock())
    await run(does.book_event, REQUEST)
    await run(does.send_approved_reply, REQUEST, email, decided)
    for kind in NoticeKind:
        await run(does.send_notice, REQUEST, email, kind, [])

    mails = [
        "approval_request:req-1",
        "drafted_reply",
        "approval_reminder:req-1",
        "approval_expired:req-1",
        "approval_slot_taken:req-1",
        "approval_offer_outdated:req-1",
        "approval_withdrawn:req-1",
        "approval_not_carried_out:req-1",
    ]
    assert _keys(world) == {
        **{f"{MESSAGE_ID}:{action}": "send" for action in mails},
        f"{MESSAGE_ID}:create_calendar_event": "create_calendar_event",
    }
    assert world.gmail.send_keys == _mail_keys(*mails)


async def test_the_keys_of_a_poll() -> None:
    world = World()
    await _asked(world)
    poller = PollerActivities(world.deps)
    run = world.env.run
    stored = await world.store.get_approval(REQUEST)
    assert stored is not None
    before = set(_keys(world))

    def answer(text: str) -> str:
        thread = str(stored.approval_thread_id)
        return world.gmail.reply_from(MANAGER, thread, text, headers=VERIFIED)

    unclear = [answer(f"hm {number}") for number in range(MAX_CLARIFICATIONS)]
    for reply in unclear:
        await run(poller.route_message, reply)
    await world.store.set_approval_status(
        REQUEST, ApprovalStatus.EXPIRED, world.clock() + timedelta(hours=72)
    )
    late = answer("APPROVE")
    await run(poller.route_message, late)
    new_ids = {"message_id": "", "thread_id": ""}
    failed = world.gmail.deliver(world.gmail.messages[MESSAGE_ID].model_copy(update=new_ids))
    await run(poller.give_up_on, failed)
    await run(poller.give_up_on, failed)
    await run(poller.record_failure, failed, "HTTP 500")

    questions = [f"approval_clarification:{number}:req-1" for number in (1, 2, 3)]
    assert {key: kind for key, kind in _keys(world).items() if key not in before} == {
        **{f"{reply}:route": "route" for reply in [*unclear, late, failed]},
        **{
            f"{MESSAGE_ID}:approval_clarification_for:req-1:{number}": "clarification"
            for number in (1, 2, 3)
        },
        **{f"{MESSAGE_ID}:{action}": "send" for action in questions},
        f"{MESSAGE_ID}:approval_late:req-1": "send",
        f"{failed}:route_stopped:1": "stop",
        f"{failed}:route_stopped:2": "stop",
        f"{failed}:needs_review": "labels",
    }
    assert world.gmail.send_keys[1:] == _mail_keys(*questions, "approval_late:req-1")
