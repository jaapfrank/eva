"""Read the host's immutable task journal, without contacting any provider."""

from __future__ import annotations

from hashlib import sha256
from eva.application.task_runtime import engine as task_engine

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


def _interrupted_before_dispatch(rows, identity):
    return task_engine().delegation_interrupted(rows, identity)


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
    bound = task_engine().delegation_subcall(work.spec, rows, thread, step)
    if bound is None:
        return None
    operation, binding, index = bound
    e = operational_events.c
    events = conn.execute(sa.select(e.sequence, e.event_type, e.occurred_at, e.payload, e.payload_sha256).where(
        e.tenant_id == scope.tenant_id, e.installation_id == scope.installation_id,
        e.thread_id == "tool:" + operation).order_by(e.sequence).limit(4)).all()
    return task_engine().delegation_refusal(rows, events, binding, index)


def _service_summary(conn, work, scope) -> str | None:
    """Count only bound, retained observations, never treating a reply as task success."""
    spec = work.spec
    namespace, binding, ids = task_engine().delegation_services(spec)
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
    return task_engine().delegation_observations(spec, rows, binding)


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
    from eva.application.work_failure_notice import BLOCKED_BEFORE_DISPATCH
    return BLOCKED_BEFORE_DISPATCH
