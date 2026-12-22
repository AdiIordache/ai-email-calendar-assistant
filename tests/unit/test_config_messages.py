"""Settings a first-time user gets wrong are normalised or refused with a usable message."""

import pytest
from pydantic import ValidationError

from assistant.config import Settings


def _settings(**values: object) -> Settings:
    return Settings(_env_file=None, **values)  # type: ignore[call-arg]


@pytest.mark.parametrize(
    ("written", "domains"),
    [
        ("example.com", ["example.com"]),
        ("@example.com", ["example.com"]),
        (" @Example.COM , corp.example.org ", ["example.com", "corp.example.org"]),
        ("", []),
        (" , ", []),
    ],
)
def test_internal_domains_are_read_with_or_without_the_at_sign(
    written: str, domains: list[str]
) -> None:
    assert _settings(internal_domains=written).internal_domain_list == domains


@pytest.mark.parametrize("written", ["jane@example.com", "example com", "a@b@example.com"])
def test_an_address_or_a_broken_domain_is_refused(written: str) -> None:
    with pytest.raises(ValidationError, match="INTERNAL_DOMAINS takes domains such as"):
        _settings(internal_domains=written)


@pytest.mark.parametrize("seconds", [0, -5])
def test_a_model_timeout_must_be_positive(seconds: int) -> None:
    with pytest.raises(ValidationError, match="LLM_TIMEOUT_SECONDS must be greater than 0"):
        _settings(llm_timeout_seconds=seconds)


@pytest.mark.parametrize("name", ["working_hours_start", "working_hours_end"])
def test_a_working_hour_that_is_not_a_time_names_the_format(name: str) -> None:
    with pytest.raises(ValidationError, match=f"{name.upper()} must be a time such as"):
        _settings(**{name: "nine"})


def test_working_hours_still_read_normal_times() -> None:
    settings = _settings(working_hours_start="08:30", working_hours_end="17:00:00")

    assert (settings.working_hours_start.hour, settings.working_hours_start.minute) == (8, 30)
    assert settings.working_hours_end.hour == 17


def test_an_unknown_fallback_provider_lists_the_choices() -> None:
    with pytest.raises(
        ValidationError,
        match="LLM_FALLBACK_PROVIDER must be one of anthropic, openai, azure_openai",
    ):
        _settings(llm_fallback_provider="foo")
