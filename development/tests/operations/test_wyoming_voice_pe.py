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
    assert any("zou ik hem niet afzeggen" in ex["eva"] for ex in rich["example_responses"])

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


def test_hermes_working_memory_person_isolation_and_on_demand_skills(
    tmp_path: Any, monkeypatch: Any
) -> None:
    from datetime import UTC, datetime
    from types import SimpleNamespace

    from eva.adapters.connectors.camera_snapshot_buffer import CameraSnapshotRingBuffer
    from eva.application.conversation import ConversationTurn
    from eva.bootstrap.camera_photo_runtime import CameraPhotoConversationActions
    from eva.operations.appliance_mcp_gateway import UniversalIntegrationHub
    from eva.operations.appliance_realtime_voice import build_codex_v3_eva_instructions
    from eva.operations.hermes_working_memory import (
        MAX_ENV_CARD_CHARS,
        HermesWorkingMemoryStore,
        render_prompt_prefix_working_memory,
    )

    runtime_root = tmp_path / "rt"
    hub = UniversalIntegrationHub(runtime_root)
    mp_dir = hub.mp_dir
    monkeypatch.setenv("EVA_MODEL_PROVIDER_DIRECTORY", str(mp_dir))

    # 1. Environment & active jobs card: add, update in-place by prefix, reject raw secrets, enforce char cap & prune
    r1 = hub.handle_hermes_memory_and_skills_tool(
        {
            "actie": "werk_omgeving_en_klussen_bij",
            "operatie": "voeg_toe_of_werk_bij",
            "persoon_sleutel": "owner",
            "doel_of_skill_id": "",
            "titel": "",
            "triggers_komma": "",
            "zoek_of_vervang_tekst": "",
            "inhoud_of_stappenplan": "HA Voice PE keuken: firmware v26.4 staat klaar in engineering-workspace, nog flashen na USB-koppeling.",
        }
    )
    assert r1["ok"] is True
    assert r1["used_chars"] <= MAX_ENV_CARD_CHARS

    # Updating the same prefix replaces in-place rather than duplicating
    r2 = hub.handle_hermes_memory_and_skills_tool(
        {
            "actie": "werk_omgeving_en_klussen_bij",
            "operatie": "voeg_toe_of_werk_bij",
            "persoon_sleutel": "owner",
            "doel_of_skill_id": "",
            "titel": "",
            "triggers_komma": "",
            "zoek_of_vervang_tekst": "",
            "inhoud_of_stappenplan": "HA Voice PE keuken: geflasht op v26.4, alleen nog wakeword-gevoeligheid testen.",
        }
    )
    assert r2["ok"] is True
    assert len(r2["items"]) == 1
    assert "wakeword-gevoeligheid" in r2["items"][0]

    # Raw API secret must be rejected before touching disk
    sec_reject = hub.handle_hermes_memory_and_skills_tool(
        {
            "actie": "werk_omgeving_en_klussen_bij",
            "operatie": "voeg_toe_of_werk_bij",
            "persoon_sleutel": "owner",
            "doel_of_skill_id": "",
            "titel": "",
            "triggers_komma": "",
            "zoek_of_vervang_tekst": "",
            "inhoud_of_stappenplan": "OpenAI sleutel sk-" + "proj-ABCDEFGHIJKLMNOPQRSTUVWXYZ123456",
        }
    )
    assert sec_reject["ok"] is False

    # 2. Person preferences card: strict isolation across person boundaries & guest shield
    assert hub.handle_hermes_memory_and_skills_tool(
        {
            "actie": "werk_persoonsvoorkeur_bij",
            "operatie": "voeg_toe_of_werk_bij",
            "persoon_sleutel": "owner",
            "doel_of_skill_id": "",
            "titel": "",
            "triggers_komma": "",
            "zoek_of_vervang_tekst": "",
            "inhoud_of_stappenplan": "Geef technische samenvattingen altijd zonder inleidende beleefdheidszinnen.",
        }
    )["ok"] is True
    assert hub.handle_hermes_memory_and_skills_tool(
        {
            "actie": "werk_persoonsvoorkeur_bij",
            "operatie": "voeg_toe_of_werk_bij",
            "persoon_sleutel": "person:partner_lid",
            "doel_of_skill_id": "",
            "titel": "",
            "triggers_komma": "",
            "zoek_of_vervang_tekst": "",
            "inhoud_of_stappenplan": "Recepten graag in grammen en voor 2 personen.",
        }
    )["ok"] is True

    owner_prefix = render_prompt_prefix_working_memory(
        mp_dir=mp_dir,
        principal_id="owner-alpha",
        audience_kind="private_person",
    )
    assert "wakeword-gevoeligheid" in owner_prefix
    assert "zonder inleidende beleefdheidszinnen" in owner_prefix
    assert "Recepten graag in grammen" not in owner_prefix

    partner_prefix = render_prompt_prefix_working_memory(
        mp_dir=mp_dir,
        principal_id="partner_lid",
        audience_kind="private_person",
    )
    assert "Recepten graag in grammen" in partner_prefix
    assert "zonder inleidende beleefdheidszinnen" not in partner_prefix
    assert "wakeword-gevoeligheid" not in partner_prefix

    # Live voice also receives active jobs when not in guest mode, and suppresses them in guest mode
    v3_normal = build_codex_v3_eva_instructions({"household": {"owner_name": "Eigenaar", "guest_mode_active": False}})
    v3_guest = build_codex_v3_eva_instructions({"household": {"owner_name": "Eigenaar", "guest_mode_active": True}})
    assert "wakeword-gevoeligheid" in v3_normal
    assert "wakeword-gevoeligheid" not in v3_guest

    # 3. Self-learning on-demand Skills library: zero bloat on unrelated turns, full recipe on matching turns
    sk_save = hub.handle_hermes_memory_and_skills_tool(
        {
            "actie": "bewaar_skill",
            "operatie": "voeg_toe_of_werk_bij",
            "persoon_sleutel": "owner",
            "doel_of_skill_id": "zigbee_deursensor_herkoppelen",
            "titel": "Zigbee deursensor herkoppelen in ZHA",
            "triggers_komma": "zigbee, deursensor, zha herkoppelen",
            "zoek_of_vervang_tekst": "Bewezen 3-staps ZHA permit-join recept",
            "inhoud_of_stappenplan": (
                "1. Roep `zha.permit` aan met `duration=60` via Home Assistant.\n"
                "2. Houd de resetknop van de Aqara-deursensor 5 seconden ingedrukt.\n"
                "3. Controleer `binary_sensor.*_contact` readback binnen 15 seconden."
            ),
        }
    )
    assert sk_save["ok"] is True
    assert sk_save["skill"]["version"] == 1

    # Refining the skill increments version to v2
    sk_v2 = hub.handle_hermes_memory_and_skills_tool(
        {
            "actie": "bewaar_skill",
            "operatie": "voeg_toe_of_werk_bij",
            "persoon_sleutel": "owner",
            "doel_of_skill_id": "zigbee_deursensor_herkoppelen",
            "titel": "Zigbee deursensor herkoppelen in ZHA",
            "triggers_komma": "zigbee, deursensor, zha herkoppelen",
            "zoek_of_vervang_tekst": "Bewezen ZHA permit-join recept met ieee-filter",
            "inhoud_of_stappenplan": (
                "1. Roep `zha.permit` aan met `duration=90` op de dichtstbijzijnde router.\n"
                "2. Druk 5s op reset en verifieer LQI > 80."
            ),
        }
    )
    assert sk_v2["ok"] is True
    assert sk_v2["skill"]["version"] == 2

    shared_buf = CameraSnapshotRingBuffer(mp_dir / "camera-snapshots")
    rt_stub = SimpleNamespace(_dashboard_owner_principal_id="owner-alpha", _delegated_work_owner_service=None)
    actions = CameraPhotoConversationActions(lambda: rt_stub, buffer_factory=lambda: shared_buf)
    now_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")

    unrelated_turn = ConversationTurn.private(
        tenant_id="t1",
        installation_id="i1",
        principal_id="owner-alpha",
        conversation_id="dashboard:owner",
        message_id="m-weather",
        text="Hoe warm is het vandaag buiten?",
        occurred_at=now_iso,
    )
    (mp_dir / "autonomous-missions.json").write_text(
        '{"missions":[{"titel":"demo_mission","status":"actief"}]}')
    (mp_dir / "connection-goals.json").write_text('{"goals":{"a":{"goal_nl":"demo_goal"}}}')
    (mp_dir / "engineering-workspace").mkdir(exist_ok=True)
    (mp_dir / "engineering-workspace" / "demo_file.py").touch()
    unrelated_ctx = "\n".join(str(x) for x in actions.active_context(unrelated_turn))
    assert not any(token in unrelated_ctx for token in ("demo_mission", "demo_goal", "demo_file"))
    assert "zigbee_deursensor_herkoppelen" in unrelated_ctx
    assert "dichtstbijzijnde router" not in unrelated_ctx  # No prompt bloat when unrelated!

    matching_turn = ConversationTurn.private(
        tenant_id="t1",
        installation_id="i1",
        principal_id="owner-alpha",
        conversation_id="dashboard:owner",
        message_id="m-zigbee",
        text="De zigbee deursensor bij de achterdeur is uitgevallen, kun je hem herkoppelen?",
        occurred_at=now_iso,
    )
    matching_ctx = "\n".join(str(x) for x in actions.active_context(matching_turn))
    assert "On-demand geladen eigen Skill" in matching_ctx
    assert "dichtstbijzijnde router" in matching_ctx  # Loaded automatically on-demand!

    loaded_explicit = HermesWorkingMemoryStore(mp_dir).load_skill("zigbee_deursensor_herkoppelen")
    assert loaded_explicit["ok"] is True
    assert loaded_explicit["skill"]["usage_count"] == 1


