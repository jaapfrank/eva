"""Private, content-free AIDE² observations using the real Postgres timeline."""
import asyncio
from datetime import datetime, timedelta
import hashlib
import re
from types import SimpleNamespace

import pytest

from eva.adapters.postgres.external_conversation_tools import PostgresExternalConversationTools
from eva.adapters.postgres.owner_initiatives import PostgresOwnerInitiatives
from eva.application.orchestration import ToolDispatchResult, ToolProofObservation, ToolRequest, VerifiedToolOrchestrator
from eva.bootstrap.outcome_replay import _clarifications, _private_sources
from eva.operations.aide2_decisions import scope_key
from eva.contracts.canonical_json import JsonValue, canonical_sha256
from tests.postgres.test_people_memory_overview import (
    NOW, people_memory_engine, selected_private_case,  # noqa: F401
)
from tests.postgres.test_preference_sources import _seed, _stamp


def _replay(c, alias=False, *, now=NOW):
    owner = PostgresOwnerInitiatives(c.engine, tenant_id=c.query.tenant_id,
        installation_id=c.query.installation_id, owner=c.owner, binding=c.binding,
        authority_scope=c.authority)
    principals = {str(c.owner)}
    if alias:
        principals.add("telegram:101")
    rows = []
    with c.engine.begin() as conn:
        owner._authorize(conn, now)
        private = _private_sources(conn, owner, principals, now)
        _clarifications(conn, owner, principals, now, private, practice=rows)
    return rows


def _step(c, doc, *, index=0, name="discover_connector_tools", delay=0, start=1,
          restart=False, conflict=False, item="private-marker", mismatch=False, negative=False, timeout=False,
          mcp=False, bad_hash=False, wrong_binding=False):
    turn = SimpleNamespace(tenant_id=doc.tenant_id, installation_id=doc.installation_id,
        principal_id=doc.principal_id, conversation_id=doc.conversation_id, message_id=doc.source_ref)
    op = PostgresExternalConversationTools._historical_operation_id(turn, name, {}, index)
    if mismatch:
        op = op[:-1] + ("1" if op[-1] != "1" else "0")
    args: dict[str, JsonValue] = {"test": item}
    expected: dict[str, JsonValue] = {"label": "done"}
    config = "a" * 64 if mcp else None
    if mcp:
        args, expected = {"resource": item}, {}
    req = ToolRequest(thread_id="tool:" + op, operation_id=op, checkpoint_prefix="checkpoint:" + op,
        tool_name="test.read", arguments=args, expected_proof=expected, tool_configuration_sha256=config,
        observation_tool_name="test.read" if mcp else None, observation_arguments=args if mcp else None)
    then = datetime.fromisoformat(doc.occurred_at)
    admission = dict(action_name=name, action_arguments=args, action_call_id=f"call-{index}",
        receipt_output={}, request_arguments=args,
        request_expected_proof=expected, request_tool_name=req.tool_name, step_index=index,
        source_message_id=doc.source_ref, principal_id=doc.principal_id, conversation_id=doc.conversation_id)
    if config:
        admission.update(request_observation_tool_name="test.read", request_observation_arguments=args,
                         request_tool_configuration_sha256=config, receipt_output={
            "transport": "mcp_gateway", "tool_configuration_sha256": "b" * 64 if wrong_binding else config})
    c.timeline.create_thread(thread_id=req.thread_id, checkpoint_id=req.checkpoint_prefix + ":admitted",
        occurred_at=then, data=admission, event_type="TOOL_REQUEST_ADMITTED", operation_id=op)
    clock = [then + timedelta(seconds=start)]
    calls = []

    class Tool:
        async def execute(self, request):
            calls.append(request)
            if restart:
                raise asyncio.CancelledError
            if mcp:
                return ToolDispatchResult(True, config, {"operation_kind": "read", "provider_call_deferred": True})
            return ToolDispatchResult(True, "example", {})

        async def observe(self, request, dispatch):
            if timeout:
                return ToolProofObservation("pending", {}, {})
            clock[0] += timedelta(seconds=delay)
            if mcp:
                observation = {"ok": not negative, "example": item}
                return ToolProofObservation("verified", {}, {"source": "mcp_gateway_read", "observation": observation,
                    "observation_sha256": "f" * 64 if bad_hash else canonical_sha256(observation)})
            return ToolProofObservation("conflict" if conflict else "verified", expected,
                                        {"observation": {"tools": [item], "ok": not negative}})

    def invoke():
        async def wait(_):
            clock[0] += timedelta(seconds=req.verification_timeout_seconds)

        runner = VerifiedToolOrchestrator(c.timeline, Tool(), clock=lambda: clock[0],
            monotonic=lambda: clock[0].timestamp(), sleep=wait)
        return asyncio.run(runner.run(req))

    if restart:
        with pytest.raises(asyncio.CancelledError):
            invoke()
        clock[0] += timedelta(seconds=1)
    result = invoke()
    assert result.status == ("timed_out" if timeout else "failed" if conflict else "verified")
    assert len(calls) == 1


