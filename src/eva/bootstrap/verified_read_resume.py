"""Read-only reconciliation for explicitly resumed private work after a clean stop."""
from eva.adapters.postgres.conversation_journal import PostgresConversationJournal
from eva.adapters.postgres.external_conversation_tools import PostgresExternalConversationTools
from eva.adapters.postgres.operational_timeline import OperationalTimelineError, PostgresOperationalTimeline
from eva.adapters.postgres.work_source_retention import retained_source_guard
from eva.application.background_execution import BackgroundExecutionScope
from eva.application.conversation import ConversationConflict, ConversationStopped
from eva.application.outcome_learning import negative_fields
from eva.contracts.canonical_json import canonical_sha256

# No general connector execution, program, arbitrary HTTP request or device change.
_READS = frozenset({"discover_connector_tools", "read_home_assistant_inventory",
                    "read_home_assistant_state", "read_home_assistant_history"})
_CHAIN = ("TOOL_REQUEST_ADMITTED", "TOOL_PREPARED", "TOOL_EXECUTED", "STATE_VERIFIED")


def _verified_read(timeline, source, namespace, slot):
    step, name, call_id = slot
    op = PostgresExternalConversationTools._historical_operation_id(
        source, name, {"execution_namespace": namespace}, step)
    head, events = timeline.load_with_events("tool:" + op)
    if (head.phase != "state_verified" or head.status != "completed" or head.operation_id != op
            or tuple(e.event_type for e in events) != _CHAIN or any(e.operation_id != op for e in events)):
        return None
    admission, prepared, executed, final = (e.payload.get("data") for e in events)
    if not all(isinstance(d, dict) for d in (admission, prepared, executed, final)):
        return None
    binding = {"execution_namespace": namespace, "source_message_id": source.message_id,
               "principal_id": source.principal_id, "conversation_id": source.conversation_id,
               "action_name": name, "action_call_id": call_id}
    if (any(admission.get(k) != v for k, v in binding.items())
            or admission.get("step_index", 0) != step or not isinstance(admission.get("action_arguments"), dict)):
        return None
    output = admission.get("receipt_output")
    if not isinstance(output, dict):
        return None
    expected = admission.get("request_expected_proof")
    proof, dispatch = final.get("proof"), executed.get("dispatch")
    if (not isinstance(expected, dict) or not expected or not isinstance(proof, dict)
            or not isinstance(dispatch, dict) or dispatch.get("accepted") is not True
            or not isinstance(prepared.get("tool_name"), str)
            or not isinstance(prepared.get("arguments"), dict)
            or any(canonical_sha256(prepared.get(key)) != canonical_sha256(admission.get("request_" + key))
                   for key in ("tool_name", "arguments", "expected_proof"))
            or any(canonical_sha256(proof.get(key)) != canonical_sha256(expected) for key in ("expected", "observed"))
            or not isinstance(proof.get("evidence"), dict)):
        return None
    evidence = proof["evidence"]
    observation = evidence.get("observation")
    key = admission.get("observation_output_key")
    if key is not None and (not isinstance(key, str) or not key.isidentifier() or len(key) > 80
                            or key in output or key in {"contract", "durable", "proof", "status"}
                            or not isinstance(observation, dict)):
        return None
    if any(negative_fields(value) for value in (expected, evidence, observation, dispatch.get("details"),
                                                 output, output.get("result"), output.get("operation_result"))):
        return None
    return events[-1].payload_sha256


def reconcile_stopped_reads(service, work):
    # Counters are per attempt, journals per execution. Never use a later
    # attempt's count to vouch for a whole chain of earlier attempts.
    spec = work.spec
    count = getattr(work.usage, "tool_calls", None)
    if (work.state != "stopped" or type(count) is not int or count < 1
            or work.stop_requested_at is None or work.completed_at is None or not work.call_id
            or work.call_started_at is None or work.lease_owner is not None or work.lease_expires_at is not None
            or spec.generation != 1 or spec.execution_id != spec.work_id or count > spec.grant.maximum_tool_calls
            or work.retention_until <= service.now() or not service.digital_profile
            or not service.digital_profile.accepts_grant(spec.grant)):
        return None
    from eva.bootstrap.delegated_digital_runner import _recorded_action_slots

    engine = service.store._engine
    with retained_source_guard(service, spec) as source:
        if source is None:
            return None
        timeline = PostgresOperationalTimeline(engine, service.conversation_scope)
        namespace = BackgroundExecutionScope(source, spec.execution_id).namespace
        try:
            PostgresConversationJournal(engine, service.conversation_scope).ensure_running(source)
            slots = _recorded_action_slots(engine, spec, source)
            allowed = _READS.intersection(spec.grant.capability_ids, service.digital_profile.capability_ids)
            if (len(slots) != count or sorted(i for i, _, _ in slots) != list(range(count))
                    or len({key for _, _, key in slots}) != count or any(name not in allowed for _, name, _ in slots)):
                return None
            # pending() may dispatch unfinished work. Only inspect immutable history here.
            proofs = [_verified_read(timeline, source, namespace, slot) for slot in slots]
            if not all(proofs):
                return None
        except (ConversationConflict, ConversationStopped, OperationalTimelineError):
            return None
    return {"kind": "verified_reads_before_stop", "work_id": spec.work_id, "spec_sha256": spec.sha256,
            "verified_reads": count, "proofs_sha256": canonical_sha256(proofs)}