def test_lean4_golden_vectors_and_native_rust_bridge_equivalence() -> None:
    import json
    import math
    from pathlib import Path

    from eva.domain.lean_policy_gate import (
        AccessContext,
        BudgetConfig,
        BudgetRequest,
        BudgetState,
        CloudFailoverRequest,
        OwnerEdgeRequest,
        ResourceTarget,
        SmartHomeRequest,
        classify_ha_domain,
        decide_access,
        decide_background_budget,
        decide_cloud_failover,
        decide_owner_edge,
        decide_smart_home_action,
        is_forbidden_ha_domain,
        normalize_principal_role,
    )
    from eva.operations.native_rust_bridge import (
        get_native_rust_lib,
        has_native_policy_abi,
    )
    from tests.native_biometrics import native_cosine_similarity, native_fft_power_512

    repo_root = Path(__file__).resolve().parents[3]
    golden_path = repo_root / "native" / "eva-policy-lean" / "golden_vectors.json"
    assert golden_path.is_file()
    golden = json.loads(golden_path.read_text(encoding="utf-8"))
    assert golden["contract"] == "EvaLeanPolicyVectors/v2"

    for v in golden["access_vectors"]:
        got = decide_access(
            AccessContext(
                role=v["role"],
                person_id=int(v["person_id"]),
                guest_shield=bool(v["guest_shield"]),
                mandate_valid=bool(v["mandate_valid"]),
            ),
            ResourceTarget(
                kind=v["resource"]["kind"],
                target_person_id=int(v["resource"]["target_person_id"]),
            ),
        )
        assert got == v["expected"], f"access vector mismatch: {v['name']}"

    for v in golden["budget_vectors"]:
        got = decide_background_budget(
            BudgetConfig(
                max_tokens=int(v["max_tokens"]),
                max_steps=int(v["max_steps"]),
                min_cooldown_sec=int(v["min_cooldown_sec"]),
            ),
            BudgetState(
                tokens_spent=int(v["tokens_spent"]),
                steps_taken=int(v["steps_taken"]),
            ),
            BudgetRequest(
                requested_tokens=int(v["requested_tokens"]),
                elapsed_cooldown_sec=int(v["elapsed_cooldown_sec"]),
                duplicate_payload=bool(v["duplicate_payload"]),
            ),
        )
        assert got == v["expected"], f"budget vector mismatch: {v['name']}"

    for v in golden["edge_vectors"]:
        got = decide_owner_edge(
            OwnerEdgeRequest(
                is_loopback=bool(v["is_loopback"]),
                valid_host_and_path=bool(v["valid_host_and_path"]),
                has_origin=bool(v["has_origin"]),
                origin_matches_expected=bool(v["origin_matches_expected"]),
                is_voice_route_invalid=bool(v["is_voice_route_invalid"]),
                is_voice_post=bool(v["is_voice_post"]),
                is_package_callback=bool(v["is_package_callback"]),
                is_embedded_dest=bool(v["is_embedded_dest"]),
                is_dashboard_path=bool(v["is_dashboard_path"]),
                is_shell_nav_path=bool(v["is_shell_nav_path"]),
                is_top_level_get_doc=bool(v["is_top_level_get_doc"]),
                sec_fetch_site=str(v["sec_fetch_site"]),
            )
        )
        assert got == v["expected"], f"edge vector mismatch: {v['name']}"

    for v in golden["smart_home_vectors"]:
        got = decide_smart_home_action(
            SmartHomeRequest(
                role=v["role"],
                guest_shield=bool(v["guest_shield"]),
                guest_mode=bool(v["guest_mode"]),
                domain_class=v["domain_class"],
                is_mutation=bool(v["is_mutation"]),
            )
        )
        assert got == v["expected"], f"smart_home vector mismatch: {v['name']}"

    for v in golden["cloud_failover_vectors"]:
        got = decide_cloud_failover(
            CloudFailoverRequest(
                auto_fallback_enabled=bool(v["auto_fallback_enabled"]),
                primary_on_cooldown=bool(v["primary_on_cooldown"]),
                is_target_paid_api=bool(v["is_target_paid_api"]),
                target_ready=bool(v["target_ready"]),
                explicit_owner_override=bool(v["explicit_owner_override"]),
            )
        )
        assert got == v["expected"], f"cloud_failover vector mismatch: {v['name']}"

    # Dutch role normalization + HA domain classifier invariants (including hardened edge cases)
    assert normalize_principal_role("gezinshoofd") == "owner"
    assert normalize_principal_role("familie_extern") == "external_family"
    assert normalize_principal_role("bekende") == "known_contact"
    assert normalize_principal_role("unknown_role") == "guest"
    assert classify_ha_domain("light.woonkamer") == "safe_home"
    assert classify_ha_domain("lock.voordeur") == "security_critical"
    assert classify_ha_domain("shell_command") == "privileged_exec"
    assert is_forbidden_ha_domain("alarm_control_panel.thuis") is True
    assert is_forbidden_ha_domain("hue") is False
    for bad_domain in (
        "",
        "../lock",
        "light.",
        "light.../lock",
        "light.foo/../../lock",
        "light .foo",
        "light\x00foo",
        "light\ud800",
        "light." + ("a" * 300),
    ):
        assert classify_ha_domain(bad_domain) == "privileged_exec", f"expected fail-closed for {bad_domain!r}"

    # No u64 wrap-around cross-person bypass, no negative Nat bypass, no unknown role allow
    assert (
        decide_access(
            AccessContext(role="owner", person_id=1, guest_shield=False, mandate_valid=True),
            ResourceTarget(kind="person_memory", target_person_id=(1 << 64) + 1),
        )
        == "deny"
    )
    assert (
        decide_access(
            AccessContext(role="owner", person_id=-1, guest_shield=False, mandate_valid=True),
            ResourceTarget(kind="person_memory", target_person_id=-1),
        )
        == "deny"
    )
    assert (
        decide_access(
            AccessContext(role="invalid_role", person_id=1, guest_shield=False, mandate_valid=True),  # type: ignore[arg-type]
            ResourceTarget(kind="public_stage", target_person_id=0),
        )
        == "deny"
    )
    assert (
        decide_background_budget(
            BudgetConfig(max_tokens=4000, max_steps=6, min_cooldown_sec=1800),
            BudgetState(tokens_spent=4200, steps_taken=1),
            BudgetRequest(requested_tokens=-500, elapsed_cooldown_sec=2000, duplicate_payload=False),
        )
        == "deny"
    )

    # Vault HA REST & WebSocket transport bypass defenses
    from eva.operations.mcp_plugins.vault_transports import (
        _contains_forbidden_ha_payload,
        _is_forbidden_ha_ws_message,
        _normalize_ha_rest_path,
    )

    assert _normalize_ha_rest_path("/api/states/../services/lock/unlock") is None
    assert _normalize_ha_rest_path("/api/services/light/../lock/unlock") is None
    assert _normalize_ha_rest_path("/api/%73ervices/lock/unlock") is None
    assert _normalize_ha_rest_path("/api//services/lock/unlock") == "/api/services/lock/unlock"
    assert _normalize_ha_rest_path("/api/history/period?end_time=2026-12-08T12%3A00%3A00Z") == "/api/history/period?end_time=2026-12-08T12%3A00%3A00Z"
    assert _contains_forbidden_ha_payload({"entity_id": "script.evil"}) is True
    assert _contains_forbidden_ha_payload({"target": {"entity_id": ["lock.voordeur"]}}) is True
    assert _contains_forbidden_ha_payload({"entity_id": "light.woonkamer"}) is False
    assert _is_forbidden_ha_ws_message({"type": "execute_script", "sequence": [{"service": "lock.unlock"}]}) is True
    assert _is_forbidden_ha_ws_message({"type": "backup/generate"}) is True
    assert _is_forbidden_ha_ws_message({"type": "call_service"}) is True
    assert _is_forbidden_ha_ws_message({"type": "call_service", "domain": "homeassistant", "service": "turn_on", "service_data": {"entity_id": "script.evil"}}) is True
    assert _is_forbidden_ha_ws_message({"type": "call_service", "domain": "light", "service": "turn_on", "target": {"entity_id": "light.woonkamer"}}) is False

    if get_native_rust_lib() is not None:
        stereo_48k = struct.pack("<6h", 1000, 1000, 2000, 2000, 3000, 3000)
        import ctypes
        native = get_native_rust_lib()
        assert native is not None
        normalize = native.eva_pcm_normalize_16k_mono
        normalize.argtypes = [ctypes.c_char_p, ctypes.c_size_t, ctypes.c_uint32, ctypes.c_uint32,
                              ctypes.c_uint32, ctypes.c_char_p, ctypes.c_size_t]
        normalize.restype = ctypes.c_ssize_t
        out = ctypes.create_string_buffer(2)
        assert normalize(stereo_48k, len(stereo_48k), 48000, 2, 2, out, len(out)) == 2
        assert out.raw == struct.pack("<1h", 1000)

        sim = native_cosine_similarity([1.0, 0.0, 0.0], [1.0, 0.0, 0.0])
        assert sim is not None and abs(sim - 1.0) < 1e-9

        win = [math.sin(2.0 * math.pi * 16.0 * n / 512.0) for n in range(512)]
        pow_spec = native_fft_power_512(win)
        assert pow_spec is not None and len(pow_spec) == 257
        assert pow_spec[16] > 60000.0

        assert has_native_policy_abi()
        classify = native.eva_policy_classify_ha_domain
        classify.argtypes = [ctypes.c_char_p, ctypes.c_size_t]
        classify.restype = ctypes.c_int32
        assert classify(b"lock.front", 10) == 1
        assert classify(b"light.kitchen", 13) == 0
        for decide, args in (
            (native.eva_policy_decide_smart_home, (2, 0, 0, 0, 1)),
            (native.eva_policy_decide_cloud_failover, (0, 1, 1, 1, 0)),
        ):
            decide.argtypes = [ctypes.c_uint8] * 5
            decide.restype = ctypes.c_int32
            assert decide(*args) == 0


