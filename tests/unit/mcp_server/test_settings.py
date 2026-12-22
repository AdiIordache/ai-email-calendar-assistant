"""The settings of the MCP server: their defaults, and the values that are refused."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from tests.builders import make_settings


def test_by_default_only_this_machine_reaches_the_server() -> None:
    settings = make_settings()
    assert (settings.mcp_host, settings.mcp_port) == ("127.0.0.1", 8765)
    assert settings.mcp_hosts() == {"localhost", "127.0.0.1", "[::1]"}


def test_host_names_are_read_like_those_of_the_dashboard() -> None:
    settings = make_settings(mcp_allowed_hosts=" Tools.Example , localhost,, ")
    assert settings.mcp_hosts() == {"tools.example", "localhost"}


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("mcp_port", 0),
        ("mcp_port", 65536),
        ("mcp_host", " "),  # would mean every address of the machine
        ("mcp_allowed_hosts", " , "),
        ("mcp_allowed_hosts", "localhost,*"),  # would switch the check off
        # No Host header ever matches these, so every request would be refused without a reason.
        ("mcp_allowed_hosts", "http://localhost"),
        ("mcp_allowed_hosts", "localhost:8765"),
        ("mcp_allowed_hosts", "*.example"),
        ("mcp_allowed_hosts", "::1"),
        ("mcp_allowed_hosts", "localhost 127.0.0.1"),
    ],
)
def test_a_value_that_cannot_work_is_refused_by_name(name: str, value: object) -> None:
    with pytest.raises(ValidationError, match=rf"(?i){name}"):
        make_settings(**{name: value})
