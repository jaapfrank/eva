"""Atomic private budget reports retain text without a successful result."""
import asyncio
import hashlib
from pathlib import Path
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from eva.adapters.postgres import delegated_work as module
from eva.adapters.postgres.delegated_work import PostgresDelegatedWorkStore, DelegatedWorkConflict
from eva.adapters.subagents.tool_free_child import ToolFreeChildOutcome
from eva.application.conversation import ConversationTurn
from eva.bootstrap.delegated_digital_profile import DelegatedDigitalProfile
from eva.bootstrap.delegated_work_owner_service import DelegatedWorkOwnerService
from eva.operations.delegated_work_worker import DelegatedWorkWorker
from tests.postgres.test_scheduled_failure_return import database
from tests.postgres.test_delegated_work_store import _seed_authority, _id
from tests.postgres.test_delegated_delivery_store import NOW, _usage


def setup(engine, label, *, separate=False, include_program=False):
    scope, _, binding = _seed_authority(engine, label)
    chat = label + "-conversation" if separate else label
    conversation = _seed_authority(engine, chat)[0] if separate else scope
    clock = [NOW]
    store = PostgresDelegatedWorkStore(engine, scope, failure_report_clock=lambda: clock[0])
    profile = DelegatedDigitalProfile("model:controlled", "a"*64, "b"*64,
        (("use_connector_tool", "run_tool_program") if include_program else ("use_connector_tool",)), (("bootstrap/delegated_digital_runner.py", hashlib.sha256((Path(__file__).resolve().parents[3] / "src/eva/bootstrap/delegated_digital_runner.py").read_bytes()).hexdigest()),))
    service = DelegatedWorkOwnerService(store, owner_principal_id=_id(label, "principal"),
        principal_binding_id=binding, digital_profile=profile, conversation_scope=conversation, clock=lambda: clock[0])
    turn = ConversationTurn.private("tenant:"+chat, "installation:"+chat,
        str(service.owner_principal_id), "dashboard:"+str(binding), "message", "Prepare report",
        NOW.strftime("%Y-%m-%dT%H:%M:%SZ"))
    from eva.adapters.postgres.conversation_journal import PostgresConversationJournal
    PostgresConversationJournal(engine, service.conversation_scope).admit(turn)
    work_id = service.execute("digital", turn, task=turn.text, request_key="start")["work"]["work_id"]
    return store, profile, service, work_id, clock


@pytest.mark.parametrize("separate", [True, False])
def test_private_program_check_uses_original_conversation_scope(database, separate):
    from eva.adapters.postgres.operational_timeline import PostgresOperationalTimeline
    from eva.contracts.delegated_digital_work import DelegatedDigitalWorkSpec
    from eva.contracts.canonical_json import canonical_sha256
    from eva.application.work_failure_notice import delivery_outcome

    store, profile, service, identifier, clock = setup(
        database, "proof-scope-" + str(separate), separate=separate, include_program=True)
    assert (service.conversation_scope != store.scope) == separate
    claim = store.claim_next(worker_id="worker:proof", release=profile.release, now=NOW+timedelta(seconds=1))
    assert claim is not None
    call = store.start_call(claim, now=NOW+timedelta(seconds=2))
    assert call is not None
    spec = store.load(identifier, **service._owner).spec
    assert isinstance(spec, DelegatedDigitalWorkSpec)
    identity: dict[str, Any] = {"execution_id": spec.execution_id, "source": spec.source.model_dump(mode="json"),
                "source_ingress_sha256": spec.source_ingress_sha256}
    thread = "tool-program:" + canonical_sha256({**identity, "step": 0})
    timeline = PostgresOperationalTimeline(database, service.conversation_scope)
    events = [
        ("PROGRAM_STARTED", dict(identity, name="run_tool_program")),
        ("PROGRAM_SANDBOX_STARTED", dict(round=0, source_sha256="b"*64, input_sha256="c"*64)),
        ("PROGRAM_SANDBOX_RECORDED", dict(round=0, report_sha256="d"*64)),
    ]
    for i, (name, data) in enumerate(events):
        values: dict[str, Any] = dict(thread_id=thread, checkpoint_id=thread+":"+str(i+1), phase="tool_program",
                      status="active", occurred_at=NOW+timedelta(seconds=3), event_type=name, data=data)
        if i:
            timeline.transition(expected_revision=i, **values)
        else:
            timeline.create_thread(**values)
    clock[0] = NOW+timedelta(seconds=4)
    store.record_failure(call, usage=_usage(), error_code="internal_error",
                         error_fingerprint="e"*64, ambiguous=True, now=clock[0])
    with store.delivery_transaction() as conn:
        work = store.load_delivery_work(conn, identifier)
        store.validate_delivery_authority(conn, **service._owner)
    result = delivery_outcome(work)
    assert result is not None and work.execution_check and work.execution_check in result.output
    assert service._view(work)["failure_description"] == work.execution_check
    assert not work.result and work.state == "ambiguous"
    clock[0] = work.retention_until
    assert store.load(identifier, **service._owner).execution_check is None


