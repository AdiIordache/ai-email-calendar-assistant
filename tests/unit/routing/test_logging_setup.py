"""JSON log lines, and nothing private in them: planted secrets must never come out."""

from __future__ import annotations

import io
import json
import logging
from collections.abc import Iterator
from datetime import datetime
from typing import Any

import pytest

from assistant.logging_setup import JsonFormatter, configure_logging
from assistant.ports import PermanentError
from assistant.resilience import CircuitState, TransitionReason
from assistant.workflows.deps import log_transition
from tests.unit.pipeline.support import make_settings

SECRETS = {
    "google_client_secret": "planted-client-secret",
    "google_refresh_token": "planted/refresh+token",
    "anthropic_api_key": "planted-anthropic",
    "openai_api_key": "planted-openai",
    "azure_openai_api_key": "planted-azure",
    "llm_fallback_api_key": "planted-fallback",
    "temporal_api_key": "planted-temporal",
}
DATABASE = "postgresql://assistant:planted-db@db:5432/assistant"


class Log:
    def __init__(self, stream: io.StringIO) -> None:
        self.stream = stream

    @property
    def text(self) -> str:
        return self.stream.getvalue()

    @property
    def lines(self) -> list[dict[str, Any]]:
        return [json.loads(line) for line in self.text.splitlines()]


@pytest.fixture(autouse=True)
def _restored_loggers() -> Iterator[None]:
    """The configuration is of the whole process: no other test may see it."""
    loggers = [logging.getLogger(name) for name in ("", "assistant", "temporalio")]
    before = [(logger, logger.level, list(logger.handlers)) for logger in loggers]
    yield
    for logger, level, handlers in before:
        logger.setLevel(level)
        logger.handlers[:] = handlers


@pytest.fixture
def log() -> Log:
    stream = io.StringIO()
    configure_logging(make_settings(**SECRETS, database_url=DATABASE), stream=stream)
    return Log(stream)


logger = logging.getLogger("assistant.something")


def test_an_event_line_keeps_its_fields_and_gets_the_context(log: Log) -> None:
    logger.info(json.dumps({"event": "classify", "message_id": "m1", "attempt": 2, "error": None}))

    [line] = log.lines
    moment = datetime.fromisoformat(line.pop("timestamp"))
    assert moment.utcoffset() is not None
    assert line == {
        "level": "INFO",
        "logger": "assistant.something",
        "event": "classify",
        "message_id": "m1",
        "attempt": 2,
        "error": None,
    }


def test_an_event_cannot_replace_the_level_or_the_time(log: Log) -> None:
    logger.info(json.dumps({"event": "x", "level": "DEBUG", "timestamp": "never"}))
    assert log.lines[0]["level"] == "INFO"
    assert log.lines[0]["timestamp"] != "never"


def test_plain_text_becomes_a_log_event(log: Log) -> None:
    logger.warning("stopped at %d messages", 500)
    [line] = log.lines
    assert (line["event"], line["message"]) == ("log", "stopped at 500 messages")


def test_the_workflow_id_is_taken_from_temporals_context(log: Log) -> None:
    """Temporal's loggers add their context behind the text; the event must still be read."""
    text = json.dumps({"event": "step_given_up", "message_id": "m1"}) + " ({'attempt': 1})"
    logger.warning(text, extra={"temporal_workflow": {"workflow_id": "email-m1"}})
    logger.info("note", extra={"temporal_activity": {"workflow_id": "poll-inbox"}})
    first, second = log.lines
    assert (first["event"], first["workflow_id"]) == ("step_given_up", "email-m1")
    assert second["workflow_id"] == "poll-inbox"


def test_lines_below_the_level_are_dropped() -> None:
    stream = io.StringIO()
    configure_logging(make_settings(log_level="warning"), stream=stream)
    logger.info("quiet")
    logger.warning("loud")
    assert "quiet" not in stream.getvalue()
    assert "loud" in stream.getvalue()


def test_an_unknown_level_names_the_variable() -> None:
    with pytest.raises(PermanentError, match="LOG_LEVEL"):
        configure_logging(make_settings(log_level="chatty"))


def test_configuring_twice_logs_once(log: Log) -> None:
    configure_logging(make_settings(), stream=log.stream)
    logger.info("once")
    assert len(log.lines) == 1


# --------------------------------------------------------------------------- secrets


@pytest.mark.parametrize("secret", [*SECRETS.values(), "planted-db"])
@pytest.mark.parametrize("shape", ["{}", "key={}!", "https://x.example/?k={}", '{{"a": "{}"}}'])
def test_configured_secrets_never_come_out(log: Log, secret: str, shape: str) -> None:
    text = shape.format(secret)
    logger.error(text)
    logger.error(json.dumps({"event": "x", "error": text, "deep": {"list": [text]}}))
    logger.error(json.dumps({"event": "x", text: 1}))
    try:
        raise ValueError(text)
    except ValueError:
        logger.exception("it failed")
    assert secret not in log.text
    assert len(log.lines) == 4


