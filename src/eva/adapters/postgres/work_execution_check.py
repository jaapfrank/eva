"""Read the host's immutable task journal, without contacting any provider."""

from __future__ import annotations

from hashlib import sha256
import re

import sqlalchemy as sa

from eva.adapters.postgres.operational_timeline import PostgresOperationalTimeline, external_timeline_scope, operational_events
from eva.contracts.canonical_json import canonical_sha256
from eva.contracts.delegated_digital_work import DelegatedDigitalWorkSpec
from eva.contracts.delegated_work import DelegatedResearchSpec


def acknowledged_id(work, authorized, original):
    """Recognize the prior Telegram notice only during an authenticated history read."""
    if authorized.operation_id == original:
        return True
    if work.state != "ambiguous" or authorized.outcome != "ambiguous":
        return False
    from dataclasses import replace
    from eva.application.work_failure_notice import WorkFailureNotice, delivery_outcome

    # Old acknowledgements are bound to exact bytes. Never use a previous
    # shape to admit work, authorize a new delivery or mark anything complete.
    if getattr(work, "execution_check", None):
        old = delivery_outcome(work, include_execution_check=False)
        if old and replace(authorized, result_sha256=canonical_sha256(dict(old.to_payload()))).operation_id == original:
            return True
    prefix = "Over " + work.title[:160].strip() + ": " if work.title[:160].strip() and not work.repair_notice else ""
    previous = WorkFailureNotice(work.spec.work_id, work.spec.sha256, work.state, work.updated_at.isoformat(),
        prefix + "Ik weet niet of de laatste handeling is gelukt. "
        "Ik voer die niet nog eens uit zolang dat onduidelijk is.")
    return replace(authorized, result_sha256=canonical_sha256(dict(previous.to_payload()))).operation_id == original


def _digest(value):
    return isinstance(value, str) and re.fullmatch("[0-9a-f]{64}", value) is not None


def _interrupted_before_dispatch(rows, identity):
    # PROGRAM_SUBCALL_REQUESTED is committed before the connector may run.
    # Require a full, unbroken host sequence, including the sandbox return.
    if [r.event_type for r in rows] != [
        "PROGRAM_STARTED", "PROGRAM_SANDBOX_STARTED", "PROGRAM_SANDBOX_RECORDED"
    ]:
        return False
    if any(row.sequence != i or canonical_sha256(row.payload) != bytes(row.payload_sha256).hex()
           for i, row in enumerate(rows, 1)):
        return False
    start, ran, returned = (r.payload.get("data") for r in rows)
    return (all(isinstance(data, dict) for data in (start, ran, returned))
            and all(start.get(k) == v for k, v in identity.items())
            and start.get("name") == "run_tool_program"
            and type(ran.get("round")) is type(returned.get("round")) is int
            and ran["round"] == returned["round"] == 0
            and _digest(ran.get("source_sha256")) and _digest(ran.get("input_sha256"))
            and _digest(returned.get("report_sha256")))


def execution_check(conn, work, queue_scope):
    """Explain a specific failed step. This never approves a retry or the whole task."""
    spec = work.spec
    if (work.state != "ambiguous" or work.error_code != "internal_error"
            or work.stop_requested_at is not None or not work.call_started_at or not work.completed_at):
        return None
    if (type(spec) is DelegatedResearchSpec and work.error_fingerprint == sha256(
            b"ValueError:research lacks a verified source artifact").hexdigest()):
        # This isolated grant only permits public research. An incomplete report
        # says nothing about a mutation and cannot authorize another paid run.
        elapsed = int((work.completed_at - work.call_started_at).total_seconds())
        when = f" na {elapsed} seconden" if elapsed > 1 else ""
        return f"Ik heb{when} geen controleerbaar onderzoeksresultaat met bronnen ontvangen."
    if (type(spec) is not DelegatedDigitalWorkSpec or spec.generation != 1
            or not {"run_tool_program", "use_connector_tool", "home_assistant_request"}.intersection(
                spec.grant.capability_ids)):
        return None
    # The queue and the user's conversation may live in distinct timeline scopes.
    # ToolProgramActions always binds its journal to the signed source turn.
    scope = external_timeline_scope(spec.source.tenant_id, spec.source.installation_id,
                                    "program scope required")
    if scope == queue_scope:
        return _read(conn, work, scope)
    # Row-level security binds the queue transaction to a different namespace.
    # Only query the signed conversation using its ordinary timeline role.
    # Never switch the caller's role or scope during a delivery transaction.
    with conn.engine.begin() as source:
        source.exec_driver_sql("SET TRANSACTION READ ONLY")
        PostgresOperationalTimeline(conn.engine, scope).apply_scope(source)
        return _read(source, work, scope)


