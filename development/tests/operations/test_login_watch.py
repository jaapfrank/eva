"""Login-bound source checks, using a disposable encrypted vault and offline transports."""

from __future__ import annotations

import json
import socket
import ssl
from threading import Event
from unittest.mock import MagicMock, Mock

import pytest
from tests.operations.test_vault_calendar_read import DAV, ICS, _Clock

from eva.contracts.canonical_json import canonical_sha256
from eva.operations.mcp_plugins import UniversalIntegrationHub, login_watch, vault_protocols
from eva.operations.mcp_plugins.login_proof import LoginProof
from eva.operations.mcp_plugins.login_watch import LoginWatch, validate_selection

SID = "fixture_source"
URL = "https://service.example.test/v1"
SECRET = "synthetic-secret"


@pytest.fixture
def local(tmp_path, monkeypatch):
    monkeypatch.setattr(socket, "getaddrinfo", Mock(side_effect=AssertionError("unexpected network")))
    wire = Mock(return_value=(200, {}, b'{"price":10}'))
    monkeypatch.setattr(UniversalIntegrationHub, "_http_request", wire)
    return UniversalIntegrationHub(tmp_path), wire


def _save(local, kind="rest_api", mode="api_key", url=URL):
    hub, wire = local
    args = {"service_id": SID, "title": "Example", "service_kind": kind, "default_url": url,
            "auth_mode": mode, "instructions_nl": "Gebruik het koppelvak."}
    card = hub.record_connection_request(args)
    proof = LoginProof(hub.services_file)
    pin = proof.pending(args, card, card["request"]["requested_at"])
    if kind == "rest_api":
        wire.side_effect = [wire.return_value, (401, {}, b"")]
    hub.save_and_verify_service(service_id=SID, title="Example", service_kind=kind, base_url=url,
                                auth_mode=mode, username="fixture", secret=SECRET,
                                verify_tls=True, request_id=pin["request_id"])
    assert proof.verified(pin)
    wire.reset_mock(side_effect=True)
    return LoginWatch(hub.services_file), pin


def _change(hub, **changes):
    rows = json.loads(hub.services_file.read_bytes())
    rows["services"][SID].update(changes)
    hub.services_file.write_text(json.dumps(rows))


def _snapshot(hub):
    return {f: (f.stat().st_mtime_ns, f.read_bytes()) for f in hub.mp_dir.rglob("*") if f.is_file()}


def test_read_verified_rest_only_exact_probe_and_no_writes(local, monkeypatch):
    hub, wire = local
    reader, pin = _save(local)
    before = _snapshot(hub)
    monkeypatch.setattr(UniversalIntegrationHub, "execute_service", Mock(side_effect=AssertionError))
    assert reader.observe(SID, "/data/price", pin=pin) == canonical_sha256(10)
    wire.return_value = (200, {}, b'{"price":10,"unused":true}')
    assert reader.observe(SID, "/data/price", pin=pin) == canonical_sha256(10)
    wire.return_value = (200, {}, b'{"price":0,"a/b":[false,7.5]}')
    assert reader.observe(SID, "/data/price", pin=pin) == canonical_sha256(0)
    assert reader.observe(SID, "/data/a~1b/0", pin=pin) == canonical_sha256(False)
    assert reader.observe(SID, "/data/a~1b/1", pin=pin) == canonical_sha256("7.5")
    assert reader.observe(SID, "", pin=pin) == canonical_sha256({"price": 0, "a/b": [False, "7.5"]})
    assert wire.call_count == 6
    for call in wire.call_args_list:
        assert call.args == (URL, "GET", URL)
        assert call.kwargs["body_bytes"] is None
        assert call.kwargs["verify_tls"] is True
        assert call.kwargs["headers"]["X-API-Key"] == SECRET
    assert _snapshot(hub) == before


@pytest.mark.parametrize("response", [
    (302, {}, b'{"price":42}'), (401, {}, b'{"price":42}'), (200, {}, b""),
    (200, {}, b'{"price":7,"price":42}'), (200, {}, b'{"price":7,"truncated":true}'),
    (200, {}, b'{"price":7,"error":"denied"}'), (200, {}, b'{"price":NaN}'),
    (200, {}, b'{"price":null}'), (200, {}, b'{"price":1e999}'),
    (200, {}, b'{"price":7,"status":"failed"}'), (200, {}, b'{"price":7,"ok":false}'),
    (200, {}, b'<html>login</html>'), (200, {}, b'{"price":7}' + b" " * 32_000),
])
def test_failure_never_fabricates_digest(local, response):
    _, wire = local
    reader, pin = _save(local)
    wire.return_value = response
    with pytest.raises(ValueError, match="Login watch unavailable"):
        reader.observe(SID, "/data/price", pin=pin)
    assert wire.call_count == 1


