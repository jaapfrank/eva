"""Cross the export/review boundary with two fictitious businesses and a simulated clock."""

from datetime import UTC, datetime, timedelta

import pytest

from eva.application.company_metrics import company_metrics
from eva.application.company_review import company_review

NOW = datetime(2026, 12, 16, 8, tzinfo=UTC)
PROFILE = {"company_id": "demo", "name": "Voorbeeld", "stage": "live", "goal": "Eerste bestelling"}
REQUEST = {"id": "q1", "channel": "web", "test": False, "status": "open", "due_at": NOW.isoformat()}
ORDER = {
    "id": "o1",
    "channel": "web",
    "test": False,
    "request_id": "q1",
    "paid_cents": 9000,
    "refunded_cents": 0,
    "direct_cost_cents": 3500,
}
SNAPSHOT = {
    "company_id": "demo",
    "as_of": NOW.isoformat(),
    "requests": [REQUEST],
    "orders": [],
    "channel_costs": {"web": 400},
}


def review(snapshot=None, now=NOW, **changes):
    profile = {**PROFILE, **changes}
    return company_review(profile, company_metrics(profile["company_id"], snapshot, now), now)


def by_kind(result):
    return {action["kind"]: action for action in result["actions"]}


def test_prelaunch_works_from_its_own_goals_without_simulating_sales():
    values: dict = {
        "stage": "prelaunch",
        "blockers": ["Prijs onbekend"],
        "experiments": ["web"],
        "target_cents": 12000,
    }
    first = review(**values)
    assert first["company_id"] == "demo" and not first["material_change"]
    assert list(by_kind(first)) == ["blocker", "experiment", "baseline", "goal"]
    assert "Prijs onbekend" in first["actions"][0]["reason"]
    assert "Eerste bestelling" in first["actions"][0]["reason"]
    assert "€120,00" in by_kind(first)["goal"]["reason"]
    assert "onbekend" in by_kind(first)["goal"]["reason"]
    test_only = dict(SNAPSHOT, requests=[dict(REQUEST, test=True)], orders=[dict(ORDER, test=True)])
    actions = by_kind(review(test_only, **values))
    assert "testgegevens" in actions["baseline"]["reason"]
    assert "€" not in actions["experiment"]["reason"]
    conflict = review(SNAPSHOT, **values)["actions"][0]
    assert conflict["kind"] == "verify_stage" and conflict["needs_owner"]


def test_overdue_request_reprioritised_once_payment_closes_it_and_refund_updates_contribution():
    initial = review(SNAPSHOT, experiments=["web"])
    before = by_kind(initial)["request"]
    after = NOW + timedelta(minutes=1)
    late = review(SNAPSHOT, after, last_evidence_id=initial["evidence_id"], experiments=["web"])
    current = late["actions"][0]
    assert late["material_change"] and current["kind"] == "request"
    assert current["priority"] > before["priority"] and before["id"] == current["id"]
    paid = review(dict(SNAPSHOT, orders=[ORDER, ORDER]), after, experiments=["web"])
    assert "request" not in by_kind(paid) and "loss" not in by_kind(paid)
    assert "€51,00" in by_kind(paid)["experiment"]["reason"]
    returned = review(
        dict(SNAPSHOT, orders=[dict(ORDER, refunded_cents=9000)]),
        after,
        experiments=["web"],
        last_evidence_id=paid["evidence_id"],
    )
    assert returned["material_change"]
    actions = by_kind(returned)
    assert "request" not in actions and "conversion" not in actions
    assert "-€39,00" in actions["loss"]["reason"]
    assert "€90,00" in actions["refund"]["reason"]
    assert "0 betaalde" in actions["experiment"]["reason"]


def test_snapshot_refresh_does_not_repeat_work_but_expired_evidence_requires_refresh():
    first = review(SNAPSHOT, NOW + timedelta(seconds=1))
    options: dict = {"last_evidence_id": first["evidence_id"]}
    later = NOW + timedelta(days=1)
    assert review(dict(SNAPSHOT, as_of=later.isoformat()), later, **options) == first
    stale = review(SNAPSHOT, NOW + timedelta(days=2), **options)
    assert stale["material_change"] and stale["actions"][0]["kind"] == "refresh"
    assert "loss" not in by_kind(stale) and "request" not in by_kind(stale)