def test_sleep_time_consolidation_and_fase5b_acceptance_tracker(tmp_path: Any, monkeypatch: Any) -> None:
    from datetime import UTC, datetime, timedelta
    import json

    from eva.operations.sleep_time_consolidation import SleepTimeConsolidator

    rt_root = tmp_path / "rt"
    mp_dir = rt_root / "work" / "model-providers"
    mp_dir.mkdir(parents=True, exist_ok=True)

    # Seed duplicate person-card facts, completed + duplicate working-memory items, and orphaned skill
    (mp_dir / "owner-person-card.json").write_text(
        json.dumps(
            {
                "contract": "EvaOwnerPersonCard/v1",
                "facts": [
                    "Eigenaar werkt aan een Home Assistant Voice PE project in de keuken.",
                    "Eigenaar werkt aan een Home Assistant Voice PE project in de keuken.",
                    "Gezin gebruikt zonnepanelen en dynamische energieprijzen.",
                ],
            }
        ),
        encoding="utf-8",
    )
    (mp_dir / "hermes-working-memory.json").write_text(
        json.dumps(
            {
                "contract": "EvaHermesWorkingMemory/v1",
                "environment_and_active_jobs": [
                    "[x] Oude Zigbee migratie afgerond",
                    "Voice PE microfoon gain controleren",
                    "Voice PE microfoon gain controleren",
                ],
                "person_preferences": {
                    "owner": ["Korte antwoorden", "korte antwoorden"],
                    "person:partner": ["Recepten voor 2 personen"],
                },
            }
        ),
        encoding="utf-8",
    )
    (mp_dir / "learned-skills-index.json").write_text(
        json.dumps({"contract": "EvaLearnedSkillsIndex/v1", "skills": {"ghost_skill": {"skill_id": "ghost_skill"}}}),
        encoding="utf-8",
    )

    cons = SleepTimeConsolidator(rt_root, time_zone="UTC")

    # Daytime automatic check must NOT run
    daytime = datetime(2026, 12, 2, 14, 30, tzinfo=UTC)
    assert cons.maybe_run_nightly(now=daytime)["ran"] is False

    # Nightly 03:20 UTC quiet window runs cleanly at 0 LLM tokens and prunes duplicates + completed items
    night1 = datetime(2026, 12, 2, 3, 20, tzinfo=UTC)
    # A quiet night is not evidence that the household used this release.
    from eva.application.household_observation import HouseholdObservationLedger

    path = rt_root / "work/household-observation/ledger-v1.json"
    monkeypatch.delenv("EVA_HOUSEHOLD_OBSERVATION_FILE", raising=False)
    monkeypatch.setattr(cons, "_probe_live_rust_edge_active", lambda: False)
    ledger = HouseholdObservationLedger(
        state_file=path, release_id="rel-0123456789abcdef-0123456789abcdef", now=night1 - timedelta(days=2),
    )
    ledger.record_turn(principal_id="owner", channel="cockpit", used_model=False, elapsed_ms=2, now=night1 - timedelta(hours=12))
    res1 = cons.maybe_run_nightly(now=night1)
    assert res1["ran"] is True
    assert res1["summary"]["llm_tokens_spent"] == 0
    assert res1["summary"]["pruned_person_facts"] == 1
    assert res1["summary"]["pruned_working_memory"] == 3
    assert res1["summary"]["reconciled_skills"] == 1
    assert res1["fase5b_acceptance"]["consecutive_healthy_days"] == 1
    assert res1["fase5b_acceptance"]["ready_for_owner_signoff"] is False

    # Second automatic attempt 30 minutes later is blocked by the 20h Lean budget/cooldown gate
    assert cons.maybe_run_nightly(now=night1 + timedelta(minutes=30))["ran"] is False

    # Simulate 6 additional consecutive healthy nights -> reaches 7/7 Fase 5B target!
    for day_offset in range(1, 7):
        ledger.record_turn(principal_id="owner", channel="cockpit", used_model=False, elapsed_ms=2, now=night1 + timedelta(days=day_offset, hours=-12))
        r_day = cons.maybe_run_nightly(now=night1 + timedelta(days=day_offset))
        assert r_day["ran"] is True
    final_status = cons.status(now=night1 + timedelta(days=6))
    assert final_status["fase5b_acceptance"]["consecutive_healthy_days"] == 7
    assert final_status["fase5b_acceptance"]["ready_for_owner_signoff"] is True




