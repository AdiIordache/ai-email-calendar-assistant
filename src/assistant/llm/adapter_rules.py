"""The rules every provider adapter applies identically, so that swapping providers changes nothing:
the output token ceiling and how the answer text becomes a JSON object.

How an error response is judged is in ``llm.errors``.
"""

from __future__ import annotations

import json
from typing import Any

from assistant.ports import PermanentError

# On reasoning models the output limit also covers the reasoning, so a structured answer of
# ``max_output_tokens`` needs headroom. The cap stays below the Anthropic SDK's limit for
# non-streaming calls.
_REASONING_HEADROOM = 4  # times the answer's own limit
MIN_OUTPUT_CEILING = 4096
MAX_OUTPUT_CEILING = 16384


def output_token_ceiling(max_output_tokens: int) -> int:
    """The output limit sent to the provider for an answer of ``max_output_tokens``."""
    return min(max(_REASONING_HEADROOM * max_output_tokens, MIN_OUTPUT_CEILING), MAX_OUTPUT_CEILING)


def parse_json_object(text: str, *, provider: str) -> dict[str, Any]:
    """The answer text as a JSON object; PermanentError when it is not one."""
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise PermanentError(f"{provider}: the answer is not valid JSON ({exc.msg})") from exc
    if not isinstance(data, dict):
        raise PermanentError(f"{provider}: the answer is JSON but not an object")
    return data
