"""The dashboard has no login, so it answers only to the host names it is meant to be reached
by. A page on another site that points a name of its own at 127.0.0.1 (DNS rebinding) sends
that other name in the Host header and is refused."""

from __future__ import annotations

import pytest

from assistant.config import Settings
from tests.unit.dashboard.client import make_client


@pytest.mark.parametrize("host", ["localhost", "localhost:8000", "LOCALHOST", "testserver"])
def test_an_allowed_host_is_served(host: str) -> None:
    assert make_client().get("/healthz", headers={"host": host}).status_code == 200


@pytest.mark.parametrize(
    "host",
    ["evil.example", "localhost.evil.example", "evil.example:8000", "", "localhost@evil.example"],
)
@pytest.mark.parametrize("path", ["/", "/emails", "/approvals", "/metrics", "/healthz"])
def test_another_host_is_refused_without_any_content(host: str, path: str) -> None:
    response = make_client().get(path, headers={"host": host})

    assert response.status_code == 400
    assert response.text == "Invalid Host header"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert "content-security-policy" in response.headers


def test_ipv6_and_port_forms_are_understood() -> None:
    client = make_client(dashboard_allowed_hosts="[::1],127.0.0.1")

    assert client.get("/healthz", headers={"host": "[::1]:8000"}).status_code == 200
    assert client.get("/healthz", headers={"host": "127.0.0.1:8000"}).status_code == 200
    assert client.get("/healthz", headers={"host": "[::2]:8000"}).status_code == 400


def test_a_star_allows_every_host() -> None:
    client = make_client(dashboard_allowed_hosts="*")

    assert client.get("/healthz", headers={"host": "anything.example"}).status_code == 200


def test_the_default_covers_local_access_and_the_compose_service_name() -> None:
    hosts = Settings(_env_file=None).dashboard_hosts()  # type: ignore[call-arg]

    assert hosts == frozenset({"localhost", "127.0.0.1", "[::1]", "dashboard"})


def test_an_empty_list_is_refused_at_startup() -> None:
    with pytest.raises(ValueError, match="DASHBOARD_ALLOWED_HOSTS"):
        Settings(_env_file=None, dashboard_allowed_hosts=" , ")  # type: ignore[call-arg]
