"""Synthetic Home Assistant writes and later independent observations; no transport."""
import json

import pytest
from tests.application.test_delegated_digital_runner import _automation_batch, _automation_receipt

from eva.adapters.connectors.delegated_completion import completed_tool_evidence as complete
from eva.adapters.connectors.home_assistant_completion import rest_change_verified
from eva.contracts.base import JsonValue
from eva.application.conversation import ConversationActionCall as Call, ConversationActionReceipt as Receipt

STATE = "/api/states/switch.sample"
SERVICE = "/api/services/switch/turn_on"
CONFIG = "/api/config/automation/config/first"


def rest(method, path, *, body=None, value=None, success=True, args=None, result=None):
    call = {"transport": "rest", "method": method, "path": path, "target_query": "",
            "body_json": "" if body is None else json.dumps(body),
            "response_pointer": "", "offset": 0, "limit": 50, **(args or {})}
    data = {"success": success, "truncated": False, "response_json": json.dumps(value),
            "total": len(value) if isinstance(value, dict) else None, "next_offset": None,
            "http_status": 200 if success else 400, **(result or {})}
    return Receipt(Call(method + path, "home_assistant_request", call), {"status": "verified", "result": data})


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
def test_failed_rest_mutation_is_not_erased_by_another_successful_call(method):
    body = {"entity_id": "switch.sample"}
    failed = rest(method, SERVICE, body=body, success=False)
    read = rest("GET", STATE, value={"entity_id": "switch.sample", "state": "on"})
    assert not complete([failed, read])
    assert not complete([failed, rest(method, SERVICE, body={"entity_id": "switch.other"}), read])
    assert not complete([failed, rest(method, SERVICE, body=body, args={"target_query": "elsewhere"})])
    assert not complete([failed, rest(method, SERVICE + "?different", body=body)])
    assert complete([failed, read, rest(method, SERVICE, body=body)])
    assert complete([rest("GET", "/api/services", success=False), read])


@pytest.mark.parametrize("change", [{"request_sent": False}, {"http_status": 501}])
def test_contradictory_write_receipt_does_not_count(change):
    assert not complete([rest("POST", SERVICE, result=change), rest("GET", "/api/services")])


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH"])
def test_automation_requires_requested_nested_values_from_latest_full_read(method):
    body = {"alias": "test", "actions": [{"level": 1.5, "enabled": True}]}
    write = rest(method, CONFIG, body=body)
    valid = rest("GET", CONFIG, value={**body, "id": "first", "extra": 7})
    assert complete([write, valid])
    for change in ({"alias": "other"}, {"actions": []}, {"id": "second"},
                   {"actions": [{"level": 1.5, "enabled": 1}]}, {"actions": [{"level": 1.51, "enabled": True}]}):
        wrong = rest("GET", CONFIG, value={**body, **change})
        assert not complete([write, wrong])
        assert not complete([write, valid, wrong])
        assert complete([write, wrong, valid])
    assert not complete([write, valid, rest(method, CONFIG, body={"alias": "new"}), valid])


def test_batch_readback_checks_payload_and_ignores_pinned_snapshot():
    write = rest("POST", CONFIG, body={"alias": "Example"})
    stale = _automation_batch()
    stale.call.arguments["snapshot_sha256"] = "a" * 64
    assert not complete([write, stale])
    assert not complete([rest("POST", CONFIG, body={"alias": "new"}), _automation_batch()])
    assert complete([write, _automation_batch()])


@pytest.mark.parametrize("invalid", ['{"alias":"A","alias":"B"}', '[]', '{"alias":NaN}', '{'])
def test_invalid_or_duplicate_fields_never_verify_a_write(invalid):
    write = _automation_receipt("POST", arguments={"body_json": invalid})
    assert not complete([write, _automation_receipt("GET")])


def test_one_exact_state_after_write_and_no_unrelated_or_older_confirmation():
    write = rest("POST", STATE, body={"state": "on", "attributes": {"mode": "night"}})
    value = {"entity_id": "switch.sample", "state": "on", "attributes": {"mode": "night", "extra": 3}}
    read = rest("GET", STATE, value=value)
    assert not complete([read, write])
    assert complete([write, read])
    assert not complete([write, rest("GET", STATE + "_other", value=value)])
    for wrong in ({"entity_id": "switch.other"}, {"state": "off"}, {"attributes": {}},
                  {"attributes": {"mode": "day"}}):
        assert not complete([write, rest("GET", STATE, value={**value, **wrong})])
    pointer = rest("GET", STATE, value="on", args={"response_pointer": "/state"})
    assert not complete([write, pointer])
    assert complete([rest("POST", STATE, body={"state": "on"}), pointer])
    assert not complete([rest("POST", STATE, body={"state": "off"}), pointer])