@pytest.mark.parametrize("error_code", ["budget_exceeded", "incomplete_work"])
def test_atomic_report_replay_retention_and_old_failure_path(database, monkeypatch, error_code):
    store, profile, service, identifier, clock = setup(database, "budget-report-"+error_code)
    claim = store.claim_next(worker_id="worker:report", release=profile.release, now=NOW+timedelta(seconds=1))
    assert claim is not None
    call = store.start_call(claim, now=NOW+timedelta(seconds=2))
    assert call is not None
    report = "Already returned report. " * 400
    kwargs: dict[str, Any] = dict(usage=_usage(), error_code=error_code, error_fingerprint="d"*64,
                  ambiguous=False, now=NOW+timedelta(seconds=3), failure_report=report)
    original = module.insert_initial_timeline_thread
    def failed_insert(*args, **kwargs): raise RuntimeError("report persistence failure")
    monkeypatch.setattr(module, "insert_initial_timeline_thread", failed_insert)
    with pytest.raises(RuntimeError, match="persistence"):
        store.record_failure(call, **kwargs)
    assert store.load(identifier, **service._owner).state == "call_started"
    monkeypatch.setattr(module, "insert_initial_timeline_thread", original)
    saved = store.record_failure(call, **kwargs)
    assert saved.state == "failed" and saved.result is None and saved.failure_report == report
    detail = service._view(saved)
    summary = service._view(saved, include_result=False)
    assert detail["result"] is None and detail["result_available"] is False
    assert detail["failure_report_available"] is True
    assert detail["failure_description"].endswith(report)
    assert report not in summary["failure_description"]
    from eva.application.work_failure_notice import delivery_outcome
    notice = delivery_outcome(saved)
    assert notice is not None and notice.state == "failed" and len(notice.output) < 500
    assert report not in notice.output and saved.failure_report == report
    assert store.record_failure(call, **kwargs).failure_report == report
    with pytest.raises(DelegatedWorkConflict):
        store.record_failure(call, **{**kwargs, "failure_report": "Changed report"})
    with pytest.raises(DelegatedWorkConflict):
        store.record_failure(call, **{**kwargs, "failure_report": None})
    with pytest.raises((ValueError, RuntimeError)):
        store.load(identifier, owner_principal_id=_id("other", "principal"),
                   principal_binding_id=service.principal_binding_id)
    clock[0] += timedelta(days=8)
    assert store.load(identifier, **service._owner).failure_report is None
    other_store, other_profile, other_service, other_id, _ = setup(database, "budget-no-report-"+error_code)
    other_claim = other_store.claim_next(worker_id="worker:old", release=other_profile.release, now=NOW+timedelta(seconds=1))
    assert other_claim is not None
    other_call = other_store.start_call(other_claim, now=NOW+timedelta(seconds=2))
    assert other_call is not None
    old = other_store.record_failure(other_call, **{k:v for k,v in kwargs.items() if k != "failure_report"})
    assert old.failure_report is None and old.result is None


@pytest.mark.parametrize("error_code", ["budget_exceeded", "incomplete_work"])
def test_worker_passes_budget_report_and_stop_wins(database, error_code):
    for stop in (False, True):
        store, profile, service, identifier, clock = setup(database, "budget-worker-"+error_code+str(stop))
        class Runner:
            async def run(self, spec, **kwargs):
                if stop:
                    store.request_stop(identifier, **service._owner, now=NOW+timedelta(seconds=2))
                clock[0] = NOW+timedelta(seconds=3)
                return ToolFreeChildOutcome(error_code, None, _usage(), False, "d"*64,
                                            failure_report="Returned report")
        worker = DelegatedWorkWorker(store, Runner(), worker_id="worker:report",
                                     release=profile.release, clock=lambda: clock[0])
        assert asyncio.run(worker.run_once()) == ("stopped" if stop else "failed")
        saved = store.load(identifier, **service._owner)
        assert saved.result is None
        assert saved.failure_report == (None if stop else "Returned report")


