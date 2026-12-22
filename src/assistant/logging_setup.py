"""JSON log lines on stdout, with nothing private in them.

The code logs events as ``logger.info(json.dumps({"event": ..., ...}))``. The formatter here
adds the time, level, logger and workflow id, and is the last line of defence: known secret
values, anything shaped like a token, and the local part of every address are replaced. The
text of an exception, and any text a library writes, may quote an email, so neither is
logged: an exception shows its types and places only.
"""

from __future__ import annotations

import json
import logging
import re
import sys
import traceback
from collections.abc import Iterable
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TextIO
from urllib.parse import quote, unquote, urlsplit

import psycopg
from psycopg.conninfo import conninfo_to_dict

from assistant.config import Settings
from assistant.ports import PermanentError

_HIDDEN = "[redacted]"
_REMOVED = "[removed]"
# The settings that hold a secret, by the end of their name.
_SECRET_FIELD = re.compile(r"(?:_key|_secret|_token)$")
# Names under which an event would carry a secret itself, whatever it looks like.
_SECRET_NAME = re.compile(r"(?i)(?:api_?key|secret|password|_token)$")
# Hiding a secret wherever it occurs only works when it is no ordinary word: a short one, or
# one .env.example publishes, would blank "assistant" or "manager" in every line.
_SHORTEST_HIDDEN = 8
_PUBLISHED = frozenset({"assistant", "temporal"})
# What to tell a person about the variables that ``weak_secrets`` names.
WEAK_VALUE_HINT = (
    "shorter than 8 characters or the template's own password, so log lines cannot hide it "
    "everywhere; use a longer one outside local use"
)
# Names under which no event may carry a value: mail content and people.
_PRIVATE_NAMES = frozenset(
    {"subject", "body", "body_text", "draft", "draft_body", "draft_subject", "summary"}
    | {"from", "from_address", "from_name", "sender", "to", "cc", "reply_to", "token"}
)
# Loggers whose plain text is fixed words and ids; psycopg.pool says why it cannot connect.
_TRUSTED_TEXT = ("assistant", "temporalio", "psycopg.pool")
_MAX_CAUSES = 10  # of one exception: a chain can be very long
_WORD_START = r"(?<![A-Za-z0-9])"
_TOKENS = [
    (re.compile(pattern), replacement)
    for pattern, replacement in (
        (r"(?i)\b(bearer|basic)\s+[^\s\"',;]+", rf"\1 {_HIDDEN}"),
        (r"(?i)((?:api[_-]?key|token|secret|password))([\"')]?\s*[=:]\s*[\"'(]?)[^\s\"',;&)]+",
         rf"\1\2{_HIDDEN}"),
        (r"(://[^\s/:@]*:)[^\s]{1,300}@", rf"\1{_HIDDEN}@"),  # may hold "/" or "@" itself
        (rf"{_WORD_START}(?:ya29\.|1//|sk-|GOCSPX-|AIza)[\w./~+-]{{4,}}", _HIDDEN),
        (rf"{_WORD_START}eyJ[\w-]+\.[\w-]+\.[\w-]*", _HIDDEN),
        # An approval token by itself: 32 characters (domain.ids), not one kind of letter only.
        (r"(?<![\w-])(?=[\w-]*[a-z])(?=[\w-]*[A-Z])(?=[\w-]*[\d_-])[\w-]{32}(?![\w-])", _HIDDEN),
        (r"(?i)(\[assistant approval )[^\]\s]+", rf"\1{_HIDDEN}"),
        (r"(\bRef: )[\w-]{16,}", rf"\1{_HIDDEN}"),
    )
]  # fmt: skip
# Characters that end an address that is not in quotes.
_BREAKS = r"\s<>\"'(),:;@\[\]"
# Starts only where a word starts, so a long text without an "@" is read once.
_ADDRESS = re.compile(rf"(?:\"[^\"@]{{1,200}}\"|(?<![^{_BREAKS}])[^{_BREAKS}]+)(?:@|%40)(?=[\w.-])")


def configure_logging(settings: Settings, *, stream: TextIO | None = None) -> None:
    """Send every log record to ``stream`` (stdout) as one JSON line.

    LOG_LEVEL applies to this application. Libraries log from WARNING on, whatever it says:
    at DEBUG the model SDKs write whole prompts.
    """
    level = logging.getLevelNamesMapping().get(settings.log_level.strip().upper())
    if level is None:
        raise PermanentError(f"LOG_LEVEL is not a log level: {settings.log_level!r}")
    handler = logging.StreamHandler(stream or sys.stdout)
    handler.setFormatter(JsonFormatter(secret_values(settings)))
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(logging.WARNING)
    logging.getLogger("assistant").setLevel(level)
    logging.getLogger("temporalio").setLevel(max(level, logging.INFO))


