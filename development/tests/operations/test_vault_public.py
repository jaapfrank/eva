"""Public HTTP links use a real gateway and a network-free synthetic wire."""
import json
import socket
from unittest.mock import Mock

import pytest

from eva.operations.appliance_mcp_gateway import UniversalIntegrationHub, dispatch_hub_tool
from eva.operations.mcp_plugins import vault_public as public
from eva.operations.mcp_plugins.catalog import BUILTIN_TOOL_DEFINITIONS
from eva.operations.mcp_plugins.common import write_private_json
from eva.application.schema_validation import validate_schema_value

ID = "public_market"
SPEC = {"url": "https://market.example.org/v1/current", "query": {"symbol": "EUR"}, "expect_keys": ["price"]}
GRANT = {"contract": "OwnerConnectorMandate/v1", "enabled": True, "public_https": True}


@pytest.fixture
def local(tmp_path, monkeypatch):
    monkeypatch.setattr(UniversalIntegrationHub, "public_authorize", Mock(), raising=False)
    hub = UniversalIntegrationHub(tmp_path)
    write_private_json(tmp_path / "private/mcp-owner-mandate.json", GRANT)
    response = Mock(status=200, length=0)
    response.getheader.side_effect = lambda key: "application/json" if key == "Content-Type" else None
    response.read.return_value = b'{"price":10,"unused":true}'
    wire = Mock()
    wire.getresponse.return_value = response
    monkeypatch.setattr(public, "_PublicConnection", Mock(return_value=wire))
    monkeypatch.setattr(socket, "getaddrinfo", Mock(side_effect=AssertionError("unexpected network")))
    return hub, wire, response


def call(hub, operation, params, sid=ID):
    args = {"service_id": sid, "operation": operation, "params_json": json.dumps(params)}
    tool = next(t for t in BUILTIN_TOOL_DEFINITIONS if t["name"] == "use_vault_service")
    validate_schema_value(args, tool["input_schema"], "arguments")
    return dispatch_hub_tool(hub, tool["name"], args)


def test_save_only_after_proof_and_reuse_after_restart(local):
    hub, wire, response = local
    assert call(hub, "connect_public", SPEC)["data"] == {"price": 10}
    assert "EUR" not in hub.services_file.read_text() and "unused" not in hub.services_file.read_text()
    hub = UniversalIntegrationHub(hub.runtime_root)
    assert not hub.list_services()[0]["has_credential"]
    assert call(hub, "list_public", {})["services"] == [
        {"service_id": ID, "base_url": SPEC["url"], "public_query_keys": ["symbol"],
         "expect_keys": ["price"], "verified": True}]
    assert wire.request.call_count == 1
    response.read.return_value = b'{"price":0}'
    assert call(hub, "request", {"query": {"symbol": "USD"}})["data"] == {"price": 0}
    assert wire.request.call_args.args == ("GET", "/v1/current?symbol=USD")
    assert wire.request.call_args.kwargs["headers"] == {
        "Accept": "application/json", "Connection": "close", "User-Agent": "Eva",
    }
    response.read.return_value = b'{"wrong":1}'
    assert not call(hub, "request", {"query": {"symbol": "USD"}})["ok"]
    assert not hub.vault.list_metadata()


@pytest.mark.parametrize("bad", [
    {"url": "http://market.example.org"}, {"url": "https://localhost"},
    {"url": "https://127.0.0.1"}, {"url": "https://[::1]"}, {"url": "https://api.example.org:8080"},
    {"url": "https://fake@api.example.org"}, {"url": "https://api.example.org/../info"},
    {"url": "https://api.example.org/path?key=hidden"}, {"url": "https://api.example.org/#secret"},
    {"headers": {}}, {"method": "POST"}, {"query": {"api_key": "test"}},
    {"query": {"email": "test"}}, {"query": {"city": "x&auth=test"}},
    {"expect_keys": []}, {"expect_keys": ["token"]}, {"expect_keys": "price"},
])
def test_bad_public_config_rejected_before_connection(local, bad):
    hub, wire, _ = local
    assert not call(hub, "connect_public", {**SPEC, **bad})["ok"]
    wire.request.assert_not_called()
    assert not hub.services_file.exists()