def test_same_state_can_be_observed_through_a_fresh_independently_authorized_reader():
    write = rest("POST", STATE, body={"state": "on"})
    row: dict[str, JsonValue] = {"entity_id": "switch.sample", "state": "on"}
    direct = Receipt(Call("state", "read_home_assistant_state", {"target": "switch.sample"}),
                     {"status": "verified", "state": {**row, "source": "home_assistant_state"}})
    inventory = Receipt(Call("inventory", "read_home_assistant_inventory",
                             {"section": "entities", "offset": 0, "snapshot_sha256": ""}),
                        {"status": "verified", "inventory": {"section": "entities", "items": [row]}})
    assert complete([write, direct]) and complete([write, inventory])
    inventory.call.arguments["snapshot_sha256"] = "a" * 64
    assert not complete([write, inventory])
    direct.call.arguments["target"] = "switch.other"
    assert not complete([write, direct])


def test_pending_changes_remain_independent_for_multiple_fields_and_resources():
    first = rest("PATCH", CONFIG, body={"alias": "test"})
    second = rest("PATCH", CONFIG, body={"mode": "single"})
    third = rest("POST", STATE, body={"state": "on"})
    observed = rest("GET", STATE, value={"entity_id": "switch.sample", "state": "on"})
    assert not complete([first, second, third, observed, rest("GET", CONFIG, value={"mode": "single"})])
    settings = rest("GET", CONFIG, value={"alias": "test", "mode": "single"})
    assert not complete([first, second, third, settings])
    assert complete([first, second, third, observed, settings])
    missing = rest("GET", STATE, value={"entity_id": "switch.sample", "state": "unknown"})
    assert not complete([third, observed, missing])
    assert not complete([rest("POST", STATE, body={"state": "unknown"}), missing])


def test_receipt_policy_distinguishes_confirmed_effect_from_ordinary_reads_and_unknown_protocols():
    read = rest("GET", CONFIG, value={"alias": "test"})
    write = rest("POST", CONFIG, body={"alias": "test"})
    state = rest("POST", STATE, body={"state": "on"})
    proof = rest("GET", STATE, value={"state": "on", "entity_id": "switch.sample"})
    assert rest_change_verified([read]) is None
    assert rest_change_verified([read, write]) is False
    assert rest_change_verified([write, read]) is True
    assert rest_change_verified([state, proof]) is True
    assert rest_change_verified([state, read]) is False
    assert rest_change_verified([write, read, state, proof]) is True
    assert rest_change_verified([write, read, rest("POST", "/api/services/scene/turn_on")]) is None
    assert rest_change_verified([rest("POST", CONFIG), read]) is None


@pytest.mark.parametrize("command,desired,other", [("turn_on", "on", "off"), ("turn_off", "off", "on")])
def test_binary_service_cannot_ignore_a_later_contradictory_state(command, desired, other):
    url = "/api/services/switch/" + command
    write = rest("POST", url, body={"entity_id": "switch.sample"})
    contrary = rest("GET", STATE, value={"state": other, "entity_id": "switch.sample"})
    correct = rest("GET", STATE, value={"state": desired, "entity_id": "switch.sample"})
    assert rest_change_verified([write]) is None and complete([write])
    assert not complete([write, contrary]) and not complete([write, correct, contrary])
    assert complete([write, contrary, correct])
    assert not complete([rest("POST", url, body={"entity_id": ["switch.a", "switch.sample"]}), contrary])
    assert complete([rest("POST", url, body={"entity_id": "switch.a"}), contrary])
    assert complete([rest("POST", "/api/services/switch/toggle", body={"entity_id": "switch.sample"}), contrary])


def test_later_observation_that_deleted_resource_still_exists_blocks_completion():
    request = rest("DELETE", CONFIG)
    read = rest("GET", CONFIG, value={"alias": "test"})
    assert complete([read, request]) and rest_change_verified([request]) is None
    assert not complete([request, read])
    assert not complete([request, _automation_batch()])
    assert complete([request, rest("GET", CONFIG + "other", value={"alias": "other"})])


