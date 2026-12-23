"""Owner selection and the worker's independently admitted model, all transports offline."""
import asyncio
from dataclasses import replace
from datetime import timedelta
import json
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
import httpx2
import pytest
from eva.adapters.model.contracts import ConversationModelError
from tests.bootstrap.test_delegated_digital_composition import configuration
from tests.model.test_optional_model_providers import configured
from tests.model.test_pydantic_conversation_model import _identity, _memory, _phase_transport_adapter, _runtime_budget
from tests.postgres.test_scheduled_failure_return import database as database
from tests.postgres.test_scheduled_tool_nullability import configured as scheduled

from eva.adapters.connectors.home_assistant_api import HomeAssistantApiTool
from eva.adapters.postgres.external_conversation_tools import PostgresExternalConversationTools
from eva.adapters.model import pydantic_conversation
from tests.application.test_delegated_read_alternatives import API, GET
from tests.model import test_pydantic_conversation_model as transport
from eva.adapters.api.dashboard_access import DashboardAccess
from eva.adapters.api.dashboard_model_providers import install_dashboard_model_providers
from eva.adapters.postgres.conversation_journal import PostgresConversationJournal
from eva.adapters.projection.hindsight import HindsightMemoryEngine
from eva.application.conversation import GroundedReply
from eva.bootstrap import delegated_digital_composition, private_conversation_resources
from eva.bootstrap.optional_model_providers import OptionalConversationModel
from eva.operations.delegated_work_worker import DelegatedWorkWorker


