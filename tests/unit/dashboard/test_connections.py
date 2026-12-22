"""The "Connections" table of the overview: the circuit breakers as the store has them."""

from __future__ import annotations

import asyncio
from datetime import timedelta

import pytest
from bs4 import BeautifulSoup
from fastapi.testclient import TestClient

import assistant.dashboard.app as dashboard_app
from assistant.dashboard.app import create_app
from assistant.ports import PermanentError, TransientError
from assistant.resilience.rules import BreakerMode, BreakerPolicy, BreakerStatus, FailureKind
from assistant.store.breakers import MemoryBreakerStore
from assistant.store.memory import MemoryStore
from tests.unit.dashboard.client import html
from tests.unit.dashboard.pages import body_rows, find, text
from tests.unit.monitoring.builders import NOW, FixedClock, settings

POLICY = BreakerPolicy(
    failure_threshold=1,
    failure_window_seconds=600,
    reset_seconds=60,
    reset_max_seconds=900,
    endpoint_error_reset_seconds=900,
    trial_timeout_seconds=120,
)
NAMES = ["gmail", "calendar", "llm", "llm_fallback"]


class BrokenBreakers(MemoryBreakerStore):
    def __init__(self, error: Exception | None) -> None:
        super().__init__()
        self.error = error

    async def snapshot(self) -> dict[str, BreakerStatus]:
        if self.error is None:
            await asyncio.Event().wait()  # never answers
        assert self.error is not None
        raise self.error


def overview(breakers: MemoryBreakerStore | None) -> BeautifulSoup:
    app = create_app(MemoryStore(), settings(), clock=FixedClock(), breakers=breakers)
    response = TestClient(app).get("/")
    assert response.status_code == 200
    return html(response)


def rows(breakers: MemoryBreakerStore) -> dict[str, list[str]]:
    table = find(overview(breakers), "#connections")
    return {row[0]: row[1:] for row in body_rows(table)}


async def fail(
    store: MemoryBreakerStore,
    name: str,
    kind: FailureKind = FailureKind.TRANSIENT,
    reason: str = "",
) -> None:
    await store.record_failure(
        name, now=NOW, policy=POLICY, trial_started_at=None, kind=kind, reason=reason or None
    )


def test_without_a_breaker_store_there_is_no_table() -> None:
    page = overview(None)

    assert page.select_one("#connections") is None
    assert "Connections" not in text(page)


def test_unused_breakers_are_closed() -> None:
    shown = rows(MemoryBreakerStore())

    assert list(shown) == NAMES
    assert all(row == ["closed", "-", "-", "-"] for row in shown.values())


def test_an_open_circuit_shows_since_when_why_and_when_it_is_tried_again() -> None:
    store = MemoryBreakerStore()
    asyncio.run(
        fail(store, "gmail", FailureKind.ENDPOINT_ERROR, "endpoint unavailable: authentication")
    )

    shown = rows(store)

    assert shown["gmail"] == [
        "open",
        "2026-03-02 10:00 CET",
        "endpoint unavailable: authentication",
        "2026-03-02 10:15 CET",
    ]
    assert shown["llm"][0] == "closed"


def test_a_half_open_circuit_says_that_a_trial_is_due() -> None:
    store = MemoryBreakerStore()

    async def trial() -> None:
        await fail(store, "llm")
        assert (await store.admit("llm", now=NOW + timedelta(seconds=60), policy=POLICY)).is_trial

    asyncio.run(trial())

    assert rows(store)["llm"] == ["half open", "2026-03-02 10:00 CET", "1 failure", "trial call"]


@pytest.mark.parametrize(
    ("mode", "expected"),
    [(BreakerMode.FORCED_OPEN, "forced open"), (BreakerMode.FORCED_CLOSED, "forced closed")],
)
def test_an_operators_override_is_shown_instead_of_the_stored_state(
    mode: BreakerMode, expected: str
) -> None:
    store = MemoryBreakerStore()
    asyncio.run(fail(store, "calendar"))
    store.set_mode("calendar", mode, now=NOW)

    assert rows(store)["calendar"] == [expected, "-", "set by an operator", "-"]


def test_a_breaker_the_dashboard_does_not_know_is_listed_and_escaped() -> None:
    store = MemoryBreakerStore()
    asyncio.run(fail(store, "<b>x</b>", FailureKind.ENDPOINT_ERROR, "<script>x</script>"))

    page = overview(store)

    assert find(page, "#connections").select("b, script") == []
    assert rows(store)["<b>x</b>"][2] == "<script>x</script>"


@pytest.mark.parametrize(
    "error", [TransientError("down"), PermanentError("no table"), RuntimeError("bug")]
)
def test_a_failed_read_shows_unknown_and_the_rest_of_the_page(error: Exception) -> None:
    store = BrokenBreakers(error)

    shown = rows(store)

    assert list(shown) == NAMES
    assert all(row == ["unknown", "-", "-", "-"] for row in shown.values())
    assert "Newest emails" in text(overview(store))


def test_a_read_that_never_ends_shows_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(dashboard_app, "_BREAKERS_TIMEOUT_SECONDS", 0.01)

    assert rows(BrokenBreakers(None))["gmail"][0] == "unknown"
