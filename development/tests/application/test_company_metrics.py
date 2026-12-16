"""Exercise the business export contract with deliberately fictitious records."""

from copy import deepcopy
from datetime import UTC, datetime

import pytest

from eva.application.company_metrics import company_metrics
from eva.contracts.canonical_json import canonical_sha256

_NOW = datetime(2026, 12, 16, 8, 30, tzinfo=UTC)
_EXPORT = {"company_id": "alpha", "as_of": "2026-12-16T08:00:00Z", "requests": [], "orders": []}
_REQUEST = {"id": "q1", "channel": "web", "test": False, "status": "open", "due_at": "2026-12-16T09:15:00+01:00"}
_ORDER = {"id": "o1", "channel": "web", "test": False, "paid_cents": 9000,
          "refunded_cents": 2000, "direct_cost_cents": 3500}


def _metrics(**changes):
    return company_metrics("alpha", {**_EXPORT, **changes}, _NOW)


def test_absent_test_and_empty_live_are_distinct():
    missing = company_metrics("alpha", None, _NOW)
    demo = _metrics(orders=[dict(_ORDER, test=True)])
    assert missing["status"] == "missing" and missing["as_of"] is None
    assert demo["status"] == _metrics(test=True)["status"] == "test_only"
    for result in (missing, demo):
        assert result["channels"] == {} and result["next_requests"] == []
        assert result["paid_orders"] is result["revenue_cents"] is result["open_requests"] is None
    assert _metrics()["status"] == "live"
    assert _metrics()["paid_orders"] == _metrics()["revenue_cents"] == 0
    assert _metrics()["contribution_cents"] is None
    assert _metrics(channel_costs={})["contribution_cents"] == 0


def test_only_spending_is_not_free_and_demo_spending_stays_out_of_the_books():
    costs = {"web": 1312, "search": 500}
    actual = _metrics(channel_costs=costs)
    assert actual["status"] == "live" and not actual["next_requests"]
    assert actual["revenue_cents"] == actual["paid_orders"] == actual["direct_cost_cents"] == 0
    assert actual["contribution_cents"] == -1812
    assert actual["channels"]["search"]["contribution_cents"] == -500
    for demo in (
        _metrics(test=True, channel_costs=costs),
        _metrics(orders=[dict(_ORDER, test=True)], channel_costs=costs),
        _metrics(requests=[dict(_REQUEST, test=True)], channel_costs=costs),
    ):
        assert demo["status"] == "test_only"
        assert demo["contribution_cents"] is demo["channel_cost_cents"] is None
        assert demo["channels"] == {} and demo["next_requests"] == []


def test_identical_replays_count_once_and_costs_survive_a_return():
    request = dict(_REQUEST, id="q2", channel="store")
    first = dict(_ORDER, request_id="q1")
    returned = dict(_ORDER, id="o2", request_id="q2", channel="store", refunded_cents=9000)
    export = {**_EXPORT, "requests": [_REQUEST, _REQUEST, request, dict(_REQUEST, id="q3", test=True)],
              "orders": [first, returned, first, dict(_ORDER, id="o3", test=True, channel="demo")],
              "channel_costs": {"web": 300, "store": 0, "event": 900}}
    initial = deepcopy(export)
    result = company_metrics("alpha", export, _NOW)
    assert export == initial
    assert result["requests"] == 2 and result["open_requests"] == 0 and result["next_request"] is None
    assert result["paid_orders"] == result["fully_refunded_orders"] == 1
    assert result["refunded_cents"] == 11000 and result["revenue_cents"] == 7000
    assert result["direct_cost_cents"] == 7000 and result["channel_cost_cents"] == 1200
    assert result["contribution_cents"] == -1200
    assert {k: v["contribution_cents"] for k, v in result["channels"].items()} == {
        "store": -3500, "web": 3200, "event": -900}
    assert canonical_sha256(result) == canonical_sha256(company_metrics("alpha", export, _NOW))


def test_order_attribution_requires_a_reference_even_for_unpaid_or_refunded_orders():
    linked = dict(_ORDER, id="linked", request_id="q1")
    returned = dict(_ORDER, id="returned", request_id=None, refunded_cents=9000)
    unpaid = dict(_ORDER, id="unpaid", channel="store", paid_cents=0, refunded_cents=0)
    demo = dict(_ORDER, id="demo", test=True)
    data = _metrics(requests=[_REQUEST], orders=[linked, _ORDER, _ORDER, returned, unpaid, demo])
    assert data["unlinked_orders"] == 3
    assert data["channels"]["web"]["unlinked_orders"] == 2
    assert data["channels"]["store"]["unlinked_orders"] == 1
    assert _metrics(requests=[_REQUEST], orders=[linked])["unlinked_orders"] == 0
    assert _metrics(orders=[demo])["unlinked_orders"] is None
    assert company_metrics("alpha", None, _NOW)["unlinked_orders"] is None


