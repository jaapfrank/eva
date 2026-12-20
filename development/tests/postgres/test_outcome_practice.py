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
from eva.contracts.canonical_json import JsonValue
from tests.postgres.test_people_memory_overview import (
    NOW, people_memory_engine, selected_private_case,  # noqa: F401
)
from tests.postgres.test_preference_sources import _seed, _stamp


def _replay(c, alias=False):
    owner = PostgresOwnerInitiatives(c.engine, tenant_id=c.query.tenant_id,
        installation_id=c.query.installation_id, owner=c.owner, binding=c.binding,
        authority_scope=c.authority)
    principals = {str(c.owner)}
    if alias:
        principals.add("telegram:101")
    rows = []
    with c.engine.begin() as conn:
        owner._authorize(conn, NOW)
        private = _private_sources(conn, owner, principals, NOW)
        _clarifications(conn, owner, principals, NOW, private, practice=rows)
    return rows


def _step(c, doc, *, index=0, name="discover_connector_tools", delay=0, start=1,
          restart=False, conflict=False, item="private-marker", mismatch=False, negative=False, timeout=False):
    turn = SimpleNamespace(tenant_id=doc.tenant_id, installation_id=doc.installation_id,
        principal_id=doc.principal_id, conversation_id=doc.conversation_id, message_id=doc.source_ref)
    op = PostgresExternalConversationTools._historical_operation_id(turn, name, {}, index)
    if mismatch:
        op = op[:-1] + ("1" if op[-1] != "1" else "0")
    args: dict[str, JsonValue] = {"test": item}
    expected: dict[str, JsonValue] = {"label": "done"}
    req = ToolRequest(thread_id="tool:" + op, operation_id=op, checkpoint_prefix="checkpoint:" + op,
        tool_name="test.read", arguments=args, expected_proof=expected)
    then = datetime.fromisoformat(doc.occurred_at)
    admission = dict(action_name=name, action_arguments=args, action_call_id=f"call-{index}",
        receipt_output={}, request_arguments=args,
        request_expected_proof=expected, request_tool_name=req.tool_name, step_index=index,
        source_message_id=doc.source_ref, principal_id=doc.principal_id, conversation_id=doc.conversation_id)
    c.timeline.create_thread(thread_id=req.thread_id, checkpoint_id=req.checkpoint_prefix + ":admitted",
        occurred_at=then, data=admission, event_type="TOOL_REQUEST_ADMITTED", operation_id=op)
    clock = [then + timedelta(seconds=start)]
    calls = []

    class Tool:
        async def execute(self, request):
            calls.append(request)
            if restart:
                raise asyncio.CancelledError
            return ToolDispatchResult(True, "example", {})

        async def observe(self, request, dispatch):
            if timeout:
                return ToolProofObservation("pending", {}, {})
            clock[0] += timedelta(seconds=delay)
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
