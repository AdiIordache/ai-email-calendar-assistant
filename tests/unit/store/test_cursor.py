"""The Gmail history cursor: stored as given, and never moved backwards."""

from __future__ import annotations

import asyncio
import random

import pytest

from assistant.ports import Store

UINT64_MAX = str(2**64 - 1)
INT64_OVERFLOW = str(2**63)


async def test_there_is_no_cursor_before_the_first_poll(store: Store) -> None:
    assert await store.get_cursor() is None


async def test_the_cursor_reads_back_as_written(store: Store) -> None:
    await store.set_cursor("4711")

    assert await store.get_cursor() == "4711"


@pytest.mark.parametrize(
    ("stored", "new", "expected"),
    [
        pytest.param("100", "250", "250", id="larger-number-replaces"),
        pytest.param("250", "100", "250", id="smaller-number-is-ignored"),
        pytest.param("99", "100", "100", id="compared-as-numbers-not-text"),
        pytest.param("100", "100", "100", id="same-number"),
        pytest.param(UINT64_MAX, INT64_OVERFLOW, UINT64_MAX, id="64-bit-smaller-ignored"),
        pytest.param(INT64_OVERFLOW, UINT64_MAX, UINT64_MAX, id="64-bit-larger-replaces"),
        pytest.param("500", "page-token", "page-token", id="text-replaces-number"),
        pytest.param("page-token", "100", "100", id="number-replaces-text"),
        pytest.param("12a", "5", "5", id="almost-numeric-is-text"),
    ],
)
async def test_a_numeric_cursor_never_moves_backwards(
    store: Store, stored: str, new: str, expected: str
) -> None:
    await store.set_cursor(stored)

    await store.set_cursor(new)

    assert await store.get_cursor() == expected


async def test_concurrent_cursor_updates_keep_the_largest(store: Store) -> None:
    values = random.Random(7).sample(range(1, 41), 40)

    await asyncio.gather(*(store.set_cursor(str(v)) for v in values))

    assert await store.get_cursor() == "40"