@pytest.mark.parametrize("changes", [
    {"service_kind": "ssh"}, {"service_kind": "vault_only"}, {"service_kind": "smb"},
    {"auth_mode": "public_get"}, {"verified": False}, {"verified": 1}, {"service_id": "other"},
    {"base_url": "https://other.example.test"}, {"base_url": "http://service.example.test"}, {"base_url": "https://user@example.test"},
    {"header_name": "Host"}, {"header_name": "X-Key\r\nUnexpected: 1"},
])
def test_invalid_config_never_contacts_source(local, changes):
    hub, wire = local
    reader, pin = _save(local)
    _change(hub, **changes)
    with pytest.raises(ValueError):
        reader.observe(SID, "", pin=pin)
    wire.assert_not_called()


def test_pointer_cannot_change_endpoint_or_access_metadata(local):
    hub, wire = local
    reader, pin = _save(local)
    for pointer in ("price", "/summary_nl", "/url", "/data/~2", "/data/١", "/data/" + "a" * 256):
        with pytest.raises(ValueError):
            reader.observe(SID, pointer, pin=pin)
    for other in ("", "other", "../fixture_source"):
        with pytest.raises(ValueError):
            reader.observe(other, "", pin=pin)
    hub.pending_file.write_text(json.dumps({"service_id": SID}))
    with pytest.raises(ValueError):
        reader.observe(SID, "", pin=pin)
    wire.assert_not_called()


@pytest.mark.parametrize("missing", ["key", "invalid_mode", "lock", "corrupt", "symlink", "deleted", "rotated"])
def test_damage_does_not_trigger_vault_repair_or_unauthenticated_get(local, missing):
    hub, wire = local
    reader, pin = _save(local)
    if missing == "key":
        hub.vault.key_file.unlink()
    elif missing == "invalid_mode":
        hub.vault.key_file.chmod(0o644)
    elif missing == "lock":
        hub.vault.lock_file.unlink()
    elif missing == "deleted":
        hub.vault.vault_file.unlink()
    elif missing == "rotated":
        hub.vault.store_secret(device_id=SID, credential_kind="api_key", username="fixture",
                               secret_value="replacement", require_tls=True)
    elif missing == "symlink":
        real = hub.vault.key_file.rename(hub.mp_dir / "other.key")
        hub.vault.key_file.symlink_to(real)
    else:
        hub.vault.vault_file.write_bytes(b"{")
    before = _snapshot(hub)
    with pytest.raises(ValueError):
        reader.observe(SID, "", pin=pin)
    wire.assert_not_called()
    assert _snapshot(hub) == before


def test_changed_registration_or_driver_error_with_secret_is_not_a_measurement(local):
    hub, wire = local
    reader, pin = _save(local)

    def swapped(*args, **kwargs):
        _change(hub, base_url="https://other.example.test")
        return 200, {}, b'{"price":3}'

    wire.side_effect = swapped
    with pytest.raises(ValueError):
        reader.observe(SID, "/data/price", pin=pin)
    _change(hub, base_url=URL)
    wire.side_effect = OSError(SECRET)
    with pytest.raises(ValueError) as error:
        reader.observe(SID, "/data/price", pin=pin)
    assert SECRET not in str(error.value)
    assert error.value.__context__ is None
    assert wire.call_count == 2


def test_imaps_only_recent_ids_or_unread_count_with_tls_and_readonly_select(local, monkeypatch):
    hub, wire = local
    factory = MagicMock()
    monkeypatch.setattr(login_watch.imaplib, "IMAP4_SSL", factory)
    client = factory.return_value.__enter__.return_value
    client.select.return_value = ("OK", [])
    client.response.return_value = ("UIDVALIDITY", [b"31"])
    client.uid.return_value = ("OK", [b""])
    reader, pin = _save(local, "email", "imap_password", "imaps://mail.example.test")
    before = _snapshot(hub)
    factory.reset_mock()
    client.uid.return_value = ("OK", [b"1 5 9 10 21 41 45 68 85"])
    expected: list = [{"uid": str(n), "uidvalidity": "31"} for n in (85, 68, 45, 41, 21, 10, 9, 5)]
    assert reader.observe(SID, "", pin=pin) == canonical_sha256(expected)
    assert reader.observe(SID, "/recent_messages/0/uid", pin=pin) == canonical_sha256("85")
    client.uid.return_value = ("OK", [b""])
    assert reader.observe(SID, "/unread_count", pin=pin) == canonical_sha256(0)
    assert [call.args for call in client.uid.call_args_list] == [
        ("search", "ALL"), ("search", "ALL"), ("search", "UNSEEN")]
    client.select.assert_called_with("INBOX", readonly=True)
    tls = factory.call_args.kwargs["ssl_context"]
    assert tls.check_hostname and tls.verify_mode == ssl.CERT_REQUIRED
    _change(hub, base_url="imap://mail.example.test")
    with pytest.raises(ValueError):
        reader.observe(SID, "/unread_count", pin=pin)
    assert factory.call_count == 3
    wire.assert_not_called()
    assert _snapshot(hub).keys() == before.keys()


