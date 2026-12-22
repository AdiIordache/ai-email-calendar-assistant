"""Promises of ``docker-compose.yml`` that a small edit could break without anybody noticing.

Read as text: the YAML parser is not a dependency, and CI runs ``docker compose config``.
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).parents[2]
COMPOSE = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
LONG_RUNNING = ("postgresql", "temporal", "temporal-ui", "worker", "dashboard")


def _service(name: str) -> str:
    services = COMPOSE.split("\nservices:\n", 1)[1]
    match = re.search(rf"^  {name}:\n((?:    .*\n|\n)+)", services, re.MULTILINE)
    assert match, f"no service {name}"
    return match[1]


def _published() -> list[str]:
    return re.findall(r'^      - "([^"]*:\d+)"$', COMPOSE, re.MULTILINE)


def test_every_published_port_is_bound_to_localhost() -> None:
    assert len(_published()) == 3
    assert all(port.startswith("127.0.0.1:") for port in _published())
    assert COMPOSE.count("ports:") == 3


def test_every_long_running_service_has_a_health_check_and_restarts() -> None:
    for name in LONG_RUNNING:
        assert "healthcheck:" in _service(name), name
        assert "restart: unless-stopped" in _service(name), name


def test_the_worker_can_be_scaled() -> None:
    assert "container_name" not in COMPOSE
    assert "ports:" not in _service("worker")


def test_the_worker_gets_longer_to_stop_than_it_needs() -> None:
    """The steps get ``GRACEFUL_STOP``; a request to Google that runs even then is waited for."""
    from assistant.ports import GOOGLE_CALL_TIMEOUT_SECONDS
    from assistant.worker.process import GRACEFUL_STOP

    period = re.search(r"stop_grace_period: (\d+)s", _service("worker"))
    assert period
    needed = GRACEFUL_STOP.total_seconds() + GOOGLE_CALL_TIMEOUT_SECONDS
    assert int(period[1]) >= needed + 10  # and the rest: connections, the metrics endpoint


def test_every_image_is_pinned_to_an_exact_version() -> None:
    # An image may carry an anchor (&name) for a second service that points to it (*name).
    found = re.findall(r"^ +image: (?:&\S+ )?([^\s*]\S*)$", COMPOSE, re.MULTILINE)
    images = set(found) - {"email-assistant:local"}
    assert len(images) == 4
    assert all(re.search(r":\d+\.\d+", image) for image in images), images


def test_no_password_has_a_fallback_in_the_compose_file() -> None:
    assert re.findall(r"PASSWORD:-", COMPOSE) == []


def test_only_the_worker_gets_the_whole_env_file() -> None:
    """The dashboard has no login and needs no Google or model credential."""
    assert COMPOSE.count("env_file:") == 1
    assert "env_file:" in _service("worker")


def test_the_image_and_the_checkout_use_the_same_python() -> None:
    version = (ROOT / ".python-version").read_text(encoding="utf-8").strip()
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert re.fullmatch(r"3\.12\.\d+", version)
    assert set(re.findall(r"^FROM python:(\S+?)-slim", dockerfile, re.MULTILINE)) == {version}


def test_the_namespace_job_gets_the_configured_retention() -> None:
    line = "TEMPORAL_RETENTION_DAYS: ${TEMPORAL_RETENTION_DAYS:-30}"
    assert line in _service("temporal-namespace")
