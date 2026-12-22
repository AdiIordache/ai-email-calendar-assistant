"""The activities that read and decide, and how every activity reports errors."""

from __future__ import annotations

import json
import logging
from dataclasses import replace
from datetime import timedelta

import pytest
from temporalio.exceptions import ApplicationError

from assistant.domain.models import ActionType, DraftPurpose, Link, PrimaryLabel, TemplateId
from assistant.pipeline import BODY_CUT_MARKER
from assistant.ports import (
    ContentRefusedError,
    EndpointUnavailableError,
    NotFoundError,
    PermanentError,
    TransientError,
)
from assistant.resilience import CircuitOpenError
from tests.unit.pipeline.support import (
    make_classification,
    make_draft,
    make_email,
    make_meeting,
    make_signals,
)

from .support import MESSAGE_ID, SENDER, RoleLLM, World, dmarc_pass

# --------------------------------------------------------------------------- run options


async def test_the_options_of_a_run_come_from_the_settings() -> None:
    world = World(
        retry_initial_seconds=3,
        retry_max_interval_seconds=100,
        retry_budget_seconds=1800,
        llm_timeout_seconds=40,
        approval_reminder_hours=5,
    )

    options = await world.env.run(world.activities.load_options)

    assert options.retry.initial_interval == timedelta(seconds=3)
    assert options.retry.maximum_interval == timedelta(seconds=100)
    assert options.retry.non_retryable_error_types == ["PermanentError"]
    assert options.budget == timedelta(minutes=30)
    assert options.io_timeout == timedelta(seconds=150)
    # One Gmail read (60 s), the primary and the fallback endpoint (40 s each), a margin.
    assert options.model_timeout == timedelta(seconds=60 + 2 * 40 + 30)
    assert options.model_heartbeat is None
    assert options.reminder_after == timedelta(hours=5)


async def test_the_development_bridge_gets_a_long_timeout_with_heartbeats() -> None:
    world = World(llm_provider="bridge")

    options = await world.env.run(world.activities.load_options)

    assert options.model_timeout > timedelta(minutes=30)
    assert options.model_heartbeat == timedelta(minutes=2)


# --------------------------------------------------------------------------- fetch


async def test_signals_are_computed_on_the_full_email_and_the_copy_is_trimmed() -> None:
    world = World()
    links = [Link(url=f"https://fernhill.example/{n}") for n in range(80)]
    links += [Link(url=f"http://198.51.100.{n}/login") for n in range(20)]
    world.deliver(body_text="x" * 30_000, links=links)

    fetched = await world.env.run(world.activities.fetch_and_analyse, MESSAGE_ID)

    assert fetched is not None
    assert len(fetched.signals.suspicious_links) == 20
    assert len(fetched.email.links) < 80
    assert fetched.email.body_text.endswith(BODY_CUT_MARKER)


async def test_a_message_deleted_after_it_was_listed_is_reported_as_gone() -> None:
    world = World()

    assert await world.env.run(world.activities.fetch_and_analyse, "gone") is None
    assert await world.env.run(world.activities.classify, "gone", make_signals()) is None


# --------------------------------------------------------------------------- classify, draft


async def test_classification_reads_the_full_email_again() -> None:
    llm = RoleLLM(make_classification())
    world = World(llm=llm)
    world.deliver(body_text="a" * 21_000 + " please sign by Friday")

    classified = await world.env.run(world.activities.classify, MESSAGE_ID, make_signals())

    assert classified is not None
    assert classified.classification.primary_label is PrimaryLabel.TASK
    assert BODY_CUT_MARKER not in llm.requests[0].user


async def test_the_decision_respects_the_daily_limit_of_automatic_replies() -> None:
    world = World(auto_reply_daily_limit=2)
    sales = make_classification(primary_label="SALES_OUTREACH")

    async def held_back() -> list[str]:
        decided = await world.env.run(world.activities.decide, make_email(), make_signals(), sales)
        assert ("rate_limited" in decided.decision.block_reasons) == bool(decided.held_back)
        return decided.held_back

    now = world.clock()
    await world.store.reserve_auto_reply(
        "one", SENDER, now - timedelta(hours=23), since=now, limit=1
    )
    await world.store.reserve_auto_reply("two", "someone@else.example", now, since=now, limit=1)
    assert await held_back() == []
    await world.store.reserve_auto_reply("three", SENDER, now, since=now, limit=1)
    assert await held_back() == ["automatic reply limit reached"]
    world.clock.advance(hours=1, seconds=1)  # type: ignore[attr-defined]
    assert await held_back() == []


async def test_a_thread_that_got_an_automatic_reply_gets_no_other() -> None:
    world = World()
    sales = make_classification(primary_label="SALES_OUTREACH")
    run, activities = world.env.run, world.activities
    first = world.deliver(message_id="one", thread_id="thread")
    decided = await run(activities.decide, first, make_signals(), sales)
    template = TemplateId.SALES_DECLINE
    assert await run(activities.send_template_reply, first, decided.decision, template) is None
    world.clock.advance(days=400)  # type: ignore[attr-defined]

    later = world.deliver(message_id="two", thread_id="thread")
    held = await run(activities.decide, later, make_signals(), sales)

    assert held.held_back == ["one automatic reply per thread"]
    assert ActionType.SEND_TEMPLATE_REPLY not in [a.type for a in held.plan.actions]
    again = await run(activities.decide, first, make_signals(), sales)
    assert again.held_back == []  # its own reply does not count against a repeated step


