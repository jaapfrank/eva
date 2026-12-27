"""One content-free record per network dispatch. No calls to a model service."""
from email.message import Message
from io import BytesIO
import json
from urllib.error import HTTPError

import pytest

from eva.adapters.model import pydantic_conversation as adapter
from eva.adapters.model.contracts import ConversationModelError
from eva.application.request_measurement import request_series
from tests.model.test_hosted_research_usage import terminal, run
from tests.model.test_pydantic_conversation_model import TOOL, _generate, _phase_transport_adapter


def observations(capsys):
    lines = capsys.readouterr().out.splitlines()
    assert "CANARY" not in repr(lines)
    return [json.loads(line) for line in lines if "eva_model_transport" in line]


def test_sdk_retry_uses_the_same_phase_without_counting_local_estimates(tmp_path, monkeypatch, capsys):
    model, _, requests, _ = _phase_transport_adapter(tmp_path, monkeypatch, [("tool", ())], reasoning_first=True)
    with request_series():
        result = _generate(model, available_actions=(TOOL.name,))
        _generate(model, available_actions=(TOOL.name,))
    first, retry, following = rows = observations(capsys)
    assert len(requests) == len(rows) == 3
    assert [r["instruction_characters"] for r in rows] == [len(req["instructions"]) for req in requests]
    assert len({row["request_group"] for row in rows}) == 1
    assert [row["request_index"] for row in rows] == [1, 2, 3]
    assert [row["phase_index"] for row in rows] == [0, 0, 1]
    assert first["tools_changed"] is None and retry["tools_changed"] == following["tools_changed"] == 0
    assert first["input_tokens"] + retry["input_tokens"] == result.usage.input_tokens == 34
    assert first["output_tokens"] + retry["output_tokens"] == result.usage.output_tokens == 14
    assert first["tool_count"] == len(requests[0]["tools"]) > 0
    assert TOOL.name not in json.dumps(rows)
    for row in rows:
        assert row["route"] == "sdk" and row["duration_ms"] >= 0
        assert row["cached_input_tokens"] == 0
        assert row["cache_write_tokens"] is row["cache_lifetime_seconds"] is None


def stream(cached=12):
    event = terminal()
    event["response"]["usage"]["input_tokens_details"] = {"cached_tokens": cached}
    return BytesIO(("data: " + json.dumps(event) + "\n\n").encode())


def test_independent_tool_membership_order_schema_and_auth_retry(tmp_path, monkeypatch, capsys):
    model = adapter.PydanticConversationModel(auth_file=tmp_path / "never")
    auth = iter(range(8))
    monkeypatch.setattr(model, "_load_auth", lambda: (f"CANARY-{next(auth)}", "CANARY"))
    sent = []

    def respond(request, **kwargs):
        sent.append(request)
        if len(sent) == 1:
            raise HTTPError(request.full_url, 401, "CANARY", Message(), BytesIO())
        return stream()

    monkeypatch.setattr(adapter.urllib.request, "urlopen", respond)
    first, second = ({"type": "function", "name": f"CANARY-{i}"} for i in range(2))

    def submit(tools):
        body = {"input": ["CANARY"], "model": "CANARY", "prompt_cache_key": "CANARY", "tools": tools}
        model._request_using(body, model._parse_research_sse, include_usage=True)
        assert json.loads(sent[-1].data) == body

    with request_series():
        submit([first, second])
        submit([second, first])
        submit([second, dict(first, parameters={"CANARY": True})])
        submit([])
    submit([])
    error, retry, reorder, schema, empty, new = observations(capsys)
    assert error["response_status"] == 401 and error["input_tokens"] is error["cached_input_tokens"] is None
    assert retry["phase_index"] == error["phase_index"] == 0 and retry["tools_changed"] == 0
    assert retry["input_tokens"] == 20 and retry["output_tokens"] == 5 and retry["cached_input_tokens"] == 12
    assert reorder["tool_set_changed"] == 0 and reorder["tool_order_changed"] == 1
    assert schema["tools_changed"] == 1 and schema["tool_set_changed"] == schema["tool_order_changed"] == 0
    assert empty["tool_count"] == 0 and empty["tool_set_changed"] == 1 and empty["tool_order_changed"] is None
    assert empty["request_group"] != new["request_group"] and new["tools_changed"] is None


