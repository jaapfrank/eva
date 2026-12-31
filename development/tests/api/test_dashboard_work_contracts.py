"""Owner scope comes from the authenticated route, never from browser data."""

import pytest

from tests.api.test_dashboard_work import owner_work_headers
from tests.api.test_private_work_guest import client_for


ROOT = "/internal/v1/dashboard/work/"


def post(client, route, payload):
    path = ROOT + route
    return client.post(path, headers=owner_work_headers("POST", path), json=payload)


@pytest.mark.parametrize("route,key,option,limit", [
    ("search", "query", "search", 200),
    ("revise_digital", "instruction", "revision", 2000),
])
def test_text_limits_count_stripped_codepoints_but_pass_the_original(route, key, option, limit):
    calls = []

    def execute(operation, work_id, **kwargs):
        calls.append((operation, work_id, kwargs))
        return {"status": "ok"}

    client = client_for(execute)
    identifier = "before_work_id" if route == "search" else "work_id"
    valid = {key: "  " + "🍏" * limit + "\t", identifier: "é" * 240}
    assert post(client, route, valid).status_code == 200
    for extra in ({key: "x" * (limit + 1)}, {key: "  "}, {key: False}, {identifier: ""},
                  {identifier: "é" * 241}, {"principal_id": "other"}):
        assert post(client, route, {**valid, **extra}).status_code == 422
    assert calls == [(route, None, {option: valid})]


@pytest.mark.parametrize("operation", ["stop", "stop_related", "schedule_cancel", "schedule_cancel_chain"])
def test_halt_does_not_disclose_a_missing_target_when_shield_changes(monkeypatch, operation):
    calls = []
    private = True

    def execute(action, identifier):
        calls.append((action, identifier))
        return {"status": "not_found", "work": {"task": "private text"}}

    monkeypatch.setattr("eva.bootstrap.private_followup.guest_present", lambda: not private and len(calls) == 2)
    client = client_for(execute)
    schedule = operation.startswith("schedule_")
    key, wrong = ("schedule_id", "work_id") if schedule else ("work_id", "schedule_id")
    identifier = "é" * 256
    assert post(client, operation, {wrong: identifier}).status_code == 422
    assert post(client, operation, {key: identifier + "x"}).status_code == 422
    assert post(client, operation, {key: identifier}).status_code == 404
    private = False
    response = post(client, operation, {key: identifier})
    assert response.status_code == 200
    assert response.json() == {"operation": operation, "private_view": False}
    assert calls == [(operation, identifier)] * 2


def test_work_states_survive_without_implying_delivery_or_completion():
    states = ["admitted", "call_started", "succeeded", "verified", "stopped",
              "ambiguous", "needs_help", "failed", "expired"]
    result = {"status": "ok", "jobs": [{"state": state, "delivery": {"state": "unknown"}} for state in states]}
    client = client_for(lambda *args: result)
    assert post(client, "related", {"work_id": "job"}).json() == result
    for operation in ("list", "conversation", "return_ack", "history"):
        assert post(client, operation, {}).status_code == 422