def test_private_practice_replay_is_stable_and_contains_no_payload(selected_private_case):
    c = selected_private_case
    doc = _seed(c, "private", 180, "private-marker", "A private answer", delay=20)
    _step(c, doc, conflict=True)
    _step(c, doc, index=1, start=4, delay=3)
    _step(c, doc, index=2, start=9)
    _step(c, doc, index=3, start=12, restart=True)
    _seed(c, "correction", 30, "Dat klopt niet.")
    rows = _replay(c)
    assert rows == _replay(c)
    assert [(r["signal"], r["outcome"], r["steps"], r["elapsed_ms"]) for r in rows] == [
        ("conflict", "step_failed", 1, 1000), ("delayed_proof", "step_verified", 2, 7000),
        ("tool_detour", "step_verified", 3, 9000), ("resumed", "step_verified", 4, 13000),
        ("correction", "corrected", 4, 20000)]
    for row in rows:
        digest, status = row.pop("recheck")
        assert re.fullmatch("[0-9a-f]{64}", digest) and status == "unresolved"
        assert set(row) == {"signal", "outcome", "steps", "elapsed_ms", "scope_sha256", "event_sha256", "task_outcome"}
        assert row["task_outcome"] == "reply_committed"
        assert re.fullmatch("[0-9a-f]{64}", row["event_sha256"])
        assert row["scope_sha256"] == scope_key(doc.tenant_id, doc.installation_id, doc.principal_id)
    assert "private-marker" not in repr(rows) and doc.source_ref not in repr(rows)
    c.outbox.erase_content(principal_sha256=hashlib.sha256(doc.principal_id.encode()).hexdigest(),
                           document_id=doc.document_id, operation_sha256="b4" * 32, erased_at=NOW)
    assert _replay(c) == []


@pytest.mark.parametrize("changes", [dict(retention_until=_stamp(5)), dict(conversation="household:guest:1"),
                                     dict(project="project:other"), dict(trust="model_inference_unconfirmed")])
def test_practice_never_uses_unrelated_or_expired_material(selected_private_case, changes):
    c = selected_private_case
    doc = _seed(c, "private", 180, "private-marker", **changes)
    _step(c, doc, conflict=True)
    assert _replay(c) == []


def test_distinct_reads_or_repeated_writes_are_not_detours(selected_private_case):
    c = selected_private_case
    doc = _seed(c, "private", 180, "private-marker")
    _step(c, doc)
    _step(c, doc, index=1, item="new-marker")
    _step(c, doc, index=2, name="change_state")
    _step(c, doc, index=3, name="change_state")
    _step(c, doc, index=4, conflict=True, mismatch=True)
    assert _replay(c) == []


def test_alias_disappears_when_binding_revoked(selected_private_case):
    c = selected_private_case
    doc = _seed(c, "private", 180, "private-marker", principal="telegram:101", conversation="telegram:101")
    _step(c, doc, restart=True)
    assert _replay(c, alias=True)[0]["signal"] == "resumed"
    assert not _replay(c)


