"""Log redaction: the shapes a secret or an address takes inside other text."""

from __future__ import annotations

import io
import json
import logging
from urllib.parse import quote

import pytest

from assistant.domain.approval import approval_subject, token_line
from assistant.domain.ids import new_approval_token
from assistant.logging_setup import configure_logging, weak_secrets
from tests.builders import make_settings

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


@pytest.mark.parametrize("token", [TOKEN, "a" * 32, "-" * 32, "_9" * 16])
@pytest.mark.parametrize("original", ["", "Contract", "[a] b] c", "\r\nBcc: x", "ä" * 900])
def test_the_token_never_comes_out_of_the_subject_of_a_request(
    log: Log, token: str, original: str
) -> None:
    """``logging_setup`` has its own pattern for how the subject starts. A token of one kind of
    letter has no shape of its own, so only that pattern can hide it."""
    subject = approval_subject(token, original)
    for text in (subject, f"Re: {subject}", subject.upper(), f"Fwd: {subject!r}"):
        logger.error(text)
        logger.error(json.dumps({"event": "x", "error": text}))
    assert token.casefold() not in log.text.casefold()


def test_the_token_never_comes_out_of_the_line_in_the_body_of_a_request(log: Log) -> None:
    logger.error("the mail ends with %s", token_line("a" * 32))
    assert "a" * 32 not in log.text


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


def _written(stream: io.StringIO, **event: object) -> dict[str, object]:
    logger.warning(json.dumps({"event": "x", **event}))
    line: dict[str, object] = json.loads(stream.getvalue().splitlines()[-1])
    return line


@pytest.mark.usefixtures("_restored_loggers")
@pytest.mark.parametrize("password", ["manager", "s3cret7", "assistant", "temporal"])
def test_a_weak_password_does_not_blank_ordinary_words(
    password: str,
) -> None:
    """Shorter than 8 characters, or a password the repository's own template publishes."""
    url = f"postgresql://worker:{password}@db:5432/x"
    settings = make_settings(database_url=url, openai_api_key="abc")
    stream = io.StringIO()
    configure_logging(settings, stream=stream)

    text = f"sent by the {password}'s own address, abc"
    line = _written(stream, task_queue=password, reason=text)
    assert (line["task_queue"], line["reason"]) == (password, text)

    line = _written(
        stream,
        api_key="abc",
        openai_api_key="abc",
        password=password,
        error=f"cannot open {url} or password={password} host=db",
    )
    del line["logger"]  # it holds the word "assistant"
    assert "abc" not in str(line)
    assert password not in str(line)
    assert weak_secrets(settings) == ["DATABASE_URL", "OPENAI_API_KEY"]


@pytest.mark.usefixtures("_restored_loggers")
@pytest.mark.parametrize("password", ["eightchr", "correcthorse", "a/b@c:dé-9"])
def test_a_longer_secret_is_hidden_everywhere(password: str) -> None:
    settings = make_settings(database_url=f"host=db user=w password={password}")
    stream = io.StringIO()
    configure_logging(settings, stream=stream)
    _written(stream, note=f"the {password}, {quote(password, safe='')}", url=f"p://u:{password}@h")
    assert password not in stream.getvalue()
    assert quote(password, safe="") not in stream.getvalue()
    assert weak_secrets(settings) == []


def test_a_short_password_with_separators_is_hidden_in_its_url(log: Log) -> None:
    logger.error("no answer from postgresql://worker:p/w@1@db:5432/x")
    assert "p/w" not in log.text
    assert "w@1" not in log.text
