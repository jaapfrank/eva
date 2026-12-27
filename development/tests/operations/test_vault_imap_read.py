from __future__ import annotations

from email.message import EmailMessage
import json

import pytest

from eva.operations.mcp_plugins import UniversalIntegrationHub, vault_protocols
from eva.operations.mcp_plugins.personal_source_read import read_personal_source


class _Vault(vault_protocols.VaultProtocolsMixin):
    def __init__(self) -> None:
        self._get_credentials = lambda _sid: ("user", "fake")


class _Imap:
    def __init__(self, raw: bytes) -> None:
        self.raw = raw
        self.uidvalidity = b"28"
        self.returned_uid = b"71"
        self.calls: list[tuple[object, ...]] = []
        self.failure = False
        self.size_extra = 0

    def __enter__(self) -> _Imap:
        return self

    def __exit__(self, *_: object) -> None:
        pass

    def login(self, account: str, password: str) -> tuple[str, list[bytes]]:
        self.calls.append(("login",))
        return "OK", []

    def select(self, folder: str, *, readonly: bool) -> tuple[str, list[bytes]]:
        self.calls.append(("select", folder, readonly))
        return "OK", [b"1"]

    def response(self, code: str) -> tuple[str, list[bytes]]:
        assert code == "UIDVALIDITY"
        return code, [self.uidvalidity]

    def uid(self, operation: str, *args: object) -> tuple[str, list[object]]:
        self.calls.append((operation, *args))
        if self.failure:
            return "NO", [None]
        if operation == "search":
            return "OK", [b"71"]
        if args[1] == "(UID BODY.PEEK[HEADER.FIELDS (FROM SUBJECT DATE)])":
            return "OK", [(b"1 (UID 71 BODY[HEADER.FIELDS (FROM SUBJECT DATE)] {48}",
                           b"From: Sender <sender@example.test>\r\nSubject: Topic\r\n\r\n"), b")"]
        assert args == ("71", "(UID RFC822.SIZE BODY.PEEK[]<0.65536>)")
        return "OK", [(b"1 (BODY[]<0> {88}", self.raw),
                      b" UID " + self.returned_uid + b" RFC822.SIZE " + str(len(self.raw) + self.size_extra).encode() + b")"]


def _mailbox(monkeypatch: pytest.MonkeyPatch, raw: bytes) -> tuple[_Vault, _Imap]:
    imap = _Imap(raw)
    monkeypatch.setattr(vault_protocols.imaplib, "IMAP4_SSL", lambda *_, **__: imap)
    return _Vault(), imap


def _read(vault: _Vault, operation: str, args: dict[str, object] | None = None) -> dict[str, object]:
    return vault._exec_email("personal", {"base_url": "imaps://mail.example.test"}, operation, args or {})


class _FolderImap(_Imap):
    folders = [rb'(\HasNoChildren \Sent) "/" "[Gmail]/Verzonden items"']

    def list(self) -> tuple[str, list[bytes]]:
        return "OK", self.folders


@pytest.mark.parametrize("folder", ["sent", "inbox"])
def test_full_latest_message_in_correct_folder(monkeypatch, folder):
    msg = EmailMessage()
    msg["From"] = "Example <sender@example.test>"
    msg["To"] = "Reader <reader@example.test>"
    msg.set_content("a" * 9950 + " end")
    imap = _FolderImap(msg.as_bytes())
    monkeypatch.setattr(vault_protocols.imaplib, "IMAP4_SSL", lambda *_, **__: imap)
    out = _read(_Vault(), "read_latest", {"folder": folder})
    expected = '"[Gmail]/Verzonden items"' if folder == "sent" else "INBOX"
    assert imap.calls[1:3] == [("select", expected, True), ("search", "ALL")]
    assert out["folder"] == folder and isinstance(out["body_text"], str) and out["body_text"].endswith(" end")
    assert "uid" not in out and "uidvalidity" not in out
    assert out["body_truncated"] is False
    assert "BODY.PEEK" in str(imap.calls[-1])


@pytest.mark.parametrize("folders", [
    [], [rb'(\Noselect \Sent) "/" "Bad"'], [b'(\\Sent) "/" "bad"\r\nEXPUNGE'],
    [rb'(\Sent) "/" "One"', rb'(\Sent) "/" "Two"'],
])
def test_sent_never_guesses_or_falls_back_to_inbox(monkeypatch, folders):
    imap = _FolderImap(b"wrong")
    imap.folders = folders
    monkeypatch.setattr(vault_protocols.imaplib, "IMAP4_SSL", lambda *_, **__: imap)
    with pytest.raises(ValueError):
        _read(_Vault(), "read_latest", {"folder": "sent"})
    assert imap.calls == [("login",)]


