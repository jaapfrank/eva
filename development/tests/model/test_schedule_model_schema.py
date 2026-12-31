"""Scheduling guidance is shorter only for unchanged, registered model definitions."""
from copy import deepcopy
from dataclasses import replace

import pytest
from jsonschema import Draft202012Validator
from pydantic_ai.profiles.openai import OpenAIJsonSchemaTransformer

from eva.adapters.model.pydantic_conversation import _descriptor_tool, _input_tokenizer
from eva.adapters.postgres.delegated_work_actions import PostgresDelegatedWorkActions
from eva.contracts.canonical_json import canonical_json_bytes


def _rules(schema):
    if isinstance(schema, dict):
        return {key: _rules(value) for key, value in schema.items() if key != "description"}
    if isinstance(schema, list):
        return [_rules(item) for item in schema]
    return schema


@pytest.mark.parametrize("name,limit", [("schedule_digital_work", 1450), ("schedule_work_resume", 155)])
def test_schedule_view_keeps_every_rule_and_unmodified_extensions(name, limit):
    tools = PostgresDelegatedWorkActions.conversation_tools(include_digital=True)
    descriptor = next(d for d in tools if d.name == name)
    original = deepcopy(descriptor.input_schema)
    tool = _descriptor_tool(descriptor)
    assert descriptor.input_schema == original
    assert _rules(tool["parameters"]) == _rules(original)
    assert tool["strict"] and tool["name"] == name and tool["type"] == "function"
    encoded = canonical_json_bytes(dict(tool, defer_loading=True)).decode()
    assert len(_input_tokenizer().encode_ordinary(encoded)) <= limit
    for other in (replace(descriptor, description="Other instructions."),
                  replace(descriptor, input_schema={**original, "description": "Changed."})):
        projected = _descriptor_tool(other)
        assert projected["description"] == other.description
        assert projected["parameters"] == other.input_schema


def test_strict_schedule_examples_before_and_after_projection():
    tools = PostgresDelegatedWorkActions.conversation_tools(include_digital=True)
    descriptor = next(d for d in tools if d.name == "schedule_digital_work")
    tool = _descriptor_tool(descriptor)
    raw = (descriptor.input_schema, tool["parameters"])
    schemas = [OpenAIJsonSchemaTransformer(deepcopy(s), strict=True).walk() for s in raw]
    assert _rules(schemas[0]) == _rules(schemas[1])
    validators = [Draft202012Validator(s) for s in raw]
    before, after = (Draft202012Validator(s) for s in schemas)
    start = "2026-10-19T13:00:00Z"
    defaults = dict.fromkeys(schemas[0]["properties"]["schedule"]["properties"])
    edit = {"field": "Test", "value": "A"}
    for valid, options in [
        (True, {"run_at": start}),
        (True, {"run_at": start, "repeat_minutes": 43200, "repeat_basis": "iedere 30 dagen"}),
        (True, {"run_at": start, "repeat_minutes": {"daily_at": "15:00", "timezone": "Europe/Amsterdam",
                                                    "grace_minutes": None}, "repeat_basis": "dagelijks"}),
        (True, {"after_schedule_id": ["a", "b"]}),
        (True, {"website_url": "https://example.test/edit", "website_action": {
            "steps": [edit, {"field": "Kleur", "value": "Blauw"}], "via": ["Menu"]}}),
        (True, {"after_login": "source"}),
        (False, {"repeat_minutes": 0}),
        (False, {"repeat_minutes": 43201}),
        (False, {"after_work_id": ["a"]}),
        (False, {"after_schedule_id": list("abcdefg")}),
        (False, {"website_action": {"steps": [edit]}}),
        (False, {"website_action": {**edit, "value": False}}),
        (False, {"watch": {"action_name": "read"}}),
        (False, {"task": ""}),
        (False, {"unknown": "extra"}),
    ]:
        args = {"schedule": {**defaults, "task": "Controleer de bron.", **options}}
        assert [v.is_valid(args) for v in validators] == [valid, valid]
        # The provider transformer may omit minLength. Its acceptance must stay identical.
        assert before.is_valid(args) == after.is_valid(args)
