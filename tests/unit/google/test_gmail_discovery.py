"""GmailAdapter over the real googleapiclient Gmail client with googleapiclient's HTTP mock.

No network: the discovery document is the one bundled with the library and every HTTP
response is canned. This checks what the hand-written fake cannot: the URLs, methods and
bodies the real client sends, and the HttpError it raises.
"""

from __future__ import annotations

import base64
import json
from datetime import datetime
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
from googleapiclient.discovery import build
from googleapiclient.http import HttpMockSequence

from assistant.domain.models import Email, NewMessages, OutgoingEmail, SentMessage
from assistant.google.gmail import GmailAdapter
from assistant.ports import TransientError

BASE = "https://gmail.googleapis.com/gmail/v1/users/me"


def _parser(raw: bytes, **meta: Any) -> Email:
    return Email(
        message_id=meta["message_id"],
        thread_id=meta["thread_id"],
        from_address="sender@example.com",
        subject=raw.decode(),
        date=meta["internal_date"],
    )


def _adapter(*responses: tuple[int, dict[str, Any]]) -> tuple[GmailAdapter, HttpMockSequence]:
    http = HttpMockSequence(
        [({"status": str(status)}, json.dumps(body)) for status, body in responses]
    )
    service = build("gmail", "v1", http=http, cache_discovery=False, static_discovery=True)
    return GmailAdapter(service, parser=_parser), http


def _requests(http: HttpMockSequence) -> list[tuple[str, str, dict[str, list[str]]]]:
    """(method, path, query) of each request sent."""
    sent = []
    for uri, method, _body, _headers in http.request_sequence:
        parts = urlsplit(uri)
        sent.append((method, f"{parts.scheme}://{parts.netloc}{parts.path}", parse_qs(parts.query)))
    return sent


async def test_history_listing_and_the_full_sync_fallback_hit_the_right_endpoints() -> None:
    adapter, http = _adapter(
        (404, {"error": {"code": 404, "message": "Requested entity was not found."}}),
        (200, {"emailAddress": "assistant@example.com", "historyId": "900"}),
        (200, {"messages": [{"id": "b", "threadId": "t"}, {"id": "a", "threadId": "t"}]}),
    )

    result = await adapter.list_new_messages("100")

    assert result == NewMessages(message_ids=["a", "b"], cursor="900")
    (m1, history, q1), (m2, profile, _), (m3, messages, q3) = _requests(http)
    assert (m1, history) == ("GET", f"{BASE}/history")
    assert q1["startHistoryId"] == ["100"]
    assert q1["historyTypes"] == ["messageAdded"]
    assert (m2, profile) == ("GET", f"{BASE}/profile")
    assert (m3, messages) == ("GET", f"{BASE}/messages")
    assert q3["q"] == ['newer_than:2d (in:inbox OR (in:sent subject:"Assistant approval"))']
    assert q3["maxResults"] == ["500"]


async def test_a_message_is_fetched_in_raw_format() -> None:
    raw = base64.urlsafe_b64encode(b"Subject: hi\r\n\r\nbody").decode().rstrip("=")
    adapter, http = _adapter(
        (200, {"id": "m1", "threadId": "t1", "internalDate": "1000", "raw": raw}),
    )

    email = await adapter.get_message("m1")

    assert email.subject == "Subject: hi\r\n\r\nbody"
    assert email.date == datetime.fromisoformat("1970-01-01T00:00:01+00:00")
    [(method, path, query)] = _requests(http)
    assert (method, path, query["format"]) == ("GET", f"{BASE}/messages/m1", ["raw"])


async def test_labels_are_created_and_applied_with_json_bodies() -> None:
    adapter, http = _adapter(
        (200, {"labels": [{"id": "INBOX", "name": "INBOX"}]}),
        (200, {"id": "Label_9", "name": "Finance"}),
        (200, {"id": "m1", "labelIds": ["Label_9"]}),
    )

    await adapter.modify_labels("m1", ["Finance"], ["INBOX"])

    (_, list_path, _), (create, create_path, _), (modify, modify_path, _) = _requests(http)
    assert list_path == f"{BASE}/labels"
    assert (create, create_path) == ("POST", f"{BASE}/labels")
    assert (modify, modify_path) == ("POST", f"{BASE}/messages/m1/modify")
    bodies = [json.loads(body) for _, _, body, _ in http.request_sequence[1:]]
    assert bodies[0]["name"] == "Finance"
    assert bodies[1] == {"addLabelIds": ["Label_9"], "removeLabelIds": ["INBOX"]}


async def test_send_posts_the_raw_message_and_thread() -> None:
    adapter, http = _adapter((200, {"id": "s1", "threadId": "t1", "labelIds": ["SENT"]}))
    mail = OutgoingEmail(
        to="bob@example.com",
        subject="Re: hello",
        body_text="Thanks.",
        message_id="<reply-1@assistant.example.com>",
        thread_id="t1",
    )

    sent = await adapter.send(mail)

    assert sent == SentMessage(message_id="s1", thread_id="t1")
    [(method, path, _)] = _requests(http)
    assert (method, path) == ("POST", f"{BASE}/messages/send")
    body = json.loads(http.request_sequence[0][2])
    assert body["threadId"] == "t1"
    assert b"Message-ID: <reply-1@assistant.example.com>" in base64.urlsafe_b64decode(body["raw"])


async def test_find_sent_sends_the_search_with_spam_and_trash() -> None:
    adapter, http = _adapter((200, {"resultSizeEstimate": 0}))

    assert await adapter.find_sent("<reply-1@assistant.example.com>") is None

    [(_, path, query)] = _requests(http)
    assert path == f"{BASE}/messages"
    assert query["q"] == ["rfc822msgid:reply-1@assistant.example.com"]
    assert query["maxResults"] == ["1"]
    assert query["includeSpamTrash"] == ["true"]


@pytest.mark.parametrize("status", [429, 503])
async def test_the_real_client_errors_are_mapped_and_not_retried(status: int) -> None:
    adapter, http = _adapter((status, {"error": {"code": status, "message": "slow down"}}))

    with pytest.raises(TransientError):
        await adapter.get_profile_address()
    assert len(http.request_sequence) == 1  # retries belong to the workflow, not the client