@pytest.mark.parametrize("status,text", [("internal_error", "report"), ("budget_exceeded", ""),
    ("budget_exceeded", "x"*65537), ("budget_exceeded", "é"*32769)])
def test_outcome_rejects_other_failures_or_unbounded_reports(status, text):
    with pytest.raises(ValueError, match="failure report"):
        ToolFreeChildOutcome(status, None, _usage(), False, "d"*64, failure_report=text)


@pytest.mark.parametrize("case", ["limit", "different_error", "other_call", "executed", "other_owner"])
def test_historical_limit_needs_bound_pre_dispatch_failure(database, case):
    from dataclasses import replace
    from eva.adapters.postgres.external_conversation_tools import PostgresExternalConversationTools
    from eva.adapters.postgres.operational_timeline import PostgresOperationalTimeline
    from eva.adapters.postgres.tool_program_actions import ToolProgramActions
    from eva.adapters.postgres.work_execution_check import acknowledged_id
    from eva.application.delegated_work_delivery import AuthorizedWorkDelivery
    from eva.application.work_failure_notice import delivery_outcome
    from eva.contracts.canonical_json import canonical_sha256

    store, profile, service, identifier, clock = setup(
        database, "limit-" + case, separate=True, include_program=True)
    claim = store.claim_next(worker_id="worker:proof", release=profile.release, now=NOW+timedelta(seconds=1))
    assert claim
    call = store.start_call(claim, now=NOW+timedelta(seconds=2))
    assert call
    spec: Any = store.load(identifier, **service._owner).spec
    source = spec.source
    timeline = PostgresOperationalTimeline(database, service.conversation_scope)
    identity: dict[str, Any] = {"execution_id": spec.execution_id, "source": source.model_dump(mode="json"),
                               "source_ingress_sha256": spec.source_ingress_sha256}
    thread = "tool-program:" + canonical_sha256({**identity, "step": 0})

    def record(key, events):
        for i, (name, data) in enumerate(events):
            values: dict[str, Any] = dict(thread_id=key, checkpoint_id=key+":"+str(i+1), phase="tool_program",
                status="active", occurred_at=NOW if name == "TOOL_REQUEST_ADMITTED" else NOW+timedelta(seconds=3),
                event_type=name, data=data)
            if i:
                timeline.transition(expected_revision=i, **values)
            else:
                timeline.create_thread(**values)

    program = [("PROGRAM_STARTED", dict(identity, name="run_tool_program"))]
    for index in range(4):
        call_id = "program:" + canonical_sha256({"thread": thread, "index": index})
        program.extend([
            ("PROGRAM_SANDBOX_STARTED", dict(round=index, source_sha256="b"*64, input_sha256="c"*64)),
            ("PROGRAM_SANDBOX_RECORDED", dict(round=index, report_sha256="d"*64)),
            ("PROGRAM_SUBCALL_REQUESTED", dict(index=index, call_id=call_id, name="use_connector_tool", arguments={})),
            ("PROGRAM_SUBCALL_RECORDED", dict(index=index, receipt_sha256="a"*64))])
    record(thread, program)
    slot = ToolProgramActions._substep(0, 3)
    admission = dict(execution_namespace="background-work:" + hashlib.sha256(spec.execution_id.encode()).hexdigest(),
        action_name="use_connector_tool", action_call_id="different" if case == "other_call" else call_id,
        principal_id="different" if case == "other_owner" else source.principal_id,
        source_message_id=source.message_id, conversation_id=source.conversation_id, step_index=slot, action_arguments={})
    op = PostgresExternalConversationTools._historical_operation_id(source, "use_connector_tool", admission, slot)
    events = [("TOOL_REQUEST_ADMITTED", admission), ("TOOL_PREPARED", {})]
    if case == "executed":
        events.append(("TOOL_EXECUTED", {}))
    error = b"_DigitalBudgetExceeded: background dispatch budget exhausted"
    fingerprint = hashlib.sha256(b"TimeoutError: " if case == "different_error" else error).hexdigest()
    record("tool:" + op, events + [("RECOVERY_FAILED", dict(error_fingerprint=fingerprint))])
    clock[0] = NOW+timedelta(seconds=4)
    store.record_failure(call, usage=_usage(), error_code="internal_error", ambiguous=True, now=clock[0],
        error_fingerprint=hashlib.sha256(b"ConversationConflict:program subcall did not confirm completion").hexdigest())
    work = store.load(identifier, **service._owner)
    assert work.state == "ambiguous" and work.result is None
    if case != "limit":
        assert work.execution_check is None
        return
    notice = delivery_outcome(work)
    assert notice is not None and "3 eerdere terugmeldingen" in notice.output and "niet gestart" in notice.output
    previous = delivery_outcome(replace(work, execution_check=None))
    assert previous is not None
    destination: Any = SimpleNamespace(to_payload=lambda: {"channel": "telegram_private"})
    current = AuthorizedWorkDelivery(destination, identifier, spec.sha256,
        canonical_sha256(dict(notice.to_payload())), notice.output, "ambiguous")
    old = replace(current, result_sha256=canonical_sha256(dict(previous.to_payload())))
    assert old.operation_id != current.operation_id and acknowledged_id(work, current, old.operation_id)
    assert not acknowledged_id(work, current, "different")


