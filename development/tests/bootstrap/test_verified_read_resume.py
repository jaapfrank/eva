"""Private stop recovery must never dispatch while inspecting prior evidence."""
from contextlib import nullcontext
from types import SimpleNamespace as Obj

import pytest

from eva.bootstrap import delegated_digital_runner as runner
from eva.bootstrap import verified_read_resume as checks
from eva.application.conversation import ConversationStopped
from eva.adapters.postgres.external_conversation_tools import PostgresExternalConversationTools
from eva.adapters.postgres.operational_timeline import OperationalTimelineError

READ = "discover_connector_tools"
WRITE = "use_connector_tool"
# The persisted protocol is the fixture's expectation, independent of the verifier.
VERIFIED_CHAIN = ("TOOL_REQUEST_ADMITTED", "TOOL_PREPARED", "TOOL_EXECUTED", "STATE_VERIFIED")


@pytest.fixture
def case(monkeypatch):
    namespace = "background-work:" + "a" * 64
    source = Obj(principal_id="owner", conversation_id="private", message_id="source",
                 tenant_id="test", installation_id="scope")
    grant = Obj(maximum_tool_calls=4, capability_ids=(READ, WRITE))
    spec = Obj(generation=1, work_id="work", execution_id="work", grant=grant, sha256="d" * 64)
    work = Obj(usage=Obj(tool_calls=1), state="stopped", spec=spec, stop_requested_at=3,
               call_started_at=2, call_id="original", completed_at=4, lease_owner=None,
               lease_expires_at=None, retention_until=10)
    profile = Obj(capability_ids=(READ, WRITE), accepts_grant=lambda g: g is grant)
    owner = Obj(digital_profile=profile, store=Obj(_engine=None), conversation_scope=None, now=lambda: 5)
    item = Obj(work=work, slots=[(0, READ, "call")], source=source, owner=owner, chains={})
    monkeypatch.setattr(checks, "retained_source_guard", lambda *_: nullcontext(source))
    monkeypatch.setattr(checks, "BackgroundExecutionScope", lambda *_: Obj(namespace=namespace))
    monkeypatch.setattr(checks, "PostgresConversationJournal", lambda *_: Obj(ensure_running=lambda *_: None))
    monkeypatch.setattr(checks, "PostgresOperationalTimeline",
                        lambda *_: Obj(load_with_events=lambda key: item.chains[key]))
    monkeypatch.setattr(runner, "_recorded_action_slots", lambda *_: item.slots)

    def bind(step, call):
        admission = dict(action_name=READ, action_call_id=call, action_arguments={},
                         source_message_id="source", principal_id="owner", conversation_id="private",
                         step_index=step, execution_namespace=namespace, request_tool_name=READ,
                         request_arguments={}, request_expected_proof={"ok": True}, receipt_output={})
        op = PostgresExternalConversationTools._historical_operation_id(source, READ, admission, step)
        head = Obj(operation_id=op, phase="state_verified", status="completed")
        data = [admission, dict(tool_name=READ, arguments={}, expected_proof={"ok": True}),
                dict(dispatch={"accepted": True}), dict(proof={"expected": {"ok": True},
                     "observed": {"ok": True}, "evidence": {}})]
        events = [Obj(operation_id=op, event_type=t, payload={"data": d}, payload_sha256="b" * 64)
                  for t, d in zip(VERIFIED_CHAIN, data, strict=True)]
        item.chains["tool:" + op] = (head, events)
        return data, events

    item.data, item.events = bind(0, "call")
    item.bind = bind
    item.check = lambda: checks.reconcile_stopped_reads(owner, work)
    return item


def test_each_dispatch_requires_one_distinct_verified_read(case):
    assert case.check()["verified_reads"] == 1
    case.work.usage.tool_calls = 2
    assert case.check() is None
    case.slots.append((1, READ, "next"))
    data, events = case.bind(1, "next")
    assert case.check()["verified_reads"] == 2
    events.pop()
    assert case.check() is None


@pytest.mark.parametrize("slot", [(0, WRITE, "call"), (1, READ, "call"), (0, READ, "different"),
                                  (0, "home_assistant_request", "call")])
def test_mutations_and_mismatched_slots_stay_stopped(case, slot):
    case.slots[:] = [slot]
    assert case.check() is None


@pytest.mark.parametrize("field,value", [("state", "ambiguous"), ("state", "call_started"),
                                         ("lease_owner", "worker"), ("lease_expires_at", 6),
                                         ("stop_requested_at", None), ("retention_until", 5)])
def test_requires_released_retained_stop(case, field, value):
    setattr(case.work, field, value)
    assert case.check() is None


@pytest.mark.parametrize("index,patch", [
    (0, {"principal_id": "other"}), (0, {"execution_namespace": "another"}),
    (0, {"receipt_output": None}), (0, {"observation_output_key": "result"}),
    (0, {"receipt_output": {"operation_result": {"success": False}}}),
    (0, {"receipt_output": {"result": {"isError": True}}}),
    (1, {"arguments": {"changed": True}}), (2, {"dispatch": {"accepted": False}}),
    (3, {"proof": {"expected": {"ok": True}, "observed": {"ok": 1}, "evidence": {}}}),
    (3, {"proof": {"expected": {"ok": True}, "observed": {"ok": True},
                   "evidence": {"observation": {"success": False}}}}),
])
def test_require_bound_positive_evidence(case, index, patch):
    case.data[index].update(patch)
    assert case.check() is None


def test_revoked_read_and_later_generation_cannot_borrow_proof(case):
    case.owner.digital_profile.capability_ids = (WRITE,)
    assert case.check() is None
    case.owner.digital_profile.capability_ids = (READ, WRITE)
    case.work.spec.generation = 2
    assert case.check() is None


@pytest.mark.parametrize("error", [OperationalTimelineError, ConversationStopped])
def test_invalid_or_stopped_source_never_recovers(case, monkeypatch, error):
    def refuse(*_):
        raise error("not current")
    monkeypatch.setattr(checks, "PostgresConversationJournal", lambda *_: Obj(ensure_running=refuse))
    assert case.check() is None
