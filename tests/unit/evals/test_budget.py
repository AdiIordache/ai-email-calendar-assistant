"""The caps on tokens and money: what is charged, and when a run stops."""

from __future__ import annotations

import json

import pytest

from assistant.llm.adapter_rules import output_token_ceiling
from assistant.ports import PermanentError, TransientError
from evals.budget import (
    Budget,
    BudgetExceededError,
    MeteredLLM,
    Prices,
    Tokens,
    estimate_input_tokens,
)
from evals.loader import EvalCase
from evals.runner import prepare, run_all

from .runner_fakes import CONTEXT, SETTINGS, FakeLLM, case, cases, fake_llm


async def _metered(items: list[EvalCase], budget: Budget, llm: FakeLLM, workers: int = 1) -> int:
    """How many cases finished before the budget stopped the run."""
    finished: list[object] = []
    with pytest.raises(BudgetExceededError):
        await run_all(
            items,
            MeteredLLM(llm, budget),
            SETTINGS,
            CONTEXT,
            concurrency=workers,
            on_result=finished.append,
        )
    return len(finished)


async def test_the_token_cap_stops_the_run_and_keeps_paid_answers() -> None:
    llm = await fake_llm()
    budget = Budget(max_total_tokens=220)  # each answer costs 110
    assert await _metered(cases(1, 2, 3, 4), budget, llm) == 2
    assert len(llm.asked) == 2
    assert budget.spent == Tokens(input=200, output=20)


async def test_calls_in_progress_finish_when_the_cap_is_passed() -> None:
    llm = await fake_llm()
    assert await _metered(cases(1, 2, 3, 4, 5, 6), Budget(max_total_tokens=1), llm, 1) == 1
    llm = await fake_llm()
    done = await _metered(cases(1, 2, 3, 4, 5, 6), Budget(max_total_tokens=1), llm, 3)
    assert done == len(llm.asked) < 6


async def test_the_spend_cap_stops_the_run() -> None:
    prices = Prices(input_usd_per_mtok=1000, output_usd_per_mtok=5000)  # $0.15 an answer
    budget = Budget(prices=prices, max_usd=0.4)
    assert await _metered(cases(1, 2, 3, 4), budget, await fake_llm()) == 3
    assert budget.cost_usd == pytest.approx(0.45)


async def test_earlier_spending_counts_against_the_cap() -> None:
    budget = Budget(max_total_tokens=220, spent=Tokens(input=200, output=0))
    assert await _metered(cases(1, 2, 3), budget, await fake_llm()) == 1


async def test_a_failed_call_that_may_have_been_billed_is_charged_at_its_worst_case() -> None:
    item = case(1)
    llm = await fake_llm({item.case_id: PermanentError("truncated")})
    budget = Budget()
    await run_all([item], MeteredLLM(llm, budget), SETTINGS, CONTEXT)
    request = (await prepare(item, SETTINGS)).request
    assert budget.spent == Tokens(
        input=estimate_input_tokens(request),
        output=output_token_ceiling(request.max_output_tokens),
    )


async def test_a_transient_error_costs_nothing() -> None:
    item = case(1)
    budget = Budget()
    llm = await fake_llm({item.case_id: TransientError("429")})
    await run_all([item], MeteredLLM(llm, budget), SETTINGS, CONTEXT)
    assert budget.spent == Tokens()


async def test_without_caps_nothing_stops_and_without_prices_there_is_no_cost() -> None:
    budget = Budget(max_usd=0.0001)
    await run_all(cases(1, 2), MeteredLLM(await fake_llm(), budget), SETTINGS, CONTEXT)
    assert budget.cost_usd is None


async def test_the_input_estimate_is_a_quarter_of_the_characters_sent() -> None:
    request = (await prepare(case(1), SETTINGS)).request
    sent = len(request.system) + len(request.user) + len(json.dumps(request.json_schema))
    assert estimate_input_tokens(request) == sent // 4
