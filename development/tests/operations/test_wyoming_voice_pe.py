"""Fast Postgres-free contract tests for Eva's Wyoming Voice PE STT server (#24)."""

from __future__ import annotations

import asyncio
import struct
from typing import Any

from eva.operations.wyoming_voice_pe import (
    WYOMING_VERSION,
    WyomingVoicePeServer,
    build_wyoming_info_payload,
    encode_wyoming_event,
    normalize_pcm_to_16k_mono_s16le,
    read_wyoming_event,
)


class _StubVoicePeService:
    def __init__(self, *, allow_clients: bool = True, transcript: str = "zet de keukenlamp aan") -> None:
        self.allow_clients = allow_clients
        self.transcript = transcript
        self.calls: list[dict[str, Any]] = []

    def client_permitted(self, host: str | None) -> bool:
        return self.allow_clients and bool(host)

    def transcribe_voice_pe_pcm16(
        self,
        pcm_bytes: bytes,
        *,
        sample_rate: int = 16000,
        width: int = 2,
        channels: int = 1,
        language: str = "nl",
    ) -> dict[str, Any]:
        self.calls.append(
            {
                "bytes": len(pcm_bytes),
                "sample_rate": sample_rate,
                "width": width,
                "channels": channels,
                "language": language,
            }
        )
        return {"text": self.transcript, "speaker_match": {"matched": True, "score": 0.95}}


def test_wyoming_info_payload_and_event_codec_roundtrip() -> None:
    info = build_wyoming_info_payload()
    assert info["version"] == WYOMING_VERSION
    assert info["asr"][0]["name"] == "eva_voice_pe_stt"
    assert "nl" in info["asr"][0]["models"][0]["languages"]

    raw = encode_wyoming_event("audio-chunk", {"rate": 16000, "width": 2, "channels": 1}, b"\x01\x02\x03\x04")

    async def _decode() -> tuple[str, dict[str, Any], bytes] | None:
        reader = asyncio.StreamReader()
        reader.feed_data(raw)
        reader.feed_eof()
        return await read_wyoming_event(reader)

    decoded = asyncio.run(_decode())
    assert decoded is not None
    ev_type, data, payload = decoded
    assert ev_type == "audio-chunk"
    assert data == {"rate": 16000, "width": 2, "channels": 1}
    assert payload == b"\x01\x02\x03\x04"


def test_normalize_pcm_handles_16k_passthrough_and_48k_stereo() -> None:
    mono_16k = struct.pack("<4h", 100, -200, 300, -400)
    assert normalize_pcm_to_16k_mono_s16le(mono_16k + b"\xff") == mono_16k

    # 48 kHz stereo (3 frames -> 1 output frame at 16 kHz)
    stereo_48k = struct.pack("<6h", 1000, 1000, 2000, 2000, 3000, 3000)
    out = normalize_pcm_to_16k_mono_s16le(stereo_48k, sample_rate=48000, width=2, channels=2)
    assert len(out) >= 2
    assert len(out) % 2 == 0


def test_wyoming_server_tcp_describe_and_transcribe_roundtrip() -> None:
    svc = _StubVoicePeService(transcript="hoe laat is het")
    server = WyomingVoicePeServer(svc, host="127.0.0.1", port=0)
    bound_port = server.start_background()
    try:
        async def _exchange() -> tuple[tuple[str, dict[str, Any], bytes] | None, tuple[str, dict[str, Any], bytes] | None]:
            reader, writer = await asyncio.open_connection("127.0.0.1", bound_port)
            try:
                # 1. describe -> info
                writer.write(encode_wyoming_event("describe"))
                await writer.drain()
                info_ev = await asyncio.wait_for(read_wyoming_event(reader), timeout=3.0)

                # 2. transcribe + audio-start + audio-chunk + audio-stop -> transcript
                pcm = b"\x00\x00" * 1600
                writer.write(encode_wyoming_event("transcribe", {"language": "nl"}))
                writer.write(encode_wyoming_event("audio-start", {"rate": 16000, "width": 2, "channels": 1}))
                writer.write(encode_wyoming_event("audio-chunk", {"rate": 16000, "width": 2, "channels": 1}, pcm))
                writer.write(encode_wyoming_event("audio-stop"))
                await writer.drain()
                tx_ev = await asyncio.wait_for(read_wyoming_event(reader), timeout=3.0)
                return info_ev, tx_ev
            finally:
                writer.close()
                await writer.wait_closed()

        info_ev, tx_ev = asyncio.run(_exchange())
        assert info_ev is not None and info_ev[0] == "info"
        assert info_ev[1]["asr"][0]["name"] == "eva_voice_pe_stt"
        assert tx_ev is not None and tx_ev[0] == "transcript"
        assert tx_ev[1]["text"] == "hoe laat is het"
        assert len(svc.calls) == 1
        assert svc.calls[0]["language"] == "nl"
    finally:
        server.stop()


