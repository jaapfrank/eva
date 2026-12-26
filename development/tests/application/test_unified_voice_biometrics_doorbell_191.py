"""End-to-end tests for #77 + #191: €0 audio cost-lock, loudness/TTS fallback, F0 + Sherpa speaker guard, ArcFace enrollment & Doorbell/Courier reflex."""

from __future__ import annotations

from datetime import UTC, datetime
import io
import json
import math
from pathlib import Path
import stat
import struct
import time
from typing import Any
import wave

import pytest

from eva.adapters.connectors.home_assistant_camera import CameraSnapshot
from eva.adapters.connectors.home_assistant_events import HomeAssistantEventStream
from eva.adapters.connectors.local_face_identity import read_enrolled_profiles
from eva.application.biometric_presence import BiometricPresenceFusion
from eva.application.household_head_settings import HouseholdHeadSettings
from eva.operations import appliance_realtime_voice
from eva.operations.appliance_setup import ApplianceSetupService
from eva.operations.doorbell_reflex import (
    DoorbellReflexController,
    read_doorbell_tts_clip,
    stage_doorbell_tts_clip,
)
from eva.operations.local_face_enrollment import LocalFaceEnrollmentStore
from eva.operations.sherpa_speaker_bridge import (
    normalize_pcm16_loudness,
    normalize_wav_bytes_loudness,
    synthesize_ha_local_tts_fallback,
)


def _synth_voice_pcm16(
    *,
    f0_hz: float,
    formants_hz: tuple[float, float, float],
    amplitude: float = 9500.0,
    duration_s: float = 0.85,
    sample_rate: int = 16000,
) -> bytes:
    n_samples = int(sample_rate * duration_s)
    samples: list[int] = []
    for n in range(n_samples):
        t = n / float(sample_rate)
        inst_f0 = f0_hz * (1.0 + 0.015 * math.sin(2.0 * math.pi * 5.2 * t))
        val = 0.0
        for h in range(1, 22):
            freq = h * inst_f0
            if freq >= 7500.0:
                break
            env = sum(
                math.exp(-0.5 * ((freq - fmt) / (110.0 + 0.08 * fmt)) ** 2)
                for fmt in formants_hz
            )
            val += (env / (1.0 + 0.12 * h)) * math.sin(2.0 * math.pi * freq * t + 0.3 * h)
        s = int(max(-32000.0, min(32000.0, val * amplitude * 0.42)))
        samples.append(s)
    return struct.pack(f"<{len(samples)}h", *samples)


def _unit_vec512(idx: int) -> tuple[float, ...]:
    vals = [0.0] * 512
    vals[idx % 512] = 1.0
    return tuple(vals)


def test_f0_pitch_guard_blocks_male_visitor_when_only_female_resident_enrolled(tmp_path: Path) -> None:
    """Regression (#191): A male visitor must NEVER match an enrolled female family member even with 1 profile & identical formants."""
    hh = HouseholdHeadSettings(tmp_path)
    fusion = BiometricPresenceFusion(tmp_path, hh)

    # Enroll ONLY female family member (f0=218 Hz), leaving owner unenrolled!
    shared_formants = (580.0, 1750.0, 2750.0)
    female_enroll = _synth_voice_pcm16(f0_hz=218.0, formants_hz=shared_formants)
    fusion.speaker.enroll_pcm(member_id="family-lola", pcm_bytes=female_enroll)

    # Male visitor with IDENTICAL vocal-tract formants (worst-case MFCC overlap!) but male pitch (112 Hz & 130 Hz)
    for male_f0 in (108.0, 128.0):
        male_visitor = _synth_voice_pcm16(f0_hz=male_f0, formants_hz=shared_formants)
        res = fusion.observe_voice_pcm(male_visitor)
        assert res["status"] == "unknown_voice"
        assert res.get("reason") == "f0_pitch_mismatch"
        assert fusion.is_privacy_shield_active()[0] is True

    # Female family member speaking naturally slightly higher (226 Hz) still matches cleanly
    female_live = _synth_voice_pcm16(f0_hz=226.0, formants_hz=shared_formants, amplitude=5200.0)
    res_ok = fusion.speaker.match_pcm(female_live)
    assert res_ok["status"] == "household_voice_candidate"
    assert res_ok["member_id"] == "family-lola"


