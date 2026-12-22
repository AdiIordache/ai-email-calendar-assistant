"""The failover cases of docs/resilience.md (rows 41 to 48)."""

from __future__ import annotations

import asyncio
import logging

import pytest

from assistant.domain.models import LLMRequest, LLMResponse, ModelUsage
from assistant.ports import (
    ContentRefusedError,
    EndpointUnavailableError,
    LLMClient,
    PermanentError,
    TransientError,
)
from assistant.resilience.circuit import CircuitBreaker, CircuitOpenError
from assistant.resilience.failover import FailoverLLM, FailoverReason
from assistant.resilience.guarded import GuardedLLM
from assistant.resilience.rules import FailureKind
from assistant.store.breakers import MemoryBreakerStore
from tests.unit.resilience.support import POLICY, T0, FakeClock

PROMPT = "confidential words from the email"
REQUEST = LLMRequest(
    purpose="classify",
    system=PROMPT,
    user=PROMPT,
    schema_name="decision",
    json_schema={"type": "object"},
    prompt_version="v2",
)


class FakeModel(LLMClient):
    def __init__(self, provider: str, error: BaseException | None = None) -> None:
        self.provider = provider
        self.error = error
        self.requests: list[LLMRequest] = []

    async def complete(self, request: LLMRequest) -> LLMResponse:
        self.requests.append(request)
        if self.error is not None:
            raise self.error
        usage = ModelUsage(
            purpose=request.purpose,
            provider=self.provider,
            model=f"{self.provider}-model",
            prompt_version=request.prompt_version,
        )
        return LLMResponse(data={"answer": self.provider}, usage=usage)


async def guarded(
    model: LLMClient, name: str, store: MemoryBreakerStore, open_for: float
) -> GuardedLLM:
    """The model behind a breaker whose circuit is open for ``open_for`` more seconds."""
    await store.record_failure(
        name,
        now=T0,
        policy=POLICY,
        trial_started_at=None,
        kind=FailureKind.SERVER_WAIT,
        wait_seconds=open_for,
    )
    return GuardedLLM(model, CircuitBreaker(name, store, POLICY, clock=FakeClock()))


async def test_41_the_primary_answers_and_the_fallback_is_not_called() -> None:
    primary, fallback = FakeModel("first"), FakeModel("second")
    reasons: list[str] = []

    response = await FailoverLLM(primary, fallback, on_failover=reasons.append).complete(REQUEST)

    assert response.usage.provider == "first"
    assert primary.requests == [REQUEST]
    assert fallback.requests == []
    assert reasons == []


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (TransientError("503"), "transient"),
        (TimeoutError("read timed out"), "transient"),
        (ConnectionResetError(104), "transient"),
        (TransientError("429", retry_after_seconds=20), "rate_limited"),
        (EndpointUnavailableError("401 key rejected"), "endpoint_error"),
        (EndpointUnavailableError("no quota", retry_after_seconds=20), "endpoint_error"),
        (CircuitOpenError("llm", 30), "circuit_open"),
    ],
)
async def test_42_the_fallback_answers_and_its_usage_names_it(
    error: Exception, reason: str
) -> None:
    primary, fallback = FakeModel("first", error), FakeModel("second")
    reasons: list[str] = []

    response = await FailoverLLM(primary, fallback, on_failover=reasons.append).complete(REQUEST)

    assert response.usage.provider == "second"
    assert response.usage.model == "second-model"
    assert fallback.requests == [REQUEST]
    assert reasons == [reason]


async def test_42_a_raising_on_failover_does_not_break_the_call(
    caplog: pytest.LogCaptureFixture,
) -> None:
    def broken(reason: str) -> None:
        raise RuntimeError("metrics backend down")

    model = FailoverLLM(
        FakeModel("first", TransientError("503")), FakeModel("second"), on_failover=broken
    )

    with caplog.at_level(logging.WARNING, logger="assistant.resilience"):
        assert (await model.complete(REQUEST)).usage.provider == "second"

    assert "on_failover" in caplog.text


async def test_43_with_the_primarys_circuit_open_the_primary_is_not_called() -> None:
    primary, fallback = FakeModel("first"), FakeModel("second")
    reasons: list[str] = []
    open_primary = await guarded(primary, "llm", MemoryBreakerStore(), 300)

    response = await FailoverLLM(open_primary, fallback, on_failover=reasons.append).complete(
        REQUEST
    )

    assert response.usage.provider == "second"
    assert primary.requests == []
    assert reasons == ["circuit_open"]


async def test_44_refused_content_goes_to_the_fallback_once() -> None:
    primary = FakeModel("first", ContentRefusedError("content filter"))
    fallback = FakeModel("second")
    reasons: list[str] = []

    response = await FailoverLLM(primary, fallback, on_failover=reasons.append).complete(REQUEST)

    assert response.usage.provider == "second"
    assert reasons == ["content_refused"]
    assert (len(primary.requests), len(fallback.requests)) == (1, 1)