def test_later_service_or_partial_patch_cannot_discharge_a_pending_state_write():
    before = rest("POST", STATE, body={"state": "on", "attributes": {"mode": "night"}})
    on = rest("POST", SERVICE, body={"entity_id": "switch.sample"})
    patch = rest("PATCH", STATE, body={"attributes": {"label": "sample"}})
    incomplete = rest("GET", STATE, value={"entity_id": "switch.sample", "state": "on",
                                            "attributes": {"label": "sample"}})
    assert not complete([before, on])
    assert not complete([before, on, incomplete])
    assert not complete([before, patch, incomplete])
    final = rest("GET", STATE, value={"entity_id": "switch.sample", "state": "on",
                                      "attributes": {"label": "sample", "mode": "night"}})
    assert complete([before, patch, final])


def test_climate_settings_require_fresh_target_values_and_keep_sibling_settings():
    entity = "climate.example"
    path = "/api/states/" + entity
    heat = rest("POST", "/api/services/climate/set_hvac_mode", body={"entity_id": entity, "hvac_mode": "heat"})
    setpoint = rest("POST", "/api/services/climate/set_temperature", body={"entity_id": entity, "temperature": 21})
    row = {"state": "heat", "entity_id": entity, "attributes": {"temperature": 21.0, "current_temperature": 18}}
    read = rest("GET", path, value=row)
    assert rest_change_verified([heat, setpoint, read]) is True
    assert rest_change_verified([setpoint, read, heat]) is False
    assert rest_change_verified([setpoint, read, heat, read]) is True
    assert rest_change_verified([setpoint, rest("GET", path, value={**row, "state": "unavailable"})]) is False
    for changes in ({"state": "cool"}, {"entity_id": "climate.other"}, {"attributes": {"current_temperature": 21}},
                    {"attributes": {"temperature": "21"}}, {"attributes": {"temperature": 21.5}}):
        wrong = rest("GET", path, value={**row, **changes})
        assert not complete([heat, setpoint, read, wrong])
    assert not complete([heat, setpoint, rest("GET", path, value=row, result={"truncated": True})])
    assert not complete([heat, setpoint, rest("GET", path, value="heat", args={"response_pointer": "/state"})])


@pytest.mark.parametrize("body", [
    {"entity_id": "climate.example", "temperature": True},
    {"entity_id": "climate.example", "temperature": 21, "extra": 1},
    {"entity_id": "climate.example", "temperature": 21, "hvac_mode": "unknown"},
    {"entity_id": ["climate.example"], "temperature": 21},
    {"entity_id": "switch.example", "temperature": 21},
    {"entity_id": "climate.example/other", "temperature": 21},
])
def test_readback_requires_one_explicit_target_and_supported_service_fields(body):
    from eva.adapters.connectors.home_assistant_completion import exact_readback_path
    write = rest("POST", "/api/services/climate/set_temperature", body=body)
    assert exact_readback_path(write.call.arguments) is None


def test_volume_zero_is_distinct_from_false_and_does_not_replace_a_power_request():
    entity = "media_player.example"
    path = "/api/states/" + entity
    power = rest("POST", "/api/services/media_player/turn_on", body={"entity_id": entity})
    url = "/api/services/media_player/volume_set"
    level = rest("POST", url, body={"entity_id": entity, "volume_level": 0})
    row = {"state": "on", "entity_id": entity, "attributes": {"volume_level": 0.0}}
    assert rest_change_verified([power, level, rest("GET", path, value=row)]) is True
    playing = rest("GET", path, value={**row, "state": "playing"})
    assert rest_change_verified([power, level, playing]) is True
    assert rest_change_verified([level, power, playing]) is True
    assert rest_change_verified([level, power, rest("GET", path, value={**row, "attributes": {}})]) is False
    assert rest_change_verified([power, level, rest("GET", path, value={**row, "state": "off"})]) is False
    wrong = rest("GET", path, value={**row, "attributes": {"volume_level": False}})
    assert not complete([level, wrong])


def calendar_flow():
    read = "/api/services/calendar/get_events?return_response"
    calendar = "calendar.maintenance"
    day = {"start_date_time": "2027-03-02T00:00:00+01:00", "end_date_time": "2027-03-03T00:00:00+01:00"}
    entry = {"summary": "Filter vervangen", "description": "Ventilatie",
             "start_date_time": "2027-03-02 09:00:00", "end_date_time": "2027-03-02 09:30:00"}
    refused = rest("POST", read, body=day, args={"target_query": "*"}, success=False)
    refused.output["result"] = {"success": False, "error_code": "target_absent_or_ambiguous",
        "service_request_sent": False, "external_state_verified": False,
        "discovery": {"service": "calendar.get_events", "candidate_count": 3}}
    before = rest("POST", read, body={**day, "entity_id": calendar},
                  value={"service_response": {calendar: {"events": []}}})
    create = rest("POST", "/api/services/calendar/create_event", body={**entry, "entity_id": calendar})
    event = {"summary": entry["summary"], "description": entry["description"], "status": "confirmed",
             "start": "2027-03-02T09:00:00+01:00", "end": "2027-03-02T09:30:00+01:00"}
    after = rest("POST", read, body=day, args={"target_query": "maintenance"},
                 value={"service_response": {calendar: {"events": [event]}}},
                 result={"service_request_sent": True, "discovery": {"service": "calendar.get_events",
                                                                      "entity_id": calendar}})
    return refused, before, create, after


