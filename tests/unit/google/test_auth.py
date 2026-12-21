"""Google OAuth: scopes, credentials from settings, discovery clients and the consent step."""

from __future__ import annotations

import socket
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

import pytest

from assistant.config import Settings
from assistant.google import auth
from assistant.ports import PermanentError

GMAIL_MODIFY = "https://www.googleapis.com/auth/gmail.modify"
CALENDAR_EVENTS = "https://www.googleapis.com/auth/calendar.events"


def _settings(**overrides: str) -> Settings:
    values = {
        "google_client_id": "test-client-id.apps.googleusercontent.com",
        "google_client_secret": "test-client-secret",
        "google_refresh_token": "test-refresh-token",
    } | overrides
    return Settings(_env_file=None, **values)  # type: ignore[call-arg]


@pytest.fixture
def no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail the test if anything tries to open a connection or resolve a host."""

    def refuse(*args: object, **kwargs: object) -> None:
        raise AssertionError("network access attempted")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket, "getaddrinfo", refuse)


# --------------------------------------------------------------------------- credentials


def test_scopes_are_gmail_modify_and_calendar_events() -> None:
    assert set(auth.SCOPES) == {GMAIL_MODIFY, CALENDAR_EVENTS}
    assert len(auth.SCOPES) == 2


def test_credentials_carry_the_refresh_token_client_and_scopes() -> None:
    credentials = auth.build_credentials(_settings())

    assert credentials.token is None  # fetched on first use from the refresh token
    assert credentials.refresh_token == "test-refresh-token"
    assert credentials.client_id == "test-client-id.apps.googleusercontent.com"
    assert credentials.client_secret == "test-client-secret"
    assert credentials.token_uri == "https://oauth2.googleapis.com/token"
    assert set(credentials.scopes) == {GMAIL_MODIFY, CALENDAR_EVENTS}


@pytest.mark.parametrize(
    ("field_name", "variable"),
    [
        ("google_client_id", "GOOGLE_CLIENT_ID"),
        ("google_client_secret", "GOOGLE_CLIENT_SECRET"),
        ("google_refresh_token", "GOOGLE_REFRESH_TOKEN"),
    ],
)
def test_credentials_name_the_missing_environment_variable(field_name: str, variable: str) -> None:
    with pytest.raises(PermanentError, match=variable):
        auth.build_credentials(_settings(**{field_name: ""}))


def test_whitespace_only_values_count_as_missing() -> None:
    with pytest.raises(PermanentError, match="GOOGLE_REFRESH_TOKEN"):
        auth.build_credentials(_settings(google_refresh_token="   "))


def test_every_missing_variable_is_named_at_once() -> None:
    with pytest.raises(PermanentError) as caught:
        auth.build_credentials(_settings(google_client_id="", google_refresh_token=""))

    assert "GOOGLE_CLIENT_ID" in str(caught.value)
    assert "GOOGLE_REFRESH_TOKEN" in str(caught.value)
    assert "GOOGLE_CLIENT_SECRET" not in str(caught.value)


# --------------------------------------------------------------------------- services


@pytest.mark.usefixtures("no_network")
def test_gmail_service_is_built_from_the_bundled_discovery_document() -> None:
    service = auth.build_gmail_service(_settings())

    request = service.users().getProfile(userId="me")

    assert request.uri.startswith("https://gmail.googleapis.com/gmail/v1/users/me/profile")


@pytest.mark.usefixtures("no_network")
def test_calendar_service_is_built_from_the_bundled_discovery_document() -> None:
    service = auth.build_calendar_service(_settings())

    request = service.events().list(calendarId="primary")

    assert request.uri.startswith("https://www.googleapis.com/calendar/v3/calendars/primary/events")


def test_building_a_service_without_credentials_fails_permanently() -> None:
    with pytest.raises(PermanentError, match="GOOGLE_CLIENT_SECRET"):
        auth.build_gmail_service(_settings(google_client_secret=""))


# --------------------------------------------------------------------------- consent step


@dataclass
class _ObtainedCredentials:
    refresh_token: str | None


@dataclass
class _FakeFlow:
    refresh_token: str | None
    run_kwargs: list[dict[str, Any]] = field(default_factory=list)

    def run_local_server(self, **kwargs: Any) -> _ObtainedCredentials:
        self.run_kwargs.append(kwargs)
        return _ObtainedCredentials(self.refresh_token)


@dataclass
class _FakeFlowFactory:
    flow: _FakeFlow
    calls: list[tuple[dict[str, Any], list[str]]] = field(default_factory=list)

    def __call__(self, client_config: dict[str, Any], scopes: Sequence[str]) -> _FakeFlow:
        self.calls.append((client_config, list(scopes)))
        return self.flow


def test_consent_step_prints_the_refresh_token_line_for_env(
    capsys: pytest.CaptureFixture[str],
) -> None:
    factory = _FakeFlowFactory(_FakeFlow(refresh_token="new-refresh-token"))

    exit_code = auth.main(settings=_settings(google_refresh_token=""), flow_factory=factory)

    assert exit_code == 0
    out = capsys.readouterr().out
    assert "GOOGLE_REFRESH_TOKEN=new-refresh-token" in out.splitlines()


def test_consent_step_reminds_that_the_consent_screen_must_be_in_production(
    capsys: pytest.CaptureFixture[str],
) -> None:
    factory = _FakeFlowFactory(_FakeFlow(refresh_token="new-refresh-token"))

    auth.main(settings=_settings(), flow_factory=factory)

    out = capsys.readouterr().out
    assert "In production" in out
    assert "7 days" in out
    assert out.index("In production") < out.index("GOOGLE_REFRESH_TOKEN=")


def test_consent_step_runs_the_installed_app_loopback_flow_offline() -> None:
    factory = _FakeFlowFactory(_FakeFlow(refresh_token="new-refresh-token"))

    auth.main(settings=_settings(), flow_factory=factory)

    [(client_config, scopes)] = factory.calls
    assert client_config == {
        "installed": {
            "client_id": "test-client-id.apps.googleusercontent.com",
            "client_secret": "test-client-secret",
            "auth_uri": "https://accounts.google.com/o/oauth2/auth",
            "token_uri": "https://oauth2.googleapis.com/token",
            "redirect_uris": ["http://localhost"],
        }
    }
    assert set(scopes) == {GMAIL_MODIFY, CALENDAR_EVENTS}
    assert factory.flow.run_kwargs == [{"port": 0, "access_type": "offline", "prompt": "consent"}]


@pytest.mark.parametrize(
    ("field_name", "variable"),
    [("google_client_id", "GOOGLE_CLIENT_ID"), ("google_client_secret", "GOOGLE_CLIENT_SECRET")],
)
def test_consent_step_fails_without_client_id_or_secret(
    field_name: str, variable: str, capsys: pytest.CaptureFixture[str]
) -> None:
    factory = _FakeFlowFactory(_FakeFlow(refresh_token="new-refresh-token"))

    exit_code = auth.main(settings=_settings(**{field_name: ""}), flow_factory=factory)

    assert exit_code == 1
    assert factory.calls == []
    captured = capsys.readouterr()
    assert variable in captured.err
    assert "GOOGLE_REFRESH_TOKEN=" not in captured.out


def test_consent_step_fails_when_google_returns_no_refresh_token(
    capsys: pytest.CaptureFixture[str],
) -> None:
    factory = _FakeFlowFactory(_FakeFlow(refresh_token=None))

    exit_code = auth.main(settings=_settings(), flow_factory=factory)

    assert exit_code == 1
    captured = capsys.readouterr()
    assert "refresh token" in captured.err.lower()
    assert "GOOGLE_REFRESH_TOKEN=" not in captured.out