def test_selected_contact_and_budgeted_worker_use_only_their_own_transports(database, tmp_path, monkeypatch):
    monkeypatch.setenv("EVA_MODEL_PROVIDER_DIRECTORY", str(tmp_path / "connections"))
    service, origin, clock = scheduled(database, "provider-budget")
    turn = replace(origin, message_id="message:write", text="Controleer of de bureaulamp aan staat.")
    journal = PostgresConversationJournal(database, service.conversation_scope)
    journal.admit(turn)

    requests = []

    def respond(request):
        assert request.url.host == "127.0.0.1" and request.url.port == 11434
        assert request.headers["authorization"] == "Bearer eva-local-keyless-endpoint"
        body = json.loads(request.content)
        requests.append(body)
        chunk = {"id": "test", "object": "chat.completion.chunk", "created": 1, "model": body["model"],
                 "choices": [{"index": 0, "delta": {"content": "Ik controleer het."}, "finish_reason": "stop"}]}
        usage = {**chunk, "choices": [], "usage": {"prompt_tokens": 12, "completion_tokens": 4, "total_tokens": 16}}
        return httpx2.Response(200, headers={"content-type": "text/event-stream"},
            text="data: " + json.dumps(chunk) + "\n\ndata: " + json.dumps(usage) + "\n\ndata: [DONE]\n\n")

    baseline, control, remote = configured(tmp_path, "openai_compatible", respond)
    control.settings.record_check(remote, ready=True, usage=None)
    selected = control.settings.configure(kind="openai_compatible", label="Local", model="test-model",
                                          endpoint="http://127.0.0.1:11434/v1", api_key="")
    control.settings.record_check(selected, ready=True, usage=None)
    budget = replace(_runtime_budget(max_input_tokens=30000), tenant_id=turn.tenant_id,
                     installation_id=turn.installation_id)
    baseline._resource_budget = budget
    contact = OptionalConversationModel(baseline, control)
    monkeypatch.setattr("eva.bootstrap.dashboard_work_context.owner_turn", lambda _: turn)
    app = FastAPI()
    install_dashboard_model_providers(app, access=DashboardAccess(), runtime=SimpleNamespace(
        _model_provider_control=control))
    endpoint = "/internal/v1/dashboard/model-providers/select"
    with TestClient(app) as client:
        assert client.post(endpoint, json={"id": remote}).status_code == 422
        assert client.post(endpoint.replace("/select", "/check"), json={
            "id": remote, "allow_provider_request": True}).status_code == 422
        assert not requests
        control.settings.select(remote)  # Saved while a different budget was active.
        with pytest.raises(ConversationModelError, match="spend"):
            contact.generate(turn, _identity(), _memory(), ())
        status = control.selected_private_text_credentials()
        assert status is not None and not status.ready
        assert control.status()["selected_id"] == remote and not requests
        assert client.post(endpoint, json={"id": selected}).json()["selected_id"] == selected
        assert not requests
        reply = contact.generate(turn, _identity(), _memory(), ())
        assert reply.provider == "openai_compatible:test-model" and len(requests) == 1
        assert requests[0]["model"] == "test-model"
        assert requests[0].get("max_tokens", requests[0].get("max_completion_tokens")) == budget.max_output_tokens
        journal.commit_reply(turn, GroundedReply(turn.conversation_id, turn.message_id, reply.text, (),
                                                turn.occurred_at, reply.provider))
        final = "De bureaulamp staat aan."
        _, _, work_requests, _ = _phase_transport_adapter(tmp_path, monkeypatch, [("final_answer", (final,))])
        settings, bundle = configuration()
        reads = []

        def observe(arguments):
            reads.append(arguments)
            return {"success": True, "request_sent": True, "http_status": 200, "data": "on"}

        api = HomeAssistantApiTool(base_url="http://127.0.0.1:1", token="fixture")
        monkeypatch.setattr(api, "_request", observe)
        route = PostgresExternalConversationTools(database, api, api, authorize_turn=service.validate_authority)
        bundle = replace(bundle, conversation_tools=api.conversation_tools(), external_tools=(route,),
                         digital_action_names=(API,))
        final_provider = pydantic_conversation.OpenAICodexProvider
        monkeypatch.setattr(transport, "TOOL", bundle.conversation_tools[0])
        _, _, tool_requests, _ = _phase_transport_adapter(
            tmp_path, monkeypatch, [("tool", ())], call_arguments=GET,
            before_response=lambda: monkeypatch.setattr(pydantic_conversation, "OpenAICodexProvider", final_provider))
        settings.background_principal_id = str(service.owner_principal_id)
        settings.dashboard_principal_binding_id = str(service.principal_binding_id)
        settings.background_tenant_id = turn.tenant_id
        settings.background_installation_id = turn.installation_id
        settings.telegram_principal_bindings_file = None
        settings.conversation_auth_file = str(tmp_path / "offline")
        settings.conversation_model = "gpt-6-astra"
        settings.runtime_resource_budget = budget
        monkeypatch.setattr(private_conversation_resources, "load_conversation_identity_pack", lambda _: None)
        monkeypatch.setattr("eva.bootstrap.household_voice.load_household_voice_authority", lambda *a, **k: None)
        empty = SimpleNamespace(recall_for_presence=HindsightMemoryEngine._empty_presence)
        monkeypatch.setattr(private_conversation_resources, "build_private_conversation_resources",
                            lambda *a, **k: (empty, _identity()))
        runner = delegated_digital_composition.build_digital_runner(settings, service.store, provider_bundle=bundle)
        runner.clock = lambda: clock[0]
        service.digital_profile = runner.profile
        work_id = service.execute("digital", turn, request_key="one", task=turn.text)["work"]["work_id"]
        clock[0] += timedelta(seconds=1)
        worker = DelegatedWorkWorker(service.store, runner, worker_id="worker:budget",
                                      release=runner.profile.release, clock=lambda: clock[0])
        outcome = asyncio.run(worker.run_once())
        row = service.store.load(work_id, **service._owner)
        assert outcome == "succeeded", (outcome, row.error_code, len(work_requests))
        assert row.result is not None and row.result.output == final and len(work_requests) == 1
        assert reads == [GET] and len(tool_requests) == 1
        assert tool_requests[0]["model"] == work_requests[0]["model"] == settings.conversation_model
        assert runner.profile.maximum_response_output_tokens == budget.max_output_tokens
        assert budget.external_monthly_spend_cap_eur_cents == 0
        assert len(requests) == 1 and control.status()["selected_id"] == selected
        state = control.settings.directory / "subscription-llm-state.json"
        state.write_text(json.dumps({"selected_provider": "gemini_argon", "auto_fallback": False}))
        assert client.post(endpoint, json={"id": None}).json()["selected_id"] is None
        next_turn = replace(turn, message_id="message:next", text="Dank je.")
        _, _, resumed, _ = _phase_transport_adapter(tmp_path, monkeypatch, [("final_answer", ("Graag gedaan.",))])
        assert contact.generate(next_turn, _identity(), _memory(), ()).text == "Graag gedaan."
        assert len(resumed) == 1 and len(requests) == 1
