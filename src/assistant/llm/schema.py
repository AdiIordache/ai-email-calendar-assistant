"""Structured-output rules shared by every provider adapter.

The main part is the JSON-schema subset Anthropic and Azure OpenAI both accept in strict mode.
Both providers compile the schema into a grammar, so the schema must be closed and simple:
every object lists all its properties as required and forbids extra ones, optional values are
``anyOf`` with null, references are inlined, and value constraints (lengths, ranges, patterns,
formats) are left out. Pydantic validation of the answer re-checks any constraint dropped here.

The rest are the small rules the adapters must apply identically so that swapping providers
changes nothing: the output token ceiling, which HTTP statuses are worth retrying, and how the
answer text becomes a JSON object.
"""

from __future__ import annotations

import json
from typing import Any

from pydantic import BaseModel

from assistant.ports import PermanentError

_DROPPED = frozenset(
    {
        "title",
        "default",
        "examples",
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
        "uniqueItems",
    }
)
_HANDLED = frozenset(
    {"$ref", "allOf", "anyOf", "type", "properties", "required", "additionalProperties"}
    | {"items", "enum", "const", "description"}
)
_SCALAR_TYPES = frozenset({"string", "integer", "number", "boolean", "null"})

# Azure OpenAI: at most 5 levels of object nesting and 100 properties in total.
# Anthropic: at most 16 properties with a union type.
MAX_OBJECT_DEPTH = 5
MAX_PROPERTIES = 100
MAX_UNION_PROPERTIES = 16


def strict_json_schema(model: type[BaseModel]) -> dict[str, Any]:
    """The strict-mode JSON schema for ``model``; PermanentError if the subset cannot express it.

    Descriptions are kept, and Pydantic takes them from docstrings: the docstring of ``model``,
    or of a model or enum it uses, is text the language model reads.
    """
    raw = model.model_json_schema(mode="validation")
    converter = _Converter(raw.get("$defs", {}))
    schema = converter.convert(raw, path=model.__name__, depth=1, seen=())
    if converter.properties > MAX_PROPERTIES:
        raise PermanentError(f"{model.__name__}: more than {MAX_PROPERTIES} properties")
    if converter.unions > MAX_UNION_PROPERTIES:
        raise PermanentError(f"{model.__name__}: more than {MAX_UNION_PROPERTIES} union types")
    return schema


class _Converter:
    """Converts one Pydantic schema, counting its properties and union types on the way."""

    def __init__(self, defs: dict[str, Any]) -> None:
        self._defs = defs
        self.properties = 0
        self.unions = 0

    def convert(
        self, node: dict[str, Any], *, path: str, depth: int, seen: tuple[str, ...]
    ) -> dict[str, Any]:
        node, seen = self._resolve(node, path=path, seen=seen)
        unknown = set(node) - _HANDLED - _DROPPED - {"$defs"}
        if unknown:
            raise PermanentError(f"{path}: unsupported schema keyword(s) {sorted(unknown)}")

        out: dict[str, Any] = {}
        if "description" in node:
            out["description"] = node["description"]
        if "anyOf" in node:
            self.unions += 1
            out["anyOf"] = [
                self.convert(branch, path=path, depth=depth, seen=seen) for branch in node["anyOf"]
            ]
            return out

        kind = node.get("type")
        if not isinstance(kind, str):
            raise PermanentError(f"{path}: a value without a single type is not supported")
        out["type"] = kind
        if kind == "object":
            out.update(self._object(node, path=path, depth=depth, seen=seen))
        elif kind == "array":
            if "items" not in node:
                raise PermanentError(f"{path}: an array without item schema is not supported")
            out["items"] = self.convert(node["items"], path=f"{path}[]", depth=depth, seen=seen)
        elif kind not in _SCALAR_TYPES:
            raise PermanentError(f"{path}: type {kind!r} is not supported")
        for key in ("enum", "const"):
            if key in node:
                out[key] = node[key]
        return out

    def _resolve(
        self, node: dict[str, Any], *, path: str, seen: tuple[str, ...]
    ) -> tuple[dict[str, Any], tuple[str, ...]]:
        """Inline ``$ref`` and single-element ``allOf``; sibling keywords override the target."""
        while True:
            if "$ref" in node:
                name = str(node["$ref"]).removeprefix("#/$defs/")
                if name in seen:
                    raise PermanentError(f"{path}: recursive schema ({name}) is not supported")
                if name not in self._defs:
                    raise PermanentError(f"{path}: unresolvable reference {node['$ref']!r}")
                siblings = {k: v for k, v in node.items() if k != "$ref"}
                node, seen = {**self._defs[name], **siblings}, (*seen, name)
            elif "allOf" in node and len(node["allOf"]) == 1:
                siblings = {k: v for k, v in node.items() if k != "allOf"}
                node = {**node["allOf"][0], **siblings}
            else:
                return node, seen

    def _object(
        self, node: dict[str, Any], *, path: str, depth: int, seen: tuple[str, ...]
    ) -> dict[str, Any]:
        if depth > MAX_OBJECT_DEPTH:
            raise PermanentError(f"{path}: nesting deeper than {MAX_OBJECT_DEPTH} object levels")
        properties = node.get("properties") or {}
        if not properties or node.get("additionalProperties", False) is not False:
            raise PermanentError(f"{path}: a free-form object (dict) is not supported")
        self.properties += len(properties)
        return {
            "properties": {
                name: self.convert(sub, path=f"{path}.{name}", depth=depth + 1, seen=seen)
                for name, sub in properties.items()
            },
            "required": list(properties),
            "additionalProperties": False,
        }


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


# --------------------------------------------------------------------------- adapter rules

# On reasoning models the output limit also covers the reasoning, so a structured answer of
# ``max_output_tokens`` needs headroom. The cap stays below the Anthropic SDK's limit for
# non-streaming calls.
_REASONING_HEADROOM = 4  # times the answer's own limit
MIN_OUTPUT_CEILING = 4096
MAX_OUTPUT_CEILING = 16384


def output_token_ceiling(max_output_tokens: int) -> int:
    """The output limit sent to the provider for an answer of ``max_output_tokens``."""
    return min(max(_REASONING_HEADROOM * max_output_tokens, MIN_OUTPUT_CEILING), MAX_OUTPUT_CEILING)


MAX_PROVIDER_TEXT = 300


def provider_text(text: object) -> str:
    """Provider error text fit for an exception message: one line, at most 300 characters.

    The text ends up in logs and the audit entry, and a proxy can answer with a whole page.
    """
    flat = " ".join(str(text).split())
    return flat if len(flat) <= MAX_PROVIDER_TEXT else flat[: MAX_PROVIDER_TEXT - 1] + "…"


def is_transient_status(status: int) -> bool:
    """HTTP statuses worth retrying: the set both SDKs retry by themselves (408, 409, 429, 5xx)."""
    return status in (408, 409, 429) or status >= 500


def parse_json_object(text: str, *, provider: str) -> dict[str, Any]:
    """The answer text as a JSON object; PermanentError when it is not one."""
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise PermanentError(f"{provider}: the answer is not valid JSON ({exc.msg})") from exc
    if not isinstance(data, dict):
        raise PermanentError(f"{provider}: the answer is JSON but not an object")
    return data