def test_deadline_uses_evaluation_time_and_stable_ordering_unpaid_is_not_sold():
    requests = [dict(_REQUEST, id="q3", due_at="2026-12-16T08:45:00Z"), dict(_REQUEST, id="q2"),
                dict(_REQUEST, id="q0", status="closed"), _REQUEST]
    unpaid = dict(_ORDER, paid_cents=0, refunded_cents=0, request_id="q1")
    result = _metrics(requests=requests, orders=[unpaid])
    assert (result["open_requests"], result["overdue_requests"], result["paid_orders"]) == (3, 2, 0)
    assert result["next_request"] == {"id": "q1", "channel": "web", "due_at": "2026-12-16T08:15:00Z"}
    assert _metrics(requests=requests[::-1], orders=[unpaid]) == result


def test_six_earliest_are_selected_after_deduplication_across_offsets_and_channels():
    rows = [dict(_REQUEST, id=f"q{i}") for i in reversed(range(10))]
    rows.append(dict(_REQUEST, channel="store", id="z", due_at="2026-12-16T08:14:59.500Z"))
    result = _metrics(requests=[*rows, *rows])
    assert result["open_requests"] == 11 and result["next_request"] == result["next_requests"][0]
    assert [r["id"] for r in result["next_requests"]] == ["z", "q0", "q1", "q2", "q3", "q4"]
    assert result["next_request"]["channel"] == "store"


def test_unknown_costs_are_local_to_a_channel_but_block_total_contribution():
    known = dict(_ORDER, id="o2", channel="partner")
    result = _metrics(orders=[dict(_ORDER, direct_cost_cents=None), known], channel_costs={"web": 0, "partner": 0})
    assert result["channels"]["partner"]["contribution_cents"] == 3500
    assert result["channels"]["web"]["contribution_cents"] is None
    assert result["direct_cost_cents"] is result["contribution_cents"] is None
    assert result["revenue_cents"] == 14000
    missing = _metrics(orders=[_ORDER, known], channel_costs={"web": 0})
    assert missing["channels"]["web"]["contribution_cents"] == 3500
    assert missing["channel_cost_cents"] is missing["contribution_cents"] is None


@pytest.mark.parametrize("changes", [
    {"company_id": "beta"}, {"note": "unsolicited"}, {"orders": None}, {"test": 0},
    {"as_of": "2026-12-16T08:31:00Z"}, {"as_of": "2026-12-16T08:00:00"},
    {"as_of": "2026-12-16T09:00:00+00:60"}, {"as_of": "0001-01-01T00:00:00+01:00"},
    {"channel_costs": {"web": -1}}, {"channel_costs": {str(n): 0 for n in range(513)}},
    {"orders": [_ORDER, dict(_ORDER, paid_cents=1)]}, {"orders": [_ORDER, dict(_ORDER, test=0)]},
    {"orders": [_ORDER, dict(_ORDER, id="o2", paid_cents=2**53-1)]},
    {"orders": [dict(_ORDER, direct_cost_cents=0.1)]}, {"orders": [dict(_ORDER, refunded_cents=9001)]},
    {"orders": [dict(_ORDER, request_id="q2")]}, {"orders": [dict(_ORDER, channel="not a channel")]},
    {"requests": [dict(_REQUEST, test=True)], "orders": [dict(_ORDER, request_id="q1")]},
    {"requests": [dict(_REQUEST, channel="store")], "orders": [dict(_ORDER, request_id="q1")]},
    {"requests": [_REQUEST, dict(_REQUEST, status="closed")]}, {"requests": [dict(_REQUEST, due_at=None)]},
    {"requests": [dict(_REQUEST, contact="private")]}, {"requests": [dict(_REQUEST, company_id="beta")]},
    {"test": True, "orders": [_ORDER]}, {"requests": [dict(_REQUEST, status="unknown")]},
])
def test_invalid_or_ambiguous_evidence_is_never_an_empty_report(changes):
    with pytest.raises(ValueError):
        _metrics(**changes)


def test_empty_snapshot_is_distinct_from_unknown_or_partial_export():
    for field in _EXPORT:
        incomplete = dict(_EXPORT)
        del incomplete[field]
        with pytest.raises(ValueError):
            company_metrics("alpha", incomplete, _NOW)
    with pytest.raises(ValueError):
        company_metrics("alpha", None, _NOW.replace(tzinfo=None))
    with pytest.raises(ValueError):
        company_metrics("", None, _NOW)


def test_identical_local_ids_cannot_share_company_results():
    first = _metrics(orders=[_ORDER])
    second = company_metrics("beta", dict(_EXPORT, company_id="beta", orders=[dict(_ORDER, refunded_cents=9000)]), _NOW)
    assert first["company_id"] != second["company_id"]
    assert first["paid_orders"] == 1 and second["paid_orders"] == 0
    assert _metrics(orders=[_ORDER]) == first
