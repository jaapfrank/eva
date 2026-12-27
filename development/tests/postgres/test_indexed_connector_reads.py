"""Indexed stored-result replay through PostgreSQL and the real conversation loop."""
import asyncio
import json
from dataclasses import replace
from types import SimpleNamespace

import pytest

from eva.adapters.postgres.connector_results import ConnectorResults, result_capture
from eva.adapters.postgres.external_conversation_tools import PostgresExternalConversationTools
from eva.adapters.postgres.operational_timeline import PostgresOperationalTimeline, external_timeline_scope
from eva.application.background_execution import BackgroundExecutionScope, background_execution
from eva.application.conversation import (ConversationActionCall, ConversationConflict,
    ConversationModelResult, ConversationToolPreparation, IdentityProfile, LivingConversation)
from eva.application.orchestration import ToolDispatchResult, ToolProofObservation
from eva.bootstrap.delegated_digital_runner import BackgroundConnectorActions, _recorded_action_slots
from tests.connectors.test_connector_results import setup
from tests.connectors.test_mcp_discovery import TURN
from tests.postgres.test_operational_timeline import timeline_engine
from tests.application.test_conversation import _Memory


class _LocalOnly:
    action_names = ("use_connector_tool",)
    supports_stored_results = True

    async def prepare(self, turn, call) -> ConversationToolPreparation:
        raise AssertionError("a local page must not prepare an external request")

    async def execute(self, request) -> ToolDispatchResult:
        raise AssertionError("a local page must not dispatch")

    async def observe(self, request, dispatch) -> ToolProofObservation:
        raise AssertionError("a local page must not contact the service")


def _slots(engine, turn, execution_id):
    keys = ("tenant_id", "installation_id", "principal_id", "conversation_id", "message_id")
    source = {key: getattr(turn, key) for key in keys}
    spec = SimpleNamespace(execution_id=execution_id, generation=2, source_ingress_sha256="b"*64,
        source=SimpleNamespace(**source, model_dump=lambda **kw: source),
        grant=SimpleNamespace(maximum_tool_calls=12, capability_ids=("use_connector_tool", "write_document")))
    return _recorded_action_slots(engine, spec, turn)


def _reader(adapter, request) -> str:
    invoked = asyncio.run(adapter.execute(request)).details["invocation_response"]
    assert isinstance(invoked, dict)
    reader = invoked["reader"]
    assert isinstance(reader, dict)
    tool_id = reader["tool_id"]
    assert isinstance(tool_id, str)
    return tool_id


@pytest.mark.parametrize("invalid_first,middle", [(False, False), (True, False), (False, True)])
def test_local_read_then_effect_replays_every_slot_without_repeating_effect(timeline_engine, invalid_first, middle):
    turn = replace(TURN, message_id=f"indexed:{invalid_first}:{middle}")
    effects, dispatches = [], []
    class Planner:
        action_names = ("use_connector_tool", "write_document")
        async def prepare(self, turn, call):
            assert call.name == "write_document"
            return ConversationToolPreparation(tool_name="fixture.write", arguments=call.arguments,
                expected_proof={"stored": True}, receipt_output={"saved": True})
    class Provider:
        supports_stored_results = True
        async def execute(self, request):
            effects.append(request.operation_id)
            return ToolDispatchResult(True, request.operation_id, {})
        async def observe(self, request, dispatch):
            return ToolProofObservation("verified", {"stored": True}, {})
    def route():
        return PostgresExternalConversationTools(timeline_engine, Planner(), Provider())
    scope = BackgroundExecutionScope(turn, "work:stable:" + str(invalid_first), lambda t: dispatches.append(t))
    adapter, request, fetches, _ = setup({"text": "stored source " + "x" * 90000})
    with background_execution(scope):
        timeline = PostgresOperationalTimeline(timeline_engine, external_timeline_scope(turn.tenant_id, turn.installation_id, "test"))
        capture = ConnectorResults(timeline, turn, lambda t: None)
        with result_capture(capture):
            reader = _reader(adapter, request)
        def read_call(call_id, limit, offset=0):
            return ConversationActionCall(call_id, "use_connector_tool", {"tool_id": reader,
                "arguments_json": json.dumps({"pointer": "/text", "offset": offset, "limit": limit, "query": None})})
        initial = route()
        calls = [read_call("bad", 9000), read_call("good", 100)] if invalid_first else [read_call("good", 100)]
        if middle:
            calls = [ConversationActionCall("first-write", "write_document", {"content": "first"})]
            calls.extend(read_call(f"page-{n}", 100, offset=n*100) for n in range(5))
        receipts = [initial.execute(turn, call, step_index=index) for index, call in enumerate(calls)]
        write = ConversationActionCall("write", "write_document", {"content": "one effect"})
        receipts.append(initial.execute(turn, write, step_index=len(calls)))
        assert len(effects) == 1 + int(middle)
        before = len(dispatches)
        restarted = route()
        for index, receipt in enumerate(receipts):
            assert restarted.pending(turn, step_index=index) == receipt
        expected = tuple((index, r.call.name, r.call.call_id) for index, r in enumerate(receipts))
        assert _slots(timeline_engine, turn, scope.work_id) == expected
        actions = BackgroundConnectorActions((restarted,), Planner.action_names, lambda t: None, 12,
            recorded_action_slots=lambda: _slots(timeline_engine, turn, scope.work_id))
        class AfterRestart:
            def generate(self, *args, **kwargs):
                assert kwargs["completed_action"].call == write
                assert len(kwargs.get("prior_actions", ())) == len(calls)
                return ConversationModelResult("Existing effect verified.", "controlled")
        reply = LivingConversation(_Memory(), AfterRestart(), IdentityProfile("Eva", "Helpful", ("Be honest",)), actions).respond(turn)
        assert reply.text == "Existing effect verified."
        assert len(effects) == 1 + int(middle) and len(fetches) == 1 and len(dispatches) == before
        assert actions.calls == actions.dispatches == 0
        assert actions.receipts == receipts
        with pytest.raises(ConversationConflict):
            restarted.execute(turn, read_call("different", 100), step_index=len(calls))
        with pytest.raises(ConversationConflict):
            restarted.execute(turn, read_call("different", 99), step_index=1 if middle else 0)
        assert len(effects) == 1 + int(middle)


