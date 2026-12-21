"""``assistant.breakers``: the stores without the SDKs, every name still in ``resilience``."""

from __future__ import annotations

import subprocess
import sys

import pytest

import assistant.resilience as resilience

MOVED = [
    "Admission",
    "BreakerMode",
    "BreakerPolicy",
    "BreakerStatus",
    "BreakerStore",
    "CALENDAR",
    "CircuitState",
    "FailureKind",
    "GMAIL",
    "LLM",
    "LLM_FALLBACK",
    "MemoryBreakerStore",
    "PostgresBreakerStore",
    "SERVER_WAIT_CAP_SECONDS",
    "TRIAL_LEASE_MARGIN_SECONDS",
    "Transition",
    "TransitionReason",
]


@pytest.mark.parametrize("name", MOVED)
def test_a_moved_name_is_the_same_object_in_both_modules(name: str) -> None:
    import assistant.breakers as breakers

    assert getattr(resilience, name) is getattr(breakers, name)
    assert name in resilience.__all__


@pytest.mark.parametrize("module", ["assistant.breakers", "assistant.dashboard.app"])
def test_importing_the_module_loads_no_sdk(module: str) -> None:
    """The dashboard reads the breaker states: it must not pay for the SDKs' imports."""
    script = (
        f"import sys, {module}; heavy = {{'anthropic', 'openai', 'googleapiclient', 'temporalio',"
        " 'assistant.resilience'}; print(sorted(heavy & set(sys.modules)))"
    )

    result = subprocess.run(  # noqa: S603 (our own interpreter and a fixed script)
        [sys.executable, "-c", script], capture_output=True, text=True, timeout=60, check=True
    )

    assert result.stdout.strip() == "[]"
