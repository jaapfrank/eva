"""Private conversation through real local skill evaluation. No live model or gateway."""
import asyncio
from dataclasses import replace
import hashlib
import json
from typing import cast

from sqlalchemy import create_engine

import pytest

from eva.adapters.connectors.mcp_gateway import McpGatewayConfig, McpGatewayToolAdapter
from eva.adapters.model.pydantic_conversation import PydanticConversationModel
from eva.adapters.model.tool_namespaces import presentation_rules
from eva.adapters.model.tool_namespaces import direct_candidates
from eva.adapters.postgres.conversation_actions import PostgresConversationActions
from eva.adapters.postgres.operational_timeline import TimelineEvent
from eva.adapters.postgres.external_conversation_tools import PostgresExternalConversationTools
from eva.application.conversation import ConversationActionCall, LivingConversation
from eva.application.orchestration import AsyncToolPort, OperationalTimelinePort, VerifiedToolOrchestrator
from eva.contracts.base import JsonValue
from eva.application.skill_guidance import recovery_guidance
from eva.operations.appliance_mcp_gateway import dispatch_hub_tool
from eva.operations.mcp_plugins import UniversalIntegrationHub
from eva.operations.mcp_plugins.catalog import build_appliance_gateway_catalog, gateway_tool_rows
from eva.providers.mcp_gateway import parse_mcp_gateway_catalog
from tests.application.test_contact_model import Actions, IDENTITY, turn
from tests.application.test_conversation import _Memory
from tests.application.test_orchestration import Event, Timeline
from tests.support.scripted_pydantic_conversation import (
    ScriptedCall, ScriptedPhase, ScriptedPydanticConversation, tool_returns,
)

BUILD = "build_and_run_capability"
FIND = "discover_tools"
VAULT = "use_vault_service"
CID = "packing_boxes"
SPECS = tuple(s for s in parse_mcp_gateway_catalog(json.dumps(build_appliance_gateway_catalog()))
              if s.descriptor.name in (FIND, BUILD, VAULT))
DESCRIPTORS = McpGatewayToolAdapter.conversation_tools(SPECS)
BAD = "def run_capability(ctx, params):\n    return {'boxes': params['units'] // params['size']}"
GOOD = BAD.replace("params['units']", "(params['units'] + params['size'] - 1)")
CHECKS = [{"units": n, "size": 3, "_expect": {"boxes": result}} for n, result in ((6, 2), (7, 3), (0, 0))]
PREMATURE = "Ik heb de dozenteller opgeslagen en je hebt zes dozen nodig."


class InMemoryGateway(McpGatewayToolAdapter):
    """Use the appliance's real catalog and dispatcher instead of a network connection."""

    def __init__(self, hub):
        super().__init__(McpGatewayConfig("https://fixture.invalid", "fixture"), SPECS)
        self.hub = hub
        asyncio.run(self.verify_catalog())

    def _request_json(self, method, path, payload):
        assert method == "GET" and path.startswith("/tools?")
        return {"tools": gateway_tool_rows(), "nextCursor": None}

    def _call_tool(self, name, arguments, rpc_id, **kwargs):
        assert name in (BUILD, VAULT)
        return dispatch_hub_tool(self.hub, name, arguments)


class LocalSkills(Actions):
    """Use in-memory persistence with the real provider's continuation and receipt logic."""
    action_names = (FIND, BUILD, VAULT)
    requires_bound_read = True

    def __init__(self, root, saved=None):
        super().__init__()
        self.hub = UniversalIntegrationHub(root)
        self.adapter = InMemoryGateway(self.hub)
        # The real adapter and test timeline implement only the needed port methods.
        self.provider = cast(AsyncToolPort, self.adapter)
        engine = create_engine("sqlite://")
        self.route = PostgresExternalConversationTools(engine, self.adapter.planner(), self.provider)
        self.routes = PostgresConversationActions(engine, external_tools=(self.route,))
        self.receipts = []
        self.saved = saved

    def pending(self, turn):
        return self.saved

    def memory_query_hints(self, turn):
        return ()

    def continuation_action_names(self, turn):
        return self.routes.continuation_action_names(turn)

    def execute(self, turn, call, *, step_index=0):
        prepared = self.route._prepare(turn, call, step_index)
        request = self.route._request(turn, call.name, prepared, step_index)
        timeline = Timeline()
        timeline.state = replace(timeline.state, thread_id=request.thread_id)
        admission = {"action_name": call.name, "action_call_id": call.call_id,
                     "action_arguments": call.arguments, "conversation_id": turn.conversation_id,
                     "principal_id": turn.principal_id, "source_message_id": turn.message_id,
                     "step_index": step_index, "receipt_output": prepared.receipt_output,
                     "observation_output_key": prepared.observation_output_key}
        timeline.recorded.append(Event("TOOL_REQUEST_ADMITTED", {"data": admission}))
        asyncio.run(VerifiedToolOrchestrator(cast(OperationalTimelinePort, timeline), self.provider).run(request))
        events = cast(tuple[TimelineEvent, ...], timeline.events(request.thread_id))
        receipt = self.route._receipt(turn, events, step_index)
        assert receipt.output["status"] == "verified" and receipt.output["external_state_verified"] is False
        result = receipt.output["result"]
        proof = receipt.output["proof"]
        assert isinstance(result, dict) and isinstance(proof, dict)
        evidence = proof["evidence"]
        assert isinstance(evidence, dict) and evidence["observation"] == result
        self.receipts.append(receipt)
        if result.get("status") == "verification_failed":
            assert not (self.hub.capabilities_dir / f"{CID}.json").exists()
        return receipt

    def execute_step(self, turn, call, *, step_index):
        assert step_index == len(self.receipts) + int(self.saved is not None)
        return self.execute(turn, call, step_index=step_index)