def test_an_experiment_uses_only_its_exact_channel_and_never_treats_unknown_costs_as_zero():
    snapshot = dict(SNAPSHOT, orders=[ORDER], channel_costs={"Web": 400})
    actions = by_kind(review(snapshot, experiments=["web"], target_cents=900))
    assert "costs" in actions and "onbekend" in actions["goal"]["reason"]
    assert "onbekend" in actions["experiment"]["reason"] and "€" not in actions["experiment"]["reason"]
    other = by_kind(review(snapshot, experiments=["different"]))
    assert "geen afzonderlijke" in other["experiment"]["reason"]


def test_goal_time_and_amount_comparisons_rely_on_facts():
    options: dict = {"target_cents": 5500, "due_at": "2026-12-17T10:00:00+01:00"}
    snapshot = dict(SNAPSHOT, orders=[ORDER])
    initial = review(snapshot, **options)
    assert "Verschil €4,00" in by_kind(initial)["goal"]["reason"]
    later = review(snapshot, NOW + timedelta(hours=25), last_evidence_id=initial["evidence_id"], **options)
    assert later["material_change"]
    assert by_kind(later)["goal"]["priority"] > by_kind(initial)["goal"]["priority"]
    assert by_kind(later)["goal"]["id"] == by_kind(initial)["goal"]["id"]


def test_action_list_is_bounded_and_stable_across_duplicate_items_and_reordered_export():
    initial = review(blockers=["x", "x", "y"], experiments=["a", "b", "c", "d"])
    assert len({a["id"] for a in initial["actions"]}) == len(initial["actions"]) == 6
    assert initial == review(blockers=["x", "y"], experiments=["a", "b", "c", "d"])
    a = review(dict(SNAPSHOT, channel_costs={"web": 100, "other": 100}))
    b = review(dict(SNAPSHOT, channel_costs={"other": 100, "web": 100}))
    assert a == b and a["actions"][0]["kind"] == "loss"
    assert "other" in a["actions"][0]["reason"]


def test_same_action_in_two_companies_has_separate_ids_and_foreign_input_fails():
    a, b = review(), review(company_id="demo2")
    assert a["evidence_id"] != b["evidence_id"]
    assert a["actions"][0]["id"] != b["actions"][0]["id"]
    with pytest.raises(ValueError):
        company_review(PROFILE, company_metrics("demo2", None, NOW), NOW)


@pytest.mark.parametrize(
    "changes",
    [
        {"stage": "typo"},
        {"target_cents": True},
        {"target_cents": -5},
        {"due_at": "2026-12-17T10:00:00"},
        {"now": NOW.replace(tzinfo=None)},
    ],
)
def test_invalid_time_or_profile_rejected(changes):
    with pytest.raises(ValueError):
        review(**changes)


def test_multiple_deadlines_keep_room_for_other_work():
    requests = [dict(REQUEST, id=f"q{i}", due_at=(NOW + timedelta(hours=i)).isoformat()) for i in [3, 0, 1, 2]]
    snapshot = dict(SNAPSHOT, requests=requests)
    initial = review(snapshot, NOW + timedelta(hours=1, minutes=1))
    assert [a["kind"] for a in initial["actions"]][:3] == ["request", "request", "loss"]
    assert "q0" in initial["actions"][0]["reason"] and "q1" in initial["actions"][1]["reason"]
    after = review(dict(snapshot, orders=[ORDER]), NOW + timedelta(hours=1, minutes=1))
    assert "q2" in by_kind(after)["request"]["reason"]


def test_unpaid_closed_requests_flag_conversion_gap_but_pending_requests_do_not():
    assert "conversion" not in by_kind(review(SNAPSHOT))
    closed = dict(SNAPSHOT, requests=[dict(REQUEST, status="closed")])
    assert "conversion" in by_kind(review(closed))


def test_strategy_change_updates_evidence_and_does_not_repeat_on_a_routine_check():
    a = review(strategy="Vergelijk binnenlandse aanvragen")
    b = review(strategy="Vergelijk alle aanvragen", last_evidence_id=a["evidence_id"])
    c = review(strategy="Vergelijk alle aanvragen", last_evidence_id=b["evidence_id"])
    assert b["material_change"] and not c["material_change"]
    assert c["evidence_id"] == b["evidence_id"] != a["evidence_id"]
