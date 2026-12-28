"""Cross-check the production projection before any transport can run."""
from __future__ import annotations

import json
from itertools import product
from unittest.mock import patch

import httpx2
import pytest

from eva.adapters.local_tokenizer import native_text
from eva.adapters.model import codex_projection as projection
from eva.adapters.model.openai_codex_provider import _codex_compatible_request
from eva.adapters.model.tool_namespaces import direct_tool_hints
from eva.application.request_measurement import RequestMeasurement, RequestShape, request_series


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


def _reference(request, namespaces):
    wire, key, body = projection.project_python(request, namespaces)
    return wire, key, RequestShape.from_body(body)


def _require_native():
    if not getattr(native_text(), "project_request", None):
        pytest.skip("native request projection not installed")


def test_native_projection_preserves_every_byte_and_counter(monkeypatch):
    _require_native()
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
            expected = _reference(request, grouped)
            with patch.object(projection, "project_python", side_effect=AssertionError("unexpected fallback")):
                assert projection.project(request, grouped, None) == expected
                projected = _codex_compatible_request(request, namespace_functions=grouped)
                assert projected.content == expected[0]
                assert projected.headers["session-id"] == expected[1]
                assert int(projected.headers["content-length"]) == len(projected.content)
        assert json.loads(request.content)["tools"] == tools


def test_native_summary_is_compatible_with_direct_measurements_and_retains_no_text(capsys):
    _require_native()
    tools = [_function("SENSITIVE-NAME"), _function("stop_delegated_work")]
    with request_series():
        for i, current in enumerate([tools, tools, tools[::-1], tools[:1]]):
            request = _request(tools=current)
            expected = _reference(request, False)
            with patch.object(projection, "project_python", side_effect=AssertionError):
                _, _, counters = projection.project(request, False, None)
            assert counters == expected[2]
            measurement = RequestMeasurement(counters if i else json.loads(expected[0]), route="sdk")
            assert measurement.fields["tool_order_changed"] == [None, 0, 1, None][i]
            assert measurement.fields["tool_set_changed"] == [None, 0, 0, 1][i]
            assert measurement.fields["tool_count"] == len(current)
            text = repr(vars(measurement)) + repr(counters) + capsys.readouterr().out
            assert not any(v in text for v in ("SENSITIVE-NAME", "TEST-DESCRIPTION", "INVOER-TEST",
                                                "RESULTAAT-TEST", "fixture/scope"))


@pytest.mark.parametrize("changes", [
    {"store": True}, {"stream": False}, {"parallel_tool_calls": True}, {"extra_field": "x"},
    {"input": []}, {"input": [{"role": "system", "content": "hello"}]},
    {"input": [{"role": "developer", "content": "hello"}]}, {"instructions": "e\u0301"},
    {"instructions": "\uffff"}, {"instructions": "nul\0"}, {"prompt_cache_key": "wrong\r\nheader"},
    {"tools": "x"}, {"tools": [None]}, {"tools": [{"type": "function"}]},
    {"tools": [{"type": "namespace", "tools": [1], "name": "broken"}, _function("abc")]},
    {"reasoning": {"value": 1.5}}, {"reasoning": {"value": 1 << 53}},
    {"reasoning": {"value": [1] * 1025}}, {"instructions": "x" * 1_048_576},
])
def test_invalid_projection_stays_rejected_with_the_same_error(changes):
    request = _request(**changes)
    with pytest.raises((ValueError, RuntimeError, TypeError, KeyError, AttributeError)) as ref:
        _reference(request, True)
    with pytest.raises(type(ref.value)) as got:
        projection.project(request, True, None)
    assert str(got.value) == str(ref.value)


def test_native_contract_limits_and_content_length():
    _require_native()
    for special in ("\n\t", "IJsselmeer", "हिन्दी", "👋🏽", "日本語"):
        request = _request(instructions=special, reasoning={"number": -(2**53-1), "v": [True]*1024})
        expected = _reference(request, False)
        with patch.object(projection, "project_python", side_effect=AssertionError):
            assert projection.project(request, False, None) == expected


def test_explicit_projection_and_missing_extension_still_use_the_reference(monkeypatch):
    req = _request(tools=[_function("get_delegated_work")])
    wire, _, body = projection.project_python(req, True)
    projected = {}
    assert _codex_compatible_request(req, namespace_functions=True, projected=projected).content == wire
    assert projected == {key: body[key] for key in ("tools", "instructions", "model")}
    monkeypatch.setattr("eva.adapters.local_tokenizer.native_text", lambda: None)
    assert _codex_compatible_request(req, namespace_functions=True).content == wire


def test_literal_and_escaped_schema_keys_are_always_data():
    _require_native()
    marker = "$serde_json::private::RawValue"
    req = _request(tools=[dict(_function("example"), parameters={marker: "42"})])
    for key in (marker.encode(), b"\\u0024serde_json::private::RawValue", b"$s\\u0065rde_json::private::RawValue"):
        wire = req.content.replace(marker.encode(), key)
        request = httpx2.Request("POST", req.url, content=wire)
        expected = _reference(request, True)
        with patch.object(projection, "project_python", side_effect=AssertionError):
            assert projection.project(request, True, None) == expected
    disguised = _request(input=[{marker: json.dumps({"role": "user", "content": "not a message"})}])
    with pytest.raises(RuntimeError, match="configuration"):
        projection.project(disguised, True, None)


@pytest.mark.parametrize("target", ["rules", "unicode"])
def test_callback_cancellation_is_never_retried(target):
    _require_native()
    request = _request(tools=[_function("example")])
    callback = "eva.adapters.model.tool_namespaces.presentation_rules" if target == "rules" else "unicodedata.is_normalized"
    with patch(callback, side_effect=KeyboardInterrupt) as interrupted, patch.object(
            projection, "project_python", side_effect=AssertionError):
        with pytest.raises(KeyboardInterrupt):
            projection.project(request, True, None)
        interrupted.assert_called_once()
