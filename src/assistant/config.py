"""Configuration. Everything comes from environment variables (see .env.example)."""

from __future__ import annotations

import re
from collections.abc import Iterator
from datetime import time
from enum import StrEnum
from functools import lru_cache
from math import inf
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import (
    BaseModel,
    Field,
    ValidationError,
    ValidationInfo,
    field_validator,
    model_validator,
)
from pydantic_settings import BaseSettings, SettingsConfigDict

# The shortest and longest meeting the assistant books, in minutes: for the default length
# here and for a length an email states (scheduling.times).
MIN_MEETING_MINUTES = 5
MAX_MEETING_MINUTES = 480

# Longest time a retry, circuit or call setting may name, and the most attempts: far beyond any
# use, and small enough for every calculation with them (dates, and the workflow engine's fields).
_MAX_SECONDS = 30 * 24 * 3600
_MAX_ATTEMPTS = 1_000_000

# A name as a Host header has it, without the port.
_HOST_NAME = re.compile(r"[a-z0-9._-]+|\[[0-9a-f:.]+\]")


class SendMode(StrEnum):
    """Whether a kind of reply goes out by itself, after the manager's approval, or never."""

    AUTO = "auto"
    APPROVAL = "approval"
    OFF = "off"


class LLMProvider(StrEnum):
    ANTHROPIC = "anthropic"
    OPENAI = "openai"
    AZURE_OPENAI = "azure_openai"
    BRIDGE = "bridge"  # development only: a person types the answers


class PolicyConfig(BaseModel):
    """The part of the configuration the pure policy and guardrail code needs."""

    sales_decline_mode: SendMode = SendMode.AUTO
    auto_reply_mode: SendMode = SendMode.AUTO  # acknowledgements and thank-yous
    require_approval_for_all_sends: bool = False
    label_prefix: str = ""


class SchedulingConfig(BaseModel):
    """The part of the configuration the slot search needs, checked when it is built."""

    timezone: str = "Europe/Berlin"
    working_hours_start: time = time(9, 0)
    working_hours_end: time = time(17, 0)
    working_days: list[int] = Field(default_factory=lambda: [0, 1, 2, 3, 4])  # Monday = 0
    default_meeting_minutes: int = 30
    buffer_minutes: int = 0  # kept free before and after every event
    alternatives: int = 3  # how many other times to offer when no proposed one is free
    search_days: int = 10  # how many days are searched for them

    @model_validator(mode="after")
    def _check(self) -> SchedulingConfig:
        """Reject values that would silently produce wrong or double bookings."""
        try:
            ZoneInfo(self.timezone)
        except (ZoneInfoNotFoundError, ValueError) as error:
            raise ValueError(
                f"MANAGER_TIMEZONE is not a known time zone: {self.timezone!r}"
            ) from error
        if self.working_hours_end <= self.working_hours_start:
            raise ValueError("WORKING_HOURS_END must be later than WORKING_HOURS_START")
        if not self.working_days or any(day not in range(7) for day in self.working_days):
            raise ValueError("WORKING_DAYS must be a non-empty list of days 0 (Monday) to 6")
        if not MIN_MEETING_MINUTES <= self.default_meeting_minutes <= MAX_MEETING_MINUTES:
            raise ValueError(
                "DEFAULT_MEETING_MINUTES must be between "
                f"{MIN_MEETING_MINUTES} and {MAX_MEETING_MINUTES}"
            )
        if not 0 <= self.buffer_minutes <= 240:
            raise ValueError("MEETING_BUFFER_MINUTES must be between 0 and 240")
        if not 0 <= self.alternatives <= 10:
            raise ValueError("MEETING_ALTERNATIVES must be between 0 and 10")
        if not 1 <= self.search_days <= 60:
            raise ValueError("MEETING_SEARCH_DAYS must be between 1 and 60")
        return self


