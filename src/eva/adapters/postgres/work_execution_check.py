"""Read the host's immutable task journal, without contacting any provider."""

from __future__ import annotations

import re

import sqlalchemy as sa

from eva.adapters.postgres.operational_timeline import PostgresOperationalTimeline, external_timeline_scope, operational_events
from eva.contracts.canonical_json import canonical_sha256
from eva.contracts.delegated_digital_work import DelegatedDigitalWorkSpec


def acknowledged_id(work, authorized, original):
    """Recognize the prior Telegram notice only during an authenticated history read."""
    if authorized.operation_id == original:
        return True
    if work.state != "ambiguous" or authorized.outcome != "ambiguous":
        return False
    from dataclasses import replace
    from eva.application.work_failure_notice import WorkFailureNotice

    # Old acknowledgements are bound to exact bytes. Never use a previous
    # shape to admit work, authorize a new delivery or mark anything complete.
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
            or type(spec) is not DelegatedDigitalWorkSpec or spec.generation != 1
            or work.stop_requested_at is not None or not work.call_started_at or not work.completed_at
            or "run_tool_program" not in spec.grant.capability_ids):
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
        return None
    # Slots within a first attempt are monotonically increasing, including
    # calls made in the same second. Never summarize a different execution.
    thread = max(latest, key=ids.index)
    rows = conn.execute(sa.select(e.sequence, e.event_type, e.occurred_at, e.payload, e.payload_sha256).where(
        e.tenant_id == scope.tenant_id, e.installation_id == scope.installation_id, e.thread_id == thread,
    ).order_by(e.sequence).limit(4)).all()
    if (any(not work.call_started_at <= r.occurred_at <= work.completed_at for r in rows)
            or not _interrupted_before_dispatch(rows, identity)):
        return None
    return ("Mijn lokale controle liep vast bij het verwerken van het antwoord. "
            "Vanuit die controle is geen externe actie gestart. "
            "Eerdere handelingen staan daar los van.")