def test_read_crash_after_page_record_recovers_index_without_reinvocation(timeline_engine, monkeypatch):
    turn = replace(TURN, message_id="indexed:crash")
    adapter, command, fetches, _ = setup({"text": "x" * 90000})
    with background_execution(BackgroundExecutionScope(turn, "work:crash", lambda t: None)):
        timeline = PostgresOperationalTimeline(timeline_engine, external_timeline_scope(turn.tenant_id, turn.installation_id, "test"))
        capture = ConnectorResults(timeline, turn, lambda t: None)
        with result_capture(capture):
            reader = _reader(adapter, command)
        def route():
            return PostgresExternalConversationTools(timeline_engine, _LocalOnly(), _LocalOnly())
        call = ConversationActionCall("read", "use_connector_tool", {"tool_id": reader,
            "arguments_json": json.dumps({"pointer": "/text", "offset": 0, "limit": 100, "query": None})})
        original = PostgresOperationalTimeline.transition
        def interrupt(self, **kwargs):
            if kwargs.get("event_type") == "CONNECTOR_SELECTION_COMPLETED":
                raise RuntimeError("controlled crash after local page save")
            return original(self, **kwargs)
        with monkeypatch.context() as patch:
            patch.setattr(PostgresOperationalTimeline, "transition", interrupt)
            with pytest.raises(RuntimeError, match="controlled crash"):
                route().execute(turn, call, step_index=4)
        assert _slots(timeline_engine, turn, "work:crash") == ((4, "use_connector_tool", "read"),)
        recovered = route().pending(turn, step_index=4)
        assert recovered is not None and recovered.call == call and recovered.output["status"] == "verified"
        result = recovered.output["result"]
        assert isinstance(result, dict) and result["text"] == "x" * 100
        assert route().pending(turn, step_index=4) == recovered
        assert len(fetches) == 1