def test_calendar_only_the_configured_https_source(local, monkeypatch):
    hub, wire = local
    monkeypatch.setattr(vault_protocols, "datetime", _Clock)
    dav = (DAV + "<d:response><d:propstat><d:status>HTTP/1.1 200 OK</d:status><d:prop>"
           f"<c:calendar-data>{ICS.decode()}</c:calendar-data></d:prop>"
           "</d:propstat></d:response></d:multistatus>").encode()
    wire.return_value = (207, {}, dav)
    reader, pin = _save(local, "calendar", "basic_auth")
    before = _snapshot(hub)
    assert reader.observe(SID, "/events/0/uid", pin=pin) == canonical_sha256("fixture-1")
    assert wire.call_args.args == (URL, "REPORT", URL)
    assert wire.call_args.kwargs["verify_tls"] is True
    assert wire.call_args.kwargs["headers"]["Authorization"].startswith("Basic ")
    wire.return_value = (200, {}, b"<html>not an ICS</html>")
    with pytest.raises(ValueError):
        reader.observe(SID, "", pin=pin)
    assert _snapshot(hub) == before


@pytest.mark.parametrize(("kind", "raw", "pointer", "path"), [
    ("unifi_network", b'{"data":[{"name":"fixture"}]}', "/items/0/name", "/proxy/network/api/s/default/stat/health"),
    ("unifi_protect", b'[{"name":"fixture"}]', "/cameras/0/name", "/proxy/protect/integration/v1/cameras"),
])
def test_unifi_only_api_key_summary(local, kind, raw, pointer, path):
    hub, wire = local
    wire.return_value = (200, {}, raw)
    reader, pin = _save(local, kind)
    assert reader.observe(SID, pointer, pin=pin) == canonical_sha256("fixture")
    assert wire.call_args.args == (URL, "GET", path)
    assert wire.call_args.kwargs["verify_tls"] is True
    _change(hub, auth_mode="basic_auth")
    with pytest.raises(ValueError):
        reader.observe(SID, "", pin=pin)
    assert wire.call_count == 1


def test_timeout_limits_concurrent_reads_and_never_queues_more(local, monkeypatch):
    _, wire = local
    reader, pin = _save(local)
    release = Event()
    started = Event()

    def slow(*args, **kwargs):
        started.set()
        release.wait(5)
        return 200, {}, b'{"price":10}'

    wire.side_effect = slow
    monkeypatch.setattr(login_watch, "_TIMEOUT", 0.1)
    try:
        for _ in range(3):
            with pytest.raises(ValueError):
                reader.observe(SID, "", pin=pin)
            assert started.is_set()
        assert wire.call_count == 2
    finally:
        release.set()
        assert login_watch._SLOTS.acquire(timeout=3)
        assert login_watch._SLOTS.acquire(timeout=3)
        login_watch._SLOTS.release()
        login_watch._SLOTS.release()


@pytest.mark.parametrize(("kind", "mode", "pointer"), [
    ("rest_api", "api_key", ""), ("rest_api", "bearer_token", "/data/nested/0/value"),
    ("rest_api", "basic_auth", "/data"), ("email", "imap_password", "/recent_messages/0/uidvalidity"),
    ("email", "imap_password", "/unread_count"), ("calendar", "bearer_token", "/events/29/start_iso"),
    ("calendar", "basic_auth", "/events"), ("unifi_network", "api_key", "/items/0/status"),
    ("unifi_network", "api_key", "/count"), ("unifi_protect", "api_key", "/cameras/0"),
])
def test_valid_selection_before_login(kind, mode, pointer):
    assert validate_selection(kind, mode, pointer) is None


@pytest.mark.parametrize(("kind", "mode", "pointer"), [
    ("rest_api", "public_get", "/data"), ("rest_api", "api_key", "/status"),
    ("rest_api", "api_key", "/data/~2"), ("rest_api", "api_key", "url"),
    ("calendar", "basic_auth", "/events/today"), ("calendar", "basic_auth", "/events/30"),
    ("calendar", "basic_auth", "/events/0/url"), ("calendar", "ics_url", "/events"),
    ("email", "imap_password", "/recent_messages/8"), ("email", "imap_password", "/recent_messages/01"),
    ("email", "imap_password", "/unread_count/0"), ("email", "imap_password", "/recent_messages/0/body"),
    ("unifi_network", "basic_auth", "/items"), ("unifi_protect", "api_key", "/items"),
    ("ssh", "basic_auth", ""), (None, None, None),
])
def test_unsupported_selection_rejected_before_login(kind, mode, pointer):
    with pytest.raises(ValueError):
        validate_selection(kind, mode, pointer)


def test_same_service_reconnected_cannot_replace_the_original_pin(local):
    _, wire = local
    reader, first = _save(local)
    _, current = _save(local)
    for pin in (first, {}, dict(current, service_id="other"), dict(current, request_id="f" * 32),
                dict(current, request_sha256="a" * 64), dict(current, extra="unexpected")):
        with pytest.raises(ValueError):
            reader.observe(SID, "/data/price", pin=pin)
    wire.assert_not_called()
    assert reader.observe(SID, "/data/price", pin=current) == canonical_sha256(10)
