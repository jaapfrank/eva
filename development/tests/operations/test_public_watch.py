"""Exercise credential-free watches using a real registration and an offline test wire."""

from __future__ import annotations

import json
from threading import Event
from unittest.mock import Mock

import pytest
from tests.operations import test_vault_public
from tests.operations.test_vault_public import GRANT, ID, SPEC, call

from eva.operations.mcp_plugins import vault_public as public
from eva.operations.mcp_plugins.public_watch import PublicWatchReader

local = test_vault_public.local
QUERY = SPEC["query"]


def reader(hub, **kwargs):
    return PublicWatchReader(hub.services_file, hub.runtime_root / "private/mcp-owner-mandate.json", **kwargs)


def arm(local, body=b'{"price":10}', spec=SPEC, **options):
    hub, wire, response = local
    response.read.return_value = body
    data = call(hub, "connect_public", spec)["data"]
    watch = reader(hub, **options)
    binding = watch.pin(ID, spec["query"], data, expected_url=spec["url"])
    wire.reset_mock()
    return watch, binding


def replace_record(hub, **changes):
    registry = json.loads(hub.services_file.read_bytes())
    registry["services"][ID].update(changes)
    hub.services_file.write_text(json.dumps(registry))


def test_host_get_uses_bound_fields_and_exact_query_without_any_registry_write(local, monkeypatch):
    hub, wire, response = local
    watch, binding = arm(local, b'{"price":12.5,"unselected":"ignore"}')
    assert watch.pin(ID, QUERY, {"price": "12.5"}) == binding
    fail = Mock(side_effect=AssertionError("unexpected registration or credential function"))
    monkeypatch.setattr(public, "public_service", fail)
    monkeypatch.setattr(public, "atomic_write_private_blob", fail)
    monkeypatch.setattr(hub.vault, "list_metadata", fail)
    state = hub.services_file.read_bytes(), hub.services_file.stat().st_mtime_ns
    assert reader(hub).read(ID, QUERY, binding) == {"price": "12.5"}
    assert wire.request.call_args.args == ("GET", "/v1/current?symbol=EUR")
    assert wire.request.call_args.kwargs["headers"] == {
        "Accept": "application/json", "Connection": "close", "User-Agent": "Eva",
    }
    response.read.return_value = b'{"price":0}'
    assert watch.read(ID, QUERY, binding) == {"price": 0}
    assert (hub.services_file.read_bytes(), hub.services_file.stat().st_mtime_ns) == state
    fail.assert_not_called()


def test_refuse_arbitrary_endpoint_bad_proof_or_different_query_before_contact(local):
    _, wire, _ = local
    watch, binding = arm(local)
    for url in (
        "http://example.org",
        "https://127.0.0.1/items",
        "https://elsewhere.example.org/items",
        SPEC["url"] + "?token=a",
    ):
        with pytest.raises(ValueError):
            watch.pin(ID, QUERY, {"price": 10}, expected_url=url)
    for invalid in (
        {},
        {"other": 1},
        {"price": 10, "extra": False},
        {"price": "free"},
        {"price": True},
        {"price": None},
    ):
        with pytest.raises(ValueError):
            watch.pin(ID, QUERY, invalid)
    for sid, query, token in (
        (ID, {"symbol": "USD"}, binding),
        (ID, {}, binding),
        (ID, {"user": "a"}, binding),
        ("public_unbound", QUERY, binding),
        (ID, QUERY, "x" * 64),
    ):
        with pytest.raises(ValueError):
            watch.read(sid, query, token)
    wire.request.assert_not_called()


@pytest.mark.parametrize(
    "changes",
    [
        {"auth_mode": "bearer"},
        {"base_url": "https://other.example.org/v1/current"},
        {"verify_tls": False},
        {"private": True},
        {"service_id": "public_other"},
        {"updated_at": "1991-04-04T00:00:00Z"},
        {"verified": False},
        {"public_result_types": {}},
        {"public_field_map": {"price": "quote"}},
        {"public_result_types": {"price": "string"}},
        {"public_query_keys": ["code"]},
    ],
)
def test_record_change_rejected_without_transport(local, changes):
    hub, wire, _ = local
    watch, binding = arm(local)
    replace_record(hub, **changes)
    with pytest.raises(ValueError):
        watch.read(ID, QUERY, binding)
    wire.request.assert_not_called()