def test_protocol_verification_is_not_a_successful_service_result(selected_private_case):
    c = selected_private_case
    doc = _seed(c, "private", 180, "private-marker")
    _step(c, doc, restart=True, negative=True)
    row, = _replay(c)
    assert row["signal"] == "resumed" and row["outcome"] == "step_failed"
    assert row["task_outcome"] == "unknown"


def test_plain_correction_has_no_invented_tool_count(selected_private_case):
    c = selected_private_case
    _seed(c, "original", 130, "Een vraag", "Een antwoord", delay=2)
    _seed(c, "request", 100, "Ik bedoelde de andere.")
    row, = _replay(c)
    assert row["signal"] == "correction" and row["steps"] == 0 and row["elapsed_ms"] == 2000


def test_timeout_remains_failed_and_one_slow_execution_is_not_proof_delay(selected_private_case):
    c = selected_private_case
    doc = _seed(c, "private", 180, "private-marker")
    _step(c, doc, start=30)
    _step(c, doc, index=1, start=35, timeout=True)
    row, = _replay(c)
    assert row["signal"] == "delayed_proof" and row["outcome"] == "step_failed"
    assert row["steps"] == 2 and row["elapsed_ms"] == 45000


@pytest.mark.parametrize("changes,expected", [
    ({}, "verified"), ({"negative": True}, "failed"), ({"item": "different"}, "unresolved"),
    ({"bad_hash": True}, "unresolved"), ({"wrong_binding": True}, "unresolved"),
    ({"index": 1, "start": 2}, "verified"), ({"index": 1, "start": 2, "item": "other"}, "unresolved"),
    ({"index": 2, "start": 3}, "unresolved"),
])
def test_correction_needs_same_retained_object_after_restart(selected_private_case, tmp_path, monkeypatch,
                                                            changes, expected):
    from datetime import UTC
    from eva.application.conversation import ConversationTurn, RecentConversationMessage as Message
    from eva.operations.aide2_engine import Aide2SelfEvolutionEngine
    from eva.operations.aide2_decisions import decision_for, owner_report, update
    from tests.application.test_outcome_learning import validated_cases
    from tests.operations.test_aide2_practice import FixtureRunner

    c = selected_private_case
    _seed(c, "example", 320, "Een vraag", "Een antwoord")
    _seed(c, "earlier", 300, "Ik bedoelde de andere.")
    first = _seed(c, "original", 180, "Een nieuwe vraag", "Een ander antwoord", delay=10)
    _step(c, first, mcp=True, name="read_object", restart=True)
    engine = Aide2SelfEvolutionEngine(runtime_root=tmp_path)
    monkeypatch.setenv("EVA_MODEL_PROVIDER_DIRECTORY", str(engine.mp_dir))
    rows = _replay(c)
    assert [r["signal"] for r in rows] == ["correction", "resumed"]
    scopes = [rows[0]["scope_sha256"]]
    update(engine, engine.mp_dir, scopes, validated_cases(), 1, datetime.now(UTC))
    engine.sync_practice(rows, executor=FixtureRunner())
    text = "Ik bedoelde de andere."
    doc = _seed(c, "current", 60, text)
    user = ConversationTurn.private(doc.tenant_id, doc.installation_id, doc.principal_id,
                                    doc.conversation_id, doc.source_ref, text, doc.occurred_at)
    prior = canonical_sha256({"conversation_id": first.conversation_id, "message_id": first.source_ref})
    recent = (Message("Gebruiker", "Een nieuwe vraag", first.occurred_at, source_turn_sha256=prior),
              Message("Eva", "Een ander antwoord", _stamp(170), source_turn_sha256=prior))
    for _ in range(2):
        advice, trace = decision_for(user, None, recent)
        assert len(advice) == 1 and trace.practice is not None
        trace.advised(changed=False, elapsed_ms=21)
    assert owner_report(engine.mp_dir, scopes=scopes)["practice"]["unresolved"] == 1
    if "index" in changes:
        _step(c, doc)
    _step(c, doc, mcp=True, name="read_object", **changes)
    for _ in range(2):
        fresh = Aide2SelfEvolutionEngine(runtime_root=tmp_path)
        fresh.sync_practice(_replay(c), executor=FixtureRunner())
    counts = owner_report(engine.mp_dir, scopes=scopes)["practice"]
    assert counts["advised"] == counts[expected] == 1
    assert counts["elapsed_ms"] == 21 and not counts["measured"]
    if expected == "failed":
        from dataclasses import replace
        from eva.operations.aide2_practice import bind_proposal, eligible
        later = replace(user, message_id="next-round")
        advice, trace = decision_for(later, None, recent)
        key = trace.practice.key
        assert key in advice[0]
        trace.advised(changed=True)
        args = dict(actie="stel_kern_pr_voor", doel_pad_of_id=key, nieuwe_code_of_json="{}")
        assert bind_proposal(later, args) and eligible(fresh, args) and not eligible(fresh, args)
    c.outbox.erase_content(principal_sha256=hashlib.sha256(doc.principal_id.encode()).hexdigest(),
                           document_id=doc.document_id, operation_sha256="b4" * 32, erased_at=NOW)
    engine.sync_practice(_replay(c), executor=FixtureRunner())
    assert owner_report(engine.mp_dir, scopes=scopes)["practice"]["advised"] == 0
    assert "failed_node" not in engine.state_file.read_text()
    assert all(v not in engine.state_file.read_text() for v in (text, "private-marker", doc.source_ref))


