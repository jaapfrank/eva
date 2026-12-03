"""Owner live-voice utterances reach long-term memory through the existing Core outbox, within person boundaries."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast

from fastapi.testclient import TestClient

from eva.adapters.api.app import RuntimeHealth, create_app

TOKEN = "t" * 32
URL = "/internal/v1/dashboard/conversation/remember-voice"
HEADERS = {"authorization": "Bearer " + TOKEN}


class _VoiceRuntime:
    def __init__(self) -> None:
        self.retained: list[str] = []

    def health(self) -> RuntimeHealth:
        return RuntimeHealth(ready=True, database="ok", memory_projection="ok", detail="", model_provider="ok")

    def dashboard_retain_voice_utterance(self, text: str) -> bool:
        if not text.strip():
            raise ValueError("empty")
        self.retained.append(text)
        return True


def test_remember_voice_endpoint_is_owner_gated_and_strict() -> None:
    runtime = _VoiceRuntime()
    client = TestClient(create_app(cast(Any, runtime), dashboard_access_token=TOKEN))
    assert client.post(URL, json={"text": "Ik werk graag 's avonds aan Eva."}).status_code == 401
    assert client.post(URL, json={"text": "x", "principal_id": "other"}, headers=HEADERS).status_code == 422
    assert client.post(URL, json={"text": 5}, headers=HEADERS).status_code == 422
    assert client.post(URL, json={"text": "/kluis cam1 geheim123"}, headers=HEADERS).status_code == 422
    assert runtime.retained == []
    ok = client.post(URL, json={"text": "Ik werk graag 's avonds aan Eva."}, headers=HEADERS)
    assert ok.status_code == 200
    assert ok.headers["cache-control"] == "no-store"
    assert ok.json() == {"contract": "EvaVoiceMemoryQueued/v1", "queued": True}
    assert runtime.retained == ["Ik werk graag 's avonds aan Eva."]


def test_remember_voice_endpoint_reports_missing_runtime_support() -> None:
    class Bare:
        def health(self) -> RuntimeHealth:
            return _VoiceRuntime().health()

    client = TestClient(create_app(cast(Any, Bare()), dashboard_access_token=TOKEN))
    assert client.post(URL, json={"text": "Hallo daar Eva hoe gaat het"}, headers=HEADERS).status_code == 503


def test_runtime_voice_document_is_owner_private_direct_testimony() -> None:
    from eva.bootstrap.runtime import PostgresHindsightMemoryRuntime

    submitted: list[Any] = []
    fake = SimpleNamespace(
        _runtime_tenant_id="tenant:t",
        _runtime_installation_id="installation:i",
        _dashboard_owner_principal_id="person:owner",
        _dashboard_principal_binding_id="binding-1",
        _cold_path=SimpleNamespace(
            submit=lambda doc: submitted.append(doc) or SimpleNamespace(admitted=True)
        ),
    )
    queued = PostgresHindsightMemoryRuntime.dashboard_retain_voice_utterance(cast(Any, fake), "  Ik hou van wandelen in de duinen.  ")
    assert queued is True
    doc = submitted[0]
    assert doc.principal_id == "person:owner"
    assert doc.audience.kind == "private_person"
    assert doc.trust == "direct_user"
    assert doc.retention_mode == "dream"
    assert doc.conversation_id == "dashboard:binding-1"
    assert doc.document_id == f"{doc.conversation_id}:exchange:{doc.source_ref}"
    assert doc.content == "Gebruiker (directe bron, live spraak): Ik hou van wandelen in de duinen."


def _wizard_fake(tmp_path: Any, *, guest: bool, user_text: str) -> Any:
    import threading

    mp_dir = tmp_path / "mp"
    mp_dir.mkdir(parents=True)
    from eva.operations.appliance_setup import _write_json_private

    mp_dir.chmod(0o700)
    _write_json_private(
        mp_dir / "stage-recent-turns.json",
        {"contract": "EvaStageRecentTurns/v1", "turns": [
            {"channel": "Live Spraak", "user_text": user_text, "eva_reply": "Leuk!", "occurred_at": "2026-12-02T12:00:00Z"},
        ]},
    )
    calls: list[dict[str, Any]] = []

    def _stream(**kw: Any) -> tuple[int, dict[str, str], bytes]:
        calls.append(kw)
        return 200, {}, b"{}"

    from eva.operations.appliance_setup import ApplianceSetupService

    fake = SimpleNamespace(
        _load_state=lambda: {"guest_mode_active": guest, "owner": {}},
        _model_providers_dir=lambda: mp_dir,
        _lock=threading.Lock(),
        open_dashboard_stream=_stream,
        core_base_url="http://127.0.0.1:44710",
        calls=calls,
        mp_dir=mp_dir,
    )
    fake._resolve_living_turn_audience = (
        lambda m, *, guest_mode_active: ApplianceSetupService._resolve_living_turn_audience(
            cast(Any, fake), m, guest_mode_active=guest_mode_active
        )
    )
    return fake


def test_wizard_retains_owner_voice_once_and_respects_boundaries(tmp_path: Any) -> None:
    import json

    from eva.operations.appliance_setup import ApplianceSetupService

    retain = ApplianceSetupService._retain_voice_turn_now
    owner = _wizard_fake(tmp_path / "a", guest=False, user_text="Ik ben deze week druk bezig om jou te verbeteren")
    assert retain(owner, occurred_at="2026-12-02T12:00:00Z", speaker_match=None) == "queued"
    assert owner.calls[0]["path"] == "/internal/v1/dashboard/conversation/remember-voice"
    assert json.loads(owner.calls[0]["body"])["text"].startswith("Ik ben deze week")
    # Second attempt for the same turn is a no-op (stored once)
    assert retain(owner, occurred_at="2026-12-02T12:00:00Z", speaker_match=None) == "skipped_missing_or_done"
    assert len(owner.calls) == 1

    guest = _wizard_fake(tmp_path / "b", guest=True, user_text="Ik ben deze week druk bezig om jou te verbeteren")
    assert retain(guest, occurred_at="2026-12-02T12:00:00Z", speaker_match=None) == "skipped_guest"
    unknown = _wizard_fake(tmp_path / "c", guest=False, user_text="Ik ben deze week druk bezig om jou te verbeteren")
    assert retain(unknown, occurred_at="2026-12-02T12:00:00Z", speaker_match={"status": "unknown_voice"}) == "skipped_guest"
    trivial = _wizard_fake(tmp_path / "d", guest=False, user_text="ja hoor")
    assert retain(trivial, occurred_at="2026-12-02T12:00:00Z", speaker_match=None) == "skipped_trivial"
    assert guest.calls == unknown.calls == trivial.calls == []