def _step_limit(conn, work, scope, rows, thread: str, step: int) -> str | None:
    """Historical guard failures are evidence only for the exact refused dispatch."""
    from eva.adapters.postgres.external_conversation_tools import PostgresExternalConversationTools
    from eva.adapters.postgres.tool_program_actions import ToolProgramActions

    spec = work.spec
    # A recorded return is not evidence that the effect succeeded.
    if len(rows) < 5 or (len(rows) - 1) % 4:
        return None
    for i, row in enumerate(rows[3:], 3):
        data = row.payload.get("data")
        if (row.sequence != i + 1 or canonical_sha256(row.payload) != bytes(row.payload_sha256).hex()
                or not isinstance(data, dict)):
            return None
    for i in range((len(rows) - 1) // 4):
        group = rows[1 + i * 4:5 + i * 4]
        if [r.event_type for r in group] != ["PROGRAM_SANDBOX_STARTED", "PROGRAM_SANDBOX_RECORDED",
                                             "PROGRAM_SUBCALL_REQUESTED", "PROGRAM_SUBCALL_RECORDED"]:
            return None
        ran, returned, request, recorded = (r.payload["data"] for r in group)
        call_id = "program:" + canonical_sha256({"thread": thread, "index": i})
        if (any(type(n) is not int or n != i for n in
                (ran.get("round"), returned.get("round"), request.get("index"), recorded.get("index")))
                or request.get("call_id") != call_id or not _digest(recorded.get("receipt_sha256"))):
            return None

    last = rows[-2].payload["data"]
    index = last["index"]
    name = last.get("name")
    if name not in spec.grant.capability_ids or not isinstance(last.get("arguments"), dict):
        return None
    slot = ToolProgramActions._substep(step, index)
    source = spec.source
    binding = {"execution_namespace": "background-work:" + sha256(spec.execution_id.encode()).hexdigest(),
               "step_index": slot, "action_call_id": last["call_id"], "action_name": name,
               "action_arguments": last["arguments"], "principal_id": source.principal_id,
               "conversation_id": source.conversation_id, "source_message_id": source.message_id}
    operation = PostgresExternalConversationTools._historical_operation_id(source, name, binding, slot)
    e = operational_events.c
    events = conn.execute(sa.select(e.sequence, e.event_type, e.occurred_at, e.payload, e.payload_sha256).where(
        e.tenant_id == scope.tenant_id, e.installation_id == scope.installation_id,
        e.thread_id == "tool:" + operation).order_by(e.sequence).limit(4)).all()
    # Admission is stamped with the original user message, not the worker's clock.
    if ([r.event_type for r in events] != ["TOOL_REQUEST_ADMITTED", "TOOL_PREPARED", "RECOVERY_FAILED"]
            or any(r.sequence != j or canonical_sha256(r.payload) != bytes(r.payload_sha256).hex()
                   or not isinstance(r.payload.get("data"), dict) for j, r in enumerate(events, 1))
            or not rows[-2].occurred_at <= events[1].occurred_at <= events[2].occurred_at <= rows[-1].occurred_at
            or any(events[0].payload["data"].get(k) != v for k, v in binding.items())
            or events[2].payload["data"].get("error_fingerprint") != sha256(
                b"_DigitalBudgetExceeded: background dispatch budget exhausted").hexdigest()):
        return None
    from eva.application.work_failure_notice import step_limit_notice
    return step_limit_notice(index)


def _service_summary(conn, work, scope) -> str | None:
    """Count only bound, retained observations, never treating a reply as task success."""
    from eva.adapters.postgres.external_conversation_tools import PostgresExternalConversationTools
    from eva.application.outcome_learning import service_case

    spec, source = work.spec, work.spec.source
    namespace = "background-work:" + sha256(spec.execution_id.encode()).hexdigest()
    binding = {"execution_namespace": namespace, "source_message_id": source.message_id,
               "principal_id": source.principal_id, "conversation_id": source.conversation_id}
    # After slot zero all providers share the same operation ID per step.
    identify = PostgresExternalConversationTools._historical_operation_id
    ids = ["tool:" + identify(source, name, binding, 0) for name in spec.grant.capability_ids]
    ids.extend("tool:" + identify(source, "use_connector_tool", binding, i)
               for i in range(1, spec.grant.maximum_tool_calls))
    a, b = operational_events.alias("admission"), operational_events.alias("check")
    rows = conn.execute(sa.select(a.c.thread_id, a.c.payload, a.c.payload_sha256, b.c.event_type,
        b.c.payload.label("reply"), b.c.payload_sha256.label("digest")).select_from(a.join(b, sa.and_(
            b.c.tenant_id == a.c.tenant_id, b.c.installation_id == a.c.installation_id,
            b.c.thread_id == a.c.thread_id, b.c.sequence > a.c.sequence))).where(
        a.c.tenant_id == scope.tenant_id, a.c.installation_id == scope.installation_id,
        a.c.thread_id.in_(ids), a.c.sequence == 1, a.c.event_type == "TOOL_REQUEST_ADMITTED",
        a.c.payload["data"]["execution_namespace"].astext == namespace,
        b.c.event_type.in_(("STATE_VERIFIED", "STATE_VERIFICATION_CONFLICT")),
        b.c.occurred_at.between(work.call_started_at, work.completed_at)
    ).limit(spec.grant.maximum_tool_calls + 1)).all()
    if not rows or len(rows) > spec.grant.maximum_tool_calls:
        return None
    seen: set[int] = set()
    positives = failures = conflicts = 0
    for row in rows:
        data = row.payload.get("data")
        if (canonical_sha256(row.payload) != bytes(row.payload_sha256).hex()
                or canonical_sha256(row.reply) != bytes(row.digest).hex()
                or not isinstance(data, dict) or any(data.get(k) != v for k, v in binding.items())):
            return None
        name, slot = data.get("action_name"), data.get("step_index", 0)
        if (name not in spec.grant.capability_ids or type(slot) is not int
                or not 0 <= slot < spec.grant.maximum_tool_calls or slot in seen
                or row.thread_id != "tool:" + PostgresExternalConversationTools._historical_operation_id(
                    source, name, binding, slot)):
            return None
        seen.add(slot)
        if row.event_type == "STATE_VERIFICATION_CONFLICT":
            conflicts += 1
            continue
        result = row.reply.get("data")
        proof = result.get("proof") if isinstance(result, dict) else None
        evidence = proof.get("evidence") if isinstance(proof, dict) else None
        if not isinstance(evidence, dict) or evidence.get("source") not in (
                "home_assistant_api_response", "mcp_gateway_invocation_response", "mcp_gateway_read"):
            continue
        observed = evidence.get("observation")
        if (evidence["source"] != "home_assistant_api_response"
                and evidence.get("observation_sha256") != canonical_sha256(observed)):
            return None
        case = service_case(observed)
        if case is not None:
            if case.negative:
                failures += 1
            else:
                positives += 1
    if conflicts:
        return "Bij het teruglezen kon ik de verwachte uitkomst niet bevestigen. De opdracht staat nog open."
    if failures:
        return "Ik heb de terugmeldingen nagekeken. Een dienst meldde een fout. De opdracht staat nog open."
    if positives:
        count = "één positieve terugmelding" if positives == 1 else f"{positives} positieve terugmeldingen"
        return f"Ik heb {count} van de gebruikte diensten teruggelezen. Voor de opdracht als geheel ontbreekt nog de eindcontrole."
    return None


def _read(conn, work, scope):
    spec = work.spec
    identity = {"execution_id": spec.execution_id, "source": spec.source.model_dump(mode="json"),
                "source_ingress_sha256": spec.source_ingress_sha256}
    ids = ["tool-program:" + canonical_sha256({**identity, "step": i})
           for i in range(min(spec.grant.maximum_tool_calls, 1024))]
    e = operational_events.c
    latest = conn.execute(sa.select(e.thread_id).where(
        e.tenant_id == scope.tenant_id, e.installation_id == scope.installation_id,
        e.thread_id.in_(ids), e.sequence == 1, e.event_type == "PROGRAM_STARTED",
        e.occurred_at.between(work.call_started_at, work.completed_at),
    )).scalars().all()
    if not latest:
        return _service_summary(conn, work, scope)
    # Slots within a first attempt are monotonically increasing, including
    # calls made in the same second. Never summarize a different execution.
    thread = max(latest, key=ids.index)
    failed_subcall = work.error_fingerprint == sha256(
        b"ConversationConflict:program subcall did not confirm completion").hexdigest()
    limit = 2 + 4 * min(spec.grant.maximum_tool_calls, 1024) if failed_subcall else 4
    rows = conn.execute(sa.select(e.sequence, e.event_type, e.occurred_at, e.payload, e.payload_sha256).where(
        e.tenant_id == scope.tenant_id, e.installation_id == scope.installation_id, e.thread_id == thread,
    ).order_by(e.sequence).limit(limit)).all()
    if (any(not work.call_started_at <= r.occurred_at <= work.completed_at for r in rows)
            or not _interrupted_before_dispatch(rows[:3], identity)):
        return None
    if failed_subcall:
        return _step_limit(conn, work, scope, rows, thread, ids.index(thread))
    if len(rows) != 3:
        return None
    return ("Mijn lokale controle liep vast bij het verwerken van het antwoord. "
            "Vanuit die controle is geen externe actie gestart. "
            "Eerdere handelingen staan daar los van.")
