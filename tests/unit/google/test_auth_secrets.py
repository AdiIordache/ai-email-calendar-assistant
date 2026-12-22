"""The OAuth bootstrap fails cleanly and never puts a secret in an error."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from assistant.config import Settings
from assistant.google import auth
from assistant.ports import PermanentError


def test_running_the_module_without_configuration_fails_cleanly() -> None:
    # Empty variables win over any .env; the cwd has no .env either. No browser flow runs.
    env = {
        "PATH": os.environ.get("PATH", ""),
        "PYTHONPATH": os.environ.get("PYTHONPATH", ""),
        "PYTHONDONTWRITEBYTECODE": "1",
        "GOOGLE_CLIENT_ID": "",
        "GOOGLE_CLIENT_SECRET": "",
        "GOOGLE_REFRESH_TOKEN": "",
    }
    result = subprocess.run(
        [sys.executable, "-m", "assistant.google.auth"],
        cwd=Path(__file__).parent,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )

    assert result.returncode == 1
    assert "GOOGLE_CLIENT_ID" in result.stderr
    assert "GOOGLE_CLIENT_SECRET" in result.stderr
    assert "Traceback" not in result.stderr
    assert "GOOGLE_REFRESH_TOKEN=" not in result.stdout


@pytest.mark.parametrize("missing", ["google_client_id", "google_refresh_token"])
def test_a_missing_variable_error_never_contains_the_secrets_that_are_set(missing: str) -> None:
    values = {
        "google_client_id": "test-client-id",
        "google_client_secret": "test-client-secret-value",
        "google_refresh_token": "test-refresh-token-value",
    } | {missing: ""}
    settings = Settings(_env_file=None, **values)  # type: ignore[call-arg]

    with pytest.raises(PermanentError) as caught:
        auth.build_credentials(settings)

    text = f"{caught.value!s} {caught.value!r}"
    assert "test-client-secret-value" not in text
    assert "test-refresh-token-value" not in text
