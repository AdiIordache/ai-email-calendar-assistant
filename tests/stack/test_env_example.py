"""``.env.example`` is the only list of settings a new user sees, so it must be the real one."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from assistant.config import Settings

ROOT = Path(__file__).parents[2]
TEMPLATE = ROOT / ".env.example"
COMPOSE = ROOT / "docker-compose.yml"
# Read by the cloud deployment (deploy/gcp), not by the application or the compose file.
CLOUD = {"GCP_PROJECT_ID", "GCP_REGION", "GCP_ZONE", "GCP_MACHINE_TYPE", "ALERT_EMAIL"}
# A setting that compose fixes for its containers is listed commented out: "# NAME=value".
_LINE = re.compile(r"^(?P<comment># ?)?(?P<name>[A-Z][A-Z0-9_]*)=(?P<value>.*)$", re.MULTILINE)


def _lines() -> list[tuple[str, str, bool]]:
    found = _LINE.finditer(TEMPLATE.read_text(encoding="utf-8"))
    return [(match["name"], match["value"], match["comment"] is None) for match in found]


def _settings_names() -> set[str]:
    return {name.upper() for name in Settings.model_fields}


def _compose_names() -> set[str]:
    return set(re.findall(r"\$\{([A-Z][A-Z0-9_]*)", COMPOSE.read_text(encoding="utf-8")))


def test_every_setting_has_a_line() -> None:
    assert _settings_names() - {name for name, _, _ in _lines()} == set()


def test_every_variable_of_the_compose_file_has_a_line() -> None:
    assert _compose_names() - {name for name, _, _ in _lines()} == set()


def test_every_line_names_a_variable_that_something_reads() -> None:
    readers = _settings_names() | _compose_names() | CLOUD
    assert {name for name, _, _ in _lines()} - readers == set()


def test_no_variable_is_listed_twice() -> None:
    names = [name for name, _, _ in _lines()]
    assert sorted(names) == sorted(set(names))


def test_the_untouched_template_means_the_defaults_of_the_code(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name in _settings_names():
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)
    template = Settings(_env_file=TEMPLATE).model_dump()
    defaults = Settings(_env_file=None).model_dump()
    assert template == defaults


def test_the_template_holds_no_credential() -> None:
    """Only the bundled database's local default passwords may have a value."""
    secret = re.compile(r"(KEY|SECRET|TOKEN|PASSWORD)$")
    filled = {name for name, value, _ in _lines() if secret.search(name) and value}
    assert filled == {"POSTGRES_PASSWORD", "APP_DB_PASSWORD"}