@pytest.mark.parametrize(
    "kind", ["disabled", "denied", "pending", "collision", "metadata", "field_map", "mandate"]
)
def test_revocation_or_replacement_while_reading_discards_result_and_blocks_further_reads(local, kind):
    hub, wire, response = local
    watch, binding = arm(local)
    index = hub.services_file.with_name("credential-vault.enc.json")
    index.write_text(json.dumps({"contract": "EvaPreLlmVault/v1", "entries": {"unrelated": {}}}))

    def replace(*_):
        if kind in {"disabled", "denied", "mandate"}:
            changes = {
                "disabled": {"enabled": False},
                "denied": {"public_https": False},
                "mandate": {"mandate_id": "different"},
            }[kind]
            watch.mandate.write_text(json.dumps({**GRANT, **changes}))
        elif kind == "pending":
            hub.pending_file.write_text(json.dumps({"service_id": ID}))
        elif kind == "collision":
            index.write_text(json.dumps({"contract": "EvaPreLlmVault/v1", "entries": {ID: {}}}))
        elif kind == "metadata":
            index.write_text("{")
        else:
            replace_record(hub, public_field_map={"price": "quote"})
        return b'{"price":500}'

    response.read.side_effect = replace
    for _ in range(2):
        with pytest.raises(ValueError):
            watch.read(ID, QUERY, binding)
    assert wire.request.call_count == 1
    assert index.exists()


@pytest.mark.parametrize(
    "body",
    [
        b'{"price":null}',
        b'{"price":false}',
        b'{"price":"12.5"}',
        b'{"price":10,"price":11}',
        b'{"price":10,"error":"failed"}',
        b'{"price":10,"secret":"no"}',
        b'{"price":10,"status":"unavailable"}',
    ],
)
def test_unverifiable_response_is_not_a_change(local, body):
    _, _, response = local
    watch, binding = arm(local)
    response.read.return_value = body
    with pytest.raises(ValueError):
        watch.read(ID, QUERY, binding)


@pytest.mark.parametrize("empty", [b"[]", b"{}"])
def test_empty_collection_cannot_invent_a_change(local, empty):
    _, _, response = local
    watch, binding = arm(local, b'{"price":[1.25]}' if empty == b"[]" else b'{"price":{"now":1.25}}')
    response.read.return_value = b'{"price":' + empty + b"}"
    with pytest.raises(ValueError):
        watch.read(ID, QUERY, binding)


def test_decimal_query_and_repaired_field_reuse_real_gateway_contract(local):
    hub, _, response = local
    spec = {**SPEC, "query": {"amount": 1.5}}
    watch, previous = arm(local, spec=spec)
    response.read.return_value = b'{"quote":12.25}'
    failure = call(hub, "request", {"query": spec["query"]})
    data = call(
        hub,
        "repair_public",
        {"query": spec["query"], "field_map": {"price": "quote"}, "source_version": failure["source_version"]},
    )["data"]
    with pytest.raises(ValueError):
        watch.read(ID, spec["query"], previous)
    binding = watch.pin(ID, spec["query"], data)
    assert watch.read(ID, spec["query"], binding) == {"price": "12.25"}


@pytest.mark.parametrize(
    ("body", "canonical"),
    [
        (b'{"price":1.0000001}', "1"),
        (b'{"price":-0.00000049}', "-0"),
        (b'{"price":1.0}', 1),
        (b'{"price":{"quotes":[1.25, 2.0]}}', {"quotes": ["1.25", 2]}),
    ],
)
def test_rereads_follow_the_same_decimal_projection_as_the_gateway(local, body, canonical):
    watch, binding = arm(local, body)
    assert watch.read(ID, QUERY, binding) == {"price": canonical}


@pytest.mark.parametrize("damage", ["duplicate", "symlink", "directory", "oversize", "corrupt"])
def test_malformed_registry_or_pending_metadata_is_never_repaired(local, damage):
    hub, wire, _ = local
    watch, binding = arm(local)
    if damage == "duplicate":
        watch.mandate.write_text(json.dumps(GRANT)[:-1] + ', "enabled": true}')
    elif damage == "symlink":
        hub.pending_file.symlink_to(hub.services_file)
    elif damage == "directory":
        hub.pending_file.mkdir()
    elif damage == "oversize":
        hub.pending_file.write_bytes(b"{}" + b" " * 4_194_304)
    else:
        hub.services_file.write_bytes(b"{")
    for action in (lambda: watch.pin(ID, QUERY, {"price": 10}), lambda: watch.read(ID, QUERY, binding)):
        with pytest.raises(ValueError, match="Public watch binding unavailable"):
            action()
    wire.request.assert_not_called()


def test_background_timeout_drops_late_result(local, monkeypatch):
    watch, binding = arm(local, timeout_seconds=0.1)
    release, finished = Event(), Event()

    def delayed(*_):
        if not release.wait(5):
            return None, {}
        finished.set()
        return {"price": 99}, {}

    monkeypatch.setattr(public, "_verify_fields", delayed)
    try:
        with pytest.raises(ValueError, match="Public watch binding unavailable"):
            watch.read(ID, QUERY, binding)
    finally:
        release.set()
        assert finished.wait(2)
