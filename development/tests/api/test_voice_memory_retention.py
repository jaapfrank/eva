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

    def dashboard_retain_voice_utterance(self, text: str, reply: str | None = None) -> bool:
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


def test_runtime_voice_turn_uses_journal_and_normal_retention() -> None:
    from eva.application.conversation import ConversationTurn, GroundedReply
    from eva.bootstrap.runtime import PostgresHindsightMemoryRuntime

    events: list[tuple[str, Any]] = []

    class _Journal:
        def admit(self, turn: ConversationTurn) -> None:
            events.append(("admit", turn))

        def commit_reply(self, turn: ConversationTurn, reply: GroundedReply) -> GroundedReply:
            events.append(("reply", reply))
            return reply

        def load(self, turn: ConversationTurn) -> Any:
            return SimpleNamespace(phase="memory_queued")

    fake = SimpleNamespace(
        _runtime_tenant_id="tenant:t",
        _runtime_installation_id="installation:i",
        _dashboard_owner_principal_id="person:owner",
        _dashboard_principal_binding_id="binding-1",
        _journal=lambda turn: _Journal(),
        after_response=lambda turn, reply: events.append(("after", turn)),
    )
    queued = PostgresHindsightMemoryRuntime.dashboard_retain_voice_utterance(
        cast(Any, fake), "  Ik hou van wandelen in de duinen.  ", "Wat leuk!"
    )
    assert queued is True
    assert [kind for kind, _ in events] == ["admit", "reply", "after"]
    turn = events[0][1]
    assert turn.principal_id == "person:owner"
    assert turn.audience.kind == "private_person"
    assert turn.conversation_id == "dashboard:binding-1"
    assert turn.message_id.startswith("dashboard:")  # erasable via the normal dashboard erase route
    assert turn.text == "Ik hou van wandelen in de duinen."
    assert events[1][1].provider == "live-voice-transcript"
    assert events[1][1].text == "Wat leuk!"


_OWNER_MATCH = {"status": "household_voice_candidate", "member_id": "owner-jaap", "display_name": "Jaap", "similarity_ppm": 820_000}


def _wizard_fake(tmp_path: Any, *, guest: bool, user_text: str, response: bytes = b'{"queued": true}') -> Any:
    import threading

    from eva.operations.appliance_setup import ApplianceSetupService, _write_json_private

    mp_dir = tmp_path / "mp"
    mp_dir.mkdir(parents=True)
    mp_dir.chmod(0o700)
    _write_json_private(
        mp_dir / "stage-recent-turns.json",
        {"contract": "EvaStageRecentTurns/v1", "turns": [
            {"channel": "Live Spraak", "user_text": user_text, "eva_reply": "Leuk!",
             "occurred_at": "2026-12-02T12:00:00Z", "turn_id": "t1"},
        ]},
    )
    calls: list[dict[str, Any]] = []

    def _stream(**kw: Any) -> tuple[int, dict[str, str], bytes]:
        calls.append(kw)
        return 200, {}, response

    fake = SimpleNamespace(
        _load_state=lambda: {"guest_mode_active": guest, "owner": {}},
        _model_providers_dir=lambda: mp_dir,
        _lock=threading.Lock(),
        open_dashboard_stream=_stream,
        core_base_url="http://127.0.0.1:44710",
        calls=calls,
        VOICE_MEMORY_MIN_SIMILARITY_PPM=ApplianceSetupService.VOICE_MEMORY_MIN_SIMILARITY_PPM,
    )
    fake._resolve_living_turn_audience = (
        lambda m, *, guest_mode_active: ApplianceSetupService._resolve_living_turn_audience(
            cast(Any, fake), m, guest_mode_active=guest_mode_active
        )
    )
    return fake


def test_wizard_retains_only_verified_owner_voice_once(tmp_path: Any) -> None:
    import json

    from eva.operations.appliance_setup import ApplianceSetupService

    retain = ApplianceSetupService._retain_voice_turn_now
    text = "Ik ben deze week druk bezig om jou te verbeteren"
    owner = _wizard_fake(tmp_path / "a", guest=False, user_text=text)
    assert retain(owner, turn_id="t1", speaker_match=_OWNER_MATCH) == "queued"
    sent = json.loads(owner.calls[0]["body"])
    assert owner.calls[0]["path"] == "/internal/v1/dashboard/conversation/remember-voice"
    assert sent == {"text": text, "reply": "Leuk!"}
    assert retain(owner, turn_id="t1", speaker_match=_OWNER_MATCH) == "skipped_missing_or_done"
    assert len(owner.calls) == 1


