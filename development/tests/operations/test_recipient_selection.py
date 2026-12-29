"""Identity resolution with synthetic speakers and a network-free Telegram adapter."""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from eva.application.telegram_ingress import TelegramPrincipalBinding, TelegramPrincipalBindings
from eva.bootstrap.camera_photo_runtime import _deliver_photo_to_verified_telegram
from eva.operations.appliance_setup import ApplianceSetupService


@pytest.mark.parametrize("mid,name,expected", [
    ("family-kim", "Kim", ("household_member", "resident-2")),
    ("owner-a", "Different", ("owner", None)),
    ("owner-fake", "Kim", ("guest", None)),
    ("", "Kim", ("guest", None)),
    ("missing", "Jo", ("guest", None)),
    ("", " jo ", ("household_member", "resident-3")),
    ("blocked", "Jo", ("guest", None)),
    ("", "", ("guest", None)),
])
def test_speaker_uses_unique_active_identity(mid, name, expected, monkeypatch):
    def person(key, label, principal, role="gezin", status="active"):
        return dict(member_id=key, display_name=label, principal_id=principal, role=role, status=status)
    members = [person("owner-a", "Kim", "resident-1", "gezinshoofd"),
               person("family-kim", "Kim", "resident-2"),
               person("family-jo", "Jo", "resident-3"),
               person("blocked", "Other", "resident-4", status="paused")]
    service = object.__new__(ApplianceSetupService)
    monkeypatch.setattr(service, "_read_household_view", lambda: {"members": members})
    match = dict(status="household_voice_candidate", member_id=mid, display_name=name)
    resolve = ApplianceSetupService._resolve_living_turn_audience
    assert resolve(service, match, guest_mode_active=False) == expected
    assert resolve(service, dict(match, matched=False), guest_mode_active=False) == ("guest", None)
    assert resolve(service, match, guest_mode_active=True) == ("guest", None)


@pytest.mark.parametrize("grants,expected", [
    ([(101, "household:kim:old"), (102, "household-member:family-kim")], "102"),
    ([(101, "household:kim:old"), (102, "household:kim:new")], None),
    ([(101, "household-member:family-kim"), (102, "household-member:family-kim")], None),
    ([(101, "household:kim:old"), (102, "household-member:family-kim", "777")], None),
    ([(101, "household:kim:old")], "101"),
    ([(101, "household:another:id")], None),
])
def test_snapshot_recipient_is_unambiguous(monkeypatch, grants, expected):
    pid = "household-member:family-kim"
    def binding(uid, principal, chat=None):
        return TelegramPrincipalBinding(uid, principal, (chat or str(uid),))
    roster = TelegramPrincipalBindings(tuple(binding(*grant) for grant in grants))
    monkeypatch.setenv("EVA_TELEGRAM_BOT_TOKEN_FILE", "fixture")
    monkeypatch.setenv("EVA_TELEGRAM_PRINCIPAL_BINDINGS_FILE", "fixture")
    monkeypatch.setenv("EVA_TELEGRAM_PROACTIVE_CHAT_ID", "890")
    monkeypatch.setattr("eva.adapters.credentials.runtime_files.read_runtime_secret_file", lambda *a, **k: "fixture")
    monkeypatch.setattr("eva.adapters.credentials.telegram_bindings.load_principal_bindings", lambda _: roster)
    api = Mock()
    monkeypatch.setattr("eva.adapters.connectors.telegram.TelegramBotApiAdapter", api)
    send = api.return_value.send_photo_bytes
    send.return_value = "photo"
    result = _deliver_photo_to_verified_telegram(SimpleNamespace(principal_id=pid), meta={},
                                                raw_bytes=b"test", caption="", owner_principal_id=pid)
    if expected:
        assert result == "photo" and send.call_count == 1 and send.call_args.args[0] == expected
    else:
        assert result is None
        api.assert_not_called()
