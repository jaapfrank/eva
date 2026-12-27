"""Only correlated, observed tool executions can support a change of approach."""
import hashlib
import runpy
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from eva.adapters.postgres.external_conversation_tools import PostgresExternalConversationTools
from eva.adapters.postgres.operational_timeline import PostgresOperationalTimeline
from eva.contracts.delegated_digital_work import DelegatedDigitalWorkResult
from tests.postgres.test_budget_failure_report import setup
from tests.postgres.test_delegated_delivery_store import NOW
from tests.postgres.test_delegated_work_store import _usage
from tests.postgres.test_scheduled_failure_return import database as database


audit = runpy.run_path(str(Path(__file__).resolve().parents[2] / "tools/work_routes.py"))["audit"]


def test_rejects_naive_start(database):
    with pytest.raises(ValueError, match="time zone"):
        audit(database, NOW.replace(tzinfo=None))


@pytest.mark.parametrize("case", ["same", "prepared", "foreign", "scope", "other_check", "not_accepted",
    "unverified", "concurrent", "late", "catalog", "mismatch", "recovered", "no_result", "uncertain", "duplicate", "wrong_installation"])
def test_different_route_with_execution_and_verified_result(database, case):
    start = audit(database, NOW)
    store, profile, service, work_id, _ = setup(database, "route-" + case, separate=True)
    claim = store.claim_next(worker_id="worker:route", release=profile.release, now=NOW+timedelta(seconds=1))
    assert claim is not None
    call = store.start_call(claim, now=NOW+timedelta(seconds=2))
    assert call is not None
    spec: Any = store.load(work_id, **service._owner).spec
    namespace = "background-work:" + hashlib.sha256(spec.execution_id.encode()).hexdigest()
    proof = {"room": "synthetic", "on": True}

    if case == "duplicate":
        source = spec.source
        PostgresOperationalTimeline(database, store.scope).create_thread(
            thread_id="conversation:" + source.message_id, checkpoint_id="duplicate:ingress",
            occurred_at=NOW, data=dict(kind="conversation_ingress", message_id=source.message_id,
                conversation_id=source.conversation_id, principal_id=source.principal_id))

    def write(step, connector, when, expected, outcome):
        target = store.scope if step and case == "scope" else service.conversation_scope
        timeline = PostgresOperationalTimeline(database, target)
        source = spec.source
        name = "discover_connector_tools" if step and case == "catalog" else "use_connector_tool"
        admission = dict(action_name=name, action_call_id="call"+str(step),
            principal_id="other" if step and case == "foreign" else source.principal_id,
            source_message_id=source.message_id, conversation_id=source.conversation_id,
            execution_namespace=namespace, step_index=step,
            action_arguments={"tool_id": connector, "arguments_json": "{}"},
            request_tool_name=connector, request_expected_proof=expected, request_arguments={})
        op = PostgresExternalConversationTools._historical_operation_id(source, name, admission, step)
        thread = "tool:" + op
        events: list[tuple[str, int, dict]] = [
            ("TOOL_REQUEST_ADMITTED", 0, admission),
            ("TOOL_PREPARED", when, dict(arguments={}, tool_name=connector, expected_proof=expected))]
        if outcome:
            events.append((outcome, when+1, {"dispatch": {"accepted": outcome == "TOOL_EXECUTED" and case != "not_accepted"}}))
        if outcome == "TOOL_EXECUTED" and case != "unverified":
            events.append(("STATE_VERIFIED", when+2, {"proof": {"expected": expected,
                "observed": {} if case == "mismatch" else expected}}))
        for index, (event, at, data) in enumerate(events):
            values: dict[str, Any] = dict(thread_id=thread, operation_id=op,
                checkpoint_id=thread+":"+str(index+1), phase="tool_test", status="active",
                occurred_at=NOW+timedelta(seconds=at), event_type=event, data=data)
            if index:
                timeline.transition(expected_revision=index, **values)
            else:
                timeline.create_thread(**values)

    write(0, "sensor", 3, proof, "RECOVERY_FAILED" if case == "uncertain" else "TOOL_REJECTED")
    write(1, "sensor" if case == "same" else "meter", 4 if case == "concurrent" else 10 if case == "late" else 6,
          {"room": "elsewhere"} if case == "other_check" else proof, None if case == "prepared" else "TOOL_EXECUTED")
    finished = NOW + timedelta(seconds=10)
    if case == "no_result":
        store.record_failure(call, usage=_usage(), error_code="incomplete_work",
            error_fingerprint="e"*64, ambiguous=False, now=finished)
    else:
        text = "Synthetic observation"
        result = DelegatedDigitalWorkResult.model_validate(dict(contract="DelegatedDigitalWorkResult/v4",
            schema_version=4, work_id=work_id, call_id=call.call_id, output=text,
            output_sha256=hashlib.sha256(text.encode()).hexdigest(), spec_sha256=spec.sha256,
            usage=_usage().to_payload(), completed_at=finished.strftime("%Y-%m-%dT%H:%M:%SZ")))
        store.record_success(call, result, now=finished)

    if case == "wrong_installation":
        # The only visible conversation has matching message, principal and
        # operation identifiers, but belongs to a different source installation.
        lookup = audit.__globals__["external_timeline_scope"]
        with pytest.MonkeyPatch.context() as patch:
            patch.setitem(audit.__globals__, "external_timeline_scope", lambda t, i, e:
                          lookup(t, i + "-elsewhere" if i == spec.source.installation_id else i, e))
            end = audit(database, NOW)
        assert tuple(end) == (start.started_and_closed + 1, *tuple(start)[1:])
        return
    end = audit(database, NOW)
    assert end.started_and_closed == start.started_and_closed + 1
    assert end.with_evidence == start.with_evidence + 1
    assert end.rejected == start.rejected + (case != "uncertain")
    assert end.uncertain == start.uncertain + (case == "uncertain")
    switched = case in {"other_check", "unverified", "mismatch", "recovered", "no_result", "uncertain", "duplicate"}
    assert end.later_other_tool == start.later_other_tool + switched
    assert end.other_tool_same_check == start.other_tool_same_check + (case in {"recovered", "no_result", "uncertain", "duplicate"})
    assert end.saved_after_same_check == start.saved_after_same_check + (case in {"recovered", "uncertain", "duplicate"})
