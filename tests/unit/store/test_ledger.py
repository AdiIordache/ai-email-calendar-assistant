"""The side-effect ledger: one NEW per key, IN_FLIGHT until completed, then DONE."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Any

import pytest

from assistant.domain.models import LedgerEntry, LedgerState
from assistant.ports import PermanentError, Store
from tests.unit.store.support import CONCURRENCY

KEY = "msg-1:send_template_reply"
KIND = "send"
RESULT: dict[str, Any] = {
    "gmail_id": "18c2f",
    "attempts": 2,
    "detail": {"ok": True, "ids": ["a", "b"], "size": 2**80, "note": None},
}


async def test_the_first_begin_creates_the_intent(store: Store) -> None:
    entry = await store.ledger_begin(KEY, KIND)

    assert entry == LedgerEntry(key=KEY, kind=KIND, state=LedgerState.NEW, result=None)


async def test_a_begin_before_completion_finds_the_intent_in_flight(store: Store) -> None:
    await store.ledger_begin(KEY, KIND)

    entry = await store.ledger_begin(KEY, KIND)

    assert entry == LedgerEntry(key=KEY, kind=KIND, state=LedgerState.IN_FLIGHT, result=None)


async def test_a_begin_after_completion_returns_the_stored_result(store: Store) -> None:
    await store.ledger_begin(KEY, KIND)
    await store.ledger_complete(KEY, RESULT)

    entry = await store.ledger_begin(KEY, KIND)

    assert entry == LedgerEntry(key=KEY, kind=KIND, state=LedgerState.DONE, result=RESULT)


async def test_get_reports_unknown_in_flight_and_done_keys(store: Store) -> None:
    assert await store.ledger_get(KEY) is None

    await store.ledger_begin(KEY, KIND)
    in_flight = await store.ledger_get(KEY)
    await store.ledger_complete(KEY, RESULT)
    done = await store.ledger_get(KEY)

    assert in_flight == LedgerEntry(key=KEY, kind=KIND, state=LedgerState.IN_FLIGHT)
    assert done == LedgerEntry(key=KEY, kind=KIND, state=LedgerState.DONE, result=RESULT)


async def test_an_empty_result_still_marks_the_entry_done(store: Store) -> None:
    await store.ledger_begin(KEY, KIND)
    await store.ledger_complete(KEY, {})

    assert await store.ledger_get(KEY) == LedgerEntry(
        key=KEY, kind=KIND, state=LedgerState.DONE, result={}
    )


async def test_entries_keep_their_own_kind(store: Store) -> None:
    await store.ledger_begin("msg-1:create_calendar_event", "create_event")
    await store.ledger_begin(KEY, KIND)

    entry = await store.ledger_get("msg-1:create_calendar_event")

    assert entry is not None
    assert entry.kind == "create_event"


async def test_completing_an_unknown_key_is_a_permanent_error(store: Store) -> None:
    with pytest.raises(PermanentError):
        await store.ledger_complete(KEY, RESULT)


async def test_completing_twice_keeps_the_first_result(store: Store) -> None:
    await store.ledger_begin(KEY, KIND)
    await store.ledger_complete(KEY, {"gmail_id": "first"})

    await store.ledger_complete(KEY, {"gmail_id": "second"})

    entry = await store.ledger_get(KEY)
    assert entry is not None
    assert entry.result == {"gmail_id": "first"}


@pytest.mark.parametrize(
    "result",
    [
        pytest.param({"at": datetime(2026, 1, 1, tzinfo=UTC)}, id="datetime"),
        pytest.param({"ids": {"a", "b"}}, id="set"),
        pytest.param({"ratio": 0.25}, id="float"),
        pytest.param({"whole": 1.0}, id="whole-float"),
        pytest.param({"items": [{"deep": (1, 1e23)}]}, id="nested-float"),
        pytest.param({2.5: "x"}, id="float-key"),
        pytest.param({"ratio": float("nan")}, id="nan"),
        pytest.param({"ratio": float("inf")}, id="infinity"),
        pytest.param({("a", "b"): 1}, id="tuple-key"),
        pytest.param({"text": "nul\x00byte"}, id="nul-in-value"),
        pytest.param({"nul\x00key": 1}, id="nul-in-key"),
        pytest.param({"items": ["unpaired \udc80 surrogate"]}, id="unpaired-surrogate"),
    ],
)
async def test_a_result_that_is_not_storable_json_is_a_permanent_error(
    store: Store, result: dict[str, Any]
) -> None:
    await store.ledger_begin(KEY, KIND)

    with pytest.raises(PermanentError):
        await store.ledger_complete(KEY, result)

    entry = await store.ledger_get(KEY)
    assert entry is not None
    assert entry.state is LedgerState.IN_FLIGHT


async def test_results_are_copies_not_shared_objects(store: Store) -> None:
    result: dict[str, Any] = {"ids": ["a"]}
    await store.ledger_begin(KEY, KIND)
    await store.ledger_complete(KEY, result)
    result["ids"].append("changed by caller")
    first = await store.ledger_get(KEY)
    assert first is not None
    assert first.result is not None
    first.result["ids"].append("changed by reader")

    again = await store.ledger_get(KEY)

    assert again is not None
    assert again.result == {"ids": ["a"]}


async def test_exactly_one_of_many_concurrent_begins_is_new(store: Store) -> None:
    entries = await asyncio.gather(*(store.ledger_begin(KEY, KIND) for _ in range(CONCURRENCY)))

    states = [entry.state for entry in entries]
    assert states.count(LedgerState.NEW) == 1
    assert states.count(LedgerState.IN_FLIGHT) == CONCURRENCY - 1


async def test_concurrent_completions_keep_exactly_one_result(store: Store) -> None:
    await store.ledger_begin(KEY, KIND)

    await asyncio.gather(*(store.ledger_complete(KEY, {"n": n}) for n in range(CONCURRENCY)))

    entry = await store.ledger_get(KEY)
    assert entry is not None
    assert entry.state is LedgerState.DONE
    assert entry.result in [{"n": n} for n in range(CONCURRENCY)]


async def test_concurrent_begins_after_completion_all_see_the_result(store: Store) -> None:
    await store.ledger_begin(KEY, KIND)
    await store.ledger_complete(KEY, RESULT)

    entries = await asyncio.gather(*(store.ledger_begin(KEY, KIND) for _ in range(CONCURRENCY)))

    assert all(entry.state is LedgerState.DONE for entry in entries)
    assert all(entry.result == RESULT for entry in entries)


async def test_a_result_that_contains_itself_is_a_permanent_error(store: Store) -> None:
    await store.ledger_begin(KEY, KIND)
    result: dict[str, Any] = {}
    result["self"] = result

    with pytest.raises(PermanentError):
        await store.ledger_complete(KEY, result)