def test_long_spoken_dutch_preserves_full_text_and_splits_on_sentence_boundaries() -> None:
    from eva.operations.appliance_realtime_voice import clean_spoken_dutch, split_spoken_dutch_chunks

    sentences = [
        f"Dit is uitgebreide zin nummer {i} over de slimme thuisopstelling en het energieoverzicht van vandaag."
        for i in range(1, 28)
    ]
    long_text = " ".join(sentences)
    assert len(long_text) > 2200

    cleaned = clean_spoken_dutch(long_text)
    assert "zin nummer 1" in cleaned
    assert "zin nummer 27" in cleaned
    assert len(cleaned) == len(long_text)

    chunks = split_spoken_dutch_chunks(long_text, max_chunk_chars=420)
    assert len(chunks) >= 6
    assert all(len(c) <= 420 for c in chunks)
    assert all(c.endswith(".") for c in chunks)
    assert " ".join(chunks) == cleaned


def test_immersive_stage_speaker_wire_and_playback_drain_contracts() -> None:
    from eva.adapters.api.immersive_stage_html import IMMERSIVE_STAGE_HTML

    html = IMMERSIVE_STAGE_HTML
    assert "const dc = sess.dc || sess.wire?.dc;" in html
    assert "const proto = sess.protocol || sess.wire?.protocol || '';" in html
    assert "sess?.flushBioVoiceCheck?.(true);" in html
    assert "waitForWebrtcPlaybackDrain(wire" in html
    assert "output_audio_buffer.stopped" in html
    assert "splitIntoSpokenChunks(" in html
    assert "Math.min(30000," not in html


def test_multi_microphone_exemplar_diversity_and_ecapa192_matching(tmp_path: Any) -> None:
    from eva.application.biometric_presence import LocalSpeakerBiometrics

    class _StubHouseholdSettings:
        def status(self, *, now: Any = None) -> dict[str, Any]:
            return {
                "members": [
                    {"member_id": "owner-alpha", "display_name": "Eigenaar", "role": "gezinshoofd", "status": "active"},
                    {"member_id": "family-beta", "display_name": "Gezinslid", "role": "gezin", "status": "active"},
                ]
            }

    eng = LocalSpeakerBiometrics(tmp_path, _StubHouseholdSettings())  # type: ignore[arg-type]
    # Enroll kitchen-mic vector + 7 repeated laptop-mic vectors for owner-alpha; kitchen exemplar must survive!
    kitchen_vec = [1.0] + [0.0] * 63
    laptop_vec = [0.0, 1.0] + [0.0] * 62
    eng.enroll_embedding(member_id="owner-alpha", embedding=kitchen_vec)
    for _ in range(7):
        eng.enroll_embedding(member_id="owner-alpha", embedding=laptop_vec)

    match_kitchen = eng.match_embedding(kitchen_vec)
    assert match_kitchen["status"] == "household_voice_candidate"
    assert match_kitchen["member_id"] == "owner-alpha"

    # Also verify 192-D ECAPA-TDNN embedding enrollment & matching
    ecapa_owner = [1.0] + [0.0] * 191
    eng.enroll_embedding(member_id="owner-alpha", embedding=ecapa_owner)
    match_ecapa = eng.match_embedding(ecapa_owner)
    assert match_ecapa["status"] == "household_voice_candidate"
    assert match_ecapa["space"] == "ecapa192"
    assert match_ecapa["member_id"] == "owner-alpha"