def call(key, action, params, code=""):
    return ScriptedPhase.deferred(ScriptedCall(key, BUILD, {
        "action": action, "capability_id": "" if action == "list" else CID,
        "title": "Dozenteller" if code else "", "description": "Dozen voor units bij doosgrootte size" if code else "",
        "python_code": code, "service_id": "", "params_json": json.dumps(params),
    }))


def dialogue(tmp_path, actions, source, *phases):
    script = ScriptedPydanticConversation(phases)
    model = PydanticConversationModel(auth_file=tmp_path / "absent", model_backend=script.model,
                                      conversation_tools=DESCRIPTORS)
    response = LivingConversation(_Memory(), model, IDENTITY, actions, contact_model=model).respond(source)
    assert not script.remaining_phases
    assert all(BUILD in request.offered_tool_names for request in script.captures)
    assert BUILD not in presentation_rules()[1]  # Presentation does not persist across turns.
    return response, script.captures


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.delenv("EVA_PROCEDURE_EXECUTION_CLIENT_FILE", raising=False)
    monkeypatch.setenv("EVA_MODEL_PROVIDER_DIRECTORY", str(tmp_path / "work" / "model-providers"))


def test_rejected_skill_is_corrected_then_reused_after_reopening(tmp_path):
    source = replace(turn(text="Bereken telkens hoeveel dozen nodig zijn. Nu 19 stuks, maximaal 3 per doos."),
                     conversation_id="dashboard:fixture")
    actions = LocalSkills(tmp_path)
    params = {"units": 19, "size": 3, "_checks": CHECKS}
    reply, requests = dialogue(tmp_path, actions, source,
        call("search", "list", {"query": "dozen"}),
        call("wrong", "create_or_update", params, BAD),
        ScriptedPhase.text(PREMATURE),
        call("fixed", "create_or_update", params, GOOD),
        ScriptedPhase.text("Je hebt zeven dozen nodig."))
    assert reply.text == "Je hebt zeven dozen nodig."
    empty, rejected, created = (row.output["result"] for row in actions.receipts)
    assert empty["capabilities"] == []
    assert rejected["status"] == "verification_failed" and not rejected["ok"]
    assert created["status"] == "created_and_verified" and created["output"] == {"boxes": 7}
    assert created["total_cases"] == created["passed_cases"] == len(CHECKS)
    assert created["code_sha256"] == hashlib.sha256(GOOD.encode()).hexdigest()
    assert "verification_failed" in repr(tool_returns(requests[3].messages))
    assert recovery_guidance("repair_required") in (requests[3].instructions or "")
    assert PREMATURE not in repr(requests[3])
    state = json.loads(actions.hub.aide2.state_file.read_bytes())
    assert '"units": 19' not in json.dumps(state)
    tree = state["trees"][f"cap_{CID}"]
    assert len(tree["nodes"]) == 2 and tree["best_node_id"] == tree["nodes"][-1]["node_id"]

    second = LocalSkills(tmp_path)
    fresh = replace(turn(message="two", text="Hoeveel dozen zijn er nodig voor 41 stuks met 5 per doos?"),
                    conversation_id="telegram:123")
    reply, requests = dialogue(tmp_path, second, fresh,
        call("lookup", "list", {"query": "dozen"}),
        call("reuse", "run", {"units": 41, "size": 5}),
        ScriptedPhase.text("Daarvoor heb je negen dozen nodig."))
    assert reply.text == "Daarvoor heb je negen dozen nodig."
    found, result = (row.output["result"] for row in second.receipts)
    assert [row["capability_id"] for row in found["capabilities"]] == [CID]
    assert CID in repr(tool_returns(requests[1].messages))
    assert result["output"] == {"boxes": 9} and result["code_sha256"] == created["code_sha256"]
    record = json.loads((second.hub.capabilities_dir / f"{CID}.json").read_bytes())
    assert record["successful_uses"] == 1 and record["regression_cases"] == CHECKS