def test_corrected_calendar_selection_and_verified_event_resolve_pre_dispatch_refusal():
    refused, before, create, after = calendar_flow()
    assert complete([refused, before])
    assert complete([refused, before, create, after])
    assert not complete([refused, rest("GET", STATE)])
    assert not complete([refused, before, create])
    assert not complete([refused, before, create, after, before])
    assert not complete([refused, before, create, create, after])


@pytest.mark.parametrize("change", ["different_period", "already_sent", "unknown_dispatch", "different_service",
                                    "new_target", "truncated", "projection", "partial", "different_subject",
                                    "different_time", "missing_details", "duplicate", "cancelled", "other_calendar"])
def test_other_results_cannot_verify_calendar_recovery(change):
    refused, before, create, after = calendar_flow()
    result = after.output["result"]
    rejection = refused.output["result"]
    original = refused.call.arguments["body_json"]
    assert isinstance(original, str) and isinstance(rejection, dict)
    assert isinstance(result, dict) and isinstance(result["response_json"], str)
    page = json.loads(result["response_json"])
    events = page["service_response"]["calendar.maintenance"]["events"]
    if change == "different_period":
        refused.call.arguments["body_json"] = original.replace("03-02", "03-01")
    elif change == "already_sent":
        rejection["service_request_sent"] = True
    elif change == "unknown_dispatch":
        del rejection["service_request_sent"]
    elif change == "different_service":
        refused.call.arguments["path"] = "/api/services/calendar/create_event?return_response"
    elif change == "new_target":
        refused.call.arguments["target_query"] = "elsewhere"
    elif change == "truncated":
        result["truncated"] = True
    elif change == "projection":
        after.call.arguments["response_pointer"] = "/service_response"
    elif change == "partial":
        result["next_offset"] = 1
    elif change == "different_subject":
        events[0]["summary"] = "Ander onderhoud"
    elif change == "different_time":
        events[0]["end"] = "2027-03-02T09:31:00+01:00"
    elif change == "missing_details":
        del events[0]["description"]
    elif change == "duplicate":
        events.append(events[0])
    elif change == "cancelled":
        events[0]["status"] = "cancelled"
    elif change == "other_calendar":
        page["service_response"]["calendar.other"] = page["service_response"].pop("calendar.maintenance")
    result["response_json"] = json.dumps(page)
    assert not complete([refused, before, create, after])


def test_calendar_read_can_cover_explicit_group_and_reject_preexisting_result():
    refused, before, create, after = calendar_flow()
    args, result = before.call.arguments, before.output["result"]
    assert isinstance(args["body_json"], str) and isinstance(result, dict)
    assert isinstance(result["response_json"], str)
    page = json.loads(result["response_json"])
    args["body_json"] = json.dumps({**json.loads(args["body_json"]),
                                    "entity_id": ["calendar.maintenance", "calendar.office"]})
    assert not complete([refused, before])
    data = page["service_response"]
    data["calendar.office"] = {"events": []}
    result["response_json"] = json.dumps(page)
    assert complete([refused, before])
    assert complete([refused, before, create, after])
    assert not complete([refused, after, create, after])


def test_calendar_proof_cannot_change_offset_or_count_one_event_twice():
    import copy

    refused, before, create, after = calendar_flow()
    second = copy.deepcopy(create)
    raw = second.call.arguments["body_json"]
    assert isinstance(raw, str)
    second.call.arguments["body_json"] = raw.replace("09:00:00", "09:00")
    assert not complete([refused, before, create, second, after])
    result = after.output["result"]
    assert isinstance(result, dict) and isinstance(result["response_json"], str)
    result["response_json"] = result["response_json"].replace("+01:00", "+04:00")
    assert not complete([refused, before, create, after])
    day = after.call.arguments["body_json"]
    assert isinstance(day, str)
    after.call.arguments["body_json"] = day.replace("+01:00", "+04:00")
    assert not complete([refused, before, create, after])
