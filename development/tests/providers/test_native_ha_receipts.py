"""Pure retained receipts must never promote an old dispatch to a verified effect."""
from copy import deepcopy
import json
from types import SimpleNamespace

import pytest

from eva.providers import home_assistant_receipts as ha

API = "home_assistant_request"
INVENTORY = "read_home_assistant_inventory"


def receipt(args, observation, *, action=API):
    data = {"contract": "EvaConversationActionReceipt/v1", "status": "verified",
            "durable": True, "operation_kind": "invoke", "external_state_verified": False,
            "proof": {"evidence": {"observation": deepcopy(observation), "source": "home_assistant_api_response"}}}
    data["inventory" if action == INVENTORY else "result"] = observation
    return SimpleNamespace(call=SimpleNamespace(name=action, arguments=args), output=data)


@pytest.mark.parametrize("command", ["get_config", "lovelace/config", "lovelace/dashboards/list",
                                     "config/entity_registry/get_entries", "config_entries/get"])
def test_checkpoint_retains_only_proven_metadata(command):
    args = {"transport": "websocket", "method": "GET", "body_json": json.dumps({"type": command})}
    row = receipt(args, {"success": True, "response_json": "sensitive", "total": 3, "next_offset": 1})
    original = deepcopy(row)
    assert ha.checkpoint_source_read(row) == ("result", {"success": True, "total": 3, "next_offset": 1})
    assert row == original
    row.output["proof"]["evidence"]["observation"]["total"] = 4
    assert ha.checkpoint_source_read(row) is None


@pytest.mark.parametrize("body", ['{"type":"lovelace/config/save"}', '{"type":"call_service"}', '[1]', '{', None])
def test_websocket_get_cannot_admit_write_or_unknown_command(body):
    args = {"transport": "websocket", "method": "GET", "body_json": body}
    assert ha.checkpoint_source_read(receipt(args, {"success": True})) is None


@pytest.mark.parametrize("bad", [{"missing": ["device"]}, {"coverage": {"complete": False}},
                                 {"automations": [{"coverage": {"complete": False}}]},
                                 {"automations": [{"configuration_read": False}]},
                                 {"automations": [{"reason": "forbidden"}]}, {"error": "failed"}])
def test_partial_inventory_stays_historical(bad):
    assert ha.checkpoint_source_read(receipt({}, bad, action=INVENTORY)) is None
    assert ha.retained_source_observation(INVENTORY, {}) == ("inventory", None)


@pytest.mark.parametrize("bad", [{"success": 1}, {"request_sent": False}, {"http_status": 201.0},
                                  {"http_status": 300}, {"http_status": 199}])
def test_readback_requires_real_success_and_exact_matching_evidence(bad):
    args = {"method": "POST", "transport": "rest", "path": "/api/services/light/turn_on",
            "body_json": '{"entity_id":"light.room"}'}
    result = {"success": True, "request_sent": True, "http_status": 201}
    good = receipt(args, result)
    assert ha.write_readback_arguments(good) == {
        "transport": "rest", "method": "GET", "path": "/api/states/light.room", "target_query": "",
        "body_json": "", "response_pointer": "", "offset": 0, "limit": 50}
    assert ha.write_readback_arguments(receipt(args, {**result, **bad})) is None
    good.output["proof"]["evidence"]["observation"]["http_status"] = 202
    assert ha.write_readback_arguments(good) is None


def test_state_targets_and_history_have_different_domains():
    target = "climate." + "a" * 140
    assert ha.state_read_target(ha.state_read_arguments(target)) == target
    for invalid in [target + "a", "sensor.room", "light.A", "light.room?x", "light."]:
        with pytest.raises(ValueError):
            ha.state_read_arguments(invalid)
    args = {"method": "GET", "transport": "rest", "path": "/api/states/sensor.Room"}
    assert ha.state_read_target(args) == "sensor.Room"
    assert ha.state_read_target({**args, "path": args["path"] + "?x"}) is None


def test_attention_is_bounded_unique_and_keeps_source_order():
    ids = ["wrong", "light.a", "light.a", "sensor." + "a"*249, "switch.b", "sensor.C", "sensor.d", "sensor.e"]
    observation = {"section": "entities", "items": [{"entity_id": name} for name in ids]}
    rows = ha.retained_source_attention_selectors(INVENTORY, {"section": "entities"}, observation)
    assert isinstance(rows, tuple)
    assert [row["selector_value"] for row in rows] == ["light.a", "switch.b", "sensor.C", "sensor.d"]


def test_historical_read_error_recovery_excludes_unverified_mutations():
    evidence = {"source": "home_assistant_inventory_read_error", "operation_kind": "read"}
    assert ha.recoverable_read_error("failed", evidence)
    assert not ha.recoverable_read_error("timed_out", evidence)
    evidence.update(source="home_assistant_api_read_error")
    assert ha.recoverable_read_error("timed_out", evidence)
    evidence.update(operation_kind="invoke")
    assert not ha.recoverable_read_error("timed_out", evidence)