def test_sherpa_512d_and_256d_neural_embeddings_supported(tmp_path: Path) -> None:
    hh = HouseholdHeadSettings(tmp_path)
    fusion = BiometricPresenceFusion(tmp_path, hh)

    v512_a = [math.cos(i * 0.11) for i in range(512)]
    v512_b = [math.sin(i * 0.23 + 0.7) for i in range(512)]
    fusion.speaker.enroll_embedding(member_id="owner-jaap", embedding=v512_a)
    fusion.speaker.enroll_embedding(member_id="family-lola", embedding=v512_b)

    hit = fusion.speaker.match_embedding(v512_a)
    assert hit["status"] == "household_voice_candidate"
    assert hit["member_id"] == "owner-jaap"
    assert hit["space"] == "sherpa512"

    v256 = [math.cos(i * 0.19) for i in range(256)]
    fusion.speaker.enroll_embedding(member_id="family-lola", embedding=v256)
    hit256 = fusion.speaker.match_embedding(v256)
    assert hit256["status"] == "household_voice_candidate"
    assert hit256["member_id"] == "family-lola"
    assert hit256["space"] == "sherpa256"


def test_paid_audio_api_key_locked_by_default_until_explicit_owner_opt_in(tmp_path: Path) -> None:
    """Regression (#77): Text model keys or leftover vault slots never trigger paid STT/TTS/WebRTC unless opted in."""
    svc = ApplianceSetupService(
        workspace=tmp_path / "workspace",
        runtime_root=tmp_path / "rt",
        repo_root=Path(__file__).resolve().parents[3],
        codex_auth_file=tmp_path / "codex" / "auth.json",
        dry_run_apply=True,
        http_get_json=lambda _url: (0, None),
    )
    # Seed a vault entry directly without owner opt-in flag
    svc._integration_hub().save_and_verify_service(
        service_id="openai_realtime",
        title="OpenAI Realtime",
        service_kind="openai_realtime",
        base_url="https://api.openai.com",
        auth_mode="api_key",
        secret="sk-test-synthetic-not-real-0000",
        run_probe=False,
    )
    assert svc._find_realtime_api_key("openai") is None

    # Explicit save with api_key opts in; explicit allow_paid_audio_api=False locks it back out
    svc.save_realtime_voice_preference(
        {"model": "gpt-realtime-2.1", "voice": "juniper", "api_key": "sk-test-synthetic-not-real-1111"}
    )
    assert svc._find_realtime_api_key("openai") == "sk-test-synthetic-not-real-1111"

    svc.save_realtime_voice_preference(
        {"model": "gpt-realtime-2.1", "voice": "juniper", "allow_paid_audio_api": False}
    )
    assert svc._find_realtime_api_key("openai") is None