def test_sent_rejects_unscoped_or_invalid_folder():
    for params in ({}, {"folder": "unknown"}, {"folder": "sent", "uid": "10"}):
        with pytest.raises(ValueError):
            _read(_Vault(), "read_latest", dict(params))


def test_mail_summary_returns_reference_and_fetch_returns_exact_body(monkeypatch: pytest.MonkeyPatch) -> None:
    msg = EmailMessage()
    msg["From"] = "Example user <user@example.test>"
    msg["Subject"] = "Topic"
    msg.set_content("The attachment is not part of this message body.")
    msg.add_attachment(b"do_not_return_this", maintype="text", subtype="plain", filename="private.txt")
    vault, imap = _mailbox(monkeypatch, msg.as_bytes())
    summary = _read(vault, "inbox_summary")
    assert summary["recent_messages"] == [{"uid": "71", "uidvalidity": "28", "unread": True,
                                           "from": "Sender <sender@example.test>", "subject": "Topic"}]
    body = _read(vault, "read_message", {"uid": "71", "uidvalidity": "28"})
    assert body["body_text"] == "The attachment is not part of this message body."
    assert body["body_truncated"] is False
    assert imap.calls[-2:] == [("select", "INBOX", True), ("fetch", "71", "(UID RFC822.SIZE BODY.PEEK[]<0.65536>)")]


def test_mail_read_checks_uidvalidity_and_does_not_read_another_message(monkeypatch: pytest.MonkeyPatch) -> None:
    vault, imap = _mailbox(monkeypatch, b"Subject: Topic\r\n\r\nExample.")
    with pytest.raises(ValueError, match="gewijzigd"):
        _read(vault, "read_message", {"uid": "71", "uidvalidity": "27"})
    assert not any(call[0] == "fetch" for call in imap.calls)
    imap.returned_uid = b"72"
    with pytest.raises(ValueError, match="precieze bericht"):
        _read(vault, "read_message", {"uid": "71", "uidvalidity": "28"})


def test_mail_html_has_no_active_content_and_reports_bounded_result(monkeypatch: pytest.MonkeyPatch) -> None:
    msg = EmailMessage()
    msg.set_content("<html><head><title>Hidden</title></head><body><p>First &amp; second</p>"
                    "<script>hidden secret</script><img src='https://invalid.test/no'></body></html>", subtype="html")
    vault, imap = _mailbox(monkeypatch, msg.as_bytes())
    imap.size_extra = 5000
    body = _read(vault, "read_message", {"uid": "71", "uidvalidity": "28"})
    assert body["body_text"] == "First & second"
    assert body["body_truncated"] is True


def test_mail_search_passes_bounded_quoted_subject_and_failure_does_not_list_inbox(monkeypatch: pytest.MonkeyPatch) -> None:
    vault, imap = _mailbox(monkeypatch, b"")
    out = _read(vault, "search", {"query": 'a "b"'})
    assert out["ok"] is True
    assert ("search", b"CHARSET", b"UTF-8", b"SUBJECT", b'"a \\"b\\""') in imap.calls
    with pytest.raises(ValueError, match="Onbekende e-mailactie"):
        _read(vault, "unrecognized")
    imap.calls.clear()
    with pytest.raises(ValueError, match="concrete zoekterm"):
        _read(vault, "search", {"query": "not allowed\r\n"})
    assert imap.calls == []
    imap.failure = True
    with pytest.raises(ValueError, match="Zoeken in de mailbox"):
        _read(vault, "search", {"query": "Topic"})


def test_summary_fetches_only_the_number_of_latest_headers_requested(monkeypatch: pytest.MonkeyPatch) -> None:
    vault, imap = _mailbox(monkeypatch, b"")
    original = imap.uid
    def uid_with_history(operation: str, *args: object):
        if (operation, *args) == ("search", "ALL"):
            return ("OK", [b"40 50 60 71"])
        return original(operation, *args)

    monkeypatch.setattr(imap, "uid", uid_with_history)
    recent = _read(vault, "inbox_summary", {"limit": 1})["recent_messages"]
    assert isinstance(recent, list) and [row["uid"] for row in recent] == ["71"]
    assert [call[1] for call in imap.calls if call[0] == "fetch"] == ["71"]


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
