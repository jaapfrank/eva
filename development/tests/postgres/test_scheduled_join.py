"""Model-selected joins use disposable PostgreSQL; all parent results are synthetic."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import timedelta
import hashlib
import json

import pytest
from tests.postgres.test_recurring_private_work import _start, _succeed
from tests.postgres.test_scheduled_failure_return import database as database
from tests.postgres.test_scheduled_tool_nullability import configured, strict_arguments
from tests.postgres.test_scheduled_work_lifecycle import CoordinatorInterrupted

from eva.adapters.postgres import scheduled_join, scheduled_work
from eva.adapters.postgres.delegated_work_actions import PostgresDelegatedWorkActions
from eva.adapters.postgres.scheduled_work import ScheduledOwnerWork
from eva.application.conversation import ConversationActionCall
from eva.contracts.timestamps import format_required_utc_timestamp as utc


def _jobs(service, turn, clock, count=2):
    owners = []
    for i in range(count):
        result = service.execute("digital", turn, request_key=f"source:{i}", task=f"Read source {i}")
        owners.append(result["work"]["work_id"])
        clock[0] += timedelta(seconds=1)
    return owners


def _next(service, clock):
    claim = service.store.claim_next(worker_id="worker:joining", release=service.digital_profile.release,
                                     now=clock[0], lease_seconds=240)
    assert claim is not None
    clock[0] += timedelta(seconds=1)
    call = service.store.start_call(claim, now=clock[0])
    assert call is not None
    return call


def _calls(service, clock, parents):
    # Several branches can have the same timestamp. The queue is free to
    # claim them in any order, independent of the requested report order.
    calls = {_call.work_id: _call for _call in (_next(service, clock) for _ in parents)}
    assert set(calls) == set(parents)
    return [calls[identifier] for identifier in parents]


def _view(service, key):
    return next(row for row in ScheduledOwnerWork(service).list()["schedules"] if row["schedule_id"] == key)


def _merged(service, key):
    child = _view(service, key)
    assert child["state"] == "dispatched"
    return service.store.load(child["work_id"], **service._owner).spec.task


def _schedules(service, turn, clock):
    sched = ScheduledOwnerWork(service)
    return [sched.schedule(turn, request_key=f"after:{i}", request={
        "task": f"Read source {i}", "run_at": utc(clock[0] + timedelta(seconds=i + 1)),
    })["schedule_id"] for i in range(2)]


def test_strict_call_records_three_dependencies_and_combines_in_request_order_once(database):
    service, turn, clock = configured(database, "join-strict")
    parents = _jobs(service, turn, clock, 3)
    calls = _calls(service, clock, parents)
    arguments = strict_arguments({
        "task": "Compare the three reports", "after_work_id": parents,
        "run_at": None, "after_schedule_id": None,
    })
    action = ConversationActionCall("combine", "schedule_digital_work", {"schedule": arguments["schedule"]})
    actions = PostgresDelegatedWorkActions(database, service)
    receipt = actions.execute(turn, action)
    assert actions.execute(turn, action) == receipt
    data = receipt.output["operation_result"]
    assert isinstance(data, dict)
    key = data["schedule_id"]
    assert data["dependency"] == {"state": "waiting", "total": 3, "completed": 0}
    assert _view(service, key)["after_work_id"] == parents
    for done, call in enumerate(reversed(calls), 1):
        assert ScheduledOwnerWork(service).run_once() == "idle"
        _succeed(service, call, clock, f"Synthetic totals {done}")
        view = _view(service, key)
        assert "Synthetic totals" not in repr(view)
        assert view["dependency"]["completed"] == done
    assert view["dependency"]["state"] == "ready"
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(lambda _: ScheduledOwnerWork(service).run_once(), range(2))) in (
            ["dispatched", "idle"], ["dispatched", "dispatched"])
    assert ScheduledOwnerWork(service).run_once() == "idle"
    task = _merged(service, key)
    assert task.startswith("Compare the three reports")
    entries = json.loads(task.splitlines()[-1])
    assert [item["work_id"] for item in entries] == parents
    assert [item["excerpt"] for item in entries] == [f"Synthetic totals {i}" for i in (3, 2, 1)]
    for item in entries:
        assert item["result_sha256"] == hashlib.sha256(item["excerpt"].encode()).hexdigest()
    assert len(service.store.list_owned(**service._owner, limit=10)) == 4
    related = ScheduledOwnerWork(service).related((parents[0],))
    assert set(related["linked_work_ids"]) == {*parents, _view(service, key)["work_id"]}
    assert len(related["schedules"]) == 1 and not related["truncated"]


def test_pending_schedules_resolve_then_join_and_link_both_branches(database):
    service, turn, clock = configured(database, "join-schedules")
    sched = ScheduledOwnerWork(service)
    keys = _schedules(service, turn, clock)
    child = sched.schedule(turn, request_key="join", request={
        "task": "Compare both reports", "after_schedule_id": keys})
    assert sched.run_once() == "idle"
    clock[0] += timedelta(seconds=2)
    for i, key in enumerate(keys):
        assert sched.run_once() == "dispatched"
        work_id = _view(service, key)["work_id"]
        _succeed(service, _start(service, clock, work_id), clock, f"Sample {i}")
    assert sched.run_once() == "dispatched"
    result = _merged(service, child["schedule_id"])
    assert "Sample 0" in result and "Sample 1" in result
    planning = sched.related((_view(service, keys[1])["work_id"],))
    assert not planning["missing_predecessors"]
    assert {row["schedule_id"] for row in planning["schedules"]} == {*keys, child["schedule_id"]}
    assert sched.cancel_chain(keys[0])["affected_schedules"] == 2
    assert _view(service, keys[1])["state"] == "dispatched"
    assert _view(service, child["schedule_id"])["state"] == "chain_stopped"



@pytest.mark.parametrize("stop", ("work", "schedule", "child"))
def test_stop_blocks_only_the_combination_and_leaves_the_sibling_alone(database, stop):
    service, turn, clock = configured(database, "join-stopped-" + stop)
    sched = ScheduledOwnerWork(service)
    schedules = _schedules(service, turn, clock)
    clock[0] += timedelta(seconds=2)
    assert sched.run_once() == sched.run_once() == "dispatched"
    parents = [_view(service, key)["work_id"] for key in schedules]
    child = sched.schedule(turn, request_key="join", request={
        "task": "Combine both", "after_work_id": parents})
    if stop == "work":
        service.execute("stop", turn, work_id=parents[1], request_key="stop")
        assert sched.run_once() == "blocked"
        assert "Deelopdracht 2" in _view(service, child["schedule_id"])["block_reason"]
    elif stop == "schedule":
        assert sched.cancel_chain(schedules[1])["affected_schedules"] == 2
    else:
        assert sched.cancel(child["schedule_id"])["status"] == "cancelled"
    assert sched.run_once() == "idle"
    assert len(service.store.list_owned(**service._owner, limit=10)) == 2
    assert service.store.load(parents[0], **service._owner).state == "admitted"
    assert service.store.load(parents[1], **service._owner).state == (
        "admitted" if stop == "child" else "stopped")


def test_failed_branch_returns_verified_evidence_without_exposing_other_outputs(database, monkeypatch):
    from tests.postgres.test_delegated_work_store import _usage

    service, turn, clock = configured(database, "join-program-failure")
    parents = _jobs(service, turn, clock)
    scheduler = ScheduledOwnerWork(service)
    key = scheduler.schedule(turn, request_key="combine", request={
        "task": "Compare the two readings", "after_work_id": parents})["schedule_id"]
    first, second = _calls(service, clock, parents)
    _succeed(service, first, clock, "Other source data")
    service.store.record_failure(second, usage=_usage(), error_code="internal_error",
                                 error_fingerprint="e" * 64, ambiguous=True, now=clock[0])
    # Isolate the consumer. Separate journal tests establish the evidence.
    original = scheduler._load_work
    proof = "Deze controle stopte nog vóór de eerste externe aanroep."

    def load(identifier, request):
        row = original(identifier, request)
        return replace(row, execution_check=proof) if identifier == parents[1] else row

    monkeypatch.setattr(scheduler, "_load_work", load)
    assert scheduler.run_once() == "blocked"
    reason = _view(service, key)["block_reason"]
    assert proof in reason and "Deelopdracht 2" in reason and "Other source data" not in reason
    assert len(service.store.list_owned(**service._owner, limit=10)) == 2


def test_corrected_source_is_substituted_only_after_its_own_success(database):
    service, turn, clock = configured(database, "joined-corrected")
    parents = _jobs(service, turn, clock)
    sched = ScheduledOwnerWork(service)
    active = _next(service, clock)
    if active.work_id != parents[0]:
        parents.reverse()
    child = sched.schedule(turn, request_key="joined", request={"task": "Combine", "after_work_id": parents})
    _succeed(service, active, clock, "First result")
    revised = service.execute("revise_digital", replace(turn, message_id="correct"),
        request_key="correct", revision={"work_id": parents[1], "instruction": "Compare the current year"})
    assert revised["status"] == "correction_saved"
    assert sched.run_once() == "dispatched"
    successor = _view(service, revised["schedule"]["schedule_id"])["work_id"]
    assert successor and successor != parents[1]
    assert sched.run_once() == "idle"
    _succeed(service, _start(service, clock, successor), clock, "Corrected second result")
    assert sched.run_once() == "dispatched"
    task = _merged(service, child["schedule_id"])
    details = json.loads(task.splitlines()[-1])
    assert [entry["work_id"] for entry in details] == [parents[0], successor]
    assert [entry["excerpt"] for entry in details] == ["First result", "Corrected second result"]


@pytest.mark.parametrize("recovery", ("before", "after", "expired", "revoked", "stop"))
def test_recover_without_second_admission_or_reviving_retained_data(database, monkeypatch, recovery):
    service, turn, clock = configured(database, "join-restart-" + recovery, authority_days=14)
    parents = _jobs(service, turn, clock)
    for i, active in enumerate(_calls(service, clock, parents)):
        _succeed(service, active, clock, f"Sample {i}")
    sched = ScheduledOwnerWork(service)
    child = sched.schedule(turn, request_key="join", request={
        "task": "Combine both", "after_work_id": parents})
    key = child["schedule_id"]
    transition = scheduled_work.transition_timeline_thread

    def crash(*args, **kwargs):
        if recovery != "after" or kwargs.get("event_type") == "SCHEDULED_WORK_ADMITTED":
            raise CoordinatorInterrupted()
        return transition(*args, **kwargs)

    with monkeypatch.context() as patch:
        if recovery == "after":
            patch.setattr(scheduled_work, "transition_timeline_thread", crash)
        else:
            patch.setattr(service, "_execute", crash)
        with pytest.raises(CoordinatorInterrupted):
            sched.run_once()
    assert _view(service, key)["state"] == "launching"
    reserved = sched.timeline.events(key)[-1].payload["data"]
    assert isinstance(reserved, dict)
    assert "joined_task_sha256" in reserved and "Sample" not in repr(reserved)
    restarted = ScheduledOwnerWork(service)
    if recovery == "stop":
        assert restarted.cancel(key)["status"] == "cancelled"
        assert restarted.run_once() == "idle"
        assert len(service.store.list_owned(**service._owner, limit=10)) == 2
        return
    if recovery == "expired":
        clock[0] += timedelta(days=8)
    if recovery == "revoked":
        service.digital_profile = None
    if recovery in {"expired", "revoked"}:
        assert restarted.run_once() == "blocked"
        assert len(service.store.list_owned(**service._owner, limit=10)) == 2
        assert _view(service, key)["block_reason"]
    else:
        clock[0] += timedelta(seconds=5)
        assert restarted.run_once() == "dispatched"
        assert len(service.store.list_owned(**service._owner, limit=10)) == 3
        assert "Sample 1" in _merged(service, key)
    assert restarted.run_once() == "idle"


def test_invalid_or_unrelated_sources_never_create_a_schedule(database):
    from eva.application.conversation import ConversationConflict

    service, turn, clock = configured(database, "join-strict-ids")
    other, another, now = configured(database, "join-other")
    first = _jobs(service, turn, clock)
    outside = _jobs(other, another, now)
    sched = ScheduledOwnerWork(service)

    def plan(ids, *, t=turn, **kwargs):
        return sched.schedule(t, request_key="joined", request={"task": "Combine", "after_work_id": ids, **kwargs})

    for ids in ([], ["one"], [[], "two"], ["one", 2], ["two", "two"], [first[0], outside[0]],
                ["work:" + str(i) for i in range(7)]):
        with pytest.raises(ValueError):
            plan(ids)
    with pytest.raises(ValueError, match="interval"):
        plan(first, repeat_minutes=1)
    with pytest.raises(ConversationConflict, match="private owner text"):
        plan(first, t=replace(turn, conversation_id="telegram:-42"))
    assert not sched.list()["schedules"]


def test_private_now_branch_is_claimable_after_replay_then_combines_from_strict_calls(database):
    service, turn, clock = configured(database, "join-now")
    actions = PostgresDelegatedWorkActions(database, service)
    clock[0] += timedelta(seconds=12)  # Model latency must not invalidate "now".
    branch_ids = []
    for i in range(3):
        data = ({"task": f"Read dataset {i}", "run_at": "now", "after_schedule_id": None} if i < 2 else
                {"task": "Compare the two readings", "run_at": None, "after_schedule_id": branch_ids})
        args = strict_arguments({**data, "after_work_id": None})
        call = ConversationActionCall(f"step-{i}", "schedule_digital_work", {"schedule": args["schedule"]})
        result = actions.execute(turn, call, step_index=i)
        assert actions.execute(turn, call, step_index=i) == result
        receipt = result.output["operation_result"]
        assert isinstance(receipt, dict)
        assert receipt["run_at"] == turn.occurred_at
        if i < 2:
            branch_ids.append(receipt["schedule_id"])
        else:
            child = receipt["schedule_id"]
    sched = ScheduledOwnerWork(service)
    assert sched.run_once() == sched.run_once() == "dispatched"
    parents = [_view(service, item)["work_id"] for item in branch_ids]
    assert len(set(parents)) == 2
    assert sched.run_once() == "idle"
    for i, active in enumerate(_calls(service, clock, parents)):
        _succeed(service, active, clock, f"Sample {i}")
    assert sched.run_once() == "dispatched"
    records = json.loads(_merged(service, child).splitlines()[-1])
    assert [item["work_id"] for item in records] == parents
    assert sched.run_once() == "idle"
    assert len(service.store.list_owned(**service._owner, limit=10)) == 3


def test_private_now_rejects_mixed_authority_and_rechecks_before_admission(database):
    from eva.application.conversation import ConversationConflict
    service, turn, clock = configured(database, "join-invalid-now")
    sched = ScheduledOwnerWork(service)
    request = {"task": "Read one dataset", "run_at": "now"}
    for extra in ({"after_login": "credentials"}, {"after_work_id": "work:1"},
                  {"after_schedule_id": "step:1"}, {"website_url": "https://example.com"},
                  {"repeat_minutes": 5}, {"watch": {"action_name": "read", "pointer": ""}}):
        with pytest.raises(ValueError, match="independent private one-time"):
            sched.schedule(turn, request_key="first", request={**request, **extra})
    with pytest.raises(ValueError, match="independent private one-time"):
        sched.schedule(turn, request_key="resume", request={"work_id": "old", "run_at": "now"}, resume=True)
    with pytest.raises(ConversationConflict, match="private owner text"):
        sched.schedule(replace(turn, conversation_id="voice:private"), request_key="first", request=request)
    assert sched.list()["schedules"] == []
    initial = sched.schedule(turn, request_key="first", request=request)
    clock[0] += timedelta(minutes=3)
    assert sched.schedule(turn, request_key="first", request=request) == initial
    service.digital_profile = None
    assert sched.run_once() == "blocked"
    assert not service.store.list_owned(**service._owner, limit=10)


def test_six_large_results_share_remaining_utf8_budget_with_real_ids_and_no_lost_short_result():
    raw = ('🎁\n"\\' * 3_000)
    outputs = [raw, "Short", "Small", raw, raw, "Medium " * 220]
    sources = [{"work_id": f"work:{i}", "title": f"Source {i}", "result": value,
                "result_sha256": hashlib.sha256(value.encode()).hexdigest(),
                "independently_verified": i == 0} for i, value in enumerate(outputs)]
    task = scheduled_join.append_results("A" * 8192, {"state": "ready", "total": 6, "result": sources})
    assert len(task.encode()) <= 16_384
    items = json.loads(task.split("\n")[-1])
    assert len(items) == 6 and items[0]["independently_verified"]
    for source, item in zip(sources, items, strict=True):
        assert item["work_id"] == source["work_id"]
        assert item["result_sha256"] == source["result_sha256"]
        assert item["excerpt"] and source["result"].startswith(item["excerpt"])
        assert item["excerpt_truncated"] == (source["result"] == raw)