@pytest.mark.parametrize("status,body", [
    (200, b""), (200, b"{}"), (200, b'{"price":null}'), (200, b'{"price":1,"error":"test"}'),
    (200, b'{"price":1,"price":2}'), (200, b'{"price":{"access_token":"test"}}'),
    (200, b'{"price":NaN}'), (200, b'{"price":""}'), (200, b"X" * 32769),
    (302, b'{"price":1}'), (403, b'{"price":1}'), (500, b'{"price":1}'),
])
def test_no_false_verification_or_redirect(local, status, body):
    hub, wire, response = local
    response.status, response.read.return_value = status, body
    assert not call(hub, "connect_public", SPEC)["ok"]
    assert not hub.services_file.exists() and wire.request.call_count == 1


def test_binding_and_revocation(local):
    hub, wire, _ = local
    assert call(hub, "connect_public", SPEC)["ok"]
    assert not call(hub, "connect_public", {**SPEC, "url": "https://other.example.org"})["ok"]
    for altered in ({}, {"query": {"other": 1}}, {"path": "/x"}, {"method": "POST"}):
        assert not call(hub, "request", altered)["ok"]
    write_private_json(hub.runtime_root / "private/mcp-owner-mandate.json", {**GRANT, "enabled": False})
    assert not call(hub, "request", {"query": SPEC["query"]})["ok"]
    assert wire.request.call_count == 1


@pytest.mark.parametrize("ip", ["127.0.0.1", "169.254.169.254", "10.1.1.1", "224.1.1.1", "::1", "fc00::2", "::ffff:10.0.0.1"])
def test_any_private_dns_record_blocks_entire_read(monkeypatch, ip):
    addresses = [(socket.AF_INET, 1, 6, "", ("8.8.8.8", 443)),
                 (socket.AF_INET6 if ":" in ip else socket.AF_INET, 1, 6, "", (ip, 443))]
    monkeypatch.setattr(socket, "getaddrinfo", Mock(return_value=addresses))
    with pytest.raises(ValueError):
        public._public_address("api.example.org")


def test_pins_checked_address_and_preserves_tls_hostname(monkeypatch):
    host = "api.example.org"
    dns = Mock(return_value=[(socket.AF_INET, 1, 6, "", ("8.8.8.8", 443))])
    from unittest.mock import MagicMock
    raw, tls = MagicMock(), Mock()
    monkeypatch.setattr(socket, "getaddrinfo", dns)
    monkeypatch.setattr(socket, "socket", Mock(return_value=raw))
    monkeypatch.setattr(public.ssl, "create_default_context", Mock(return_value=tls))
    public._PublicConnection(host, 443).connect()
    assert dns.call_count == 1
    raw.__enter__.return_value.connect.assert_called_once_with(("8.8.8.8", 443))
    tls.wrap_socket.assert_called_once_with(raw.__enter__.return_value, server_hostname=host)


def test_no_replacement_or_origin_escape_on_keyed_service(local, monkeypatch):
    hub, wire, _ = local
    hub.save_and_verify_service(service_id=ID, title="Example", service_kind="rest_api",
                                base_url=SPEC["url"], secret="dummy", run_probe=False)
    monkeypatch.setattr(hub, "_http_request", Mock(side_effect=AssertionError("no request")))
    assert not call(hub, "connect_public", SPEC)["ok"]
    assert not call(hub, "request", {"path": "https://market.example.org/v1/currently"})["ok"]
    assert not call(hub, "request", {"path": "https://market.example.org.invalid"})["ok"]
    hub._http_request.assert_not_called()
    wire.request.assert_not_called()


def test_fixed_source_no_query_and_public_list_do_not_use_private_secrets(local, monkeypatch):
    hub, wire, _ = local
    assert call(hub, "connect_public", {"url": SPEC["url"], "expect_keys": ["price"]})["ok"]
    assert call(hub, "request", {})["ok"]
    assert wire.request.call_args.args == ("GET", "/v1/current")
    monkeypatch.setattr(hub.vault, "list_metadata", Mock(side_effect=AssertionError("not a private list")))
    assert call(hub, "list_public", {})["services"][0]["public_query_keys"] == []


