"""What a full sync leaves out, and whether it says so exactly."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from assistant.google.gmail import GmailAdapter

from .test_gmail import FakeGmailService, RecordingParser

SINCE = datetime(2026, 12, 14, 9, 30, tzinfo=UTC)


def _page(*ids: str, token: str | None = None) -> dict[str, Any]:
    return {"messages": [{"id": i} for i in ids], **({"nextPageToken": token} if token else {})}


def _service(*pages: dict[str, Any]) -> FakeGmailService:
    service = FakeGmailService()
    service.respond("getProfile", {"historyId": "900"})
    service.respond("messages.list", *pages)
    return service


async def test_a_token_that_leads_to_an_empty_page_is_no_cut() -> None:
    adapter = GmailAdapter(
        _service(_page("m2", "m1", token="p2"), {}), parser=RecordingParser(), full_sync_max=2
    )

    found = await adapter.list_messages_since(SINCE)

    assert (found.message_ids, found.truncated) == (["m1", "m2"], False)


async def test_a_message_listed_twice_does_not_push_out_the_oldest() -> None:
    """New mail during the listing can move a message from one page to the next."""
    adapter = GmailAdapter(
        _service(_page("m3", "m2", token="p2"), _page("m2", "m1")),
        parser=RecordingParser(),
        full_sync_max=3,
    )

    found = await adapter.list_messages_since(SINCE)

    assert (found.message_ids, found.truncated) == (["m1", "m2", "m3"], False)


@pytest.mark.parametrize("token", [None, "more"])
async def test_one_message_over_the_cap_is_a_cut(token: str | None) -> None:
    adapter = GmailAdapter(
        _service(_page("m3", "m2", "m1", token=token)), parser=RecordingParser(), full_sync_max=2
    )

    found = await adapter.list_messages_since(SINCE)

    assert (found.message_ids, found.truncated) == (["m2", "m3"], True)