async def test_44_when_both_refuse_the_fallbacks_refusal_is_raised_after_one_call_each() -> None:
    first, second = ContentRefusedError("filter one"), ContentRefusedError("filter two")
    primary, fallback = FakeModel("first", first), FakeModel("second", second)

    with pytest.raises(ContentRefusedError) as raised:
        await FailoverLLM(primary, fallback).complete(REQUEST)

    assert raised.value is second
    assert raised.value.__cause__ is first
    assert (len(primary.requests), len(fallback.requests)) == (1, 1)


@pytest.mark.parametrize("error", [PermanentError("400 invalid schema"), ValueError("bug")])
async def test_45_another_error_propagates_without_asking_the_fallback(error: Exception) -> None:
    fallback = FakeModel("second")
    reasons: list[str] = []
    model = FailoverLLM(FakeModel("first", error), fallback, on_failover=reasons.append)

    with pytest.raises(type(error)) as raised:
        await model.complete(REQUEST)

    assert raised.value is error
    assert fallback.requests == []
    assert reasons == []


async def test_45_a_cancelled_primary_call_is_not_failed_over() -> None:
    fallback = FakeModel("second")

    with pytest.raises(asyncio.CancelledError):
        await FailoverLLM(FakeModel("first", asyncio.CancelledError()), fallback).complete(REQUEST)

    assert fallback.requests == []


@pytest.mark.parametrize(
    "second",
    [
        TransientError("502"),
        TransientError("429", retry_after_seconds=700),
        CircuitOpenError("llm_fallback", 900),
        TimeoutError("read timed out"),
        PermanentError("400 schema not supported"),
        ContentRefusedError("content filter"),
    ],
)
@pytest.mark.parametrize(
    "first",
    [
        TransientError("503"),
        TransientError("429", retry_after_seconds=20),
        TimeoutError("read timed out"),
    ],
)
async def test_46_when_both_fail_the_primarys_error_and_wait_are_raised(
    first: Exception, second: Exception
) -> None:
    """The primary may recover: neither the fallback's circuit nor its 400 decides."""
    model = FailoverLLM(FakeModel("first", first), FakeModel("second", second))

    with pytest.raises(type(first)) as raised:
        await model.complete(REQUEST)

    assert raised.value is first
    assert raised.value.__cause__ is second


@pytest.mark.parametrize("second", [TransientError("502"), CircuitOpenError("llm_fallback", 40)])
async def test_46_after_a_refusal_the_fallbacks_transient_error_is_raised(
    second: Exception,
) -> None:
    """Only the fallback can still answer, so its error and its wait count."""
    first = ContentRefusedError("content filter")
    model = FailoverLLM(FakeModel("first", first), FakeModel("second", second))

    with pytest.raises(TransientError) as raised:
        await model.complete(REQUEST)

    assert raised.value is second
    assert raised.value.__cause__ is first


async def test_46_a_bug_in_the_fallback_client_is_not_hidden() -> None:
    bug = KeyError("choices")
    model = FailoverLLM(FakeModel("first", TransientError("503")), FakeModel("second", bug))

    with pytest.raises(KeyError) as raised:
        await model.complete(REQUEST)

    assert raised.value is bug


@pytest.mark.parametrize(("primary_wait", "fallback_wait"), [(300, 40), (40, 300), (40, 40)])
async def test_47_with_both_circuits_open_the_primarys_error_carries_the_shorter_wait(
    primary_wait: float, fallback_wait: float
) -> None:
    primary, fallback = FakeModel("first"), FakeModel("second")
    store = MemoryBreakerStore()
    model = FailoverLLM(
        await guarded(primary, "llm", store, primary_wait),
        await guarded(fallback, "llm_fallback", store, fallback_wait),
    )

    with pytest.raises(CircuitOpenError) as raised:
        await model.complete(REQUEST)

    assert raised.value.name == "llm"
    assert raised.value.reason == f"asked to wait {primary_wait} s"
    assert raised.value.retry_after_seconds == 40
    assert "next trial in 40.0 s" in str(raised.value)
    assert isinstance(raised.value.__cause__, CircuitOpenError)
    assert raised.value.__cause__.name == "llm_fallback"
    assert primary.requests == fallback.requests == []


async def test_47_a_fallback_that_was_asked_and_failed_does_not_shorten_the_primarys_wait() -> None:
    first = CircuitOpenError("llm", 300)
    second = TransientError("429", retry_after_seconds=20)

    with pytest.raises(CircuitOpenError) as raised:
        await FailoverLLM(FakeModel("first", first), FakeModel("second", second)).complete(REQUEST)

    assert raised.value is first
    assert raised.value.retry_after_seconds == 300


async def test_48_no_prompt_text_in_reasons_errors_or_log(
    caplog: pytest.LogCaptureFixture,
) -> None:
    reasons: list[str] = []
    store = MemoryBreakerStore()
    model = FailoverLLM(
        await guarded(FakeModel("first"), "llm", store, 300),
        await guarded(FakeModel("second"), "llm_fallback", store, 40),
        on_failover=reasons.append,
    )

    with caplog.at_level(logging.DEBUG), pytest.raises(CircuitOpenError) as raised:
        await model.complete(REQUEST)

    assert set(reasons) <= set(FailoverReason)
    assert PROMPT not in f"{raised.value} {raised.value.__cause__} {reasons} {caplog.text}"
