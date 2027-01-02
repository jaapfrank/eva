"""Grouping must change presentation only, including retained-call replay."""
import json
import httpx2
from eva.adapters.model.tool_namespaces import _GROUPS
from eva.adapters.model.openai_codex_provider import _codex_compatible_request


def tool(name):
    return {"type": "function", "name": name, "description": "Original details for " + name,
            "parameters": {"type": "object", "properties": {}, "additionalProperties": False}, "strict": True}


def project_tools(tools):
    """Observe the replay mapping on the actual request, without sending it."""
    calls = [
        {"type": "function_call", "name": item["name"], "namespace": "previous",
         "call_id": f"retained-{i}", "arguments": "{}"}
        for i, item in enumerate(tools) if item["type"] == "function"
    ]
    body = {"model": "gpt-6-sol", "store": False, "stream": True, "instructions": "Answer.",
            "input": [{"role": "user", "content": "Review."}, *calls], "tools": tools}
    request = httpx2.Request("POST", "https://example.invalid/responses", json=body)
    projected = json.loads(_codex_compatible_request(request, namespace_functions=True).content)
    replayed = projected["input"][1:]
    assert [call["call_id"] for call in replayed] == [call["call_id"] for call in calls]
    mapping = {call["name"]: call["namespace"] for call in replayed if "namespace" in call}
    return projected["tools"], mapping


def test_public_lookup_is_eager_only_when_already_authorized():
    groups, mapping = project_tools([tool("search_public_info"), tool("get_delegated_work")])
    assert groups[0] == {"type": "tool_search"}
    assert groups[1] == {**tool("search_public_info"), "defer_loading": False}
    assert groups[2]["tools"][0]["defer_loading"] is True
    assert mapping == {"get_delegated_work": "eva_work_control"}
    groups, mapping = project_tools([tool("get_delegated_work")])
    assert "search_public_info" not in mapping


def test_direct_lookup_replay_has_no_discovery_namespace():
    call = {"type": "function_call", "name": "search_public_info", "namespace": "search_public_info",
        "call_id": "retained", "arguments": "{}"}
    body = {"model": "gpt-6-sol", "store": False, "stream": True, "instructions": "Answer",
        "input": [call], "tools": [tool("search_public_info")]}
    request = httpx2.Request("POST", "https://example.invalid/responses", json=body)
    projected = json.loads(_codex_compatible_request(request, namespace_functions=True).content)
    assert "namespace" not in projected["input"][0]
    assert projected["tools"] == [{**tool("search_public_info"), "defer_loading": False}]


def test_grouping_retains_exact_definitions_and_authorized_subset():
    original = [tool("get_delegated_work"), tool("stop_delegated_work"), tool("new_extension"), {"type": "tool_search"}]
    snapshot = json.dumps(original)
    grouped, mapping = project_tools(original)
    functions = [f for group in grouped if group["type"] == "namespace" for f in group["tools"]]
    assert functions == [{**f, "defer_loading": True} for f in original if f["type"] == "function"]
    assert mapping == {"get_delegated_work": "eva_work_control", "stop_delegated_work": "eva_work_control", "new_extension": "new_extension"}
    assert json.dumps(original) == snapshot
    assert grouped[-1] == {"type": "tool_search"}
    one, mapping = project_tools([original[0]])
    assert one[0] == {"type": "tool_search"}
    assert len(one[1]["tools"]) == 1
    assert mapping["get_delegated_work"] == "eva_work_control"
    assert all(len(names) <= 8 for _, _, names in _GROUPS)
    names = [name for _, _, group in _GROUPS for name in group]
    assert len(names) == len(set(names))


def test_unknown_extension_with_group_name_does_not_merge_with_reserved_group():
    groups, mapping = project_tools([tool("get_delegated_work"), tool("eva_work_control")])
    assert mapping == {"get_delegated_work": "get_delegated_work", "eva_work_control": "eva_work_control"}
    assert groups[0] == {"type": "tool_search"}
    assert len(groups) == 3 and all(len(group["tools"]) == 1 for group in groups[1:])


def test_old_individual_namespace_receipt_projects_to_current_group_without_new_action():
    call = {"type": "function_call", "name": "get_delegated_work", "namespace": "get_delegated_work",
            "call_id": "already-completed", "arguments": "{}"}
    output = {"type": "function_call_output", "call_id": call["call_id"], "output": "Saved result"}
    body = {"model": "gpt-6-sol", "store": False, "stream": True, "instructions": "Answer from the result.",
            "input": [{"role": "user", "content": "Read my task result."}, call, output],
            "tools": [tool("get_delegated_work"), tool("stop_delegated_work")]}
    request = httpx2.Request("POST", "https://example.invalid/responses", json=body)
    projected = json.loads(_codex_compatible_request(request, namespace_functions=True).content)
    assert projected["input"][1] == {**call, "namespace": "eva_work_control"}
    assert projected["input"][2] == output
    assert len(projected["tools"]) == 2  # Search plus one group.


def test_household_destination_is_direct_only_when_authorized():
    definition = tool("set_household_work_destination")
    groups, mapping = project_tools([definition])
    assert groups == [{**definition, "defer_loading": False}] and mapping == {}
    groups, mapping = project_tools([tool("get_delegated_work")])
    assert "set_household_work_destination" not in json.dumps(groups)


def test_daily_household_actions_stay_direct_beside_native_tool_search(monkeypatch):
    monkeypatch.delenv("EVA_EXTERNAL_PROVIDERS_DISABLED", raising=False)
    direct = [tool("beheer_gezinsbord"), tool("control_or_read_smart_home")]
    groups, mapping = project_tools([*direct, tool("read_personal_source")])
    assert groups[0] == {"type": "tool_search"}
    assert groups[1:3] == [dict(t, defer_loading=False) for t in direct]
    assert mapping == {"read_personal_source": "read_personal_source"}
