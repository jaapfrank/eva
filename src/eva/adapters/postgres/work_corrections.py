"""Owner corrections retained with a digital execution across explicit resumptions."""
from contextlib import contextmanager
import sqlalchemy as sa

from eva.adapters.postgres.operational_timeline import PostgresOperationalTimeline, external_timeline_scope
from eva.application.task_runtime import engine as task_engine
from eva.contracts.canonical_json import canonical_sha256


def _timeline(engine, spec):
    return PostgresOperationalTimeline(engine, external_timeline_scope(
        spec.source.tenant_id, spec.source.installation_id, "correction scope required"))


def _thread(spec):
    return "work-corrections:" + task_engine().delegation_correction_key(spec)


def work_corrections(engine, spec):
    return [{"instruction": event.payload["data"]["instruction"],
             "recorded_at": event.occurred_at.isoformat(),
             "work_id": event.payload["data"]["work_id"]}
            for event in _timeline(engine, spec).events(_thread(spec))]


def record_work_correction(engine, spec, *, instruction, request_key, now):
    if not isinstance(instruction, str) or not 1 <= len(instruction.strip()) <= 2000:
        raise ValueError("work correction requires 1..2000 characters")
    return task_engine().delegation_correct(
        spec, instruction, request_key, now, _timeline(engine, spec), _thread(spec))


def correction_lock_key(spec):
    """Share the correction boundary with dependent schedule evaluation."""
    return "work-correction-lock:" + task_engine().delegation_correction_key(spec)


@contextmanager
def correction_boundary(engine, spec):
    # Keep stop/save/schedule indivisible to dependency readers without changing
    # the existing durable operations. Readers try the lock rather than waiting,
    # so they cannot deadlock against the scheduler's owner-level admission lock.
    with engine.begin() as connection:
        connection.execute(sa.text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
                           {"key": correction_lock_key(spec)})
        yield


def is_legacy_model_refusal(work):
    """Recognize the old typed-429 classification, never arbitrary failures."""
    return task_engine().delegation_rejection(work, False)


def is_local_host_rejection(work):
    """A completed private attempt's HTTP rejection, never timeout/unknown I/O."""
    return task_engine().delegation_rejection(work, True)


def reconcile_legacy_model_refusal(engine, work, source_turn, *, now, close_session):
    return _reconcile(engine, work, source_turn, now, close_session, host=False)


def reconcile_local_host_rejection(engine, work, source_turn, *, now, close_session, read_host_proof, queue_scope):
    return _reconcile(engine, work, source_turn, now, close_session, host=True,
                      read_host_proof=read_host_proof, queue_scope=queue_scope)


def _reconcile(engine, work, source_turn, now, close_session, *, host, read_host_proof=None, queue_scope=None):
    """Read immutable attempt evidence, then bind one no-effect reconciliation."""
    from eva.adapters.postgres.background_model_journal import BackgroundModelJournal
    from eva.adapters.postgres.conversation_journal import PostgresConversationJournal
    from eva.adapters.postgres.operational_timeline import operational_events as events

    native = task_engine()
    if not native.delegation_rejection_source(work, source_turn, now, host):
        return None
    spec = work.spec
    timeline = _timeline(engine, spec)
    scope = timeline._scope_value
    accounting = BackgroundModelJournal(PostgresConversationJournal(engine, scope),
        source_turn, work_id=spec.work_id)._accounting
    proof_inputs = {"close_session": close_session}
    if host:
        keys = native.delegation_history_keys(spec, source_turn)
    with engine.connect() as connection:
        timeline._scope(connection)
        data = events.c.payload["data"]
        names = list(connection.scalars(sa.select(events.c.thread_id).where(
            events.c.tenant_id == scope.tenant_id, events.c.installation_id == scope.installation_id,
            events.c.event_type == "CONVERSATION_MODEL_ADMITTED",
            data["message_id"].astext == accounting.message_id,
        ).limit(spec.grant.maximum_model_runs + 1)))
        if host:
            rows = connection.execute(sa.select(events).where(
                events.c.tenant_id == scope.tenant_id, events.c.installation_id == scope.installation_id,
                events.c.occurred_at >= work.call_started_at, events.c.occurred_at <= work.completed_at,
                sa.or_(events.c.thread_id.in_(tuple(keys["opaque"])),
                       data["execution_namespace"].astext == keys["namespace"]))).mappings().all()
            proof_inputs.update(rows=rows, opaque=keys["opaque"], read_host_proof=read_host_proof,
                                queue_scope=queue_scope)
    receipt = native.delegation_reconcile_refusal(
        work, timeline, accounting, source_turn, names, proof_inputs, host)
    if receipt is None:
        return None
    prefix = "work-local-host-rejection:" if host else "work-model-refusal-reconciliation:"
    thread = prefix + canonical_sha256(receipt)
    existing = timeline.events(thread)
    if existing:
        if len(existing) != 1 or existing[0].payload.get("data") != receipt:
            return None
    else:
        timeline.create_thread(thread_id=thread, checkpoint_id=thread + ":recorded", occurred_at=now,
            phase="local_host_rejection_reconciled" if host else "model_refusal_reconciled",
            status="completed", data=receipt,
            event_type="LOCAL_HOST_REJECTION_RECONCILED" if host else "LEGACY_MODEL_REFUSAL_RECONCILED")
    return receipt
