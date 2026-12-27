"""Private preferences must follow the authorized model and never enable another connection."""
from dataclasses import replace
import json

import httpx2
import pytest
from pydantic import ValidationError

from eva.adapters.model.contracts import ConversationModelError, ConversationModelUnavailable
from eva.bootstrap.optional_model_providers import OptionalConversationModel
from eva.contracts.living_cortex import SubscriptionSelectionRequest
from tests.model.test_optional_model_providers import configured, _identity, _memory, _turn


@pytest.mark.parametrize("flag", ["false", "true", 1, 0, None])
def test_subscription_requires_a_boolean_permission(flag):
    with pytest.raises(ValidationError):
        SubscriptionSelectionRequest.model_validate({"provider_id": "openai_codex", "auto_fallback": flag})


@pytest.mark.parametrize("flag", [False, "false", 1, ["no"], None])
@pytest.mark.parametrize("selected", ["claude_subscription", "openai_codex"])
def test_unselected_connection_never_receives_private_turn(tmp_path, monkeypatch, flag, selected):
    calls = []

    def denied(request):
        calls.append(request.url.host)
        return httpx2.Response(401, json={"error": {"message": "unexpected"}})

    baseline, control, key = configured(tmp_path, "openai_compatible", denied)
    control.settings.record_check(key, ready=True, usage=None)
    state = control.settings.directory / "subscription-llm-state.json"
    state.write_text(json.dumps({"selected_provider": selected, "auto_fallback": flag}), encoding="utf-8")
    attempts = []

    def unavailable(*args, **kwargs):
        attempts.append("baseline")
        raise ConversationModelUnavailable("offline")

    monkeypatch.setattr(baseline, "generate", unavailable)
    model = OptionalConversationModel(baseline, control)
    with pytest.raises(ConversationModelError):
        model.generate(replace(_turn(), conversation_id="telegram:test"), _identity(), _memory(), ())
    assert calls == []
    assert attempts == (["baseline"] if selected == "openai_codex" else [])


@pytest.mark.parametrize("data", [
    {"auto_fallback": True}, {"auto_fallback": True, "selected_provider": "other"},
    {"auto_fallback": "false", "selected_provider": "openai_codex"},
    {"auto_fallback": 1, "selected_provider": "openai_codex"},
])
def test_bad_subscription_cannot_enable_backup_for_selected_connection(tmp_path, monkeypatch, data):
    baseline, control, key = configured(tmp_path, "openai_compatible", pytest.fail)
    control.settings.record_check(key, ready=True, usage=None)
    control.settings.select(key)
    backup = control.settings.configure(kind="anthropic", label="Other", model="test-model",
        endpoint="https://api.anthropic.com", api_key="synthetic-backup-not-real", workspace_id="workspace-test")
    control.settings.record_check(backup, ready=True, usage=None)
    path = control.settings.directory / "subscription-llm-state.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    calls = []

    def fail(identifier, *args, **kwargs):
        calls.append(identifier)
        raise ConversationModelUnavailable("offline")

    model = OptionalConversationModel(baseline, control)
    monkeypatch.setattr(model, "_run_configured_connection", fail)
    with pytest.raises(ConversationModelUnavailable):
        model.generate(replace(_turn(), conversation_id="telegram:test"), _identity(), _memory(), ())
    assert calls == [key]


def test_explicit_failover_keeps_preference_but_revocation_during_cooldown_stops_it(tmp_path, monkeypatch):
    from tests.application.test_fase3_causal_delivery_continuity_and_release import _sse_text_response

    note = "Schrijf in korte zinnen en geef een voorbeeld."
    monkeypatch.setenv("EVA_MODEL_PROVIDER_DIRECTORY", str(tmp_path))
    (tmp_path / "eva-character-live.json").write_text(json.dumps({"persona_note": note}), encoding="utf-8")
    calls = []

    def respond(request):
        body = json.loads(request.content)
        assert note in json.dumps(body)
        calls.append(body["model"])
        if body["model"] == "test-model":
            return httpx2.Response(429, headers={"retry-after":"60"},
                json={"error":{"type":"rate_limit_error", "code":"rate_limit_exceeded", "message":"busy"}})
        return _sse_text_response(body["model"], "Dit is het antwoord.")

    baseline, control, key = configured(tmp_path, "openai_compatible", respond)
    backup = control.settings.configure(kind="openai_compatible", label="Other", model="backup",
        endpoint="https://backup.example.test/v1", api_key="synthetic-backup-not-real")
    for identifier in (key, backup):
        control.settings.record_check(identifier, ready=True, usage=None)
    control.settings.select(key)
    path = control.settings.directory / "subscription-llm-state.json"
    path.write_text('{"selected_provider":"openai_codex","auto_fallback":true}', encoding="utf-8")
    model = OptionalConversationModel(baseline, control)
    turn = replace(_turn(), conversation_id="telegram:test")
    assert model.generate(turn, _identity(), _memory(), ()).provider == "openai_compatible:backup"
    assert calls == ["test-model", "backup"]
    path.write_text('{"selected_provider":"openai_codex","auto_fallback":false}', encoding="utf-8")
    with pytest.raises(ConversationModelError):
        model.generate(turn, _identity(), _memory(), ())
    assert calls == ["test-model", "backup", "test-model"]


def test_zero_budget_excludes_remote_backup_even_with_explicit_fallback(tmp_path):
    from tests.model.test_pydantic_conversation_model import _runtime_budget

    calls = []
    baseline, control, key = configured(tmp_path, "openai_compatible", lambda request: calls.append(request))
    baseline._resource_budget = _runtime_budget()
    control.settings.record_check(key, ready=True, usage=None)
    state = control.settings.directory / "subscription-llm-state.json"
    state.write_text(json.dumps({"selected_provider": "openai_codex", "auto_fallback": True}), encoding="utf-8")

    control.mark_cooldown("__baseline_codex__", seconds=60)
    model = OptionalConversationModel(baseline, control)
    with pytest.raises(ConversationModelError):
        model.generate(replace(_turn(), conversation_id="telegram:test"), _identity(), _memory(), ())
    assert calls == []
    assert control.status()["connections"][0]["budget_blocked"] is True
