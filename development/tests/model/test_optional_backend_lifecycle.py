"""Count actual connection reads and SDK closes with an in-process transport."""
import asyncio
import json
from types import SimpleNamespace

import httpx2
from pydantic_ai.models import ModelRequestParameters
import pytest
from tests.model.test_optional_model_providers import configured
from tests.model.test_pydantic_conversation_model import _identity, _memory, _turn

from eva.adapters.model.contracts import ConversationModelError
from eva.adapters.model.openai_codex_provider import CodexProviderError
from eva.adapters.model.optional_backends import (
    OptionalBackend,
    _classify_upstream_provider_error,
)
from eva.application.cancellation import WorkInterrupted
from eva.bootstrap.optional_model_providers import OptionalConversationModel


def test_selected_route_uses_one_snapshot_then_checks_again_before_dispatch(tmp_path, monkeypatch):
    from openai import AsyncOpenAI

    steps = []

    def handler(request):
        steps.append("dispatch")
        body = json.loads(request.content)
        assert "openai_prompt_cache_key" not in body
        chunk = {"id": "test", "object": "chat.completion.chunk", "created": 1, "model": body["model"],
                 "choices": [{"index": 0, "delta": {"content": "Hallo"}, "finish_reason": "stop"}]}
        usage = {**chunk, "choices": [], "usage": {"prompt_tokens": 12, "completion_tokens": 4, "total_tokens": 16}}
        wire = "".join(f"data: {json.dumps(part)}\n\n" for part in (chunk, usage)) + "data: [DONE]\n\n"
        return httpx2.Response(200, headers={"content-type": "text/event-stream"}, text=wire)

    baseline, control, identifier = configured(tmp_path, "openai_compatible", handler)
    control.settings.record_check(identifier, ready=True, usage=None)
    control.settings.select(identifier)
    connection = control.settings.connection
    close = AsyncOpenAI.close

    def read(key, *, selected):
        steps.append("read")
        assert selected and key == identifier
        return connection(key, selected=selected)

    async def closing(client):
        steps.append("close")
        await close(client)

    monkeypatch.setattr(control.settings, "connection", read)
    monkeypatch.setattr(AsyncOpenAI, "close", closing)
    model = OptionalConversationModel(baseline, control)
    result = model._run_configured_connection(identifier, _turn(), _identity(), _memory(), (), selected=True)
    assert result.text == "Hallo" and result.provider == "openai_compatible:test-model"
    assert steps == ["read", "read", "dispatch", "close"]


def test_blocked_budget_cannot_open_an_sdk_client(tmp_path, monkeypatch):
    baseline, control, identifier = configured(tmp_path, "openai_compatible", lambda _: pytest.fail())
    monkeypatch.setattr(control, "budget_blocked", lambda _: True)
    monkeypatch.setattr(httpx2, "AsyncClient", lambda **kwargs: pytest.fail("client created outside budget"))
    with pytest.raises(ConversationModelError, match="external model spend is disabled"):
        OptionalConversationModel(baseline, control)._run_configured_connection(identifier, _turn())


def test_withdrawal_between_creation_and_non_streaming_request_stops_dispatch(tmp_path):
    _, control, identifier = configured(tmp_path, "openai_compatible", lambda _: pytest.fail("sent after withdrawal"))
    backend = OptionalBackend(control.settings, identifier, transport=control.transport,
                              admission_check=lambda: control.settings.disable(identifier))
    with pytest.raises(CodexProviderError, match="protocol"):
        asyncio.run(backend.request([], None, ModelRequestParameters()))
    assert backend.client.is_closed()


@pytest.mark.parametrize(("code", "category"), [
    (400, "configuration"), (401, "credentials_rejected"), (402, "credentials_rejected"),
    (403, "credentials_rejected"), (408, "unavailable"), (413, "request_too_large"),
    (429, "rate_limited"), (503, "unavailable"), (True, "protocol"), ("429", "protocol"),
])
def test_nested_response_status_without_exception_text(code, category):
    class ResponseError(ValueError):
        response = SimpleNamespace(status_code=code)

    inner = ResponseError("private upstream body")
    outer = RuntimeError("private headers")
    outer.__cause__ = inner
    result = _classify_upstream_provider_error(outer)
    assert result is not None and result.category == category and "private" not in str(result)


def test_control_exceptions_and_cyclic_transport_chains():
    for error in (asyncio.CancelledError(), WorkInterrupted(), ConversationModelError("budget"), KeyboardInterrupt()):
        outer = TimeoutError()
        outer.__context__ = error
        assert _classify_upstream_provider_error(outer) is None
    original = ConnectionError()
    original.__cause__ = TimeoutError()
    original.__cause__.__cause__ = original
    result = _classify_upstream_provider_error(original)
    assert result is not None and result.category == "deadline"
    assert _classify_upstream_provider_error(CodexProviderError("rate_limited")) is None
    assert _classify_upstream_provider_error(RuntimeError("provider usage is unconfirmed")) is None


@pytest.mark.parametrize("kind", ["openai_compatible", "anthropic"])
def test_rotated_key_blocks_already_constructed_client(tmp_path, monkeypatch, kind):
    _, control, identifier = configured(tmp_path, kind, lambda _: pytest.fail("stale key dispatched"))
    adapter = OptionalBackend(control.settings, identifier, transport=control.transport)
    connection = control.settings.connection

    def rotated(*args, **kwargs):
        row, _ = connection(*args, **kwargs)
        return row, "replacement-test-credential"

    monkeypatch.setattr(control.settings, "connection", rotated)
    with pytest.raises(RuntimeError, match="^model connection changed$"):
        asyncio.run(adapter.request([], None, ModelRequestParameters()))
    assert adapter.client.is_closed()


@pytest.mark.parametrize(("field", "replacement"), [
    ("endpoint", "https://different.example.test/v1"), ("model", "another-model"),
    ("kind", "anthropic"), ("workspace_id", "other-workspace"),
])
def test_followup_cannot_rebind_original_route(tmp_path, monkeypatch, field, replacement):
    _, control, identifier = configured(tmp_path, "openai_compatible", lambda _: pytest.fail("unexpected dispatch"))
    adapter = OptionalBackend(control.settings, identifier, transport=control.transport)
    adapter._next_backend()
    asyncio.run(adapter.client.close())
    connection = control.settings.connection

    def changed(*args, **kwargs):
        row, key = connection(*args, **kwargs)
        return {**row, field: replacement}, key

    monkeypatch.setattr(control.settings, "connection", changed)
    monkeypatch.setattr(httpx2, "AsyncClient", lambda **kwargs: pytest.fail("created client for changed route"))
    with pytest.raises(RuntimeError, match="^model connection changed$"):
        adapter._next_backend()
    assert adapter.row[field] != replacement


def test_budget_is_checked_again_after_admission_callback(tmp_path):
    _, control, identifier = configured(tmp_path, "openai_compatible", lambda _: pytest.fail("budget bypass"))
    budget = {"blocked": False}
    backend = OptionalBackend(control.settings, identifier, transport=control.transport,
                              admission_check=lambda: budget.update(blocked=True),
                              budget_blocked=lambda row: budget["blocked"])

    async def stream():
        async with backend.request_stream([], None, ModelRequestParameters()):
            pytest.fail("opened stream outside budget")

    with pytest.raises(ConversationModelError, match="external model spend is disabled"):
        asyncio.run(stream())
    assert backend.client.is_closed()
