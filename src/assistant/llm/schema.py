"""The JSON-schema subset that Anthropic and Azure OpenAI both accept in strict mode.

Both providers compile the schema into a grammar, so the schema must be closed and simple:
every object lists all its properties as required and forbids extra ones, optional values are
``anyOf`` with null, references are inlined, and value constraints (lengths, ranges, patterns,
formats) are left out. Pydantic validation of the answer re-checks any constraint dropped here.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel

from assistant.llm.adapter_rules import output_token_ceiling as output_token_ceiling  # for evals
from assistant.llm.adapter_rules import parse_json_object as parse_json_object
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
