"""What a run may spend: tokens, prices, the caps, and the client that enforces them."""

from __future__ import annotations

import json
from dataclasses import dataclass

from pydantic import BaseModel, ConfigDict

from assistant.domain.models import LLMRequest, LLMResponse
from assistant.llm.adapter_rules import output_token_ceiling
from assistant.ports import LLMClient, PermanentError

_CHARS_PER_TOKEN = 4  # a rule of thumb for English text and JSON
_TOKENS_PER_MTOK = 1_000_000


class BudgetExceededError(Exception):
    """A cap on tokens or money was passed: no further call may be made."""


class Tokens(BaseModel):
    """Input and output tokens of one call or of a whole run."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    input: int = 0
    output: int = 0

    @property
    def total(self) -> int:
        return self.input + self.output


@dataclass(frozen=True)
class Prices:
    """US dollars per million tokens."""

    input_usd_per_mtok: float
    output_usd_per_mtok: float

    def cost(self, tokens: Tokens) -> float:
        return (
            tokens.input * self.input_usd_per_mtok + tokens.output * self.output_usd_per_mtok
        ) / _TOKENS_PER_MTOK


def estimate_input_tokens(request: LLMRequest) -> int:
    """A rough estimate from the number of characters; no provider's tokenizer is used."""
    schema = json.dumps(request.json_schema)
    return (len(request.system) + len(request.user) + len(schema)) // _CHARS_PER_TOKEN


class Budget:
    """What a run has used, and the caps it may not pass. The money cap needs prices."""

    def __init__(
        self,
        *,
        max_total_tokens: int | None = None,
        max_usd: float | None = None,
        prices: Prices | None = None,
        spent: Tokens | None = None,
    ) -> None:
        self.spent = spent or Tokens()
        self._max_total_tokens = max_total_tokens
        self._max_usd = max_usd
        self._prices = prices

    @property
    def cost_usd(self) -> float | None:
        return None if self._prices is None else self._prices.cost(self.spent)

    def charge(self, *, input_tokens: int, output_tokens: int) -> None:
        """Add what one call used. Never raises: the answer is paid for and must be kept."""
        self.spent = Tokens(
            input=self.spent.input + input_tokens, output=self.spent.output + output_tokens
        )

    def check(self) -> None:
        """Raise BudgetExceededError once a cap is reached: any further call would pass it."""
        cap = self._max_total_tokens
        if cap is not None and self.spent.total >= cap:
            raise BudgetExceededError(f"token cap reached: {self.spent.total} of {cap} tokens used")
        cost = self.cost_usd
        if cost is not None and self._max_usd is not None and cost >= self._max_usd:
            raise BudgetExceededError(
                f"spend cap reached: ${cost:.2f} of ${self._max_usd:.2f} used"
            )


class MeteredLLM:
    """An ``LLMClient`` that checks the budget before every call and charges it afterwards.

    A call that fails for good reports no usage but may have been billed (an answer cut
    off at the output limit is the dearest of all), so it is charged at its worst case.
    """

    def __init__(self, llm: LLMClient, budget: Budget) -> None:
        self._llm = llm
        self._budget = budget

    async def complete(self, request: LLMRequest) -> LLMResponse:
        self._budget.check()
        try:
            response = await self._llm.complete(request)
        except PermanentError:
            self._budget.charge(
                input_tokens=estimate_input_tokens(request),
                output_tokens=output_token_ceiling(request.max_output_tokens),
            )
            raise
        self._budget.charge(
            input_tokens=response.usage.input_tokens, output_tokens=response.usage.output_tokens
        )
        return response