@pytest.mark.parametrize("case", ["reported", "negative", "conflict", "foreign", "bad_digest", "unlabelled"])
def test_scoped_service_reply_is_not_proof_of_task_completion(database, case):
    from eva.adapters.postgres.external_conversation_tools import PostgresExternalConversationTools
    from eva.adapters.postgres.operational_timeline import PostgresOperationalTimeline
    from eva.contracts.canonical_json import canonical_sha256

    store, profile, service, identifier, clock = setup(database, "receipt-" + case, separate=True)
    claim = store.claim_next(worker_id="worker:proof", release=profile.release, now=NOW+timedelta(seconds=1))
    assert claim
    call = store.start_call(claim, now=NOW+timedelta(seconds=2))
    assert call
    spec: Any = store.load(identifier, **service._owner).spec
    source = spec.source
    timeline = PostgresOperationalTimeline(database, service.conversation_scope)
    admission: dict[str, Any] = dict(execution_namespace="background-work:" + hashlib.sha256(
        spec.execution_id.encode()).hexdigest(), action_name="use_connector_tool", step_index=1,
        principal_id=source.principal_id, conversation_id=source.conversation_id,
        source_message_id="other" if case == "foreign" else source.message_id)
    key = "tool:" + PostgresExternalConversationTools._historical_operation_id(
        source, "use_connector_tool", admission, 1)
    timeline.create_thread(thread_id=key, checkpoint_id=key+":1", phase="admitted", status="active",
        occurred_at=NOW, event_type="TOOL_REQUEST_ADMITTED", data=admission)
    observation: dict[str, Any] = {"private": "fictional-hidden-value"}
    if case != "unlabelled":
        observation["ok"] = case != "negative"
    proof: dict[str, Any] = {"evidence": {"source": "mcp_gateway_invocation_response",
        "external_state_verified": False, "observation": observation,
        "observation_sha256": "b"*64 if case == "bad_digest" else canonical_sha256(observation)}}
    timeline.transition(thread_id=key, checkpoint_id=key+":2", phase="checked", status="completed",
        expected_revision=1, occurred_at=NOW+timedelta(seconds=3), data={"proof": proof},
        event_type="STATE_VERIFICATION_CONFLICT" if case == "conflict" else "STATE_VERIFIED")
    clock[0] = NOW+timedelta(seconds=4)
    store.record_failure(call, usage=_usage(), error_code="internal_error", ambiguous=True, now=clock[0],
                         error_fingerprint="e"*64)
    work = store.load(identifier, **service._owner)
    assert work.state == "ambiguous" and work.result is None
    phrase = {"reported": "positieve terugmelding", "negative": "meldde een fout",
              "conflict": "verwachte uitkomst"}.get(case)
    if phrase:
        assert work.execution_check and phrase in work.execution_check
        assert "fictional-hidden-value" not in work.execution_check
    else:
        assert work.execution_check is None


def test_public_research_without_sources_is_not_an_uncertain_write(database, monkeypatch):
    from tests.postgres.test_delegated_research import setup as research_setup
    from eva.application.work_failure_notice import delivery_outcome

    store, research, _, spec, worker, owner = research_setup(database, "public-no-artifact")
    monkeypatch.setattr(store, "_failure_report_clock", lambda: NOW)
    def unavailable(**kwargs):
        research.calls += 1
        raise TimeoutError()
    monkeypatch.setattr(research, "research_current_options", unavailable)
    assert asyncio.run(worker.run_once()) == "ambiguous"
    work = store.load(spec.work_id, owner_principal_id=owner["owner_principal_id"],
                      principal_binding_id=owner["principal_binding_id"])
    notice = delivery_outcome(work)
    assert work.result is None and notice is not None
    assert "onderzoeksresultaat met bronnen" in notice.output and "wijziging" not in notice.output
    assert asyncio.run(worker.run_once()) == "idle" and research.calls == 1