def test_wav_loudness_normalization_and_offline_ha_piper_tts_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    quiet_pcm = _synth_voice_pcm16(f0_hz=180.0, formants_hz=(500.0, 1500.0, 2500.0), amplitude=1100.0, duration_s=0.4)
    boosted_pcm = normalize_pcm16_loudness(quiet_pcm)
    q_samples = struct.unpack(f"<{len(quiet_pcm)//2}h", quiet_pcm)
    b_samples = struct.unpack(f"<{len(boosted_pcm)//2}h", boosted_pcm)
    assert max(abs(x) for x in b_samples) > max(abs(x) for x in q_samples) * 2.0
    assert max(abs(x) for x in b_samples) <= 29500

    wav_io = io.BytesIO()
    with wave.open(wav_io, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(quiet_pcm)
    raw_wav = wav_io.getvalue()
    norm_wav = normalize_wav_bytes_loudness(raw_wav)
    assert norm_wav[:4] == b"RIFF" and len(norm_wav) == len(raw_wav)

    # Simulate offline `edge_tts` + local HA `tts.piper` fallback AND block SSRF / scheme-relative paths
    requested_paths: list[str] = []

    def _fake_ha_http(url: str, tok: str, method: str, path: str, **kwargs: Any) -> tuple[int, dict[str, str], bytes]:
        requested_paths.append(path)
        if path == "/api/tts_get_url":
            engine = (kwargs.get("body") or {}).get("engine_id") or (kwargs.get("body") or {}).get("platform")
            if engine == "tts.piper":
                return 200, {"content-type": "application/json"}, json.dumps({"url": "https://evil.example//evil.example/steal.wav"}).encode()
            if engine == "piper":
                return 200, {"content-type": "application/json"}, json.dumps({"path": "//evil.example/steal.wav"}).encode()
            return 200, {"content-type": "application/json"}, json.dumps({"path": "/api/tts_proxy/clip_nl.wav"}).encode()
        if path == "/api/tts_proxy/clip_nl.wav":
            return 200, {"content-type": "audio/wav"}, raw_wav
        return 404, {}, b""

    monkeypatch.setattr("eva.operations.sherpa_speaker_bridge.ha_http_request", _fake_ha_http)
    fb = synthesize_ha_local_tts_fallback("Welkom thuis!", ha_url="http://ha.local:8123", ha_token="tok")
    assert fb is not None
    assert fb[1] == "audio/wav" and len(fb[0]) == len(raw_wav)
    assert not any("evil.example" in p for p in requested_paths)

    # Verify synthesize_neural_dutch_mp3 seamlessly falls back when edge_tts fails
    monkeypatch.setenv("EVA_HOME_ASSISTANT_URL", "http://ha.local:8123")
    appliance_realtime_voice._NEURAL_TTS_CACHE.clear()
    monkeypatch.setattr(
        "eva.operations.sherpa_speaker_bridge.synthesize_ha_local_tts_fallback",
        lambda text, language="nl-NL": (norm_wav, "audio/wav"),
    )
    import builtins

    real_import = builtins.__import__

    def _block_edge_tts(name: str, *args: Any, **kwargs: Any) -> Any:
        if name == "edge_tts":
            raise ImportError("offline simulated")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", _block_edge_tts)
    res_tts = appliance_realtime_voice.synthesize_neural_dutch_mp3("Test offline stem van Eva.")
    assert res_tts is not None
    assert res_tts[1] == "audio/wav"


def test_local_face_enrollment_store_0600_and_arcface_reader_compatibility(tmp_path: Path) -> None:
    hh = HouseholdHeadSettings(tmp_path)
    hh.update_member_or_invite(action="upsert_member", target="guest-temp", role="gast", display_name="Gast")
    store = LocalFaceEnrollmentStore(tmp_path, household_settings=hh)

    with pytest.raises(PermissionError):
        store.enroll_embedding(person_or_member_id="Gast", embedding=_unit_vec512(9))
    with pytest.raises(PermissionError):
        store.enroll_embedding(person_or_member_id="Nieuwe Gast", embedding=_unit_vec512(9), default_role="gast")

    r_owner = store.enroll_embedding(person_or_member_id="owner-jaap", embedding=_unit_vec512(0), quality=0.92)
    r_friend = store.enroll_embedding(person_or_member_id="Tante Els", embedding=_unit_vec512(1), quality=0.88, default_role="familie_extern")
    assert r_owner["role"] == "gezinshoofd"
    assert r_friend["role"] == "familie_extern"
    if hasattr(stat, "S_IMODE") and store.db_path.exists():
        # Verify read_enrolled_profiles in local_face_identity.py reads faces.db cleanly
        profiles, rev = read_enrolled_profiles(store.db_path)
        assert len(profiles) == 2 and len(rev) == 64

    matched = store.match_detections(
        [
            {"bbox": [20, 20, 120, 140], "oppervlak": 12000, "det_score": 0.95, "embedding": list(_unit_vec512(1))},
            {"bbox": [200, 20, 300, 140], "oppervlak": 12000, "det_score": 0.91, "embedding": list(_unit_vec512(77))},
        ]
    )
    assert matched[0]["status"] == "known_candidate"
    assert matched[0]["person_label"] == "Tante Els"
    assert matched[0]["role"] == "familie_extern"
    assert matched[1]["status"] == "unknown"

    assert store.delete_person_faces("Tante Els") == 1
    profiles_after, _ = read_enrolled_profiles(store.db_path)
    assert [p.person_label for p in profiles_after] == ["Jaap"]
    # Verify hard DELETE erased deleted vector from SQLite table and 0o600 permissions hold on WAL/SHM
    import sqlite3

    with sqlite3.connect(store.db_path) as conn:
        rem_rows = conn.execute("SELECT person FROM faces").fetchall()
    assert [r[0] for r in rem_rows] == ["Jaap"]
    for suffix in ("", "-wal", "-shm"):
        cand_db = Path(f"{store.db_path}{suffix}")
        if cand_db.is_file():
            assert stat.S_IMODE(cand_db.stat().st_mode) == 0o600


def test_ha_event_stream_accepts_first_fire_event_domain_without_old_state() -> None:
    stream = HomeAssistantEventStream(
        base_url="http://127.0.0.1:8123",
        token="synthetic-token",
        admitted_domains=("binary_sensor", "event"),
    )
    frame = json.dumps(
        {
            "id": 1,
            "type": "event",
            "event": {
                "time_fired": "2026-12-07T10:00:00+00:00",
                "data": {
                    "entity_id": "event.g4_doorbell_pro_poe_doorbell",
                    "old_state": None,
                    "new_state": {
                        "state": "2026-12-07T10:00:00.123+00:00",
                        "attributes": {"friendly_name": "Deurbel"},
                    },
                },
            },
        }
    )
    ev = stream._event_from_frame(frame)
    assert ev is not None
    assert ev.payload["entity_id"] == "event.g4_doorbell_pro_poe_doorbell"


def test_doorbell_reflex_home_visitor_resident_arrival_and_away_courier_shed_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """End-to-end verification (#191) of G4 Doorbell Pro PoE speaker, Telegram photo & away courier shed loop."""
    mp_dir = tmp_path / "mp"
    mp_dir.mkdir(parents=True)
    hh = HouseholdHeadSettings(mp_dir)
    # Bind synthetic positive Telegram chat ID for resident notifications (not default placeholder)
    hh.update_member_or_invite(
        action="upsert_member",
        target="family-lola",
        role="gezin",
        display_name="Lola",
        telegram_user_id=777000111,
    )
    face_store = LocalFaceEnrollmentStore(mp_dir, household_settings=hh)
    face_store.enroll_embedding(person_or_member_id="family-lola", embedding=_unit_vec512(2))
    face_store.enroll_embedding(person_or_member_id="Oom Henk", embedding=_unit_vec512(3), default_role="familie_extern")

    ha_calls: list[tuple[str, str, dict[str, Any]]] = []
    tg_photos: list[tuple[str, str]] = []
    current_person_state = {"state": "home"}
    followup_states = [
        [{"entity_id": "binary_sensor.g4_doorbell_pro_poe_package_detected", "state": "off"}],
        [{"entity_id": "binary_sensor.g4_doorbell_pro_poe_package_detected", "state": "on"}],
    ]

    def _fake_states(url: str, tok: str, **kw: Any) -> list[dict[str, Any]]:
        if current_person_state["state"] == "not_home" and ha_calls and any(c[1] == "set_value" for c in ha_calls):
            if followup_states:
                transition = followup_states.pop(0)
                transition[0]["last_changed"] = datetime.now(UTC).isoformat()
                return transition
        return [
            {"entity_id": "person.resident_one", "state": current_person_state["state"]},
            {"entity_id": "media_player.g4_doorbell_pro_poe_speaker", "state": "idle"},
            {"entity_id": "text.g4_doorbell_pro_poe_doorbell", "state": "WELCOME"},
            {"entity_id": "camera.g4_doorbell_pro_poe_high_resolution_channel", "state": "recording"},
            {"entity_id": "camera.g4_doorbell_pro_poe_package_camera", "state": "recording"},
            {"entity_id": "tts.piper", "state": "idle"},
        ]

    def _fake_service(url: str, tok: str, dom: str, svc: str, payload: Any, **kw: Any) -> bool:
        ha_calls.append((dom, svc, dict(payload)))
        return True

    monkeypatch.setattr("eva.operations.doorbell_reflex.ha_list_all_states", _fake_states)
    monkeypatch.setattr("eva.operations.doorbell_reflex.ha_invoke_service", _fake_service)
    monkeypatch.setattr("eva.operations.doorbell_reflex._detect_lan_ipv4", lambda: "192.0.2.50")
    monkeypatch.setattr(
        "eva.operations.doorbell_tts_ring.TelegramBotApiAdapter.send_photo_bytes",
        lambda self, cid, *, filename, raw_bytes, caption=None, **kw: tg_photos.append((cid, str(caption or ""))) or f"tg:{cid}:1",
    )

    fake_jpeg = b"\xff\xd8\xff\xe0" + b"x" * 600 + b"\xff\xd9"
    next_face_detections: list[dict[str, Any]] = []
    next_vision_text = {"text": "Een onbekende bezoeker staat voor de deur."}

    monkeypatch.setattr(
        face_store,
        "analyze_image_bytes_with_embeddings",
        lambda _b: {"models_ready": True, "faces": face_store.match_detections(next_face_detections)},
    )
    monkeypatch.setattr(
        face_store,
        "analyze_image_bytes",
        lambda _b: {"models_ready": True, "faces": face_store.match_detections(next_face_detections)},
    )

    ctrl = DoorbellReflexController(
        ha_url="http://ha.local:8123",
        ha_token="tok",
        mp_dir=mp_dir,
        face_store=face_store,
        telegram_bot_token="123456789:synthetic_bot_token_for_unit_test",
        tts_synthesizer=lambda txt: (b"ID3" + b"m" * 400, "audio/mpeg"),
        snapshot_capturer=lambda **kw: (
            CameraSnapshot("camera.g4_doorbell_pro_poe_high_resolution_channel", "image/jpeg", fake_jpeg, datetime.now(UTC)),
            "Voordeur",
        ),
        vision_analyzer=lambda _b: next_vision_text["text"],
    )

    # 1. Resident arriving home (`person` trigger) -> warm welcome on doorbell speaker & /wand!
    next_face_detections[:] = [{"bbox": [10, 10, 120, 140], "oppervlak": 14300, "det_score": 0.96, "sharpness": .8, "frontal_pose": .9, "embedding": list(_unit_vec512(2))}]
    r1 = ctrl.handle_trigger("person", entity_id="binary_sensor.g4_doorbell_pro_poe_person_detected")
    assert r1["status"] == "resident_welcomed"
    assert "Welkom thuis, Lola" in r1["spoken"]
    assert ha_calls[-1][0] == "media_player" and ha_calls[-1][1] == "play_media"
    clip_url = ha_calls[-1][2]["media_content_id"]
    clip_tok = clip_url.rsplit("/", 1)[-1]
    assert read_doorbell_tts_clip(clip_tok, mp_dir=mp_dir) is not None

    # 2. Unknown visitor gets a neutral acknowledgement, never a promise of someone coming.
    ctrl._last_ring_mono = 0.0
    next_face_detections[:] = []
    r2 = ctrl.handle_trigger("ring", entity_id="binary_sensor.g4_doorbell_pro_poe_doorbell")
    assert r2["status"] == "someone_home_notified"
    assert "geef even door" in r2["spoken"] and "komt zo iemand aan" not in r2["spoken"]
    assert len(tg_photos) == 1 and tg_photos[-1][0] == "777000111"

    # 3. Nobody home + courier rings doorbell -> "achter in de schuur leggen?" + follow-up "Super, dankjewel!" + Telegram confirmation!
    ctrl._last_ring_mono = 0.0
    current_person_state["state"] = "not_home"
    next_vision_text["text"] = "Een pakketbezorger met een kartonnen pakket staat voor de voordeur."
    r3 = ctrl.handle_trigger(
        "ring",
        entity_id="binary_sensor.g4_doorbell_pro_poe_doorbell",
        followup_poll_s=0.05,
        followup_max_wait_s=1.0,
    )
    assert r3["status"] == "away_courier_instructed"
    assert "achter in de schuur leggen" in r3["spoken"]

    # Wait for the same package sensor to change from off to on before thanking the courier
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline and ctrl._courier_followup_active:
        time.sleep(0.03)
    time.sleep(0.05)

    lcd_values = [c[2].get("value") for c in ha_calls if c[0] == "text" and c[1] == "set_value"]
    assert "PAKKET -> SCHUUR" in lcd_values
    assert lcd_values[-1] == "WELCOME"
    assert any("nog een melding bij de voordeur" in cap and "niet zien of er iets ligt" in cap for _, cap in tg_photos)

    # 4. Verify `proactive-inbox.json` is 0o600 and exposed via ApplianceSetupService Stage poll & /wand snapshot
    from eva.operations.doorbell_tts_ring import read_wall_proactive_alerts

    inbox_file = mp_dir / "proactive-inbox.json"
    assert inbox_file.is_file() and stat.S_IMODE(inbox_file.stat().st_mode) == 0o600
    assert len(read_wall_proactive_alerts(mp_dir, since_ms=int(time.time() * 1000) - 60_000)) >= 3


def test_ambient_household_noises_never_trigger_privacy_shield_while_real_strangers_still_do(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Coughs, footsteps, and coffee-machine noise must return `no_speech` without activating the Privacy Shield."""
    import random

    hh = HouseholdHeadSettings(tmp_path)
    fusion = BiometricPresenceFusion(tmp_path, hh)
    jaap_pcm = _synth_voice_pcm16(f0_hz=112.0, formants_hz=(480.0, 1380.0, 2420.0), amplitude=10500.0)
    stranger_pcm = _synth_voice_pcm16(f0_hz=168.0, formants_hz=(310.0, 920.0, 3680.0), amplitude=10000.0)
    fusion.speaker.enroll_pcm(member_id="owner-jaap", pcm_bytes=jaap_pcm)

    # First verify Jaap cleanly
    m_jaap = fusion.observe_voice_pcm(jaap_pcm)
    assert m_jaap["status"] == "household_voice_candidate"
    assert m_jaap["member_id"] == "owner-jaap"
    assert fusion.is_privacy_shield_active() == (False, "")

    rng = random.Random(2026)

    # 1. Cough bursts (sharp broadband unvoiced impulses)
    cough = [0] * 24000
    for st_i in (4000, 12500):
        for k in range(1800):
            env = math.sin(math.pi * k / 1800.0) ** 2
            cough[st_i + k] = int(rng.uniform(-16000, 16000) * env)
    cough_pcm = struct.pack(f"<{len(cough)}h", *cough)

    # 2. Footsteps (damped 65 Hz thumps + floor rattle)
    steps = [0] * 24000
    for st_i in (2500, 10500, 18500):
        for k in range(1600):
            t = k / 16000.0
            env = math.exp(-t * 30.0)
            val = (0.4 * math.sin(2.0 * math.pi * 65.0 * t) + 0.55 * rng.uniform(-1.0, 1.0)) * env
            steps[st_i + k] = int(max(-30000, min(30000, val * 14000)))
    steps_pcm = struct.pack(f"<{len(steps)}h", *steps)

    # 3. Broadband coffee grinder / hiss noise
    grinder_pcm = struct.pack("<24000h", *(int(rng.uniform(-6500, 6500)) for _ in range(24000)))

    # 4. Quiet room silence
    silence_pcm = struct.pack("<16000h", *(int(rng.uniform(-40, 40)) for _ in range(16000)))

    for label, clip in (
        ("cough", cough_pcm),
        ("footsteps", steps_pcm),
        ("grinder", grinder_pcm),
        ("silence", silence_pcm),
    ):
        res = fusion.observe_voice_pcm(clip)
        assert res["status"] == "no_speech", f"{label} misclassified as {res}"
        assert fusion.is_privacy_shield_active() == (False, ""), f"{label} triggered privacy shield!"
        cand = fusion.snapshot()["household_candidate"]
        assert cand is not None and cand["member_id"] == "owner-jaap"

    # 5. Silero VAD gate rejects periodic 100 Hz coffee-machine pump hum even if autocorrelation sees a tone
    pump = [
        int(max(-30000, min(30000, (0.35 * math.sin(2.0 * math.pi * 100.0 * (i / 16000.0)) + 0.2 * rng.uniform(-1.0, 1.0)) * 12000)))
        for i in range(24000)
    ]
    pump_pcm = struct.pack(f"<{len(pump)}h", *pump)
    monkeypatch.setattr(
        "eva.operations.sherpa_speaker_bridge.extract_sherpa_vad_speech_pcm",
        lambda _pcm, **_kw: b"",
    )
    res_pump = fusion.observe_voice_pcm(pump_pcm)
    assert res_pump["status"] == "no_speech"
    assert res_pump["reason"] == "silero_vad_no_speech"
    assert fusion.is_privacy_shield_active() == (False, "")

    # 6. Silero VAD extracts clean speech from noisy buffer -> Jaap still matches cleanly
    monkeypatch.setattr(
        "eva.operations.sherpa_speaker_bridge.extract_sherpa_vad_speech_pcm",
        lambda _pcm, **_kw: jaap_pcm,
    )
    res_jaap_noisy = fusion.observe_voice_pcm(pump_pcm)
    assert res_jaap_noisy["status"] == "household_voice_candidate"
    assert res_jaap_noisy["member_id"] == "owner-jaap"
    assert fusion.is_privacy_shield_active() == (False, "")

    # 7. Real unknown human speech STILL triggers `unknown_voice` + Bystander Privacy Shield fail-closed!
    monkeypatch.setattr(
        "eva.operations.sherpa_speaker_bridge.extract_sherpa_vad_speech_pcm",
        lambda _pcm, **_kw: stranger_pcm,
    )
    res_stranger = fusion.observe_voice_pcm(stranger_pcm)
    assert res_stranger["status"] == "unknown_voice"
    assert fusion.is_privacy_shield_active()[0] is True

    # Clear voice-only alarm via Jaap speaking again
    monkeypatch.setattr(
        "eva.operations.sherpa_speaker_bridge.extract_sherpa_vad_speech_pcm",
        lambda _pcm, **_kw: jaap_pcm,
    )
    assert fusion.observe_voice_pcm(jaap_pcm)["status"] == "household_voice_candidate"
    assert fusion.is_privacy_shield_active() == (False, "")

    # 8. Adversarial quiet & short whispered unknown commands (>= 0.35s Silero speech, even below RMS 180!) STILL fail closed!
    for label, n_smp, amp in (("short_whisper_0.40s", 6400, 4500), ("quiet_whisper_rms_120", 12800, 210)):
        whisper_pcm = struct.pack(f"<{n_smp}h", *(int(rng.uniform(-amp, amp)) for _ in range(n_smp)))
        monkeypatch.setattr(
            "eva.operations.sherpa_speaker_bridge.extract_sherpa_vad_speech_pcm",
            lambda _pcm, _w=whisper_pcm, **_kw: _w,
        )
        res_whisper = fusion.observe_voice_pcm(whisper_pcm)
        assert res_whisper["status"] == "unknown_voice", f"{label} failed open: {res_whisper}"
        assert fusion.is_privacy_shield_active()[0] is True
        monkeypatch.setattr(
            "eva.operations.sherpa_speaker_bridge.extract_sherpa_vad_speech_pcm",
            lambda _pcm, **_kw: jaap_pcm,
        )
        assert fusion.observe_voice_pcm(jaap_pcm)["status"] == "household_voice_candidate"
        assert fusion.is_privacy_shield_active() == (False, "")

    # 9. `no_speech` on shared wall MUST fail closed to `guest` when voiceprints are enrolled!
    svc = ApplianceSetupService(
        workspace=tmp_path / "ws",
        runtime_root=tmp_path / "rt",
        repo_root=Path(__file__).resolve().parents[3],
        codex_auth_file=tmp_path / "codex" / "auth.json",
        dry_run_apply=True,
        http_get_json=lambda _url: (0, None),
    )
    mp_dir = svc._model_providers_dir()
    mp_dir.mkdir(parents=True, exist_ok=True)
    (mp_dir / "biometric-voiceprints.json").write_text(
        json.dumps({"contract": "EvaLocalVoiceprints/v1", "profiles": {"owner-jaap": {"spaces": {"dsp64": {"vector": [1.0]}}}}}),
        encoding="utf-8",
    )
    assert svc._resolve_living_turn_audience(
        {"status": "no_speech", "reason": "silero_vad_no_speech"},
        guest_mode_active=False,
        shared_wall=True,
    ) == ("guest", None)


def test_live_silero_vad_gate_if_installed() -> None:
    """When live Sherpa Silero VAD assets exist on disk, verify real speech passes and household noise is rejected."""
    import os
    import random
    from eva.operations.sherpa_speaker_bridge import SherpaSileroVadGate

    if os.name == "nt":
        pytest.skip("Sherpa ONNX C-API is POSIX-only")
    lib_dir = Path("/var/lib/eva2-local/wakeword/sherpa/lib")
    vad_model = Path("/var/lib/eva2-local/wakeword/sherpa/silero_vad.onnx")
    greeting_wav = Path(__file__).resolve().parents[3] / "src/eva/voice_service/greetings/0.wav"
    if not (vad_model.is_file() and (lib_dir / "libsherpa-onnx-c-api.so").is_file() and greeting_wav.is_file()):
        pytest.skip("Live Silero VAD assets not present on this host")

    gate = SherpaSileroVadGate(lib_dir=lib_dir, model_path=vad_model)
    try:
        with wave.open(str(greeting_wav), "rb") as wf:
            sr = wf.getframerate()
            ch = wf.getnchannels()
            raw = wf.readframes(wf.getnframes())
        s16 = struct.unpack(f"<{len(raw) // 2}h", raw)
        mono = [s16[i] for i in range(0, len(s16), ch)]
        if sr != 16000:
            ratio = sr / 16000.0
            mono = [mono[min(len(mono) - 1, int(i * ratio))] for i in range(int(len(mono) / ratio))]
        speech_pcm = struct.pack(f"<{min(32000, len(mono))}h", *mono[:32000])
        extracted = gate.extract_speech_pcm16(speech_pcm)
        assert len(extracted) >= 8000

        rng = random.Random(99)
        coffee_pcm = struct.pack(
            "<32000h",
            *(
                int(max(-30000, min(30000, (0.2 * math.sin(2.0 * math.pi * 100.0 * (i / 16000.0)) + 0.15 * rng.uniform(-1.0, 1.0)) * 18000)))
                for i in range(32000)
            ),
        )
        assert gate.extract_speech_pcm16(coffee_pcm) == b""
    finally:
        gate.close()


def test_live_speaker_only_computes_enrolled_spaces(tmp_path, monkeypatch):
    from eva.operations import sherpa_speaker_bridge as bridge

    speaker = BiometricPresenceFusion(tmp_path, HouseholdHeadSettings(tmp_path)).speaker
    pcm = _synth_voice_pcm16(f0_hz=218.0, formants_hz=(580.0, 1750.0, 2750.0))
    monkeypatch.setattr(bridge, "extract_sherpa_speaker_embedding", lambda *a, **k: None)
    speaker.enroll_pcm(member_id="family-lola", pcm_bytes=pcm)
    calls = []
    def extract(*args, **kwargs):
        calls.append(True)
        return _unit_vec512(1), "sherpa512"
    monkeypatch.setattr(bridge, "extract_sherpa_speaker_embedding", extract)
    assert speaker.match_pcm(pcm)["space"] == "dsp64"
    assert not calls
    speaker.enroll_embedding(member_id="family-lola", embedding=_unit_vec512(1))
    assert speaker.match_pcm(pcm)["space"] == "sherpa512"
    assert calls == [True]


@pytest.mark.parametrize("dim, expected", [(192, "ecapa192"), (256, None), (512, "sherpa512")])
def test_speaker_extraction_tracks_enrollment_after_reopen_and_deletion(tmp_path, monkeypatch, dim, expected):
    from types import SimpleNamespace
    from eva.application import biometric_presence as biometric
    from eva.operations import sherpa_speaker_bridge as bridge

    pcm = _synth_voice_pcm16(f0_hz=218.0, formants_hz=(580.0, 1750.0, 2750.0))
    monkeypatch.setattr(bridge, "extract_sherpa_vad_speech_pcm", lambda *a, **k: None)
    calls = []

    def sherpa(*args, **kwargs):
        calls.append("sherpa")
        return (1.0,) + (0.0,) * 511

    def ecapa(*args):
        calls.append("ecapa")
        return (1.0,) + (0.0,) * 191

    def reopen():
        return BiometricPresenceFusion(tmp_path, HouseholdHeadSettings(tmp_path)).speaker

    assets = (tmp_path / "lib", tmp_path / "model")
    monkeypatch.setattr(bridge, "os", SimpleNamespace(name="posix"))
    monkeypatch.setattr(bridge, "resolve_sherpa_speaker_assets", lambda *_: assets)
    extractor = SimpleNamespace(dim=512, extract_pcm16=sherpa)
    monkeypatch.setattr(bridge, "_EXTRACTOR_CACHE", {f"{assets[0]}:{assets[1]}": extractor})
    monkeypatch.setattr(biometric, "extract_ecapa192_onnx_if_available", ecapa)
    speaker = reopen()
    assert speaker.match_pcm(pcm)["status"] == "unconfigured"
    assert not calls
    speaker.enroll_embedding(member_id="family-lola", embedding=[1.0] + [0.0] * (dim - 1))
    other = reopen()
    result = other.match_pcm(pcm)
    assert calls == {192: ["ecapa"], 256: [], 512: ["sherpa"]}[dim]
    if dim == 256:
        # A local 512-D extractor cannot prove identity against a 256-D enrollment.
        assert result["status"] == "unconfigured"
    else:
        assert result["space"] == expected
    calls.clear()
    assert speaker.delete_voiceprint("family-lola")
    for reader in (other, reopen()):
        assert reader.match_pcm(pcm)["status"] == "unconfigured"
    assert not calls
    if dim == 512:
        # Enrollment may compute the first print. Removal during matching must
        # still invalidate the result before the voice can count as evidence.
        assert bridge.extract_sherpa_speaker_embedding(pcm, biometric_dir=tmp_path)
        assert calls == ["sherpa"]
        speaker.enroll_embedding(member_id="family-lola", embedding=[1.0] + [0.0] * 511)

        def remove_during_inference(*args, **kwargs):
            calls.append("removed")
            assert speaker.delete_voiceprint("family-lola")
            return (1.0,) + (0.0,) * 511

        extractor.extract_pcm16 = remove_during_inference
        assert other.match_pcm(pcm)["status"] == "unconfigured"
        assert calls == ["sherpa", "removed"]
