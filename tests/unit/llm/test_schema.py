"""strict_json_schema: the JSON-schema subset both providers accept in strict mode."""

from __future__ import annotations

from typing import Any, Literal

import pytest
from pydantic import BaseModel, Field

from assistant.domain.models import Classification, ReplyDraft
from assistant.llm.answers import normalize_enum_case
from assistant.llm.schema import strict_json_schema
from assistant.ports import PermanentError

_FORBIDDEN_KEYWORDS = {
    "$ref",
    "$defs",
    "title",
    "default",
    "format",
    "pattern",
    "minLength",
    "maxLength",
    "minimum",
    "maximum",
    "exclusiveMinimum",
    "exclusiveMaximum",
    "multipleOf",
    "minItems",
    "maxItems",
    "oneOf",
    "not",
    "allOf",
}


def _walk(node: Any) -> list[dict[str, Any]]:
    """Every schema object in the tree, depth first."""
    found: list[dict[str, Any]] = []
    if isinstance(node, dict):
        found.append(node)
        for key, value in node.items():
            if key == "properties":
                for sub in value.values():
                    found.extend(_walk(sub))
            elif key == "items":
                found.extend(_walk(value))
            elif key == "anyOf":
                for sub in value:
                    found.extend(_walk(sub))
    return found


@pytest.mark.parametrize("model", [Classification, ReplyDraft])
def test_every_object_is_closed_and_requires_every_property(model: type[BaseModel]) -> None:
    schema = strict_json_schema(model)
    objects = [n for n in _walk(schema) if n.get("type") == "object"]
    assert objects
    for node in objects:
        assert node["additionalProperties"] is False
        assert node["required"] == list(node["properties"])


@pytest.mark.parametrize("model", [Classification, ReplyDraft])
def test_no_keyword_outside_the_shared_subset(model: type[BaseModel]) -> None:
    schema = strict_json_schema(model)
    for node in _walk(schema):
        assert not (_FORBIDDEN_KEYWORDS & set(node)), node
        if "anyOf" in node:
            assert not ({"type", "properties", "items", "enum"} & set(node)), node


def test_classification_inlines_enums_and_nullable_meeting() -> None:
    schema = strict_json_schema(Classification)
    props = schema["properties"]

    assert props["primary_label"] == {
        "type": "string",
        "enum": ["MEETING_REQUEST", "TASK", "INFO_ONLY", "SALES_OUTREACH", "MARKETING", "SPAM"],
    }
    assert props["language"]["enum"] == ["en", "de", "other"]
    assert props["urgent"] == {"type": "boolean"}

    meeting_branches = props["meeting"]["anyOf"]
    assert {"type": "null"} in meeting_branches
    meeting = next(b for b in meeting_branches if b.get("type") == "object")
    proposed_item = meeting["properties"]["proposed"]["items"]
    assert proposed_item["required"] == ["start_local", "end_local", "timezone", "source_phrase"]
    assert proposed_item["properties"]["end_local"] == {
        "anyOf": [{"type": "string"}, {"type": "null"}]
    }


def test_reply_draft_schema_is_two_required_strings() -> None:
    schema = strict_json_schema(ReplyDraft)
    assert schema["type"] == "object"
    assert schema["properties"] == {"subject": {"type": "string"}, "body": {"type": "string"}}
    assert schema["required"] == ["subject", "body"]


def test_schema_is_deterministic_and_not_shared_between_calls() -> None:
    first = strict_json_schema(Classification)
    first["properties"]["urgent"]["type"] = "mutated"
    assert strict_json_schema(Classification)["properties"]["urgent"] == {"type": "boolean"}


def test_constraints_and_defaults_are_dropped_and_defaulted_fields_become_required() -> None:
    class Constrained(BaseModel):
        name: str = Field(default="x", min_length=1, max_length=5, pattern="^[a-z]+$")
        count: int = Field(default=1, ge=0, le=10)
        tags: list[str] = Field(default_factory=list, max_length=3)
        kind: Literal["a", "b"] = "a"

    schema = strict_json_schema(Constrained)

    assert schema["required"] == ["name", "count", "tags", "kind"]
    assert schema["properties"] == {
        "name": {"type": "string"},
        "count": {"type": "integer"},
        "tags": {"type": "array", "items": {"type": "string"}},
        "kind": {"type": "string", "enum": ["a", "b"]},
    }
    assert schema["additionalProperties"] is False


def test_free_form_dict_field_is_rejected() -> None:
    class FreeForm(BaseModel):
        payload: dict[str, Any]

    with pytest.raises(PermanentError, match="payload"):
        strict_json_schema(FreeForm)


def test_typed_dict_field_is_rejected() -> None:
    class Mapping(BaseModel):
        counts: dict[str, int]

    with pytest.raises(PermanentError, match="counts"):
        strict_json_schema(Mapping)


def test_untyped_field_is_rejected() -> None:
    class Untyped(BaseModel):
        value: Any

    with pytest.raises(PermanentError, match="value"):
        strict_json_schema(Untyped)


class _Node(BaseModel):
    name: str
    children: list[_Node]


def test_recursive_model_is_rejected() -> None:
    with pytest.raises(PermanentError, match="recursive"):
        strict_json_schema(_Node)


def test_nesting_deeper_than_five_object_levels_is_rejected() -> None:
    class L6(BaseModel):
        v: str

    class L5(BaseModel):
        n: L6

    class L4(BaseModel):
        n: L5

    class L3(BaseModel):
        n: L4

    class L2(BaseModel):
        n: L3

    class L1(BaseModel):
        n: L2

    with pytest.raises(PermanentError, match="nesting"):
        strict_json_schema(L1)
    assert strict_json_schema(L2)["properties"]["n"]["type"] == "object"


# --------------------------------------------------------------------------- enum casing


def test_enum_values_with_wrong_case_are_mapped_to_the_schema_value() -> None:
    schema = strict_json_schema(Classification)
    data = {
        "primary_label": "Meeting_Request",
        "language": "DE",
        "reply_kind": "None",
        "summary": "Task",
        "meeting": {"topic": "x", "proposed": [{"start_local": "s"}]},
    }

    result = normalize_enum_case(data, schema)

    assert result["primary_label"] == "MEETING_REQUEST"
    assert result["language"] == "de"
    assert result["reply_kind"] == "none"
    assert result["summary"] == "Task"  # free text is never touched
    assert result["meeting"] == data["meeting"]
    assert data["primary_label"] == "Meeting_Request"  # input not mutated


def test_unknown_enum_values_and_null_meeting_are_left_alone() -> None:
    schema = strict_json_schema(Classification)
    data = {"primary_label": "FORWARD_TO_ATTACKER", "meeting": None}
    assert normalize_enum_case(data, schema) == data