def secret_values(settings: Settings) -> set[str]:
    """Every secret to hide wherever it occurs, also as it looks inside a URL. Weak ones are
    hidden only where the text says what they are: in a URL, behind a name."""
    held = _secrets_held(settings).values()
    values = {value for secrets in held for value in secrets if not _is_weak(value)}
    return values | {quote(value, safe="") for value in values}


def weak_secrets(settings: Settings) -> list[str]:
    """The variables whose secret is too short or too well known to be hidden in free text."""
    held = _secrets_held(settings).items()
    return sorted(name.upper() for name, secrets in held if any(map(_is_weak, secrets)))


def _is_weak(secret: str) -> bool:
    return len(secret) < _SHORTEST_HIDDEN or secret in _PUBLISHED


def _secrets_held(settings: Settings) -> dict[str, set[str]]:
    held = {
        name: {str(getattr(settings, name)).strip()}
        for name in type(settings).model_fields
        if _SECRET_FIELD.search(name)
    }
    held["database_url"] = _database_passwords(settings.database_url)
    return {name: secrets - {""} for name, secrets in held.items()}


def _database_passwords(url: str) -> set[str]:
    """The password as the driver reads it, in any form of the setting, and as a URL has it."""
    found: set[str] = set()
    with suppress(psycopg.ProgrammingError):  # reported when the pool is opened
        found.add(str(conninfo_to_dict(url).get("password") or ""))
    try:
        written = urlsplit(url).password or ""
    except ValueError:
        raise PermanentError("DATABASE_URL is not a valid URL") from None
    return found | {written, unquote(written)}


class JsonFormatter(logging.Formatter):
    """One record as one JSON object, redacted."""

    def __init__(self, secrets: Iterable[str]) -> None:
        super().__init__()
        longest_first = sorted(secrets, key=len, reverse=True)
        self._secrets = re.compile("|".join(map(re.escape, longest_first)) or r"(?!)")

    def format(self, record: logging.LogRecord) -> str:
        fields = self._fields(record)
        level = record.levelname
        if fields["event"] == "circuit_breaker":  # as ``workflows.deps`` writes it
            fields |= {"event": "circuit_changed", "dependency": fields.pop("breaker", None)}
            if fields.get("reason") == "endpoint_error":  # a person must act
                level = "ERROR"
        for context in ("temporal_workflow", "temporal_activity"):
            details = getattr(record, context, None)
            if isinstance(details, dict) and "workflow_id" in details:
                fields.setdefault("workflow_id", details["workflow_id"])
        if record.exc_info and record.exc_info[1] is not None:
            fields |= _exception(record.exc_info[1])
        line = {
            "timestamp": datetime.fromtimestamp(record.created, UTC).isoformat(),
            "level": level,
            "logger": record.name,
        }
        return json.dumps({**self._clean(fields), **line}, ensure_ascii=False)

    def _fields(self, record: logging.LogRecord) -> dict[str, Any]:
        """The event the code logged, or the plain text as an event of its own."""
        if not record.name.startswith(_TRUSTED_TEXT):
            place = f"{record.module}:{record.lineno}"
            return {"event": "log", "message": f"[library text left out] {place}"}
        try:
            text = record.getMessage()
        except (TypeError, ValueError):  # arguments that do not fit the format
            text = str(record.msg)
        if text.startswith("{"):
            try:
                # Temporal's loggers add their context behind the text.
                event, _ = json.JSONDecoder().raw_decode(text)
            except ValueError:
                event = None
            if isinstance(event, dict) and isinstance(event.get("event"), str):
                return event
        return {"event": "log", "message": text}

    def _clean(self, value: Any) -> Any:
        match value:
            case str():
                return self.redact(value)
            case dict():
                return {
                    self.redact(str(name)): self._clean_field(str(name), item)
                    for name, item in value.items()
                }
            case list():
                return [self._clean(item) for item in value]
            case _:
                return value

    def _clean_field(self, name: str, value: Any) -> Any:
        if value is not None and name.lower() in _PRIVATE_NAMES:
            return _REMOVED
        if isinstance(value, str) and _SECRET_NAME.search(name):
            return _HIDDEN
        return self._clean(value)

    def redact(self, text: str) -> str:
        """``text`` without known secrets, anything shaped like one, and the names in addresses."""
        text = self._secrets.sub(_HIDDEN, text)
        for pattern, replacement in _TOKENS:
            text = pattern.sub(replacement, text)
        return _ADDRESS.sub("***@", text)


def _exception(error: BaseException) -> dict[str, Any]:
    """The types of the error and its causes, and where the first one was raised."""
    types: list[str] = []
    cause: BaseException | None = error
    while cause is not None and len(types) < _MAX_CAUSES:
        types.append(type(cause).__name__)
        cause = cause.__cause__ or (None if cause.__suppress_context__ else cause.__context__)
    frames = traceback.extract_tb(error.__traceback__)
    stack = [f"{Path(frame.filename).name}:{frame.lineno} {frame.name}" for frame in frames]
    return {"exception": " <- ".join(types), "stack": stack}
