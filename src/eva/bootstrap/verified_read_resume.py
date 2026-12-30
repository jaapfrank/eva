"""Read-only reconciliation for explicitly resumed private work after a clean stop."""
from eva.adapters.postgres.conversation_journal import PostgresConversationJournal
from eva.adapters.postgres.operational_timeline import OperationalTimelineError, PostgresOperationalTimeline
from eva.adapters.postgres.work_source_retention import retained_source_guard
from eva.application.background_execution import BackgroundExecutionScope
from eva.application.conversation import ConversationConflict, ConversationStopped
from eva.application.task_runtime import engine as task_engine


def _verified_read(timeline, source, namespace, slot):
    return task_engine().delegation_read(timeline, source, namespace, slot)


def reconcile_stopped_reads(service, work):
    # Counters are per attempt, journals per execution. Never use a later
    # attempt's count to vouch for a whole chain of earlier attempts.
    spec = work.spec
    count = task_engine().delegation_resumable(service, work)
    if count is None:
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
            # This reads only immutable history. Calling pending() may dispatch work.
            return task_engine().delegation_proofs(
                timeline, source, namespace, spec, service.digital_profile, slots, count)
        except (ConversationConflict, ConversationStopped, OperationalTimelineError):
            return None