def test_wizard_voice_memory_fails_closed_on_boundaries(tmp_path: Any) -> None:
    from eva.operations.appliance_setup import ApplianceSetupService

    retain = ApplianceSetupService._retain_voice_turn_now
    text = "Ik ben deze week druk bezig om jou te verbeteren"
    cases = [
        (_wizard_fake(tmp_path / "none", guest=False, user_text=text), None, "skipped_unverified"),
        (_wizard_fake(tmp_path / "unknown", guest=False, user_text=text), {"status": "unknown_voice"}, "skipped_unverified"),
        (_wizard_fake(tmp_path / "guest", guest=True, user_text=text), _OWNER_MATCH, "skipped_guest"),
        (
            _wizard_fake(tmp_path / "member", guest=False, user_text=text),
            {"status": "household_voice_candidate", "member_id": "family-kid", "display_name": "Kind", "similarity_ppm": 900_000},
            "skipped_household_member",
        ),
        (_wizard_fake(tmp_path / "trivial", guest=False, user_text="ja hoor"), _OWNER_MATCH, "skipped_trivial"),
        (
            _wizard_fake(tmp_path / "weak", guest=False, user_text=text),
            {**_OWNER_MATCH, "similarity_ppm": 600_000},
            "skipped_low_confidence",
        ),
    ]
    for fake, match, expected in cases:
        if expected == "skipped_household_member":
            fake._read_household_view = lambda: {"members": [{"member_id": "family-kid", "role": "kind"}]}
        assert retain(fake, turn_id="t1", speaker_match=match) == expected
        assert fake.calls == []


def test_wizard_retries_when_core_does_not_admit(tmp_path: Any) -> None:
    from eva.operations.appliance_setup import ApplianceSetupService

    retain = ApplianceSetupService._retain_voice_turn_now
    fake = _wizard_fake(
        tmp_path / "refused", guest=False, user_text="Ik ben deze week druk bezig om jou te verbeteren",
        response=b'{"queued": false}',
    )
    assert retain(fake, turn_id="t1", speaker_match=_OWNER_MATCH) == "not_admitted"
    # Not flagged as stored, so a later attempt may try again
    assert retain(fake, turn_id="t1", speaker_match=_OWNER_MATCH) == "not_admitted"
    assert len(fake.calls) == 2

def test_client_speaker_match_is_scoped_to_the_same_client() -> None:
    import threading
    import time

    from eva.operations.appliance_setup import ApplianceSetupService

    fake = SimpleNamespace(
        _lock=threading.Lock(),
        _live_speaker_by_client={"kiosk_a": (time.monotonic(), dict(_OWNER_MATCH))},
    )
    get = ApplianceSetupService._client_speaker_match
    hit = get(cast(Any, fake), "kiosk_a", max_age_s=90)
    assert hit is not None and hit["member_id"] == "owner-jaap"
    assert get(cast(Any, fake), "kiosk_b", max_age_s=90) is None
    assert get(cast(Any, fake), None, max_age_s=90) is None
    fake._live_speaker_by_client["kiosk_a"] = (time.monotonic() - 120, dict(_OWNER_MATCH))
    assert get(cast(Any, fake), "kiosk_a", max_age_s=90) is None


def test_wall_dashboard_syncs_live_voice_turns_to_memory() -> None:
    from eva.adapters.api.wall_dashboard_html import WALL_DASHBOARD_HTML

    assert "/internal/v1/appliance/living/memory-sync" in WALL_DASHBOARD_HTML
    assert "function syncWallSpokenTurnMemory(" in WALL_DASHBOARD_HTML
    assert "client_id: wallClientId" in WALL_DASHBOARD_HTML


def test_reality_check_does_not_double_count_postgres_backends(monkeypatch: Any) -> None:
    from tools import check_live_eva_reality as probe

    ps_fake = "\n".join([
        "  PID %CPU    RSS COMMAND",
        " 1001  0.5 1048576 /app/api/.venv/bin/python /app/api/.venv/bin/hindsight-api",
        " 1002  0.1  204800 postgres: postgres eva2 172.18.0.1(47308) idle",
        " 1003  0.1  204800 postgres: postgres eva2 172.18.0.1(47309) idle",
        " 1004  0.1  204800 postgres: postgres eva2 172.18.0.1(47310) idle",
    ])
    docker_fake = "eva2-local-postgres 200MiB / 31.08GiB"

    def _fake_run(cmd: list[str], *, timeout: float = 8.0) -> tuple[int, str, str]:
        if cmd[0] == "ps":
            return 0, ps_fake, ""
        if cmd[0] == "docker":
            return 0, docker_fake, ""
        return 1, "", ""

    monkeypatch.setattr(probe, "_run", _fake_run)
    res = probe.check_resources_idle_budget(max_total_rss_mb=2600)
    assert res["ok"] is True
    # 1024 MB hindsight + 200 MB docker postgres = 1224 MB (NOT +600 MB from 3 idle postgres backends!)
    assert res["metrics"]["total_rss_mb"] == 1224.0
    assert res["metrics"]["process_count"] == 1