def test_character_axes_synthesis_and_uniform_core_and_voice_projection(
    tmp_path: Any, monkeypatch: Any
) -> None:
    import json

    from eva.adapters.model.pydantic_conversation import _live_eva_profile_instructions
    from eva.operations.appliance_realtime_voice import (
        build_codex_v3_eva_instructions,
        build_realtime_eva_instructions,
    )
    from eva.operations.appliance_setup import ApplianceSetupService

    rich = ApplianceSetupService._synthesize_rich_character_details(
        display_name="Eva",
        owner_name="Eigenaar",
        family_members=["Partner"],
        preset_id="nuchter_direct",
        proactivity="proactive",
        temperament=["nuchter", "scherp", "betrokken"],
        voice_qualities=["helder", "vlot", "warm"],
        humour="droogkomisch",
        axes={
            "energy": "levendig",
            "humour_style": "droog_gevat",
            "brevity": "vlot_natuurlijk",
            "opinion": "eigenwijs_eerlijk",
            "proactivity": "proactive",
        },
        persona_note="Geen overbodige uitroeptekens, lekker nuchter randje.",
    )
    assert rich["personality_axes"]["humour_style"] == "droog_gevat"
    assert rich["personality_axes"]["opinion"] == "eigenwijs_eerlijk"
    assert "droogkomische humor" in rich["persona_summary"]
    assert "Geen overbodige uitroeptekens" in rich["tone_guidelines"]
    assert len(rich["example_responses"]) == 3
    assert any("19,5" in ex["eva"] for ex in rich["example_responses"])

    live_char = {
        "contract": "EvaCharacterLive/v1",
        "display_name": "Eva",
        "preset_id": "nuchter_direct",
        "temperament": ["nuchter", "scherp", "betrokken"],
        "voice_qualities": ["helder", "vlot", "warm"],
        "humour": "droogkomisch",
        **rich,
    }
    hh_state = {
        "eva_profile": {
            "persona_summary": rich["persona_summary"],
            "tone_guidelines": rich["tone_guidelines"],
            "household_rules": [
                "Na 21:00 uur alleen storen als het echt dringend is",
                "Eigen omgeving: voer updates zelfstandig uit.",
                "Home Assistant: bedien verlichting direct.",
            ],
        }
    }
    (tmp_path / "eva-character-live.json").write_text(json.dumps(live_char), encoding="utf-8")
    (tmp_path / "household-head-state.json").write_text(json.dumps(hh_state), encoding="utf-8")
    monkeypatch.setenv("EVA_MODEL_PROVIDER_DIRECTORY", str(tmp_path))

    core_block = _live_eva_profile_instructions()
    assert "Levend karakterprofiel & huisstijl:" in core_block
    assert "droogkomische humor" in core_block
    assert "Geen overbodige uitroeptekens" in core_block
    assert "Stemkwaliteiten: helder, vlot, warm" in core_block
    assert "Concrete toonvoorbeelden" in core_block
    assert "Na 21:00 uur alleen storen als het echt dringend is" in core_block
    # Technical operational prefixes must NOT clutter the character block
    assert "Eigen omgeving:" not in core_block
    assert "Home Assistant:" not in core_block

    stage_snap = {
        "eva": {
            "display_name": "Eva",
            "temperament": ["nuchter", "scherp"],
            "voice_qualities": ["helder", "vlot", "warm"],
            "humour": "droogkomisch",
            "persona_summary": rich["persona_summary"],
            "tone_guidelines": rich["tone_guidelines"],
            "example_responses": rich["example_responses"],
        },
        "household": {
            "owner_name": "Eigenaar",
            "family_members": ["Partner"],
            "custom_rules": ["Na 21:00 uur alleen storen als het echt dringend is"],
            "guest_mode_active": False,
        },
    }
    rt_instr = build_realtime_eva_instructions(stage_snap)
    assert "Stemkwaliteit & klankprofiel: helder, vlot, warm" in rt_instr
    assert "JOUW KARAKTERKERN:" in rt_instr
    assert "JOUW TOON & RITME:" in rt_instr
    assert "VOORBEELDEN VAN JOUW EIGEN TOON" in rt_instr

    v3_instr = build_codex_v3_eva_instructions(stage_snap)
    assert "Stemprofiel & klank: helder, vlot, warm" in v3_instr
    assert "Karakterkern:" in v3_instr
    assert "Toon & spreekritme:" in v3_instr
    assert "Voorbeelden van jouw toon:" in v3_instr


def test_immersive_stage_character_studio_and_rules_drawer_contracts() -> None:
    from eva.adapters.api.immersive_stage_html import IMMERSIVE_STAGE_HTML

    html = IMMERSIVE_STAGE_HTML
    assert "✨ Karakter &amp; Regels" in html
    assert "function buildCharacterStudioHtml(" in html
    assert "function wireCharacterStudioHandlers(" in html
    assert "data-char-axis=" in html
    assert "data-char-nudge=" in html
    assert 'id="btn-char-save-axes"' in html
    assert 'id="btn-char-speak-sample"' in html
    assert "personality_axes: draftCharAxes" in html

