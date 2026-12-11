"""Tool schemas for servers that misread a nullable anyOf (flavour option nullable_type_list).

The shared tool schemas write "X or null" as anyOf [{type: X}, {type: null}].
llama.cpp serving Gemma 4 (2026-11) offers the model only the X branch of that
form, so a file creation sends expected_sha256 as the text "null" or an invented
hash. The same field written as {type: [X, "null"]} works. This module rewrites a
copy of the schemas for a flavour that opts in; every other flavour sends them
unchanged.

The rewrite keeps the schema's meaning or does nothing: the inner branch must be
one non-null type using only keywords that never reject null, and the keys next to
anyOf only annotations that the inner branch does not repeat. Anything else
($ref, const, not, allOf, unions, ...) keeps its anyOf form.
"""
from __future__ import annotations

import copy
from typing import Any

NULL = {"type": "null"}
# What the inner branch may hold: title/description, and assertions that apply to
# strings or numbers only. enum is handled below: it constrains every type, so null
# is added to it. Not here: format (a custom format may reject null), and
# default/examples (inside the branch they do not apply to null; merged they would).
NULL_SAFE = frozenset({"type", "enum", "title", "description", "pattern", "minLength", "maxLength",
                       "minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum", "multipleOf"})
# What may stand next to anyOf: annotations of the whole field.
ANNOTATIONS = frozenset({"title", "description", "default", "examples"})
# Keywords whose values are data, not schemas: never walked into. (A property that
# happens to carry one of these names is then left as it is, which is safe.)
LITERALS = frozenset({"enum", "const", "default", "examples"})


def _rewrite(node: dict[str, Any]) -> dict[str, Any]:
    variants = node.get("anyOf")
    if not isinstance(variants, list) or len(variants) != 2 or NULL not in variants:
        return node
    inner = variants[1 - variants.index(NULL)]
    kind = inner.get("type") if isinstance(inner, dict) else None
    if not isinstance(kind, str) or kind == "null" or not set(inner) <= NULL_SAFE:
        return node
    outer = {key: value for key, value in node.items() if key != "anyOf"}
    if not set(outer) <= ANNOTATIONS or set(outer) & set(inner):
        return node
    merged = {**outer, **inner, "type": [kind, "null"]}
    if isinstance(merged.get("enum"), list) and None not in merged["enum"]:
        merged["enum"] = [*merged["enum"], None]
    return merged


def _walk(value: Any) -> Any:
    if isinstance(value, list):
        return [_walk(item) for item in value]
    if isinstance(value, dict):
        return _rewrite({key: item if key in LITERALS else _walk(item) for key, item in value.items()})
    return value


def nullable_type_list(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """A rewritten copy of chat-format tools; the input is not changed."""
    return [_walk(copy.deepcopy(tool)) for tool in tools]
