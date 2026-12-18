"""An existing, working route survives registry loss without reopening login or replaying writes."""
import json

import pytest

from eva.operations.mcp_plugins import UniversalIntegrationHub
from eva.operations.mcp_plugins.personal_source_read import read_personal_source


@pytest.fixture
def connected(tmp_path, monkeypatch):
    hub = UniversalIntegrationHub(tmp_path / "home")
    monkeypatch.setattr(hub, "_exec_email", lambda sid, cfg, op, args: {
        "ok": True, "recent_messages": [], "summary_nl": "private text", "op": op,
    })
    hub.save_and_verify_service(service_id="account", title="Mail", service_kind="email",
                                base_url="imaps://test.invalid:993", auth_mode="imap_password",
                                username="owner", secret="test-password", verify_tls=True)
    backup = hub.mp_dir / "vault-verified-routes.json"
    assert not backup.stat().st_mode & 0o077
    assert all(value not in backup.read_text() for value in ("owner", "test-password", "private text", "login_proof"))
    return hub


def test_recovers_on_original_read_and_keeps_other_services(connected):
    hub = connected
    other = {"title": "other", "service_kind": "vault_only"}
    hub.services_file.write_text(json.dumps({"services": {"other": other}}))
    result = read_personal_source(hub, {"kind": "email", "limit": 1})
    assert result["ok"] and result["op"] == "inbox_summary"
    assert json.loads(hub.services_file.read_text())["services"]["other"] == other
    hub.services_file.unlink()
    assert hub.execute_service("account", "inbox_summary", {})["ok"]
    assert not hub.pending_file.exists()


def test_non_mail_recovery_is_also_automatic(connected, monkeypatch):
    hub = connected
    monkeypatch.setattr(hub, "_exec_calendar", lambda *args: {"ok": True, "events": []})
    hub.save_and_verify_service(service_id="dates", title="Calendar", service_kind="calendar",
                                base_url="https://test.invalid/dates", auth_mode="bearer_token",
                                secret="test-password", verify_tls=True)
    hub.services_file.unlink()
    assert {s["service_id"] for s in hub.list_services()} == {"dates", "account"}
    assert read_personal_source(hub, {"kind": "calendar", "limit": 2})["ok"]


@pytest.mark.parametrize("event", ["rotate", "remove", "pending", "edited", "corrupt", "unverified"])
def test_no_blind_recovery_or_overwrite(connected, event):
    hub = connected
    saved = hub.mp_dir / "vault-verified-routes.json"
    hub.services_file.unlink()
    if event == "rotate":
        hub.vault.store_secret(device_id="account", credential_kind="imap_password",
                               username="owner", secret_value="new", require_tls=True)
    if event == "remove":
        hub.remove_service("account")
    if event == "pending":
        hub.pending_file.write_text(json.dumps({"service_id": "account"}))
    if event == "edited":
        saved.write_text(saved.read_text().replace("test.invalid", "changed.invalid"))
    if event == "corrupt":
        hub.services_file.write_text("{")
    if event == "unverified":
        hub.services_file.write_text('{"services":{"account":{"verified":false}}}')
    before = hub.services_file.read_bytes() if hub.services_file.exists() else None
    assert not read_personal_source(hub, {"kind": "email", "limit": 1})["ok"]
    assert (hub.services_file.read_bytes() if hub.services_file.exists() else None) == before
    if event == "pending":
        hub.pending_file.unlink()
        assert read_personal_source(hub, {"kind": "email", "limit": 1})["ok"]


def test_two_listings_cannot_approve_a_rotated_password(connected):
    hub = connected
    hub.vault.store_secret(device_id="account", credential_kind="imap_password",
                           username="owner", secret_value="new", require_tls=True)
    hub.list_services()
    hub.list_services()
    hub.services_file.unlink()
    assert not read_personal_source(hub, {"kind": "email", "limit": 1})["ok"]