def test_recover_failed_candidate_without_repeating_the_attempt(tmp_path):
    source = replace(turn(text="Verpak 20 stuks, maximaal 4 per doos."), conversation_id="dashboard:fixture")
    params = {"units": 20, "size": 4, "_checks": CHECKS}
    first = LocalSkills(tmp_path)
    candidate = call("wrong", "create_or_update", params, BAD).calls[0]
    old = first.execute(source, ConversationActionCall(candidate.call_id, candidate.name, cast(dict[str, JsonValue], candidate.arguments)))
    result = old.output["result"]
    assert isinstance(result, dict) and result["status"] == "verification_failed"
    resumed = LocalSkills(tmp_path, saved=old)
    _, requests = dialogue(tmp_path, resumed, source, call("fixed", "create_or_update", params, GOOD),
                           ScriptedPhase.text("Je hebt vijf dozen nodig."))
    assert "verification_failed" in repr(tool_returns(requests[0].messages))
    only, = resumed.receipts
    assert only.output["result"]["output"] == {"boxes": 5}


def test_presentation_never_creates_a_grant_or_changes_other_channels():
    catalog = {row.name: row for row in DESCRIPTORS}
    for channel in ("telegram:-123", "voice:test", "household:test", "other"):
        assert not direct_candidates("Hoeveel dozen?", catalog, (BUILD,), None, conversation_id=channel)
    assert not direct_candidates(BUILD, catalog, (FIND,), None, conversation_id="dashboard:fixture")


@pytest.mark.parametrize("denial", ["Dat kan ik niet.", "Ik heb geen passende vaardigheid."])
def test_empty_skill_search_reopens_the_builder_without_publishing_a_refusal(tmp_path, denial):
    source = replace(turn(text="Maak voortaan telkens het verschil tussen de hoogste en laagste waarde."),
                     conversation_id="telegram:123")
    actions = LocalSkills(tmp_path)
    tests = [{"values": [-2, 1, 0], "_expect": {"span": 3}}, {"values": [5], "_expect": {"span": 0}}]
    build = ScriptedPhase.deferred(ScriptedCall("range", BUILD, {
        "action": "create_or_update", "capability_id": "range_width", "title": "Spreiding",
        "description": "Verschil tussen uitersten in values",
        "python_code": "def run_capability(ctx, params):\n    return {'span': max(params['values']) - min(params['values'])}",
        "service_id": "", "params_json": json.dumps({"values": [-5, 0, 4], "_checks": tests})}))
    reply, requests = dialogue(tmp_path, actions, replace(source, text=source.text + " Nu -5, 0 en 4."),
        call("lookup", "list", {"query": "spreiding"}), ScriptedPhase.text(denial),
        build, ScriptedPhase.text("Het verschil is 9."))
    assert reply.text == "Het verschil is 9."
    assert len(actions.receipts) == 2 and actions.receipts[-1].output["result"]["output"] == {"span": 9}
    assert denial not in repr(requests[2]) and set(requests[2].offered_tool_names) == {BUILD}


def test_only_listing_skills_is_a_valid_answer(tmp_path):
    source = replace(turn(text="Welke dozentellers heb je al?"), conversation_id="dashboard:fixture")
    actions = LocalSkills(tmp_path)
    answer = "Ik heb nog geen dozentellers in mijn overzicht."
    reply, _ = dialogue(tmp_path, actions, source, call("search", "list", {"query": "dozen"}),
                        ScriptedPhase.text(answer))
    assert reply.text == answer and len(actions.receipts) == 1
    assert not list(actions.hub.capabilities_dir.glob("*.json"))


