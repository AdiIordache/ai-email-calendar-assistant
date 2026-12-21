"""Review of the log redaction: shapes a secret or an address takes inside other text."""

from __future__ import annotations

import json
import logging

import pytest

from assistant.domain.ids import new_approval_token

from .test_logging_setup import Log, _restored_loggers, log

__all__ = ["_restored_loggers", "log"]

TOKEN = "Zk3v9QpLxT7mWc2RbN8sYd4HfJ6aUe1G"
logger = logging.getLogger("assistant.something")


@pytest.mark.parametrize(
    ("text", "secret"),
    [
        (f"approval token {TOKEN}", TOKEN),  # as an approval request holds it
        (f"Key (token)=({TOKEN}) already exists.", TOKEN),  # as PostgreSQL quotes a row
        ("{'access_token': 'zzz99zzz', 'n': 1}", "zzz99zzz"),  # a dict in an error text
        ("client GOCSPX-abcDEF123", "abcDEF123"),  # a Google client secret
        ("https://x.example/?key=AIzaSyA1234567890abcdefghijk", "AIzaSyA"),  # a Google API key
        ("GET /users/sophie.laurent%40fernhill.example/x", "sophie"),  # an address in a URL
    ],
)
def test_a_secret_inside_other_text_never_comes_out(log: Log, text: str, secret: str) -> None:
    logger.error(text)
    logger.error(json.dumps({"event": "x", "error": text, "deep": [{"y": text}]}))
    assert secret not in log.text


def test_approval_tokens_as_they_are_made_never_come_out(log: Log) -> None:
    tokens = [new_approval_token() for _ in range(300)]
    for token in tokens:
        logger.error("request %s is unknown", token)
    assert sum(token in log.text for token in tokens) <= 3  # letters only: once in 230


def test_ids_an_operator_needs_stay_readable(log: Log) -> None:
    ids = [
        "email-18c2f0a1b2c3d4e5",
        "5e9af26116df44715e9af26116df4471",
        "WorkflowAlreadyStartedError",
    ]
    ids += [
        "0d9f3a52-52f0-4d3a-9e58-0a4f6f4f2a11",
        "assistant.worker",
        "poll-inbox-2027-01-11T09:00:00Z",
    ]
    for value in ids:
        logger.error("see %s", value)
    assert all(value in log.text for value in ids)