@pytest.mark.parametrize("later", ["off", "unavailable", "timeout", "replacement"])
def test_selected_skill_recovers_one_group_without_second_dispatch(selected_private_case, tmp_path, monkeypatch, later):
    from dataclasses import replace
    from datetime import UTC
    from eva.application.conversation import ConversationTurn
    from eva.operations.aide2_engine import Aide2SelfEvolutionEngine
    from eva.operations.aide2_decisions import owner_report, update
    from tests.connectors.test_home_assistant_named_group import adapter, command, row
    from tests.operations.test_aide2_practice import FixtureRunner

    c = selected_private_case
    engine = Aide2SelfEvolutionEngine(runtime_root=tmp_path)
    monkeypatch.setenv("EVA_MODEL_PROVIDER_DIRECTORY", str(engine.mp_dir))
    tool = adapter(monkeypatch, [])
    name = "set_home_assistant_light"
    writes, reads = [], []

    async def execute(request):
        writes.append(request.operation_id)
        return ToolDispatchResult(True, "fixture", {})

    async def get(method, path, payload=None):
        assert method == "GET"
        if path.endswith("light.atelier"):
            reads.append(path)
            if len(reads) == 3 and later == "timeout":
                raise TimeoutError
            if len(reads) == 3 and later == "replacement":
                return row("atelier", members=["light.c"])
            return row("atelier", members=["light.a", "light.b"])
        if path.endswith("light.a"):
            return row("a")
        assert path.endswith("light.b")
        return row("b", state=later if len(reads) == 3 else "unavailable")

    monkeypatch.setattr(tool, "execute", execute)
    monkeypatch.setattr(tool, "_request_json", get)
    from unittest.mock import Mock
    provider = Mock(wraps=tool)
    provider.observe = tool.observe
    provider.execute = execute
    provider.recheck_conflict = tool.recheck_conflict
    tools = PostgresExternalConversationTools(c.engine, Mock(action_names=(name,)), provider)
    for index in range(2):
        doc = _seed(c, "example-" + str(index), 180 - 90 * index, "Doe het atelierlicht uit")
        turn = ConversationTurn.private(doc.tenant_id, doc.installation_id, doc.principal_id,
                                        doc.conversation_id, doc.source_ref, "Doe het atelierlicht uit", doc.occurred_at)
        scopes = [scope_key(doc.tenant_id, doc.installation_id, doc.principal_id)]
        op = tools._historical_operation_id(turn, name, {}, 0)
        req = replace(command(), operation_id=op, thread_id="tool:" + op, checkpoint_prefix="checkpoint:" + op)
        then = datetime.fromisoformat(doc.occurred_at)
        admission = dict(action_name=name, action_arguments={"target": "atelier", "state": "off"},
            action_call_id="test", receipt_output={}, request_arguments=req.arguments,
            request_expected_proof=req.expected_proof, request_tool_name=req.tool_name, step_index=0,
            source_message_id=doc.source_ref, principal_id=doc.principal_id, conversation_id=doc.conversation_id)
        c.timeline.create_thread(thread_id=req.thread_id, checkpoint_id=req.checkpoint_prefix + ":admitted",
            occurred_at=then, data=admission, event_type="TOOL_REQUEST_ADMITTED", operation_id=op)
        runner = tools._orchestrator(turn, c.timeline)
        runner._clock = lambda: then + timedelta(seconds=1)
        result = asyncio.run(runner.run(req))
        assert result.status == ("verified" if index and later == "off" else "failed")
        if index and later == "off":
            assert asyncio.run(runner.run(req)).status == "verified"
        assert len(writes) == index + 1 and len(reads) == 1 + 2 * index
        if not index:
            update(engine, engine.mp_dir, scopes, [], 0, datetime.now(UTC))
        else:
            assert owner_report(engine.mp_dir, scopes=scopes)["practice"]["verified"] == 0
        engine.sync_practice(_replay(c), executor=FixtureRunner())
    fresh = Aide2SelfEvolutionEngine(runtime_root=tmp_path)
    fresh.sync_practice(_replay(c), executor=FixtureRunner())
    summary = owner_report(fresh.mp_dir, scopes=scopes)["practice"]
    assert summary["advised"] == 1
    assert summary["verified" if later == "off" else "unresolved"] == 1
    assert "atelier" not in repr(_replay(c))


