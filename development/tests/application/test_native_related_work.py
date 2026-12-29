"""Owner-scoped task trees, clipping and stop races through the installed engine."""
from types import SimpleNamespace
import pytest

from eva.application.related_work import related_work, stop_related_work


def task(n, parent, state="admitted"):
    spec = SimpleNamespace(work_id=f"work:{n}", parent_task_id=parent, created_at=n)
    return SimpleNamespace(spec=spec, state=state)


def tree(selected, rows):
    return related_work(selected, load=rows.__getitem__, missing=KeyError,
                        children=lambda ids: (r for r in rows.values() if r.spec.parent_task_id in ids),
                        render=lambda r: r.spec.work_id)


def test_clipped_tree_keeps_selected_and_sorts_by_creation():
    rows = [task(0, "root", "verified"), *(task(i, "work:0") for i in range(70, 0, -1))]
    view = tree("work:1", {r.spec.work_id: r for r in rows})
    assert view["truncated"] and view["counts"] == {"verified": 1, "admitted": 63}
    assert view["jobs"][:3] == ["work:0", "work:1", "work:9"]
    assert view["open_leaf_work_ids"] == view["jobs"][1:]


def test_cycle_missing_parent_and_unrelated_failure():
    rows = {"work:1": task(1, "work:2"), "work:2": task(2, "work:1")}
    view = tree("work:1", rows)
    assert view["truncated"] and not view["open_leaf_work_ids"]
    del rows["work:2"]
    assert tree("work:1", rows)["truncated"]
    with pytest.raises(KeyError):
        tree("work:2", rows)


@pytest.mark.parametrize("confirmed", [True, False])
def test_scheduled_start_racing_with_cancellation(confirmed):
    stopped = []
    before = {"jobs": [{"work_id": "closed", "state": "verified"}],
              "planning": {"schedules": [{"schedule_id": "scheduled"}]}}
    started = {"work_id": "late", "state": "call_started"}
    views = iter([before, {"jobs": [started]}, {"jobs": [{**started, "stop_requested": confirmed}]}])
    result = stop_related_work("closed", inspect=lambda _: next(views), stop=stopped.append,
                               cancel_schedule=lambda key: {"id": key, "status": "stop_pending"})
    assert result["requested_work_ids"] == stopped == ["late"]
    assert result["schedule_stops"] == [{"id": "scheduled", "status": "stop_pending"}]
    assert result["status"] == ("stop_recorded" if confirmed else "partial_stop")


def test_deep_chain_limits_both_directions_and_excludes_closed_leaves():
    rows = {f"work:{i}": task(i, f"work:{i-1}") for i in range(34)}
    rows["work:0"].spec.parent_task_id = "root"
    rows["work:32"].state = "succeeded"
    view = tree("work:32", rows)
    assert view["root_work_id"] == "work:16"
    assert view["jobs"] == [f"work:{i}" for i in range(16, 33)]
    assert view["truncated"] and not view["open_leaf_work_ids"]


def test_access_denial_on_parent_is_not_a_missing_task():
    def load(identifier):
        if identifier == "work:1":
            return task(1, "work:2")
        raise PermissionError(identifier)

    with pytest.raises(PermissionError, match="work:2"):
        related_work("work:1", load=load, children=lambda _: (), render=str, missing=KeyError)


def test_empty_selection_makes_no_schedule_or_stop_requests():
    empty = {"jobs": [], "planning": {"schedules": [{"schedule_id": "unrelated"}]}}
    result = stop_related_work("absent", inspect=lambda _: empty, stop=pytest.fail,
                               cancel_schedule=pytest.fail)
    assert result is empty


def test_stop_without_scheduler_rechecks_only_active_jobs_and_reports_truncation():
    calls = []
    jobs = [{"work_id": state, "state": state}
            for state in ("admitted", "call_started", "verified", "stopped", "succeeded")]
    after = {"jobs": [{**job, "stop_requested": True} for job in jobs]}
    views = iter([{"jobs": jobs, "truncated": True}, after])
    result = stop_related_work("admitted", inspect=lambda _: next(views), stop=calls.append)
    assert calls == result["requested_work_ids"] == ["admitted", "call_started"]
    assert result["status"] == "partial_stop"
    assert result["schedule_stops"] == [] and "status" not in after
