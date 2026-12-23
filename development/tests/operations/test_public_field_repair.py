"""Public JSON field recovery through the gateway, using only a synthetic wire."""
import json

import pytest
from tests.operations import test_vault_public
from tests.operations.test_vault_public import GRANT, ID, SPEC, call

from eva.operations.appliance_mcp_gateway import UniversalIntegrationHub
from eva.operations.mcp_plugins.common import write_private_json

local = test_vault_public.local

READ = {"query": SPEC["query"]}


def _rejected(result):
    assert result["ok"] is False and "data" not in result


def _changed(local, body):
    hub, _, response = local
    assert call(hub, "connect_public", SPEC)["data"] == {"price": 10}
    original = hub.services_file.read_bytes()
    response.read.return_value = json.dumps(body).encode()
    result = call(hub, "request", READ)
    _rejected(result)
    assert result["status"] == "public_schema_changed"
    version = result["source_version"]
    assert isinstance(version, str) and version
    assert hub.services_file.read_bytes() == original
    return {**READ, "source_version": version, "field_map": {"price": "quote"}}


@pytest.mark.parametrize("body", [
    {"quote": 14}, {"price": {"amount": 14}}, {"price": "14"}, {"price": True},
])
def test_changed_public_response_never_supplies_an_unproven_value(local, body):
    hub, wire, _ = local
    _changed(local, body)
    assert wire.request.call_count == 2
    reopened = UniversalIntegrationHub(hub.runtime_root)
    _rejected(call(reopened, "request", READ))


def test_explicit_repair_requires_fresh_proof_and_reuses_only_field_name(local):
    hub, wire, response = local
    repair = _changed(local, {"quote": 14})
    response.read.return_value = b'{"quote":125.875,"other":"not-for-storage"}'
    result = call(hub, "repair_public", repair)
    assert result["ok"] is True and result["status"] == "verified"
    # MCP canonicalizes fractional JSON numbers as strings after validating the source type.
    assert result["service_id"] == ID and result["data"] == {"price": "125.875"}
    assert wire.request.call_count == 3
    assert wire.request.call_args.args == ("GET", "/v1/current?symbol=EUR")
    assert wire.request.call_args.kwargs["headers"] == {
        "Accept": "application/json", "Connection": "close", "User-Agent": "Eva",
    }
    saved = hub.services_file.read_text()
    assert "quote" in saved
    assert all(value not in saved for value in ("EUR", "125.875", "not-for-storage"))
    reopened = UniversalIntegrationHub(hub.runtime_root)
    assert call(reopened, "list_public", {})["services"][0]["expect_keys"] == ["price"]
    response.read.return_value = b'{"quote":0}'
    assert call(reopened, "request", {"query": {"symbol": "USD"}})["data"] == {"price": 0}
    assert wire.request.call_args.args == ("GET", "/v1/current?symbol=USD")
    response.read.return_value = b'{"price":0,"quote":123}'
    assert call(reopened, "request", READ)["data"] == {"price": 0}
    for invalid in (b'{"quote":true}', b'{"quote":"125.875"}', b'{"price":false,"quote":123}'):
        response.read.return_value = invalid
        _rejected(call(reopened, "request", READ))


def test_json_numbers_are_compatible_in_both_directions(local):
    hub, _, response = local
    response.read.return_value = b'{"price":12.5}'
    assert call(hub, "connect_public", SPEC)["data"] == {"price": "12.5"}
    response.read.return_value = b'{"price":0}'
    assert call(hub, "request", READ)["data"] == {"price": 0}
    response.read.return_value = b'{"quote":7}'
    changed = call(hub, "request", READ)
    _rejected(changed)
    repair = {**READ, "field_map": {"price": "quote"}, "source_version": changed["source_version"]}
    assert call(hub, "repair_public", repair)["data"] == {"price": 7}