async def test_a_sender_the_store_cannot_look_up_gets_no_automatic_reply() -> None:
    world = World()
    email = make_email(from_address=f"{'a' * 1100}@fernhill.example")
    sales = make_classification(primary_label="SALES_OUTREACH")

    decided = await world.env.run(world.activities.decide, email, make_signals(), sales)

    types = [action.type for action in decided.plan.actions]
    assert types == [ActionType.APPLY_LABELS, ActionType.ARCHIVE]
    assert decided.held_back == ["the sender's address is too long"]


@pytest.mark.parametrize("body", ["", " \n\t", "\u200b\u2060"])
async def test_an_empty_draft_is_refused_at_once(body: str) -> None:
    world = World(llm=RoleLLM(draft=make_draft(body=body)))
    decided = await world.env.run(
        world.activities.decide, make_email(), make_signals(), make_classification(urgent=True)
    )

    with pytest.raises(ApplicationError, match="empty") as caught:
        await world.env.run(
            world.activities.draft,
            make_email(),
            decided.decision,
            DraftPurpose.URGENT_ACK,
            None,
        )
    assert caught.value.type == "PermanentError"
    assert caught.value.non_retryable


async def test_a_date_out_of_range_fails_for_good() -> None:
    world = World(llm=RoleLLM(make_classification()))
    world.deliver(date="9999-12-31T23:00:00-05:00")

    with pytest.raises(ApplicationError, match="out of range") as caught:
        await world.env.run(world.activities.classify, MESSAGE_ID, make_signals())
    assert caught.value.type == "PermanentError"


# --------------------------------------------------------------------------- error mapping


@pytest.mark.parametrize(
    ("error", "type_", "non_retryable", "delay"),
    [
        (PermanentError("bad request"), "PermanentError", True, None),
        (NotFoundError("gone"), "PermanentError", True, None),
        (ContentRefusedError("refused"), "ContentRefused", True, None),
        (TransientError("503"), "Transient", False, None),
        (TransientError("429", retry_after_seconds=40), "Transient", False, 45),
        (CircuitOpenError("calendar", 20.0), "CircuitOpen", False, 25),
        (EndpointUnavailableError("key rejected"), "EndpointUnavailable", False, None),
        (TransientError("429", retry_after_seconds=3600), "Transient", False, 300),
        (ValueError("secret body text"), "Transient", False, None),
        (TimeoutError(), "Transient", False, None),
    ],
)
async def test_errors_become_application_errors(
    error: Exception, type_: str, non_retryable: bool, delay: float | None
) -> None:
    world = World()
    world.activities = type(world.activities)(replace(world.deps, jitter=lambda: 5.0))
    world.calendar.fail_next("list_events", error)
    meeting = make_classification(primary_label="MEETING_REQUEST", meeting=make_meeting())

    with pytest.raises(ApplicationError) as caught:
        await world.env.run(world.activities.decide, make_email(), make_signals(), meeting)

    raised = caught.value
    assert (raised.type, raised.non_retryable) == (type_, non_retryable)
    assert raised.next_retry_delay == (None if delay is None else timedelta(seconds=delay))
    assert raised.__cause__ is None  # nothing of the original travels into history
    assert "secret body text" not in str(raised)


async def test_a_refused_call_still_names_the_failure_that_opened_the_circuit() -> None:
    llm = RoleLLM(make_classification())
    world = World(llm=llm)
    world.deliver()
    beats: list[tuple[object, ...]] = []
    world.env.on_heartbeat = lambda *details: beats.append(details)

    llm.fail_next("classify", EndpointUnavailableError("the API key was rejected"))
    with pytest.raises(ApplicationError):
        await world.env.run(world.activities.classify, MESSAGE_ID, make_signals())
    world.env.info = replace(world.env.info, heartbeat_details=beats[-1], attempt=2)

    llm.fail_next("classify", CircuitOpenError("llm", 200.0))
    with pytest.raises(ApplicationError, match="API key was rejected") as caught:
        await world.env.run(world.activities.classify, MESSAGE_ID, make_signals())
    assert caught.value.type == "CircuitOpen"
    assert beats == [beats[0]] * 2  # recorded again, for the attempt after this one


async def test_each_activity_logs_one_json_line_without_email_content(
    caplog: pytest.LogCaptureFixture,
) -> None:
    world = World()
    world.deliver(headers=dmarc_pass())

    with caplog.at_level(logging.INFO, logger="assistant.workflows.activities"):
        await world.env.run(world.activities.fetch_and_analyse, MESSAGE_ID)

    [record] = caplog.records
    line = json.loads(record.getMessage())
    assert line["event"] == "fetch_and_analyse"
    assert (line["message_id"], line["outcome"]) == (MESSAGE_ID, "ok")
    assert line["duration_ms"] >= 0
    assert SENDER not in record.getMessage()
    assert "pilot" not in record.getMessage()


def test_every_activity_is_registered_with_the_worker() -> None:
    activities = World().activities
    defined = {
        name
        for name in vars(type(activities))
        if hasattr(getattr(activities, name), "__temporal_activity_definition")
    }

    assert {method.__name__ for method in activities.all()} == defined