class Settings(BaseSettings):
    """Every environment variable the code reads, under its own name in lower case.

    What only a running worker needs is checked where the worker starts
    (``assistant.worker.settings.load_settings``), so other commands run with a partial ``.env``.
    """

    model_config = SettingsConfigDict(env_file=".env", extra="ignore", case_sensitive=False)

    # Google account
    gmail_address: str = ""
    google_client_id: str = ""
    google_client_secret: str = ""
    google_refresh_token: str = ""
    google_calendar_id: str = "primary"

    # Manager
    manager_email: str = ""  # defaults to gmail_address
    manager_name: str = "the manager"
    manager_timezone: str = "Europe/Berlin"
    working_hours_start: time = time(9, 0)
    working_hours_end: time = time(17, 0)
    working_days: str = "0,1,2,3,4"
    default_meeting_minutes: int = 30
    meeting_buffer_minutes: int = 0
    meeting_alternatives: int = 3
    meeting_search_days: int = 10
    internal_domains: str = ""  # comma-separated

    # Model
    llm_provider: LLMProvider = LLMProvider.ANTHROPIC
    llm_model: str = ""
    anthropic_api_key: str = ""
    openai_api_key: str = ""
    openai_base_url: str = ""
    azure_openai_endpoint: str = ""
    azure_openai_api_key: str = ""
    azure_openai_api_version: str = ""  # empty = v1 endpoint
    # Development only: allows LLM_PROVIDER=bridge (answers supplied by hand through a table).
    llm_allow_dev_bridge: bool = False
    llm_max_spend_usd: float = 5.0  # read by the eval runner only
    llm_timeout_seconds: int = 60

    # Model failover (optional): a second provider or endpoint used when the first is down
    llm_fallback_provider: str = ""  # empty = no failover; else one of LLMProvider
    llm_fallback_model: str = ""
    llm_fallback_api_key: str = ""  # empty = the fallback provider's usual key variable
    llm_fallback_endpoint: str = ""  # empty = the fallback provider's usual endpoint variable

    # Resilience: activity retries (exponential backoff) and the circuit breakers
    retry_initial_seconds: float = 2.0
    retry_backoff_coefficient: float = 2.0
    retry_max_interval_seconds: float = 300.0
    retry_max_attempts: int = 30  # safety cap; the time budget below is the real limit
    retry_budget_seconds: float = 3600.0  # per step, granted twice; then NeedsReview
    circuit_failure_threshold: int = 5
    circuit_failure_window_seconds: float = 600.0  # failures older than this do not count
    circuit_reset_seconds: float = 60.0  # first open period; doubles on each failed trial
    circuit_reset_max_seconds: float = 900.0
    circuit_endpoint_error_reset_seconds: float = 900.0  # rejected key, missing model, no quota

    # Policy
    sales_decline_mode: SendMode = SendMode.AUTO
    auto_reply_mode: SendMode = SendMode.AUTO
    require_approval_for_all_sends: bool = False
    auto_reply_daily_limit: int = Field(default=10, ge=1)  # per sender, in any 24 hours
    notify_daily_limit: int = Field(default=10, ge=1)  # urgent notices, counted the same way
    label_prefix: str = ""

    # Approval
    approval_reminder_hours: float = 24
    approval_expiry_hours: float = 72

    # Runtime
    poll_interval_seconds: int = 30
    # How far back mail is listed when Gmail no longer knows the stored position in the inbox.
    full_sync_days: int = Field(default=7, ge=1, le=30)
    database_url: str = "postgresql://assistant:assistant@localhost:5432/assistant"
    temporal_address: str = "localhost:7233"
    temporal_namespace: str = "email-assistant"
    temporal_api_key: str = ""
    temporal_task_queue: str = "assistant"
    temporal_ui_url: str = "http://localhost:8080"
    dashboard_port: int = 8000  # used by docker-compose.yml only: the port on the host
    # Host names the dashboard answers to (it has no login): local access, and the compose
    # service name for a metrics scraper. "*" allows any host.
    dashboard_allowed_hosts: str = "localhost,127.0.0.1,[::1],dashboard"
    worker_health_port: int = 9464
    # The optional MCP server (it has no login). Host names without ports, as for the dashboard.
    mcp_host: str = "127.0.0.1"  # the address it listens on
    mcp_port: int = Field(default=8765, ge=1, le=65535)
    mcp_allowed_hosts: str = "localhost,127.0.0.1,[::1]"
    log_level: str = "INFO"

    @field_validator("gmail_address", "manager_email")
    @classmethod
    def _lower(cls, value: str) -> str:
        return value.strip().lower()

    @field_validator(
        "retry_initial_seconds",
        "retry_max_interval_seconds",
        "retry_budget_seconds",
        "circuit_failure_window_seconds",
        "circuit_reset_seconds",
        "circuit_reset_max_seconds",
        "circuit_endpoint_error_reset_seconds",
        "llm_timeout_seconds",
        "retry_max_attempts",
    )
    @classmethod
    def _not_absurd(cls, value: float, info: ValidationInfo) -> float:
        """Only the upper limit; the other rules are checked where the values are used."""
        limit = _MAX_ATTEMPTS if info.field_name == "retry_max_attempts" else _MAX_SECONDS
        if value > limit and value != inf:  # infinity is refused there, with the other rules
            raise ValueError(f"{str(info.field_name).upper()} must be at most {limit}")
        return value

    @field_validator("internal_domains")
    @classmethod
    def _domains(cls, value: str) -> str:
        """``example.com`` and ``@example.com`` mean the same; an address is a mistake."""
        domains = [d.strip().lower().removeprefix("@") for d in value.split(",")]
        domains = [d for d in domains if d]
        if any("@" in d or any(ch.isspace() for ch in d) for d in domains):
            raise ValueError(
                "INTERNAL_DOMAINS takes domains such as example.com, separated by commas"
            )
        return ",".join(domains)

    @field_validator("llm_timeout_seconds")
    @classmethod
    def _positive_timeout(cls, value: int) -> int:
        if value <= 0:
            raise ValueError("LLM_TIMEOUT_SECONDS must be greater than 0")
        return value

    @field_validator("working_hours_start", "working_hours_end", mode="before")
    @classmethod
    def _clock_time(cls, value: object, info: ValidationInfo) -> object:
        if not isinstance(value, str):
            return value
        try:
            return time.fromisoformat(value.strip())
        except ValueError:
            name = str(info.field_name).upper()
            raise ValueError(f"{name} must be a time such as 09:00") from None

    @field_validator("llm_fallback_provider")
    @classmethod
    def _known_fallback(cls, value: str) -> str:
        name = value.strip().lower()
        choices = [p.value for p in LLMProvider if p is not LLMProvider.BRIDGE]
        if name and name not in [*choices, LLMProvider.BRIDGE.value]:
            raise ValueError(f"LLM_FALLBACK_PROVIDER must be one of {', '.join(choices)}")
        return name

    @property
    def manager_address(self) -> str:
        return self.manager_email or self.gmail_address

    @property
    def manager_is_inbox(self) -> bool:
        """The manager answers from the monitored inbox, so replies are mail it sent itself."""
        return self.manager_address == self.gmail_address

    @property
    def internal_domain_list(self) -> list[str]:
        return [d.strip().lower() for d in self.internal_domains.split(",") if d.strip()]

    def fallback_llm(self) -> Settings | None:
        """Settings for the failover model client, or None when no failover is configured.

        The copy differs only in the model fields, so the same client factory builds both.
        ``ValueError`` for the development bridge.
        """
        name = self.llm_fallback_provider.strip().lower()
        if not name:
            return None
        provider = LLMProvider(name)
        if provider is LLMProvider.BRIDGE:
            raise ValueError("LLM_FALLBACK_PROVIDER cannot be the development bridge")
        update: dict[str, object] = {
            "llm_provider": provider,
            "llm_model": self.llm_fallback_model,
            "llm_fallback_provider": "",
        }
        key, endpoint = self.llm_fallback_api_key, self.llm_fallback_endpoint
        if provider is LLMProvider.ANTHROPIC and key:
            update["anthropic_api_key"] = key
        if provider is LLMProvider.OPENAI:
            if key:
                update["openai_api_key"] = key
            if endpoint:
                update["openai_base_url"] = endpoint
        if provider is LLMProvider.AZURE_OPENAI:
            if key:
                update["azure_openai_api_key"] = key
            if endpoint:
                update["azure_openai_endpoint"] = endpoint
        return self.model_copy(update=update)

    def _working_day_list(self) -> list[int]:
        try:
            return [int(d) for d in self.working_days.split(",") if d.strip()]
        except ValueError as error:
            raise ValueError(
                "WORKING_DAYS must be a comma-separated list of days 0 to 6"
            ) from error

    @model_validator(mode="after")
    def _check_scheduling(self) -> Settings:
        """Fail at startup, not at the first meeting request."""
        self.scheduling()
        return self

    @model_validator(mode="after")
    def _check_dashboard_hosts(self) -> Settings:
        if not self.dashboard_hosts():
            raise ValueError("DASHBOARD_ALLOWED_HOSTS must name at least one host (or *)")
        return self

    @model_validator(mode="after")
    def _check_mcp_server(self) -> Settings:
        if not self.mcp_host.strip():
            raise ValueError("MCP_HOST must be an address to listen on")
        if not self.mcp_hosts() or not all(map(_HOST_NAME.fullmatch, self.mcp_hosts())):
            raise ValueError(
                "MCP_ALLOWED_HOSTS must be host names without scheme and port, an IPv6 address in "
                "brackets (there is no *)"
            )
        return self

    def dashboard_hosts(self) -> frozenset[str]:
        """The Host names the dashboard answers to, lower case, without ports."""
        return _host_names(self.dashboard_allowed_hosts)

    def mcp_hosts(self) -> frozenset[str]:
        """The Host names the MCP server answers to, lower case, without ports."""
        return _host_names(self.mcp_allowed_hosts)

    def policy(self) -> PolicyConfig:
        return PolicyConfig(
            sales_decline_mode=self.sales_decline_mode,
            auto_reply_mode=self.auto_reply_mode,
            require_approval_for_all_sends=self.require_approval_for_all_sends,
            label_prefix=self.label_prefix,
        )

    def scheduling(self) -> SchedulingConfig:
        return SchedulingConfig(
            timezone=self.manager_timezone,
            working_hours_start=self.working_hours_start,
            working_hours_end=self.working_hours_end,
            working_days=self._working_day_list(),
            default_meeting_minutes=self.default_meeting_minutes,
            buffer_minutes=self.meeting_buffer_minutes,
            alternatives=self.meeting_alternatives,
            search_days=self.meeting_search_days,
        )


def _host_names(value: str) -> frozenset[str]:
    names = (name.strip().lower() for name in value.split(","))
    return frozenset(name for name in names if name)


@lru_cache
def get_settings() -> Settings:
    return Settings()


def setting_problems(error: ValidationError) -> Iterator[str]:
    """What is wrong with the settings, by variable, never with a value."""
    for problem in error.errors(include_url=False, include_input=False):
        cause = problem.get("ctx", {}).get("error")
        if isinstance(cause, ValidationError):  # its text would quote the values
            yield from setting_problems(cause)
            continue
        text = str(cause) if cause is not None else problem["msg"]
        name = str(problem["loc"][0]).upper() if problem["loc"] else ""
        yield text if name in text else f"{name}: {text}"