@pytest.mark.parametrize("cached", [None, True, 21, -1, "10"])
def test_direct_unknown_is_not_a_cache_miss(tmp_path, monkeypatch, capsys, cached):
    event = terminal()
    event["response"]["usage"]["input_tokens_details"] = {"cached_tokens": cached}
    run(monkeypatch, tmp_path, [event])
    row, = observations(capsys)
    assert row["input_tokens"] == 20 and row["cached_input_tokens"] is None


def test_direct_duplicate_is_not_usage(tmp_path, monkeypatch, capsys):
    with pytest.raises(ConversationModelError):
        run(monkeypatch, tmp_path, [terminal(), terminal()])
    row, = observations(capsys)
    assert row["input_tokens"] is row["output_tokens"] is row["cached_input_tokens"] is None


def test_direct_observation_does_not_require_usage_or_a_working_log(tmp_path, monkeypatch, capsys):
    model = adapter.PydanticConversationModel(auth_file=tmp_path / "never")
    monkeypatch.setattr(model, "_load_auth", lambda: ("CANARY", "CANARY"))
    packet = b'data: {"type":"response.output_text.delta","delta":"CANARY"}\n\n'
    monkeypatch.setattr(adapter.urllib.request, "urlopen", lambda *a, **k: BytesIO(packet))
    assert model._request({"input": []}) == ("CANARY", None)
    row, = observations(capsys)
    assert row["route"] == "direct" and row["input_tokens"] is row["output_tokens"] is None

    def broken(*args, **kwargs):
        raise BrokenPipeError

    monkeypatch.setattr("eva.adapters.model.openai_codex_provider.print", broken, raising=False)
    assert model._request({"input": []}) == ("CANARY", None)


def test_phase_time_includes_retry_and_excludes_gap_between_calls(monkeypatch, capsys):
    from eva.application import request_measurement as metrics
    from tools.report_model_requests import summarize

    clock = [0.0]
    monkeypatch.setattr(metrics, "monotonic", lambda: clock[0])
    with request_series(conversation=True):
        with metrics.request_phase():
            for _ in range(2):
                call = metrics.RequestMeasurement({"instructions": "éCANARY"}, route="sdk")
                clock[0] += 0.1
                call.finish()
                assert call.fields["instruction_characters"] == 7
                assert "CANARY" not in repr(vars(call))
                clock[0] += 0.2
        clock[0] += 80
        with pytest.raises(RuntimeError), metrics.request_phase():
            metrics.RequestMeasurement({}, route="direct")
            clock[0] += 0.4
            raise RuntimeError("CANARY")
    lines = capsys.readouterr().out.splitlines()
    assert "CANARY" not in repr(lines)
    first, failed, turn = map(json.loads, lines)
    assert first["duration_ms"] == 600 and failed["duration_ms"] == 400
    assert turn["completed_phases"] == 1 and turn["requests"] == 3
    summary = summarize(lines + lines)
    assert summary["model_phases"]["initial"]["duration_ms_sum"] == 600
    assert summary["model_phases"]["follow_up"]["failed"] == 1
    assert summary["completed_turns"] == dict(turns=1, requests=3, completed_phases=1)


def test_no_turn_for_probes_private_series_or_aborted_conversation(capsys):
    from eva.application import request_measurement as metrics

    with request_series(conversation=True), metrics.request_phase():
        pass
    with request_series(), metrics.request_phase():
        metrics.RequestMeasurement({}, route="direct")
    with pytest.raises(ValueError), request_series(conversation=True), metrics.request_phase():
        metrics.RequestMeasurement({}, route="sdk")
        raise ValueError()
    assert [json.loads(s)["event"] for s in capsys.readouterr().out.splitlines()] == ["eva_model_phase"] * 2