@pytest.mark.parametrize("change", [
    {"field_map": {}}, {"field_map": ["quote"]}, {"field_map": {"price": None}},
    {"field_map": {"unused": "quote"}}, {"field_map": {"price": "price"}},
    {"field_map": {"price": "quote", "extra": "other"}},
    {"field_map": {"price": "nested.quote"}}, {"field_map": {"price": "access_token"}},
    {"field_map": {"price": "eMail"}}, {"url": "https://other.example.org/v1/current"},
    {"query": {"symbol": "USD"}}, {"query": {"ticker": "EUR"}},
    {"source_version": ""}, {"source_version": "0" * 64},
])
def test_invalid_or_unrelated_repair_cannot_rebind_the_request(local, change):
    hub, wire, _ = local
    repair = _changed(local, {"quote": 14})
    original = hub.services_file.read_bytes()
    _rejected(call(hub, "repair_public", {**repair, **change}))
    assert hub.services_file.read_bytes() == original
    assert wire.request.call_count == 2


@pytest.mark.parametrize("body", [
    {"quote": True}, {"quote": False}, {"quote": "14"}, {"quote": {"value": 14}},
    {"quote": [14]}, {"quote": None}, {"quote": 14, "error": "failed"}, {"different": 14},
])
def test_bad_proof_never_persists_an_alias(local, body):
    hub, _, response = local
    repair = _changed(local, {"quote": 14})
    original = hub.services_file.read_bytes()
    response.read.return_value = json.dumps(body).encode()
    _rejected(call(hub, "repair_public", repair))
    assert hub.services_file.read_bytes() == original
    response.read.return_value = b'{"price":12}'
    assert call(hub, "request", READ)["data"] == {"price": 12}


@pytest.mark.parametrize("during", [False, True])
def test_revoking_public_access_blocks_repair_and_withholds_data(local, during):
    hub, wire, response = local
    repair = _changed(local, {"quote": 14})
    original = hub.services_file.read_bytes()

    def revoke(*_):
        write_private_json(hub.runtime_root / "private/mcp-owner-mandate.json", {**GRANT, "public_https": False})
        return b'{"quote":14}'

    if during:
        response.read.side_effect = revoke
    else:
        revoke()
    _rejected(call(hub, "repair_public", repair))
    assert hub.services_file.read_bytes() == original
    assert wire.request.call_count == (3 if during else 2)


def test_old_version_cannot_replace_a_newly_verified_mapping(local):
    hub, wire, response = local
    repair = _changed(local, {"quote": 14})
    assert call(hub, "repair_public", repair)["data"] == {"price": 14}
    original = hub.services_file.read_bytes()
    response.read.return_value = b'{"latest":21}'
    _rejected(call(hub, "repair_public", {**repair, "field_map": {"price": "latest"}}))
    assert hub.services_file.read_bytes() == original
    assert wire.request.call_count == 3


def test_original_recovers_before_repair_without_saving_unverified_alias(local):
    hub, _, response = local
    repair = _changed(local, {"quote": 14})
    original = hub.services_file.read_bytes()
    response.read.return_value = b'{"price":12,"quote":14}'
    assert call(hub, "repair_public", repair)["data"] == {"price": 12}
    assert hub.services_file.read_bytes() == original
    response.read.return_value = b'{"quote":14}'
    _rejected(call(hub, "request", READ))


def test_repair_keeps_other_verified_fields_and_drops_partial_results(local):
    hub, _, response = local
    spec = {**SPEC, "expect_keys": ["price", "count"]}
    response.read.return_value = b'{"price":10,"count":3}'
    assert call(hub, "connect_public", spec)["ok"] is True
    original = hub.services_file.read_bytes()
    response.read.return_value = b'{"quote":14,"count":5}'
    changed = call(hub, "request", READ)
    _rejected(changed)
    repair = {**READ, "source_version": changed["source_version"], "field_map": {"price": "quote"}}
    for mapping in ({"price": "count"}, {"price": "quote", "count": "quote"},
                    {"price": "quote", "count": "total"}):
        _rejected(call(hub, "repair_public", {**repair, "field_map": mapping}))
    response.read.return_value = b'{"quote":14}'
    _rejected(call(hub, "repair_public", repair))
    assert hub.services_file.read_bytes() == original
    response.read.return_value = b'{"quote":14,"count":6}'
    assert call(hub, "repair_public", repair)["data"] == {"price": 14, "count": 6}