@pytest.mark.parametrize("attempt", ["repeat", "substitute", "delete", "claim"])
def test_unsolved_failure_cannot_be_hidden_by_other_inputs_or_an_unsafe_retry(tmp_path, attempt):
    actions = LocalSkills(tmp_path)
    source = replace(turn(text="Hoeveel dozen voor 19 stuks? Maximaal 3 per doos."),
                     conversation_id="dashboard:fixture")
    params = {"units": 19, "size": 3, "_checks": CHECKS}
    last = {"repeat": call("again", "create_or_update", params, BAD),
            "substitute": call("other", "create_or_update", {**params, "units": 6}, GOOD),
            "delete": call("delete", "delete", {}), "claim": ScriptedPhase.text(PREMATURE)}
    reply, _ = dialogue(tmp_path, actions, source, call("first", "create_or_update", params, BAD),
                        ScriptedPhase.text(PREMATURE), last[attempt])
    assert len(actions.receipts) == 1 and "geen betrouwbare uitkomst" in reply.text
    assert not list(actions.hub.capabilities_dir.glob("*.json"))


def test_public_source_and_self_built_tool_use_live_input_after_restart(tmp_path, monkeypatch):
    """Use a fixture wire. No connection to a network, project, model or account."""
    from unittest.mock import Mock
    from eva.operations.mcp_plugins import vault_public
    from eva.operations.mcp_plugins.common import write_private_json

    monkeypatch.setattr(UniversalIntegrationHub, "public_authorize", Mock(), raising=False)
    write_private_json(tmp_path / "private/mcp-owner-mandate.json",
                       {"contract": "OwnerConnectorMandate/v1", "enabled": True, "public_https": True})
    fetch = Mock(side_effect=[{"units": 19}, {"units": 22}])
    monkeypatch.setattr(vault_public, "_read", fetch)
    endpoint = "https://warehouse.example.org/v1/count"
    query = {"symbol": "ABC"}

    def remote(key, operation, params):
        return ScriptedPhase.deferred(ScriptedCall(key, VAULT, {
            "service_id": "public_stock", "operation": operation, "params_json": json.dumps(params)}))

    source = replace(turn(text="Gebruik het openbare voorraadoverzicht en bereken de dozen bij 3 stuks per doos."),
                     conversation_id="dashboard:fixture")
    actions = LocalSkills(tmp_path)
    reply, _ = dialogue(tmp_path, actions, source,
        remote("look", "list_public", {}),
        remote("load", "connect_public", {"url": endpoint, "query": query, "expect_keys": ["units"]}),
        call("search", "list", {"query": "dozen"}),
        call("build", "create_or_update", {"units": 19, "size": 3, "_checks": CHECKS}, GOOD),
        ScriptedPhase.text("Zeven dozen voor de huidige voorraad."))
    kinds = [r.output["result"] for r in actions.receipts]
    assert kinds[0]["services"] == [] and kinds[1]["data"] == {"units": 19}
    assert kinds[2]["capabilities"] == [] and kinds[3]["output"] == {"boxes": 7}
    assert reply.text.startswith("Zeven") and fetch.call_count == 1
    second = LocalSkills(tmp_path)
    reply, _ = dialogue(tmp_path, second, replace(source, text="En hoeveel nu?", message_id="next"),
        remote("reuse", "request", {"query": query}), call("fresh", "run", {"units": 22, "size": 3}),
        ScriptedPhase.text("De voorraad past nu in acht dozen."))
    updated, result = [r.output["result"] for r in second.receipts]
    assert updated["data"] == {"units": 22} and result["output"] == {"boxes": 8}
    assert result["code_sha256"] == kinds[3]["code_sha256"] and "acht" in reply.text
    assert fetch.call_count == 2 and "ABC" not in second.hub.services_file.read_text()


def test_spoken_skill_failure_reaches_the_real_builder_and_verifier(tmp_path):
    from eva.application.voice_context import VoiceContext, voice_context
    source = replace(turn(text="Bereken telkens hoeveel dozen nodig zijn. Nu 19 stuks, maximaal 3 per doos."),
                     conversation_id="voice:fixture")
    actions = LocalSkills(tmp_path)
    params = {"units": 19, "size": 3, "_checks": CHECKS}
    with voice_context(VoiceContext((), (), lambda _: None, lambda _: None, allow_interim_speech=False)):
        reply, _ = dialogue(tmp_path, actions, source,
            call("lookup", "list", {"query": "dozen"}),
            call("bad", "create_or_update", params, BAD),
            ScriptedPhase.text(PREMATURE),
            call("repair", "create_or_update", params, GOOD),
            ScriptedPhase.text("Je hebt zeven dozen nodig."))
    assert reply.text == "Je hebt zeven dozen nodig."
    assert actions.receipts[1].output["result"]["status"] == "verification_failed"
    assert actions.receipts[2].output["result"]["status"] == "created_and_verified"
    assert actions.receipts[2].output["result"]["output"] == {"boxes": 7}
