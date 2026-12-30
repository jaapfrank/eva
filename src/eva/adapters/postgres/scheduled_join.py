"""Wait for the exact authorized sources of one owner-scheduled task."""
from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import array

from eva.application.task_runtime import engine as task_engine
from eva.adapters.postgres.delegated_work import DelegatedWorkNotFound
from eva.adapters.postgres.operational_timeline import operational_checkpoints
from eva.contracts.canonical_json import canonical_sha256
from eva.contracts.timestamps import parse_utc_timestamp


class JoinUnavailable(ValueError):
    """Only trusted, non-content failure details may be shown in a private report."""


def group(request):
    return any(isinstance(request.get(k), list) for k in ("after_work_id", "after_schedule_id"))


def bound(request):
    return group(request) or request.get("immediate") is True


def overlap(field, values):
    """Match both historical scalar IDs and ordered JSONB arrays."""
    return field.has_any(array(sorted(values), type_=sa.Text))


def validate(request, keys, turn, resume, adapter):
    return task_engine().schedule_predecessors(request, keys, turn, resume, adapter)


def _single(scheduler, conn, request, *, joining=False):
    work_id = request.get("after_work_id")
    schedule_id = request.get("after_schedule_id")
    if schedule_id is not None:
        row = conn.execute(scheduler._rows().where(
            operational_checkpoints.c.thread_id == schedule_id)).one_or_none()
        if row is None:
            raise ValueError("predecessor schedule is unavailable for this owner")
        if scheduler._request(conn, schedule_id).get("repeat_minutes"):
            raise ValueError("use one completed work ID, not an open-ended series, as a predecessor")
        if row.phase in {"scheduled", "launching"}:
            return {"state": "waiting", "schedule_id": schedule_id}
        if row.phase != "dispatched":
            return {"state": "blocked", "schedule_id": schedule_id,
                    "reason": "De vorige geplande stap is geannuleerd of geblokkeerd."}
        work_id = row.operation_id
    if work_id is None:
        return {"state": "none"}
    c = operational_checkpoints.c
    cancelled_source = conn.execute(scheduler._rows().where(
        c.operation_id == work_id, c.phase.in_(("stop_pending", "chain_stopped")),
        c.updated_at >= parse_utc_timestamp(request["source"]["occurred_at"]),
    ).limit(1)).first()
    if cancelled_source is not None:
        return {"state": "blocked", "work_id": work_id,
                "reason": "Deze vervolgstap hoort bij een inmiddels gestopte reeks."}
    try:
        work = scheduler._load_work(work_id, request)
    except DelegatedWorkNotFound:
        return {"state": "blocked", "work_id": work_id,
                "reason": "Het resultaat van de vorige opdracht is niet meer beschikbaar."}
    work, pending = scheduler._corrected_predecessor(conn, work, request)
    if pending is not None:
        return pending
    return task_engine().schedule_prior(scheduler, work, joining)


def append_results(task, dependency):
    return task_engine().schedule_append(task, dependency)


def recover(scheduler, conn, row, request, reserved):
    """Revalidate all inputs at admission, even after a coordinator restart."""
    if not scheduler._series_current(request):
        raise JoinUnavailable("De oorspronkelijke toestemming of bestemming voor de opdracht is gewijzigd.")
    if request.get("immediate"):
        return request["task"]
    try:
        # A committed admission can outlive its final scheduler transition.
        # Replay that exact specification, never recombine different inputs.
        saved = scheduler._load_work(row.operation_id, request)
    except DelegatedWorkNotFound:
        current = task_engine().schedule_resolve(scheduler, conn, request)
        if current["state"] != "ready":
            raise JoinUnavailable(current.get("reason", "De deelresultaten zijn niet meer allemaal beschikbaar.")) from None
        task = append_results(request["task"], current)
    else:
        task = saved.spec.task
    if canonical_sha256(task.strip()) != reserved["joined_task_sha256"]:
        raise JoinUnavailable("De deelresultaten zijn gewijzigd sinds het klaarzetten van de gezamenlijke opdracht.")
    return task


def single_dashboard_summary(scheduler, conn, data):
    """Only the model's one-outcome route uses immediate inputs from one turn."""
    refs = data.get("after_schedule_id")
    binding = data.get("return_binding")
    if (not isinstance(refs, list) or not binding or binding["channel"] != "private_session"
            or not binding["conversation_id"].startswith("dashboard:")):
        return False
    for identifier in refs:
        source = scheduler._request(conn, identifier)
        if source.get("immediate") is not True or source.get("return_binding") != binding:
            return False
    return True


def bundled_input(runs, now):
    """Exclude automatic interim text only for one same-turn private combination.

    Existing jobs, future follow-ups and scalar dependencies still have their
    own return. A cancelled or blocked join releases the successful inputs.
    """
    from eva.adapters.postgres.operational_timeline import operational_events

    part, group = (operational_checkpoints.alias(name) for name in ("input_schedule", "combined_schedule"))
    plan = operational_events.alias("combined_request")
    child = runs.alias("combined_result")
    request = plan.c.payload["data"]
    refs = request["after_schedule_id"]

    def same_scope(table):
        return sa.and_(table.c.tenant_id == runs.c.tenant_id,
                       table.c.installation_id == runs.c.installation_id)

    active_or_done = sa.exists(sa.select(1).select_from(child).where(
        same_scope(child), child.c.work_id == group.c.operation_id,
        child.c.owner_principal_id == runs.c.owner_principal_id,
        child.c.principal_binding_id == runs.c.principal_binding_id,
        child.c.state.not_in(("failed", "ambiguous", "needs_help", "stopped")),
        child.c.retention_until > now, child.c.stop_requested_at.is_(None)
    ).correlate(runs, group))
    return sa.and_(runs.c.state.in_(("succeeded", "verified")), sa.exists(sa.select(1).where(
        same_scope(part), part.c.operation_id == runs.c.work_id, part.c.phase == "dispatched",
        same_scope(plan), plan.c.event_type == "WORK_START_SCHEDULED", plan.c.sequence == 1,
        request["single_dashboard_summary"].astext == "true", refs.has_key(part.c.thread_id),
        same_scope(group), group.c.thread_id == plan.c.thread_id,
        sa.or_(group.c.phase.in_(("scheduled", "launching")),
               sa.and_(group.c.phase == "dispatched", active_or_done))
    ).correlate(runs)))
