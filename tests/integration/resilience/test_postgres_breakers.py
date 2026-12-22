"""Rows 16 to 21 and 40 of docs/resilience.md: what only a real PostgreSQL can show.

Two connection pools stand for two worker processes: they share nothing but the database.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator
from datetime import timedelta
from typing import Any
from uuid import uuid4

import psycopg
import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from assistant.ports import TransientError
from assistant.resilience.circuit import CircuitBreaker, CircuitOpenError
from assistant.resilience.rules import (
    BreakerMode,
    BreakerStore,
    CircuitState,
    FailureKind,
    TransitionReason,
)
from assistant.store.breakers import MemoryBreakerStore, PostgresBreakerStore
from assistant.store.migrate import migrate
from assistant.store.postgres import create_pool
from tests.unit.resilience.conftest import memory_force, postgres_force
from tests.unit.resilience.support import (
    POLICY,
    RESET,
    T0,
    THRESHOLD,
    TRIAL_TIMEOUT,
    Dependency,
    FakeClock,
    StoreKit,
    admit,
    fail_times,
    status,
)
from tests.unit.store.support import scratch_schema

pytestmark = pytest.mark.postgres

CALLERS = 50
ROUNDS = 30


@contextlib.asynccontextmanager
async def worker(dsn: str, *, connections: int = 2, **options: Any) -> AsyncIterator[BreakerStore]:
    """A breaker store on a pool of its own, as in a separate worker process."""
    pool = await create_pool(dsn, min_size=connections, max_size=connections)
    try:
        yield PostgresBreakerStore(pool, **options)
    finally:
        await pool.close()


async def test_16_a_circuit_opened_by_one_worker_refuses_calls_in_another(dsn: str) -> None:
    clock, dependency = FakeClock(), Dependency()
    async with worker(dsn) as first, worker(dsn) as second:
        await fail_times(CircuitBreaker("gmail", first, POLICY, clock=clock), THRESHOLD)

        with pytest.raises(CircuitOpenError):
            await CircuitBreaker("gmail", second, POLICY, clock=clock).call(dependency.returning())

        assert dependency.calls == 0
        assert await first.snapshot() == await second.snapshot()


async def test_17_an_open_circuit_survives_a_restart(dsn: str) -> None:
    clock, dependency = FakeClock(), Dependency()
    async with worker(dsn) as before:
        await fail_times(CircuitBreaker("gmail", before, POLICY, clock=clock), THRESHOLD)
        stored = await status(before)

    async with worker(dsn) as after:
        assert await status(after) == stored
        breaker = CircuitBreaker("gmail", after, POLICY, clock=clock)
        clock.advance(20)
        with pytest.raises(CircuitOpenError) as refused:
            await breaker.call(dependency.returning())
        assert refused.value.retry_after_seconds == RESET - 20
        clock.advance(RESET - 20)
        assert await breaker.call(dependency.returning("back")) == "back"
        assert (await status(after)).state is CircuitState.CLOSED


@pytest.mark.parametrize("start", ["period ended", "lease expired", "lease given back"])
async def test_18_exactly_one_of_many_concurrent_callers_is_the_trial(dsn: str, start: str) -> None:
    async with (
        worker(dsn, connections=CALLERS // 2, timeout_seconds=30) as first,
        worker(dsn, connections=CALLERS // 2, timeout_seconds=30) as second,
    ):
        for number in range(ROUNDS):
            name, now = f"round-{number}", T0 + timedelta(seconds=RESET)
            await fail_times(CircuitBreaker(name, first, POLICY, clock=FakeClock()), THRESHOLD)
            if start != "period ended":
                assert (await admit(first, now, name)).is_trial
            if start == "lease expired":
                now += timedelta(seconds=TRIAL_TIMEOUT)
            if start == "lease given back":
                await first.release_trial(name, now=now, trial_started_at=now)

            admissions = await asyncio.gather(
                *(admit([first, second][i % 2], now, name) for i in range(CALLERS))
            )

            admitted = [admission for admission in admissions if admission.admitted]
            assert len(admitted) == 1, f"round {number}"
            assert admitted[0].is_trial
            made = [admission for admission in admissions if admission.transition is not None]
            assert len(made) == (1 if start == "period ended" else 0)


async def test_19_concurrent_failures_open_the_circuit_exactly_once(dsn: str) -> None:
    async with (
        worker(dsn, connections=CALLERS // 2, timeout_seconds=30) as first,
        worker(dsn, connections=CALLERS // 2, timeout_seconds=30) as second,
    ):
        for number in range(ROUNDS):
            name = f"round-{number}"

            transitions = await asyncio.gather(
                *(
                    [first, second][i % 2].record_failure(
                        name, now=T0, policy=POLICY, trial_started_at=None
                    )
                    for i in range(CALLERS)
                )
            )

            made = [transition for transition in transitions if transition is not None]
            assert [transition.reason for transition in made] == [TransitionReason.THRESHOLD]
            current = await status(first, name)
            assert current.state is CircuitState.OPEN
            assert current.consecutive_failures == THRESHOLD  # no lost or extra count


# One operation of a random history. Every result it can report is replayed on both stores.
OPERATION = st.one_of(
    st.tuples(
        st.just("wait"),
        st.sampled_from([-3600.0, -1.0, 0.001, 1.0, 30.0, 59.999, 60.0, 120.0, 601.0, 3600.0]),
    ),
    st.tuples(st.just("admit"), st.none()),
    st.tuples(st.just("success"), st.sampled_from(["ordinary", "trial", "stale trial"])),
    st.tuples(
        st.just("failure"),
        st.tuples(
            st.sampled_from(["ordinary", "trial", "stale trial"]),
            st.sampled_from(FailureKind),
            st.sampled_from([0.0, 0.3, 30.0, 86400.0]),
        ),
    ),
    st.tuples(st.just("release"), st.booleans()),
    st.tuples(st.just("mode"), st.sampled_from(BreakerMode)),
)


async def replay(kit: StoreKit, name: str, history: list[tuple[str, Any]]) -> list[object]:
    """Run the history on one store and return everything it answered."""
    clock, lease, seen = FakeClock(), T0, list[object]()
    store = kit.store
    for operation, value in history:
        now = clock.now
        held = {"ordinary": None, "trial": lease, "stale trial": lease - timedelta(seconds=1)}
        match operation:
            case "wait":
                clock.advance(value)
                continue
            case "admit":
                admission = await store.admit(name, now=now, policy=POLICY)
                lease = admission.trial_started_at or lease
                seen.append(admission)
            case "success":
                seen.append(await store.record_success(name, now=now, trial_started_at=held[value]))
            case "failure":
                caller, kind, wait = value
                seen.append(
                    await store.record_failure(
                        name,
                        now=now,
                        policy=POLICY,
                        trial_started_at=held[caller],
                        kind=kind,
                        wait_seconds=wait,
                        reason="endpoint unavailable: billing",
                    )
                )
            case "release":
                mine = lease if value else lease - timedelta(seconds=1)
                await store.release_trial(name, now=now, trial_started_at=mine)
            case _:
                await kit.force(name, value, now)
        seen.append((await store.snapshot())[name])
    return seen


def test_20_both_stores_answer_every_history_alike(
    integration_schema: Any,
) -> None:
    dsn = integration_schema.dsn()
    with asyncio.Runner() as runner:
        runner.run(migrate(dsn))
        pool = runner.run(create_pool(dsn))
        postgres = StoreKit(PostgresBreakerStore(pool), postgres_force(dsn))

        @settings(max_examples=150, deadline=None, suppress_health_check=[HealthCheck.too_slow])
        @given(history=st.lists(OPERATION, min_size=1, max_size=25))
        def alike(history: list[tuple[str, Any]]) -> None:
            store, name = MemoryBreakerStore(), uuid4().hex
            expected = runner.run(replay(StoreKit(store, memory_force(store)), name, history))
            assert runner.run(replay(postgres, name, history)) == expected

        try:
            alike()
        finally:
            runner.run(pool.close())


async def test_21_the_migration_applies_twice_and_keeps_the_rows() -> None:
    with scratch_schema() as schema:
        dsn = schema.dsn()
        await migrate(dsn)
        async with worker(dsn) as store:
            await fail_times(CircuitBreaker("gmail", store, POLICY, clock=FakeClock()), THRESHOLD)
            stored = await store.snapshot()

            await migrate(dsn)
            async with await psycopg.AsyncConnection.connect(dsn, autocommit=True) as conn:
                await conn.execute(
                    "DELETE FROM schema_migrations WHERE name LIKE '0003%' OR name LIKE '0005%'"
                )
            await migrate(dsn)  # the files themselves run a second time

            assert await store.snapshot() == stored


async def test_40_a_locked_row_fails_open_after_the_statement_timeout(dsn: str) -> None:
    dependency = Dependency()
    async with worker(dsn, timeout_seconds=0.3) as store:
        breaker = CircuitBreaker("gmail", store, POLICY, clock=FakeClock())
        await fail_times(breaker, THRESHOLD)  # open: only failing open can let a call through
        async with await psycopg.AsyncConnection.connect(dsn) as other:
            await other.execute("SELECT * FROM circuit_breakers WHERE name = 'gmail' FOR UPDATE")
            with pytest.raises(TransientError):
                await admit(store, T0)

            async with asyncio.timeout(10):
                assert await breaker.call(dependency.returning("sent")) == "sent"

        with pytest.raises(CircuitOpenError):  # the lock is gone: guarded again
            await breaker.call(dependency.returning())
        assert dependency.calls == 1
