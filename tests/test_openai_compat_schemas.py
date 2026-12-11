"""openai_compat nullable_type_list: rewrite only where the schema keeps its meaning."""
import copy
import json

from boring_pirates.common.tools import TOOLS
from boring_pirates.openai_compat.schemas import nullable_type_list

NULL = {"type": "null"}


def one(schema):
    """Rewrite a single property schema through the public function."""
    tool = {"type": "function", "function": {"name": "t", "parameters": {"type": "object", "properties": {"p": schema}}}}
    return nullable_type_list([tool])[0]["function"]["parameters"]["properties"]["p"]


def test_plain_nullable_field_becomes_a_type_list_with_its_annotations():
    schema = {"anyOf": [{"type": "integer", "minimum": 0}, NULL], "default": None, "title": "Offset"}
    assert one(schema) == {"default": None, "title": "Offset", "minimum": 0, "type": ["integer", "null"]}


def test_null_order_and_enum():
    assert one({"anyOf": [NULL, {"type": "string"}]}) == {"type": ["string", "null"]}
    assert one({"anyOf": [{"type": "string", "enum": ["lf", "crlf"]}, NULL]})["enum"] == ["lf", "crlf", None]


def test_shapes_whose_meaning_could_change_are_left_alone():
    unchanged = [
        {"anyOf": [{"type": "string", "not": NULL}, NULL]},          # moving 'not' out would reject null
        {"anyOf": [{"const": "only", "type": "string"}, NULL]},       # const pins one value
        {"anyOf": [{"$ref": "#/$defs/Node"}, NULL]},
        {"anyOf": [{"type": "integer"}, {"type": "string"}, NULL]},   # a real union
        {"anyOf": [{"type": "null", "description": "x"}, NULL]},      # would become [null, null]
        {"anyOf": [{"type": ["string", "integer"]}, NULL]},
        {"anyOf": [{"type": "string", "title": "inner"}, NULL], "title": "outer"},  # conflicting annotation
        {"anyOf": [{"type": "string"}, NULL], "minLength": 3},        # an assertion beside anyOf
        {"anyOf": [{"type": "string", "format": "non-null"}, NULL]},  # a custom format may reject null
        {"anyOf": [{"type": "string", "default": "x"}, NULL]},       # inner default would apply to null
    ]
    for schema in unchanged:
        assert one(copy.deepcopy(schema)) == schema, schema


def test_literal_values_are_data_not_schemas():
    nullable = {"anyOf": [{"type": "string"}, NULL]}
    for key in ("enum", "const", "default", "examples"):
        schema = {"type": "object", key: [copy.deepcopy(nullable)] if key in ("enum", "examples") else copy.deepcopy(nullable)}
        assert one(copy.deepcopy(schema)) == schema, key


def test_nested_schemas_are_rewritten():
    schema = {"type": "array", "items": {"anyOf": [{"type": "string"}, NULL]}}
    assert one(schema)["items"] == {"type": ["string", "null"]}


def test_the_input_is_not_changed():
    tools = [{"type": "function", "function": tool} for tool in TOOLS]
    before = json.dumps(tools, sort_keys=True)
    nullable_type_list(tools)
    assert json.dumps(tools, sort_keys=True) == before


def test_the_shared_tools_carry_no_nullable_any_of_after_the_rewrite():
    tools = [{"type": "function", "function": tool} for tool in TOOLS]
    assert '"anyOf"' in json.dumps(tools)  # precondition: the shared schemas use the anyOf form
    rewritten = json.dumps(nullable_type_list(tools))
    assert '{"type": "null"}' not in rewritten
