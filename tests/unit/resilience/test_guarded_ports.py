"""The guarded ports: every protocol method goes through the breaker, otherwise unchanged."""

from __future__ import annotations

import inspect
from typing import Any

import pytest

from assistant.ports import CalendarPort, GmailPort, LLMClient, PermanentError, TransientError
from assistant.resilience.circuit import CircuitBreaker, CircuitOpenError
from assistant.resilience.guarded import GuardedCalendar, GuardedGmail, GuardedLLM
from assistant.resilience.rules import CircuitState
from assistant.store.breakers import MemoryBreakerStore
from tests.unit.resilience.support import POLICY, THRESHOLD, FakeClock, fail_times, status

PORTS: list[tuple[type, type]] = [
    (GmailPort, GuardedGmail),
    (CalendarPort, GuardedCalendar),
    (LLMClient, GuardedLLM),
]


def methods(protocol: type) -> list[str]:
    return [
        name
        for name, member in vars(protocol).items()
        if inspect.isfunction(member) and not name.startswith("_")
    ]


def parameters(protocol: type, method: str) -> list[inspect.Parameter]:
    return list(inspect.signature(getattr(protocol, method)).parameters.values())[1:]


def sample_arguments(protocol: type, method: str) -> tuple[list[object], dict[str, object]]:
    """A distinct value for every parameter, keyword-only ones by name."""
    positional: list[object] = []
    named: dict[str, object] = {}
    for parameter in parameters(protocol, method):
        if parameter.kind is inspect.Parameter.KEYWORD_ONLY:
            named[parameter.name] = object()
        else:
            positional.append(object())
    return positional, named


EVERY_METHOD = [
    pytest.param(protocol, guard, method, id=f"{guard.__name__}.{method}")
    for protocol, guard in PORTS
    for method in methods(protocol)
]


class Inner:
    """Stands for any port: records each call and answers with one fixed outcome."""

    def __init__(self, outcome: object) -> None:
        self.outcome = outcome
        self.calls: list[tuple[str, tuple[object, ...], dict[str, object]]] = []

    def __getattr__(self, name: str) -> Any:
        async def method(*args: object, **kwargs: object) -> object:
            self.calls.append((name, args, kwargs))
            if isinstance(self.outcome, Exception):
                raise self.outcome
            return self.outcome

        return method


def breaker() -> tuple[CircuitBreaker, MemoryBreakerStore]:
    store = MemoryBreakerStore()
    return CircuitBreaker("gmail", store, POLICY, clock=FakeClock()), store


@pytest.mark.parametrize(("protocol", "guard"), PORTS)
def test_a_wrapper_defines_every_method_of_its_protocol(protocol: type, guard: type) -> None:
    """A wrapper that inherited a new method from the protocol would silently return None."""
    assert methods(protocol)
    for name in methods(protocol):
        assert name in vars(guard), f"{guard.__name__} does not guard {name}"
        expected = inspect.signature(getattr(protocol, name))
        assert inspect.signature(getattr(guard, name)) == expected


@pytest.mark.parametrize(("protocol", "guard", "method"), EVERY_METHOD)
async def test_arguments_and_result_pass_unchanged(protocol: type, guard: Any, method: str) -> None:
    guarding, store = breaker()
    returns_nothing = inspect.signature(getattr(protocol, method)).return_annotation == "None"
    answer = None if returns_nothing else object()
    inner = Inner(answer)
    args, kwargs = sample_arguments(protocol, method)

    result = await getattr(guard(inner, guarding), method)(*args, **kwargs)

    assert result is answer
    assert inner.calls == [(method, tuple(args), kwargs)]
    assert (await status(store)).state is CircuitState.CLOSED


@pytest.mark.parametrize(("protocol", "guard", "method"), EVERY_METHOD)
@pytest.mark.parametrize("error", [TransientError("503"), PermanentError("400")])
async def test_errors_pass_unchanged_and_only_transient_ones_count(
    protocol: type, guard: Any, method: str, error: Exception
) -> None:
    guarding, store = breaker()
    args, kwargs = sample_arguments(protocol, method)

    with pytest.raises(type(error)) as raised:
        await getattr(guard(Inner(error), guarding), method)(*args, **kwargs)

    assert raised.value is error
    counted = (await status(store)).consecutive_failures
    assert counted == (1 if isinstance(error, TransientError) else 0)


@pytest.mark.parametrize(("protocol", "guard", "method"), EVERY_METHOD)
async def test_an_open_circuit_refuses_every_method(
    protocol: type, guard: Any, method: str
) -> None:
    guarding, _ = breaker()
    await fail_times(guarding, THRESHOLD)
    inner = Inner("never")
    args, kwargs = sample_arguments(protocol, method)

    with pytest.raises(CircuitOpenError):
        await getattr(guard(inner, guarding), method)(*args, **kwargs)

    assert inner.calls == []