def test_verified_tool_incident_survives_day_text_but_not_erasure(selected_private_case):
    from dataclasses import replace
    from eva.application.memory_audience import MemoryAudience
    from tests.postgres.test_people_memory_overview import _document
    from tests.postgres.test_memory_source_lifecycle import complete_dream_exchange

    c = selected_private_case
    conv, message = f"dashboard:{c.binding}", "synthetic-step"
    doc = replace(_document(message), tenant_id=c.query.tenant_id,
        installation_id=c.query.installation_id, principal_id=str(c.owner),
        conversation_id=conv, source_ref=message, evidence_ref="conversation-reply:" + message,
        document_id=f"{conv}:exchange:{message}", content="Gebruiker (directe bron): synthetic direct source",
        occurred_at=_stamp(90000), retention_until=_stamp(-1), audience=MemoryAudience.private_person(principal_id=str(c.owner)),
        project_id=None, retention_mode="dream", privacy_class="internal")
    f = complete_dream_exchange(c.engine, doc, now=NOW)
    _step(c, doc, conflict=True)
    before = _replay(c)
    assert [row["signal"] for row in before] == ["conflict"]
    assert len(f.outbox.compact_day_sources(now=NOW)) == 1
    assert _replay(c) == before
    assert "synthetic" not in repr(before)
    # A different retained document with the same message cannot extend the direct source.
    from datetime import timedelta
    f.outbox.enqueue(replace(doc, document_id="synthetic-alternate", retention_until=None, retention_mode="immediate", trust="model_inference_unconfirmed"))
    assert not _replay(c, now=NOW + timedelta(seconds=1))
    f.outbox.erase_content(principal_sha256=hashlib.sha256(doc.principal_id.encode()).hexdigest(),
                           document_id=doc.document_id, operation_sha256="b4" * 32, erased_at=NOW)
    assert not _replay(c)
