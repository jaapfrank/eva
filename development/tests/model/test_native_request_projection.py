"""Cross-check the production projection before any transport can run."""
from __future__ import annotations

import json
from itertools import product
from unittest.mock import patch

import httpx2
import pytest

from eva.adapters.model import codex_projection as projection
from eva.adapters.model.openai_codex_provider import CodexProviderError, _codex_compatible_request
from eva.adapters.model.tool_namespaces import direct_tool_hints
from eva.application.request_measurement import RequestMeasurement, RequestShape, request_series
from eva.contracts.canonical_json import canonical_json_bytes


def _request(**updates):
    data = {
        "model": "gpt-6-sol", "store": False, "stream": True, "instructions": "Beantwoord kort.",
        "input": [
            {"role": "system", "content": "Regels\n\t👋"},
            {"content": "INVOER-TEST", "role": "user"},
            {"role": "assistant", "content": "Ik kijk even."},
            {"type": "function_call", "name": "get_delegated_work", "namespace": "old", "arguments": "{}"},
            {"type": "function_call_output", "call_id": "ref", "output": "RESULTAAT-TEST"},
        ],
        "prompt_cache_key": "fixture/scope", "text": {"verbosity": "low"},
    }
    return httpx2.Request("POST", "https://local.invalid/responses", json={**data, **updates})


def _function(name):
    return {"name": name, "type": "function", "description": "Bèta\x7f 🧑‍🍳 TEST-DESCRIPTION",
            "parameters": {"required": [], "properties": {"a": {"type": "string"}}}}


def test_native_projection_preserves_every_byte_and_counter(monkeypatch):
    for grouped, hint, collision, eager, disabled in product((False, True), repeat=5):
        monkeypatch.setenv("EVA_EXTERNAL_PROVIDERS_DISABLED", "home_assistant" if disabled else "")
        tools = [_function("search_public_info"), {"type": "tool_search"}]
        if not eager:
            tools.extend([_function("get_delegated_work"), _function("stop_delegated_work"),
                          _function("read_workspace_document"), _function("extension_é")])
        if collision:
            tools.insert(0, _function("eva_work_control"))
        request = _request(tools=tools)
        with direct_tool_hints(frozenset({"get_delegated_work"} if hint else ())):
            wire, key, shape = projection.project(request, grouped, None)
            projected = _codex_compatible_request(request, namespace_functions=grouped)
        body = json.loads(wire)
        assert projected.content == canonical_json_bytes(body) == wire
        assert projected.headers["session-id"] == key == "fixture/scope"
        assert int(projected.headers["content-length"]) == len(wire)
        assert shape == RequestShape.from_body(body)
        assert body["instructions"] == "Beantwoord kort.\n\nRegels\n\t👋"
        assert body["parallel_tool_calls"] is False and "text" not in body
        assert body["tool_choice"] == "auto"
        user, assistant, call, output = body["input"]
        assert user == dict(type="message", role="user", content="INVOER-TEST")
        assert assistant == dict(type="message", role="assistant", content="Ik kijk even.")
        assert output == dict(type="function_call_output", call_id="ref", output="RESULTAAT-TEST")
        assert call["arguments"] == "{}" and call["name"] == "get_delegated_work"
        if not grouped:
            assert body["tools"] == tools and call["namespace"] == "old"
        else:
            expected_namespace = "old" if eager else None if hint else (
                "get_delegated_work" if collision else "eva_work_control"
            )
            assert call.get("namespace") == expected_namespace
            assert ({"type": "tool_search"} in body["tools"]) == (collision or not eager)
            flat = [child for t in body["tools"] if t["type"] != "tool_search"
                    for child in t.get("tools", [t])]
            assert [t["name"] for t in flat] == [t["name"] for t in tools if "name" in t]
            for t in flat:
                direct = t["name"] == "search_public_info" or (hint and t["name"] == "get_delegated_work")
                assert t == dict(_function(t["name"]), defer_loading=not direct)
        assert json.loads(request.content)["tools"] == tools


def test_native_summary_is_compatible_with_direct_measurements_and_retains_no_text(capsys):
    tools = [_function("SENSITIVE-NAME"), _function("stop_delegated_work")]
    with request_series():
        for i, current in enumerate([tools, tools, tools[::-1], tools[:1]]):
            request = _request(tools=current)
            wire, _, counters = projection.project(request, False, None)
            assert counters == RequestShape.from_body(json.loads(wire))
            measurement = RequestMeasurement(counters if i else json.loads(wire), route="sdk")
            assert measurement.fields["tool_order_changed"] == [None, 0, 1, None][i]
            assert measurement.fields["tool_set_changed"] == [None, 0, 0, 1][i]
            assert measurement.fields["tool_count"] == len(current)
            text = repr(vars(measurement)) + repr(counters) + capsys.readouterr().out
            assert not any(v in text for v in ("SENSITIVE-NAME", "TEST-DESCRIPTION", "INVOER-TEST",
                                                "RESULTAAT-TEST", "fixture/scope"))


@pytest.mark.parametrize("changes", [
    {"store": True}, {"stream": False}, {"parallel_tool_calls": True}, {"extra_field": "x"},
    {"input": []}, {"input": [{"role": "system", "content": "hello"}]},
    {"input": [{"role": "developer", "content": "hello"}]},
    {"prompt_cache_key": "wrong\r\nheader"}, {"tools": "x"},
])
def test_invalid_projection_stays_rejected(changes):
    with pytest.raises(CodexProviderError, match="Codex provider configuration"):
        projection.project(_request(**changes), True, None)


