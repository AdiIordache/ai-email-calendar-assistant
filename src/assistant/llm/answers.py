"""Validate the model's answers against the types the rest of the system uses."""

from __future__ import annotations

import re
from typing import Any

from pydantic import BaseModel, ValidationError

from assistant.domain.models import Classification, LLMResponse, ReplyDraft
from assistant.llm.schema import strict_json_schema
from assistant.ports import PermanentError

RESPONSE_MODELS: dict[str, type[BaseModel]] = {
    "Classification": Classification,
    "ReplyDraft": ReplyDraft,
}

# Half of a character: JSON can write one half of an emoji ("\ud83c"), but no UTF-8 text, and
# so neither Temporal nor PostgreSQL, can hold it.
_SURROGATE = re.compile(r"[\ud800-\udfff]")


def parse_classification(response: LLMResponse) -> Classification:
    """The classification answer as a validated model; PermanentError if it does not fit."""
    return _validate(Classification, response.data)


def parse_draft(response: LLMResponse) -> ReplyDraft:
    """The reply-draft answer as a validated model; PermanentError if it does not fit."""
    return _validate(ReplyDraft, response.data)


def validate_response(schema_name: str, data: dict[str, Any]) -> BaseModel:
    """Validate an answer against the model named by ``schema_name`` (used by the bridge)."""
    model = RESPONSE_MODELS.get(schema_name)
    if model is None:
        raise PermanentError(f"Unknown response schema {schema_name!r}")
    return _validate(model, data)


def _validate[M: BaseModel](model: type[M], data: dict[str, Any]) -> M:
    normalized = normalize_enum_case(_whole_characters(data), strict_json_schema(model))
    try:
        return model.model_validate(normalized)
    except ValidationError as exc:
        # Locations and messages only: the input may hold email content.
        problems = "; ".join(
            f"{'.'.join(str(part) for part in error['loc']) or '(root)'}: {error['msg']}"
            for error in exc.errors(include_input=False, include_url=False)
        )
        raise PermanentError(f"answer does not match {model.__name__}: {problems}") from exc


def _whole_characters(data: Any) -> Any:
    """A copy of ``data`` with U+FFFD for each half of a character, so that every accepted
    answer can be written as JSON."""
    if isinstance(data, str):
        return _SURROGATE.sub("\ufffd", data)
    if isinstance(data, dict):
        return {k: _whole_characters(v) for k, v in data.items()}
    if isinstance(data, list):
        return [_whole_characters(item) for item in data]
    return data


def normalize_enum_case(data: Any, schema: dict[str, Any]) -> Any:
    """A copy of ``data`` where enum strings that differ only in letter case take the schema's case.

    Anthropic documents that structured output does not guarantee the capitalisation of
    enum values; everything else is left exactly as it was for validation to judge.
    """
    if "anyOf" in schema:
        branch = next((b for b in schema["anyOf"] if _matches_type(data, b.get("type"))), None)
        return data if branch is None else normalize_enum_case(data, branch)
    if isinstance(data, str) and "enum" in schema and data not in schema["enum"]:
        matches = [v for v in schema["enum"] if isinstance(v, str) and v.lower() == data.lower()]
        return matches[0] if len(matches) == 1 else data
    if isinstance(data, dict) and "properties" in schema:
        props: dict[str, Any] = schema["properties"]
        return {k: normalize_enum_case(v, props[k]) if k in props else v for k, v in data.items()}
    if isinstance(data, list) and "items" in schema:
        return [normalize_enum_case(item, schema["items"]) for item in data]
    return data


_JSON_TYPES: dict[str, type] = {"object": dict, "array": list, "string": str, "null": type(None)}


def _matches_type(value: Any, kind: Any) -> bool:
    expected = _JSON_TYPES.get(kind) if isinstance(kind, str) else None
    return expected is not None and isinstance(value, expected)
