"""Private recurring work through the owner queue and a disposable PostgreSQL timeline.

Only the admission and settlement are real. No worker, provider or delivery is launched.
"""

from dataclasses import replace
from datetime import timedelta
from hashlib import sha256

import pytest
from tests.postgres.test_delegated_work_store import _usage
from tests.postgres.test_scheduled_failure_return import database as database  # noqa: PLC0414 - provides a disposable PostgreSQL fixture
from tests.postgres.test_scheduled_tool_nullability import configured
from eva.adapters.postgres.conversation_journal import PostgresConversationJournal

from eva.adapters.postgres.delegated_work_actions import PostgresDelegatedWorkActions
from eva.adapters.postgres.scheduled_work import ScheduledOwnerWork
from eva.application.conversation import ConversationActionCall
from eva.contracts.delegated_digital_work import DelegatedDigitalWorkResult
from eva.contracts.timestamps import format_required_utc_timestamp as utc

_TASK = "Compare the new synthetic totals with the preceding report. Read only."
_STEP = timedelta(minutes=1)


def _request(due):
    return {"task": _TASK, "run_at": utc(due), "repeat_minutes": 1}


def _view(service):
    view, = ScheduledOwnerWork(service).list()["schedules"]
    return view


def test_stop_series_cancels_pending_iteration_and_releases_retained_source(database):
    from eva.adapters.postgres.work_source_retention import WorkSourceRetention
    service, turn, clock = configured(database, "private-recurrence-stop", authority_days=45)
    scheduler = ScheduledOwnerWork(service)
    first = scheduler.schedule(turn, request_key="series", request=_request(clock[0] + _STEP))
    clock[0] += timedelta(days=40)
    assert scheduler.run_once() == "dispatched"
    retention = WorkSourceRetention(service.store)
    source = (turn.principal_id, turn.conversation_id, turn.message_id)
    assert source in retention.protected_sources(turn.tenant_id, turn.installation_id, clock[0])
    assert scheduler.cancel(first["schedule_id"])["status"] == "cancelled"
    assert _runs(service)[0].state == "stopped"
    assert source not in retention.protected_sources(turn.tenant_id, turn.installation_id, clock[0])
    clock[0] += _STEP
    assert scheduler.run_once() == "idle"


def _runs(service):
    return service.store.list_owned(**service._owner, limit=10)


def _start(service, clock, work_id):
    claim = service.store.claim_next(worker_id="worker:cycle", release=service.digital_profile.release,
                                     now=clock[0], lease_seconds=240)
    assert claim is not None and claim.spec.work_id == work_id
    clock[0] += timedelta(seconds=1)
    active = service.store.start_call(claim, now=clock[0])
    assert active is not None
    return active


def _succeed(service, call, clock, output):
    clock[0] += timedelta(seconds=1)
    result = DelegatedDigitalWorkResult.from_payload({
        "contract": "DelegatedDigitalWorkResult/v4", "schema_version": 4,
        "work_id": call.work_id, "call_id": call.call_id, "spec_sha256": call.spec.sha256,
        "output": output, "output_sha256": sha256(output.encode()).hexdigest(),
        "usage": _usage().to_payload(), "completed_at": utc(clock[0]),
    })
    service.store.record_success(call, result, now=clock[0])


def test_tool_replay_nonoverlap_catchup_and_stop(database):
    service, turn, clock = configured(database, "private-recurrence")
    due = clock[0] + timedelta(seconds=1)
    turn = replace(turn, text="Every minute from 12:00:01 UTC, compare the new synthetic totals.",
                   message_id="dashboard:series")
    PostgresConversationJournal(database, service.conversation_scope).admit(turn)
    actions = PostgresDelegatedWorkActions(database, service)
    call = ConversationActionCall("cycle", "schedule_digital_work", {
        "schedule": {**_request(due), "repeat_basis": "Every minute"}})
    receipt = actions.execute(turn, call)
    assert actions.execute(turn, call) == receipt
    response = receipt.output["operation_result"]
    assert isinstance(response, dict)
    key = response["schedule_id"]
    assert isinstance(key, str)
    assert ScheduledOwnerWork(service).run_once() == "idle"

    clock[0] = due
    assert ScheduledOwnerWork(service).run_once() == "dispatched"
    first = _view(service)
    assert first["schedule_id"] == key and first["state"] == "scheduled"
    assert first["run_at"] == utc(due + _STEP) and first["can_cancel"]
    active = _start(service, clock, first["work_id"])

    clock[0] = due + _STEP
    ScheduledOwnerWork(service).run_once()
    assert len(_runs(service)) == 1 and _view(service)["work_id"] == active.work_id
    _succeed(service, active, clock, "Synthetic total 732")
    # Missed multiple slots. Keep the original rhythm, skip the backlog.
    clock[0] = due + 3 * _STEP + timedelta(seconds=25)
    assert ScheduledOwnerWork(service).run_once() == "dispatched"
    second = _view(service)
    assert second["schedule_id"] == key and second["state"] == "scheduled"
    assert second["run_at"] == utc(due + 4 * _STEP)
    assert second["work_id"] != first["work_id"]
    assert ScheduledOwnerWork(service).run_once() == "idle" and len(_runs(service)) == 2
    following = _start(service, clock, second["work_id"])
    assert following.spec.task.startswith(_TASK)
    assert active.work_id in following.spec.task
    assert "<previous_result>\nSynthetic total 732\n</previous_result>" in following.spec.task
    _succeed(service, following, clock, "Synthetic total 751")

    clock[0] = due + 4 * _STEP
    assert ScheduledOwnerWork(service).run_once() == "dispatched"
    third = _view(service)
    assert third["schedule_id"] == key and third["run_at"] == utc(due + 5 * _STEP)
    latest = _start(service, clock, third["work_id"])
    assert "Synthetic total 751" in latest.spec.task and "Synthetic total 732" not in latest.spec.task
    _succeed(service, latest, clock, "Synthetic total 755")
    assert ScheduledOwnerWork(service).cancel(key)["status"] == "cancelled"
    clock[0] += timedelta(days=1)
    assert ScheduledOwnerWork(service).run_once() == "idle"
    assert len(_runs(service)) == 3 and _view(service)["state"] == "cancelled"