@pytest.mark.parametrize("changes,exception,detail", [
    ({"instructions": "e\u0301"}, ValueError, "all strings and object keys must be NFC normalized"),
    ({"instructions": "\uffff"}, ValueError, "Unicode noncharacters are forbidden"),
    ({"instructions": "nul\0"}, ValueError, "NUL is forbidden"),
    ({"tools": [None]}, AttributeError, "'NoneType' object has no attribute 'get'"),
    ({"tools": [{"type": "function"}]}, KeyError, "'name'"),
    ({"tools": [{"type": "namespace", "tools": [1], "name": "broken"}, _function("abc")]},
     AttributeError, "'int' object has no attribute 'get'"),
    ({"reasoning": {"value": 1.5}}, ValueError, "floating-point JSON numbers are forbidden; use scaled integers"),
    ({"reasoning": {"value": 1 << 53}}, ValueError, "JSON integer exceeds the exact I-JSON interoperable range"),
    ({"reasoning": {"value": [1] * 1025}}, ValueError, "maximum JSON array length exceeded"),
    ({"instructions": "x" * 1_048_576}, ValueError, "canonical payload exceeds 1048576 bytes"),
])
def test_invalid_sdk_inputs_preserve_diagnostics(changes, exception, detail):
    with pytest.raises(exception) as got:
        projection.project(_request(**changes), True, None)
    assert str(got.value) == detail


def test_native_contract_limits_and_content_length():
    for special in ("\n\t", "IJsselmeer", "हिन्दी", "👋🏽", "日本語"):
        request = _request(instructions=special, reasoning={"number": -(2**53-1), "v": [True]*1024})
        wire, _, counters = projection.project(request, False, None)
        body = json.loads(wire)
        assert body["instructions"] == special + "\n\nRegels\n\t👋"
        assert body["reasoning"] == {"number": -(2**53-1), "v": [True]*1024}
        assert counters == RequestShape.from_body(body)
        assert wire == canonical_json_bytes(body)


def test_explicit_projection_uses_the_same_wire_and_exports_only_selected_fields():
    req = _request(tools=[_function("get_delegated_work")])
    wire, _, _ = projection.project(req, True, None)
    projected = {}
    assert _codex_compatible_request(req, namespace_functions=True, projected=projected).content == wire
    body = json.loads(wire)
    assert projected == {key: body[key] for key in ("tools", "instructions", "model")}


@pytest.mark.parametrize("encoding", ["utf-8-sig", "utf-16", "utf-32"])
def test_unusual_sdk_envelopes_keep_native_output_and_limits(encoding):
    req = _request(parallel_tool_calls=0, text={"ignored": 1.5})
    raw = req.content.decode().encode(encoding)
    adapted = httpx2.Request("POST", req.url, content=raw)
    assert projection.project(adapted, True, None) == projection.project(_request(), True, None)


def test_many_system_messages_can_collapse_but_output_must_fit_the_limit():
    messages = [{"role": "system", "content": "x"}] * 1025 + [{"role": "user", "content": "test"}]
    wire, _, _ = projection.project(_request(input=messages), True, None)
    assert len(json.loads(wire)["input"]) == 1
    with pytest.raises(ValueError, match="maximum JSON array length"):
        projection.project(_request(input=[messages[-1]] * 1025), True, None)


def test_literal_and_escaped_schema_keys_are_always_data():
    marker = "$serde_json::private::RawValue"
    req = _request(tools=[dict(_function("example"), parameters={marker: "42"})])
    for key in (marker.encode(), b"\\u0024serde_json::private::RawValue", b"$s\\u0065rde_json::private::RawValue"):
        wire = req.content.replace(marker.encode(), key)
        request = httpx2.Request("POST", req.url, content=wire)
        projected, _, _ = projection.project(request, True, None)
        assert json.loads(projected)["tools"][1]["tools"][0]["parameters"] == {marker: "42"}
        assert projected == projection.project(req, True, None)[0]
    disguised = _request(input=[{marker: json.dumps({"role": "user", "content": "not a message"})}])
    with pytest.raises(RuntimeError, match="configuration"):
        projection.project(disguised, True, None)


@pytest.mark.parametrize("target", ["rules", "unicode"])
def test_callback_cancellation_is_never_retried(target):
    request = _request(tools=[_function("example")])
    callback = "eva.adapters.model.tool_namespaces.presentation_rules" if target == "rules" else "unicodedata.is_normalized"
    with patch(callback, side_effect=KeyboardInterrupt) as interrupted:
        with pytest.raises(KeyboardInterrupt):
            projection.project(request, True, None)
        interrupted.assert_called_once()


def test_normal_projection_keeps_the_request_out_of_python_json():
    request = _request()
    with patch.object(projection.json, "loads", side_effect=AssertionError("unexpected Python decode")):
        wire, _, shape = projection.project(request, False, None)
    assert shape == RequestShape.from_body(json.loads(wire))


def test_unread_sdk_body_is_a_configuration_error():
    request = httpx2.Request("POST", "https://local.invalid/responses", content=iter([b"{}"]))
    with pytest.raises(CodexProviderError, match="configuration"):
        projection.project(request, False, None)