@pytest.mark.parametrize(
    "token",
    [
        "Bearer abc.DEF-123_456",
        "bearer abc.DEF-123_456",
        "ya29.a0AfH6SMBxyz-123",
        "1//0gAbCdEf-GhIjKl",
        "sk-ant-api03-abcdef",
        "eyJhbGciOi.eyJzdWIi.c2lnbmF0dXJl",
        "refresh_token=abc.DEF-123_456",
        "api_key: abc.DEF-123_456",
        "postgresql://someone:abc.DEF-123_456@db/x",
        "Re: [Assistant approval Zk3v9QpLxT7mWc2RbN8sYd4HfJ6aUe1G] Call",
        "Ref: Zk3v9QpLxT7mWc2RbN8sYd4HfJ6aUe1G",
    ],
)
def test_what_looks_like_a_token_never_comes_out(log: Log, token: str) -> None:
    logger.error("request failed: %s (HTTP 401)", token)
    for part in ("abc.DEF", "a0AfH6", "0gAbCd", "api03", "c2lnbmF0", "Zk3v9Q"):
        assert part not in log.text
    assert "HTTP 401" in log.text


@pytest.mark.parametrize(
    "address",
    ["dana.weber@northwind.example", '"dana weber"@northwind.example', "dána@northwind.example"],
)
def test_the_local_part_of_an_address_never_comes_out(log: Log, address: str) -> None:
    logger.info(json.dumps({"event": "x", "error": f"no mailbox <{address}>, sorry"}))
    [line] = log.lines
    assert line["error"] == "no mailbox <***@northwind.example>, sorry"


def test_mail_content_under_a_known_name_is_removed(log: Log) -> None:
    fields = {
        "subject": "Secret plan",
        "body_text": "text",
        "nested": {"from_address": "a@b.example"},
    }
    logger.info(json.dumps({"event": "x", **fields}))
    [line] = log.lines
    assert line["subject"] == line["body_text"] == line["nested"]["from_address"] == "[removed]"


def test_an_exception_shows_its_types_and_places_but_not_its_text(log: Log) -> None:
    try:
        try:
            raise KeyError("Dear Dana, the secret plan")
        except KeyError as inner:
            raise RuntimeError("Subject: secret plan") from inner
    except RuntimeError:
        logger.exception("step failed")
    [line] = log.lines
    assert line["exception"] == "RuntimeError <- KeyError"
    assert any("test_logging_setup.py" in place for place in line["stack"])
    assert "secret plan" not in log.text


def test_the_text_of_libraries_is_left_out(log: Log) -> None:
    """asyncio, httpx and the SDKs quote exceptions, URLs and request bodies."""
    logging.getLogger("asyncio").error("Task exception: ValueError('Dear Dana')")
    logging.getLogger("openai._base_client").debug("Request options: Dear Dana")
    logging.getLogger("httpx").info("HTTP Request: GET https://x.example/?q=Dana")
    [line] = log.lines
    assert line["logger"] == "asyncio"
    assert "Dana" not in log.text


def test_temporals_own_text_is_kept(log: Log) -> None:
    logging.getLogger("temporalio.worker").info("Beginning worker shutdown")
    assert log.lines[0]["message"] == "Beginning worker shutdown"


def test_a_message_that_cannot_be_formatted_is_still_a_line() -> None:
    record = logging.LogRecord("assistant.x", logging.INFO, "x.py", 1, "%d", ("no number",), None)
    assert json.loads(JsonFormatter([]).format(record))["message"] == "%d"


def test_a_long_line_without_spaces_is_redacted_quickly(log: Log) -> None:
    logger.info("a" * 200_000)
    assert len(log.lines) == 1


# --------------------------------------------------------------------------- circuits


def test_a_circuit_change_is_logged_with_dependency_and_reason(log: Log) -> None:
    log_transition("gmail", CircuitState.CLOSED, CircuitState.OPEN, TransitionReason.THRESHOLD)
    [line] = log.lines
    assert line["event"] == "circuit_changed"
    assert line["dependency"] == "gmail"
    assert (line["old"], line["new"], line["reason"]) == ("closed", "open", "threshold")
    assert line["level"] == "WARNING"


def test_a_circuit_only_a_person_can_close_is_an_error(log: Log) -> None:
    log_transition("llm", CircuitState.CLOSED, CircuitState.OPEN, TransitionReason.ENDPOINT_ERROR)
    assert log.lines[0]["level"] == "ERROR"