@pytest.mark.parametrize("ambiguous", [False, True])
def test_failure_or_unknown_effect_blocks_future_cycles(database, ambiguous):
    service, turn, clock = configured(database, f"cycle-failure-{ambiguous}")
    due = clock[0] + timedelta(seconds=1)
    ScheduledOwnerWork(service).schedule(turn, request_key="cycle", request=_request(due))
    clock[0] = due
    assert ScheduledOwnerWork(service).run_once() == "dispatched"
    call = _start(service, clock, _view(service)["work_id"])
    clock[0] += timedelta(seconds=1)
    service.store.record_failure(call, usage=_usage(), error_code="synthetic_failure",
                                 error_fingerprint="3" * 64, ambiguous=ambiguous, now=clock[0])
    clock[0] = due + _STEP
    assert ScheduledOwnerWork(service).run_once() == "blocked"
    assert _view(service)["state"] == "blocked"
    clock[0] += timedelta(hours=1)
    assert ScheduledOwnerWork(service).run_once() == "idle"
    assert len(_runs(service)) == 1


def test_changed_grant_requires_new_owner_decision(database):
    service, turn, clock = configured(database, "grant-change")
    scheduler = ScheduledOwnerWork(service)
    scheduler.schedule(turn, request_key="one", request=_request(clock[0] + _STEP))
    grant = service.digital_profile
    assert grant is not None
    service.digital_profile = replace(grant, maximum_output_tokens=grant.maximum_output_tokens + 1)
    clock[0] += _STEP
    assert scheduler.run_once() == "blocked"
    assert not _runs(service)
    assert _view(service)["state"] == "blocked"


@pytest.mark.parametrize("stop", ["cancel", "cancel_chain", "recover"])
def test_crash_after_admission_before_planning_commit(database, monkeypatch, stop):
    from eva.adapters.postgres import scheduled_work
    service, turn, clock = configured(database, "cycle-crash-" + stop)
    scheduler = ScheduledOwnerWork(service)
    key = scheduler.schedule(turn, request_key="series", request=_request(clock[0] + _STEP))["schedule_id"]
    clock[0] += _STEP
    transition = scheduled_work.transition_timeline_thread

    def crash(*args, **kwargs):
        if kwargs["event_type"] == "SCHEDULED_WORK_ADMITTED":
            raise RuntimeError("interrupted dispatch")
        return transition(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(scheduled_work, "transition_timeline_thread", crash)
        with pytest.raises(RuntimeError, match="interrupted dispatch"):
            scheduler.run_once()
    unique, = _runs(service)
    assert unique.state == "admitted"
    if stop == "recover":
        assert scheduler.run_once() == "dispatched"
        assert _view(service)["work_id"] == unique.spec.work_id
    else:
        getattr(scheduler, stop)(key)
        assert _runs(service)[0].state == "stopped"
    assert len(_runs(service)) == 1


def test_replayed_interval_is_immutable_and_invalid_values_cannot_create_work(database):
    service, turn, clock = configured(database, "cycle-replay")
    request = _request(clock[0] + _STEP)
    scheduler = ScheduledOwnerWork(service)
    for interval in (True, 0, -1, 1.5, "1", 43201):
        with pytest.raises(ValueError):
            scheduler.schedule(turn, request_key="bad", request=dict(request, repeat_minutes=interval))
    assert scheduler.list()["schedules"] == []
    long = dict(request, repeat_minutes=43200)
    saved = scheduler.schedule(turn, request_key="monthly", request=long)
    assert scheduler.schedule(turn, request_key="monthly", request=long) == saved
    with pytest.raises(ValueError):
        scheduler.schedule(turn, request_key="monthly", request=request)
    assert _view(service)["schedule_id"] == saved["schedule_id"] and not _runs(service)
