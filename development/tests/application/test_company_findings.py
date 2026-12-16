"""Evaluate the complete trajectory from a planned comparison to reviewable observations."""

from datetime import UTC, datetime, timedelta

import pytest

from eva.application.company_findings import company_findings
from eva.application.company_metrics import company_metrics
from eva.application.company_review import company_review, experiment_codes

NOW = datetime(2026, 12, 16, 8, tzinfo=UTC)
PROPOSAL = "Test een nieuwe bestelroute"
PROFILE = {
    "company_id": "demo",
    "name": "Demo",
    "stage": "prelaunch",
    "goal": "Meer bijdrage",
    "target_cents": 10000,
    "experiments": [PROPOSAL],
}
A, B = experiment_codes("demo", PROPOSAL)
LIVE = {**PROFILE, "stage": "live"}


def export():
    return {
        "company_id": "demo",
        "as_of": NOW.isoformat(),
        "requests": [
            {"id": f"q{i}", "channel": code, "test": False, "status": "open", "due_at": NOW.isoformat()}
            for i, code in enumerate((A, B))
        ],
        "orders": [
            {
                "id": f"o{i}",
                "channel": code,
                "test": False,
                "request_id": f"q{i}",
                "paid_cents": 5200,
                "refunded_cents": 200,
                "direct_cost_cents": 1000,
            }
            for i, code in enumerate((A, B))
        ],
        "channel_costs": {A: 1000, B: 500},
    }


def findings(snapshot, profile=LIVE, now=NOW):
    return company_findings(profile, company_metrics(profile["company_id"], snapshot, now), now)


def lines(result, kind):
    return [f for f in result["findings"] if f["kind"] == kind]


def test_prelaunch_plan_has_stable_company_specific_codes_and_separates_hypotheses_from_results():
    plan = findings(None, PROFILE)
    assert "fictieve" in lines(plan, "baseline")[0]["text"] and "retour" in lines(plan, "baseline")[0]["text"]
    assert "onbekend" in lines(plan, "goal")[0]["text"]
    experiment = lines(plan, "experiment")[0]
    assert experiment["subject"] == PROPOSAL and A in experiment["text"] and B in experiment["text"]
    assert plan == findings(None, PROFILE, NOW + timedelta(days=14))
    other = findings(None, {**PROFILE, "company_id": "other"})
    assert A not in str(other) and B not in str(other)
    with pytest.raises(ValueError):
        company_findings(PROFILE, company_metrics("other", None, NOW), NOW)


def test_comparison_and_exact_contribution_gap_follow_test_plan_and_update_for_refund():
    data = export()
    measured = findings(data)
    assert "€65,00" in measured["summary"] and "€35,00" in lines(measured, "goal")[0]["text"]
    assert "B min A €5,00" in lines(measured, "experiment")[0]["text"]
    assert not lines(measured, "request")
    review = company_review(LIVE, company_metrics("demo", data, NOW), NOW)
    assert any("meetgegevens" in a["reason"] for a in review["actions"])
    data["orders"][1]["refunded_cents"] = 5200
    returned = findings(data)
    assert "B min A -€45,00" in lines(returned, "experiment")[0]["text"]
    assert "€10,00 tekort" in lines(returned, "channel")[0]["text"]
    assert not lines(returned, "request")


def test_unknown_cost_or_pending_request_prevents_premature_comparison():
    data = export()
    data["orders"][1]["direct_cost_cents"] = None
    data["channel_costs"].pop(A)
    partial = findings(data)
    assert "onbekend" in lines(partial, "goal")[0]["text"]
    assert "ontbreken kosten" in lines(partial, "experiment")[0]["text"]
    assert any("directe kosten onbekend" in f["text"] for f in lines(partial, "channel"))
    assert any("kanaalkosten onbekend" in f["text"] for f in lines(partial, "channel"))
    data = export()
    data["orders"].pop()
    open_request = findings(data, now=NOW + timedelta(minutes=1))
    assert "Termijn verstreken" in lines(open_request, "request")[0]["text"]
    assert "aanvragen open" in lines(open_request, "experiment")[0]["text"]


def test_results_suppressed_for_test_only_expired_or_conflicting_export():
    test = export()
    for row in test["orders"] + test["requests"]:
        row["test"] = True
    for result in (
        findings(export(), PROFILE),
        findings(test),
        findings(export(), now=NOW + timedelta(days=2)),
    ):
        assert not lines(result, "channel") and "€65,00" not in str(result)
        assert "B min A" not in lines(result, "experiment")[0]["text"]
        assert "onbekend" in lines(result, "goal")[0]["text"]


def test_bounded_request_queue_channel_list_and_experiments():
    data = export()
    data["orders"] = []
    data["requests"] = [{**data["requests"][0], "id": f"q{i}"} for i in reversed(range(10))]
    data["channel_costs"].update({f"c{i}": 100 + i for i in range(10)})
    result = findings(data, {**LIVE, "experiments": [f"exp{i}" for i in range(8)]})
    assert [f["subject"] for f in lines(result, "request")] == [f"q{i}" for i in range(6)]
    assert len(lines(result, "channel")) == len(lines(result, "experiment")) == 3
    assert "€10,00 om quitte te spelen" in lines(result, "channel")[0]["text"]


@pytest.mark.parametrize("refund_cents", [0, 5200])
def test_channel_totals_do_not_prove_order_attribution(refund_cents):
    data = export()
    # A closed request with an unrelated order in the same channel must not count as a comparison.
    data["requests"][1]["status"] = "closed"
    del data["orders"][1]["request_id"]
    data["orders"][1]["refunded_cents"] = refund_cents
    result = findings(data)
    text = lines(result, "experiment")[0]["text"]
    assert "B min A" not in text and "koppelingen" in text
    assert "Voor 1 bestelling ontbreekt het aanvraagnummer" in result["summary"]


def test_single_cohort_or_missing_evidence_does_not_produce_an_effect_estimate():
    data = export()
    data["requests"].pop()
    data["orders"].pop()
    data["channel_costs"].pop(B)
    text = lines(findings(data), "experiment")[0]["text"]
    assert B in text and "ontbreken aanvragen" in text and "B min A" not in text


def test_exact_refresh_boundary_and_changed_clock():
    metrics = company_metrics("demo", export(), NOW)
    with pytest.raises(ValueError):
        company_findings(LIVE, metrics, NOW - timedelta(seconds=1))
    expiry = NOW + timedelta(hours=48)
    recent = company_findings(LIVE, metrics, expiry - timedelta(microseconds=1))
    stale = company_findings(LIVE, metrics, expiry)
    assert "€65,00" in recent["summary"]
    assert "48 uur" in stale["summary"] and "€65,00" not in str(stale)