def test_pending_owner_confirmation_is_preserved(local):
    hub, wire, _ = local
    write_private_json(hub.pending_file, {"service_id": ID})
    assert not call(hub, "connect_public", SPEC)["ok"]
    assert hub.pending_file.exists() and not hub.services_file.exists()
    wire.request.assert_not_called()


def test_revocation_before_reply_drops_data_and_binding(local):
    hub, _, response = local
    def revoked(*_):
        write_private_json(hub.runtime_root / "private/mcp-owner-mandate.json", {**GRANT, "public_https": False})
        return b'{"price":10}'
    response.read.side_effect = revoked
    result = call(hub, "connect_public", SPEC)
    assert not result["ok"] and "data" not in result and not hub.services_file.exists()


def test_live_mandate_pause_blocks_even_with_enabled_file(local, monkeypatch):
    hub, wire, _ = local
    monkeypatch.setattr(hub, "public_authorize", Mock(side_effect=RuntimeError("paused")))
    assert call(hub, "connect_public", SPEC)["status"] == "public_access_denied"
    wire.request.assert_not_called()


@pytest.mark.parametrize("failure", [{"status": "unavailable"}, {"isError": True}, {"returncode": 2}])
def test_failure_fields_are_checked_before_projection(local, failure):
    hub, _, response = local
    response.read.return_value = json.dumps({"price": 10, **failure}).encode()
    assert not call(hub, "connect_public", SPEC)["ok"]
    assert hub._load_service_cfg(ID) is None


@pytest.mark.parametrize("status, expected", [(401, "needs_credentials"), (403, "public_request_refused")])
def test_forbidden_public_request_does_not_imply_missing_credentials(local, status, expected):
    hub, wire, response = local
    response.status = status
    result = call(hub, "connect_public", SPEC)
    assert not result["ok"] and result["status"] == expected
    assert not hub.services_file.exists() and wire.request.call_count == 1
    response.read.assert_not_called()


@pytest.mark.parametrize("failure", [TimeoutError, PermissionError])
def test_local_transport_failure_does_not_prompt_for_a_secret(local, failure):
    hub, wire, _ = local
    wire.getresponse.side_effect = failure("PRIVATE_DIAGNOSTIC")
    result = call(hub, "connect_public", SPEC)
    assert not result["ok"] and result["status"] == "invalid_public_connection"
    assert "PRIVATE_DIAGNOSTIC" not in str(result) and not hub.services_file.exists()
    wire.close.assert_called_once()


def test_unrequested_public_links_are_discarded_without_contact_or_storage(local):
    hub, wire, response = local
    url = "https://other.example.org/unused"
    response.read.return_value = json.dumps({
        "price": 13, "url": url, "download_url": url, "html_url": url, "git_url": url,
    }).encode()
    result = call(hub, "connect_public", SPEC)
    assert result["data"] == {"price": 13}
    assert url not in str(result) and url not in hub.services_file.read_text()
    assert not call(hub, "connect_public", {**SPEC, "expect_keys": ["download_url"]}, "public_other")["ok"]
    assert wire.request.call_count == 1


@pytest.mark.parametrize("body", [
    b'{"price":7,"url":"https://a.example","url":"https://b.example"}',
    b'{"price":7,"secret_url":"https://a.example"}',
    b'{"price":7,"callback_url":"https://a.example"}',
    b'{"price":7,"download_url":{"password":"x"}}',
    b'{"price":7,"url":"http://a.example"}',
    b'{"price":[{"url":"https://a.example"}]}',
    b'{"price":7,"unselected":[{"token":"x"}]}',
])
def test_link_metadata_exception_never_applies_to_sensitive_or_nested_fields(local, body):
    hub, wire, response = local
    response.read.return_value = body
    assert not call(hub, "connect_public", SPEC)["ok"]
    assert wire.request.call_count == 1 and not hub.services_file.exists()