@pytest.mark.parametrize("changed_boundary", ["audience", "actor", "execution"])
def test_private_indexed_selection_cannot_replay_across_owner_boundaries(timeline_engine, changed_boundary):
    from eva.application.memory_audience import HouseholdConsentReference, MemoryAudience
    sentinel = "PRIVATE_SENTINEL_ONLY_ORIGINAL_READER"
    conversation_id = "household:fixture:conversation:private-read-" + changed_boundary
    # Private turns may use arbitrary IDs. Reusing household-shaped IDs lets the
    # audience case test the owner binding even when the indexed slot is identical.
    turn = replace(TURN, conversation_id=conversation_id, message_id=conversation_id + ":source")
    execution_id = "work:private-reader:" + changed_boundary
    adapter, request, fetches, _ = setup({"text": sentinel + "x" * 90000})
    authorized = []
    def route():
        return PostgresExternalConversationTools(timeline_engine,
            _LocalOnly(), _LocalOnly(),
            authorize_turn=lambda candidate: authorized.append(candidate))
    with background_execution(BackgroundExecutionScope(turn, execution_id, lambda candidate: None)):
        timeline = PostgresOperationalTimeline(timeline_engine,
            external_timeline_scope(turn.tenant_id, turn.installation_id, "test"))
        capture = ConnectorResults(timeline, turn, lambda candidate: None)
        with result_capture(capture):
            reader = _reader(adapter, request)
        call = ConversationActionCall("private-read", "use_connector_tool", {
            "tool_id": reader, "arguments_json": json.dumps({"pointer": "/text", "offset": 0,
                                                               "limit": 100, "query": None})})
        original = route().execute(turn, call, step_index=4)
        result = original.output["result"]
        assert isinstance(result, dict) and isinstance(result["text"], str) and sentinel in result["text"]
    assert _slots(timeline_engine, turn, execution_id) == ((4, "use_connector_tool", "private-read"),)
    other, other_execution = turn, execution_id
    if changed_boundary == "audience":
        other = replace(turn, audience=MemoryAudience.household(principal_id=turn.principal_id,
            household_id="fixture", consent_ref=HouseholdConsentReference(
                turn.principal_id, "fixture", "household-consent:fixture")))
    elif changed_boundary == "actor":
        other = replace(turn, principal_id="another-owner",
                        audience=MemoryAudience.private_person(principal_id="another-owner"))
    else:
        other_execution = execution_id + ":different"
    if changed_boundary == "audience":
        with pytest.raises(ConversationConflict, match="slot binding"):
            _slots(timeline_engine, other, other_execution)
    else:
        assert _slots(timeline_engine, other, other_execution) == ()
    with background_execution(BackgroundExecutionScope(other, other_execution, lambda candidate: None)):
        candidate_route = route()
        if changed_boundary == "audience":
            with pytest.raises(ConversationConflict, match="replay differs") as pending_error:
                candidate_route.pending(other, step_index=4)
            assert sentinel not in str(pending_error.value)
        else:
            assert candidate_route.pending(other, step_index=4) is None
        with pytest.raises(ConversationConflict) as execute_error:
            candidate_route.execute(other, call, step_index=4)
        assert sentinel not in str(execute_error.value)
    with background_execution(BackgroundExecutionScope(turn, execution_id, lambda candidate: None)):
        assert route().pending(turn, step_index=4) == original
        assert route().execute(turn, call, step_index=4) == original
    assert other in authorized
    assert len(fetches) == 1


@pytest.mark.parametrize("change", ["step", "owner", "operation", "external", "wrong_receipt", "not_local"])
def test_well_hashed_selection_with_invalid_binding_blocks_replay(timeline_engine, change):
    from datetime import UTC, datetime

    turn = replace(TURN, message_id="indexed:bad:" + change)
    execution = "work:invalid:" + change
    with background_execution(BackgroundExecutionScope(turn, execution)):
        timeline = PostgresOperationalTimeline(timeline_engine,
            external_timeline_scope(turn.tenant_id, turn.installation_id, "test"))
        owner = ConnectorResults(timeline, turn, lambda t: None).owner
        op = PostgresExternalConversationTools._operation_id(turn, "use_connector_tool", 3)
    thread = "tool:" + op
    if change == "operation":
        op += ":different"
    from eva.application.connector_receipts import READER_PREFIX
    now = datetime.now(UTC).replace(microsecond=0)
    reader = "external-service" if change == "not_local" else READER_PREFIX + "a"*64 + ":" + "b"*64
    timeline.create_thread(thread_id=thread, checkpoint_id=thread+":selection-admitted", operation_id=op,
        occurred_at=now, event_type="CONNECTOR_SELECTION_ADMITTED", phase="selection_admitted",
        data={"owner": "b"*64 if change == "owner" else owner,
              "action_name": "use_connector_tool", "action_call_id": "read",
              "action_arguments": {"tool_id": reader, "arguments_json": "{}"},
              "step_index": 1 if change == "step" else 3})
    timeline.transition(thread_id=thread, checkpoint_id=thread+":selection-completed", operation_id=op,
        expected_revision=1, phase="selection_completed", status="completed", occurred_at=now,
        event_type="STATE_VERIFIED" if change == "wrong_receipt" else "CONNECTOR_SELECTION_COMPLETED",
        data={"receipt_output": {"source": "stored_connector_result", "status": "verified",
              "external_state_verified": change == "external", "result": {"external_state_verified": False}}})
    with pytest.raises(ConversationConflict, match="stored selection"):
        _slots(timeline_engine, turn, execution)
