"""Bounded retained native failure context, without execution or retry authority."""
from datetime import datetime, timedelta
from eva.application.task_runtime import engine as task_engine
import re

from eva.adapters.postgres.initiative_source_outcomes import (
    _current_work, read_recent_source_outcomes,
)
from eva.adapters.postgres.delegated_work import PostgresDelegatedWorkStore
from eva.adapters.postgres.operational_timeline import PostgresOperationalTimeline
from eva.contracts.canonical_json import canonical_json_bytes


_MAX_BYTES = 3072


def unavailable_failure(reason="retained_failure_binding_unavailable"):
    return {"status": "unavailable", "reason": reason,
            "classification": "historical_failure_not_result_or_execution_permission",
            "is_execution_permission": False, "automatic_retry_allowed": False}


def recorded_failure(authority, intent_id, *, now):
    """Read one exact current-owner blocked parent and its retained failed work.

    The caller supplies today's host authority. No old spec can select another
    owner/binding, no fingerprint is decoded into an invented historical cause,
    and an empty retained-read selection never proves that no effects occurred.
    """
    if (not isinstance(now, datetime) or now.tzinfo is None
            or now.utcoffset() != timedelta(0) or now.microsecond
            or not isinstance(intent_id, str)
            or re.fullmatch(r"personal-interest:[0-9a-f]{64}", intent_id) is None):
        raise ValueError("failure context requires an exact native intent and UTC clock")
    thread = "intent:" + intent_id
    try:
        with authority.owner._engine.begin() as connection:
            authority.owner._authorize(connection, now)
        parent = authority.timeline.load(thread)
        events = authority.timeline.events(thread)
        native = task_engine()
        work = native.outcome_failure_source(authority, parent, events, intent_id, now)
        if work is None:
            return unavailable_failure()
        work_id = work.spec.work_id
        # Reuse the immutable report validator with this read's explicit clock.
        # _current_work's optional presentation field uses the store's wall clock.
        store = PostgresDelegatedWorkStore(authority.owner._engine, authority.owner._authority,
                                          failure_report_clock=lambda: now)
        with authority.owner._engine.begin() as connection:
            authority.owner._authorize(connection, now)
            PostgresOperationalTimeline(authority.owner._engine, store.scope)._scope(connection)
            report = store._read_failure_report(connection, work)
        retained = read_recent_source_outcomes(authority, now=now, work_id=work_id)
        current, _ = _current_work(authority, work_id, now)
        if (current != work or authority.timeline.load(thread) != parent
                or authority.timeline.events(thread) != events):
            return unavailable_failure("retained_failure_changed_during_read")
        result = native.outcome_failure(work, events, intent_id, report, retained)
        if len(canonical_json_bytes(result)) > _MAX_BYTES:
            return unavailable_failure("retained_failure_context_exceeds_bound")
        return result
    except (RuntimeError, ValueError, KeyError, TypeError, LookupError):
        return unavailable_failure()
