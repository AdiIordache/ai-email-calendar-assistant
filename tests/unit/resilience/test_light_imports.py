"""The rules of the breakers and the dashboard, which reads them, load none of the SDKs."""

from __future__ import annotations

import subprocess
import sys

import pytest


@pytest.mark.parametrize("module", ["assistant.resilience.rules", "assistant.dashboard.app"])
def test_importing_the_module_loads_no_sdk(module: str) -> None:
    """The dashboard reads the breaker states: it must not pay for the SDKs' imports."""
    script = (
        f"import sys, {module}; heavy = {{'anthropic', 'openai', 'googleapiclient', 'temporalio',"
        " 'assistant.resilience.circuit'}; print(sorted(heavy & set(sys.modules)))"
    )

    result = subprocess.run(  # noqa: S603 (our own interpreter and a fixed script)
        [sys.executable, "-c", script], capture_output=True, text=True, timeout=60, check=True
    )

    assert result.stdout.strip() == "[]"
