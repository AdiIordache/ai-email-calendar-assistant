"""The settings the worker starts with, refused at the start when a later step would fail."""

from __future__ import annotations

from collections.abc import Iterator

from pydantic import ValidationError

from assistant.config import Settings
from assistant.google.gmail import recipient_address
from assistant.ports import PermanentError

_MAX_POLL_INTERVAL_SECONDS = 24 * 3600
_MAX_APPROVAL_HOURS = 365 * 24
# What to tell a person about the variables that ``logging_setup.weak_secrets`` names.
WEAK_VALUE_HINT = (
    "shorter than 8 characters or the template's own password, so log lines cannot hide it "
    "everywhere; use a longer one outside local use"
)


def load_settings() -> Settings:
    """The settings, or a ``PermanentError`` naming each wrong variable, never its value."""
    try:
        settings = Settings()
    except ValidationError as error:
        raise PermanentError("; ".join(_problems(error))) from None
    if not 1 <= settings.poll_interval_seconds <= _MAX_POLL_INTERVAL_SECONDS:
        raise PermanentError(
            f"POLL_INTERVAL_SECONDS must be between 1 and {_MAX_POLL_INTERVAL_SECONDS}"
        )
    # Without these checks every email would fail instead of the start.
    if not 0 <= settings.approval_reminder_hours <= _MAX_APPROVAL_HOURS:
        raise PermanentError(f"APPROVAL_REMINDER_HOURS must be from 0 to {_MAX_APPROVAL_HOURS}")
    if not 0 < settings.approval_expiry_hours <= _MAX_APPROVAL_HOURS:
        raise PermanentError(f"APPROVAL_EXPIRY_HOURS must be above 0, up to {_MAX_APPROVAL_HOURS}")
    for name in ("gmail_address", "manager_email"):
        address = getattr(settings, name)
        if address and not _is_one_address(address):
            raise PermanentError(f"{name.upper()} must be one plain email address")
    if not 0 <= settings.worker_health_port <= 65535:
        raise PermanentError("WORKER_HEALTH_PORT must be between 0 (any free port) and 65535")
    for name in (
        "google_calendar_id",
        "temporal_address",
        "temporal_namespace",
        "temporal_task_queue",
    ):
        if not getattr(settings, name).strip():
            raise PermanentError(f"{name.upper()} must be set")
    return settings


def _is_one_address(address: str) -> bool:
    """Whether mail can be sent to it, by the rule of the Gmail adapter."""
    try:
        return recipient_address(address) == address
    except PermanentError:
        return False


def _problems(error: ValidationError) -> Iterator[str]:
    for problem in error.errors(include_url=False, include_input=False):
        cause = problem.get("ctx", {}).get("error")
        if isinstance(cause, ValidationError):  # its text would quote the values
            yield from _problems(cause)
            continue
        text = str(cause) if cause is not None else problem["msg"]
        name = str(problem["loc"][0]).upper() if problem["loc"] else ""
        yield text if name in text else f"{name}: {text}"
