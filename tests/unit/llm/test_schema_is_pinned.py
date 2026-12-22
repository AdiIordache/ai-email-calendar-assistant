"""The output schema sent to the model is pinned, because it is part of the prompt.

The docstrings and field descriptions of ``Classification`` and ``ReplyDraft`` (and of the
models and enums inside them) travel to the provider inside the output schema. Editing one
changes what the model reads, exactly as editing the prompt text does.
"""

from __future__ import annotations

import hashlib
import json

import pytest
from pydantic import BaseModel

from assistant.domain.models import Classification, ReplyDraft
from assistant.llm.prompts import PROMPT_VERSION
from assistant.llm.schema import strict_json_schema

# PROMPT_VERSION -> model name -> SHA-256 of the strict schema, keys sorted.
PINNED = {
    "v5": {
        "Classification": "daf18008d1081d4878224de5510514b5ec2bf37329ef25e258548dcc43fc33e3",
        "ReplyDraft": "81c52ea84a85561b09fef044d1083fa985a11cfb118664192abc2dd6c9d8a325",
    },
}


def _digest(model: type[BaseModel]) -> str:
    schema = strict_json_schema(model)
    return hashlib.sha256(json.dumps(schema, sort_keys=True).encode()).hexdigest()


@pytest.mark.parametrize("model", [Classification, ReplyDraft])
def test_the_schema_changes_only_together_with_the_prompt_version(model: type[BaseModel]) -> None:
    pinned = PINNED.get(PROMPT_VERSION, {}).get(model.__name__)

    assert _digest(model) == pinned, (
        f"The schema of {model.__name__} is not the one pinned for prompt {PROMPT_VERSION}. "
        "If the change is intended, raise PROMPT_VERSION, run the evals again and pin the "
        "new digest here; if it is not, a docstring or field of the model was edited."
    )
