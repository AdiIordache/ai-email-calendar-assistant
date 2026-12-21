"""`make auth` explains a declined or failed sign-in instead of printing a traceback."""

from collections.abc import Sequence
from typing import Any

import pytest

from assistant.config import Settings
from assistant.google import auth


class AccessDeniedError(Exception):
    """Same class name as the OAuth library's error for a declined consent."""


class _RaisingFlow:
    def __init__(self, error: Exception) -> None:
        self._error = error

    def run_local_server(self, **kwargs: Any) -> Any:
        raise self._error


def _run(error: Exception) -> int:
    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        google_client_id="client-id",
        google_client_secret="client-secret-value",
    )

    def factory(client_config: dict[str, Any], scopes: Sequence[str]) -> Any:
        return _RaisingFlow(error)

    return auth.main(settings=settings, flow_factory=factory)


def test_declined_consent_gives_steps_and_exit_code_1(capsys: pytest.CaptureFixture[str]) -> None:
    assert _run(AccessDeniedError("(access_denied) code=4/secret-code")) == 1
    err = capsys.readouterr().err
    assert "Advanced" in err
    assert "BOTH access boxes" in err
    assert "Traceback" not in err


def test_other_failures_name_the_error_class_only(capsys: pytest.CaptureFixture[str]) -> None:
    assert _run(RuntimeError("token=ya29.secret client-secret-value")) == 1
    captured = capsys.readouterr()
    assert "RuntimeError" in captured.err
    assert "ya29.secret" not in captured.err + captured.out
    assert "client-secret-value" not in captured.err + captured.out
