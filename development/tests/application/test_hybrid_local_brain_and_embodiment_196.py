"""End-to-end tests for Issue #196:
1. Hybrid 90%-local CPU nervous system & Local Basic (`4B-8B` Ollama/llama.cpp) brain profile.
2. Canonical `EvaSensoryFrame/v1` -> Brain -> `EvaActuatorIntent/v1` Embodiment Contract & safety bus.
"""

from __future__ import annotations

from dataclasses import replace
import json
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient
import httpx2
import pytest

from eva.adapters.api.appliance_wizard import create_appliance_wizard_app
from eva.adapters.model.pydantic_conversation import PydanticConversationModel
from eva.bootstrap.optional_model_providers import OptionalConversationModel, OptionalModelProviders
from eva.contracts.embodiment import (
    ActuatorIntent,
    ActuatorKind,
    SensoryFrame,
    SensorySourceKind,
    normalize_actuator_intent,
    normalize_sensory_frame,
)
from eva.operations.appliance_setup import ApplianceSetupService
from eva.operations.embodiment_bus import EmbodimentBus
from eva.operations.local_cpu_brain_profile import (
    LOCAL_BASIC_CORE_ACTIONS,
    LOCAL_BASIC_CPU_GUIDANCE_NL,
    apply_local_basic_cpu_turn_profile,
    build_hybrid_nervous_system_status,
    is_local_basic_cpu_connection,
)
from eva.operations.model_provider_settings import MODEL_PROVIDER_PRESETS


def _make_service(tmp_path: Path) -> ApplianceSetupService:
    return ApplianceSetupService(
        workspace=tmp_path / "ws",
        repo_root=Path(__file__).resolve().parents[3],
        runtime_root=tmp_path / "rt",
        dry_run_apply=True,
    )


def _paired_client(service: ApplianceSetupService) -> TestClient:
    app = create_appliance_wizard_app(service)
    client = TestClient(app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 53200))
    r = client.post("/internal/v1/appliance/pair-local", headers={"Origin": "http://127.0.0.1:8765"}, json={})
    assert r.status_code == 204
    return client


def test_sensory_frame_contract_unifies_wall_doorbell_and_robot_chassis(tmp_path: Path) -> None:
    bus = EmbodimentBus(tmp_path / "rt")

    # 1. Wall screen / room microphone utterance -> EvaSensoryFrame/v1 (including room/member sanitization)
    wall_frame = bus.ingest_voice_utterance(
        source_id="wand woonkamer",
        source_kind="wall_screen",
        transcript="Hé Eva, doe het licht aan",
        room_id="Grote Woonkamer",
        speaker_match={"status": "household_voice_candidate", "display_name": "Alex", "member_id": "Lid 1", "similarity_ppm": 880_000},
        occurred_at="2026-12-07T12:00:00+00:00",
    )
    assert wall_frame["contract"] == "EvaSensoryFrame/v1"
    assert wall_frame["identity_is_not_authentication"] is True
    assert wall_frame["room_id"] == "Grote_Woonkamer"
    assert wall_frame["speaker_candidate"] == {
        "status": "known_candidate",
        "person_label": "Alex",
        "member_id": "Lid_1",
        "similarity_ppm": 880_000,
    }
    # Pre-LLM /kluis secret commands must NEVER enter SensoryFrame transcripts
    with pytest.raises(ValueError):
        bus.ingest_voice_utterance(
            source_id="wand_woonkamer",
            source_kind="wall_screen",
            transcript="/kluis hue super-secret-pw",
        )

    # 2. Doorbell camera observation AND future robot-neck camera share the exact same contract
    camera_sources: tuple[tuple[SensorySourceKind, str], ...] = (
        ("doorbell_camera", "unifi_voordeur"),
        ("robot_chassis", "eva_bot_neck_cam"),
    )
    for src_kind, src_id in camera_sources:
        cam_frame = bus.ingest_camera_frame(
            source_id=src_id,
            source_kind=src_kind,
            room_id="hal",
            faces=[{"status": "known_candidate", "person_label": "Oma", "similarity_ppm": 812_000}],
            parcel_detected=True,
            occurred_at="2026-12-07T12:01:00+00:00",
        )
        assert cam_frame["contract"] == "EvaSensoryFrame/v1"
        assert cam_frame["source_kind"] == src_kind
        assert cam_frame["payload"]["parcel_detected"] is True

    # 3. Contract rejects frames claiming authentication or missing timezone
    bad = dict(wall_frame, identity_is_not_authentication=False)
    with pytest.raises(ValueError):
        normalize_sensory_frame(bad)
    with pytest.raises(ValueError):
        normalize_sensory_frame({**wall_frame, "occurred_at": "2026-12-07T12:00:00"})


def test_actuator_intent_safety_bounds_estop_and_plug_in_robot_driver(tmp_path: Path) -> None:
    rt = tmp_path / "rt"
    household_executed: list[dict[str, Any]] = []
    bus = EmbodimentBus(rt, household_handler=lambda intent: (household_executed.append(intent) or {"ok": True}))

    # 1. Blocked smart-home domains (lock, alarm_control_panel, shell_command, script) AND target/param mismatch fail validation
    for bad_ent in ("lock.voordeur", "alarm_control_panel.huis", "shell_command.rm_rf", "script.open_slot"):
        with pytest.raises(ValueError):
            normalize_actuator_intent({
                "contract": "EvaActuatorIntent/v1",
                "intent_id": "act_bad_1",
                "created_at": "2026-12-07T12:02:00+00:00",
                "target_id": bad_ent,
                "actuator_kind": "smart_home_entity",
                "action": "turn_on",
                "parameters": {"entity_id": bad_ent},
                "safety_class": "bounded_household",
                "requires_embodiment_driver": False,
            })
    # Attempted bypass: blocked target_id paired with benign entity_id parameter must ALSO fail!
    with pytest.raises(ValueError):
        normalize_actuator_intent({
            "contract": "EvaActuatorIntent/v1",
            "intent_id": "act_bypass_1",
            "created_at": "2026-12-07T12:02:00+00:00",
            "target_id": "lock.voordeur",
            "actuator_kind": "smart_home_entity",
            "action": "turn_on",
            "parameters": {"entity_id": "light.woonkamer"},
            "safety_class": "bounded_household",
            "requires_embodiment_driver": False,
        })
    # Unsupported extra motor parameters on robot_locomotion / robot_neck_gaze must fail!
    with pytest.raises(ValueError):
        ActuatorIntent(
            intent_id="act_extra_motor",
            created_at="2026-12-07T12:03:00+00:00",
            target_id="chassis_base",
            actuator_kind="robot_locomotion",
            action="drive_twist",
            parameters={"linear_mm_s": 100, "angular_deg_s": 0, "duration_ms": 500, "raw_pwm_override": 999},
            safety_class="physical_motion_gated",
            requires_embodiment_driver=True,
        ).to_contract_dict()

    # 2. Safe household smart-home entity dispatches cleanly (and blocks in guest mode!)
    light_intent = ActuatorIntent(
        intent_id="act_light_1",
        created_at="2026-12-07T12:02:05+00:00",
        target_id="light.woonkamer",
        actuator_kind="smart_home_entity",
        action="turn_on",
        parameters={"entity_id": "light.woonkamer", "brightness_pct": 70},
        safety_class="bounded_household",
        requires_embodiment_driver=False,
    )
    res_l = bus.dispatch_intent(light_intent)
    assert res_l["ok"] is True and res_l["status"] == "executed_household"
    assert len(household_executed) == 1

    # 3. Physical robot locomotion enforces speed/duration bounds and fails closed when no chassis is attached
    with pytest.raises(ValueError):
        ActuatorIntent(
            intent_id="act_fast_1",
            created_at="2026-12-07T12:03:00+00:00",
            target_id="chassis_base",
            actuator_kind="robot_locomotion",
            action="drive_twist",
            parameters={"linear_mm_s": 1500, "angular_deg_s": 0, "duration_ms": 500},
            safety_class="physical_motion_gated",
            requires_embodiment_driver=True,
        ).to_contract_dict()

    safe_drive = ActuatorIntent(
        intent_id="act_drive_1",
        created_at="2026-12-07T12:03:05+00:00",
        target_id="chassis_base",
        actuator_kind="robot_locomotion",
        action="drive_twist",
        parameters={"linear_mm_s": 250, "angular_deg_s": 15, "duration_ms": 1200},
        safety_class="physical_motion_gated",
        requires_embodiment_driver=True,
    )
    no_drv = bus.dispatch_intent(safe_drive)
    assert no_drv["ok"] is False and no_drv["status"] == "embodiment_driver_not_attached"

    # 4. Registering a future LeRobot/ROS2 adapter executes valid motion AND halts immediately on E-Stop!
    driver_log: list[str] = []

    class FakeLeRobotDriver:
        driver_id = "lerobot_kiwi_v1"
        supported_kinds: frozenset[ActuatorKind] = frozenset({"robot_locomotion", "robot_neck_gaze"})

        def execute(self, intent: dict[str, Any]) -> dict[str, Any]:
            driver_log.append(f"exec:{intent['action']}")
            return {"ok": True, "odometry_mm": 300}

        def emergency_stop(self) -> None:
            driver_log.append("ESTOP_HALT")

    bus.register_driver(FakeLeRobotDriver())
    ok_drv = bus.dispatch_intent(safe_drive)
    assert ok_drv["ok"] is True and ok_drv["status"] == "executed_physical"
    assert driver_log == ["exec:drive_twist"]

    bus.engage_emergency_stop("obstacle_detected")
    assert "ESTOP_HALT" in driver_log
    halted = bus.dispatch_intent(safe_drive)
    assert halted["ok"] is False and halted["status"] == "blocked_emergency_stop"

    bus.clear_emergency_stop()
    resumed = bus.dispatch_intent(safe_drive)
    assert resumed["ok"] is True and resumed["status"] == "executed_physical"

    # 5. Even if disk write fails during E-Stop, physical driver STILL halts and in-memory latch blocks motion!
    driver_log.clear()
    orig_mutate = bus._mutate_state
    bus._mutate_state = lambda _m: (_ for _ in ()).throw(OSError("disk full"))  # type: ignore[method-assign]
    try:
        with pytest.raises(OSError):
            bus.engage_emergency_stop("disk_full_obstacle")
        assert driver_log == ["ESTOP_HALT"]
        assert bus.dispatch_intent(safe_drive)["status"] == "blocked_emergency_stop"
    finally:
        bus._mutate_state = orig_mutate  # type: ignore[method-assign]
        bus.clear_emergency_stop()
        bus.clear_drivers()


def test_local_basic_cpu_brain_profile_compacts_tools_and_runs_keyless_ollama(tmp_path: Path) -> None:
    from tests.model.test_pydantic_conversation_model import CALL, RECEIPT, TOOL, _identity, _memory, _turn

    # 1. Presets include CPU-friendly 7B defaults without API keys
    ollama_preset = next(p for p in MODEL_PROVIDER_PRESETS if p["preset_id"] == "ollama_local")
    assert ollama_preset["default_model"] == "qwen2.5:7b"
    assert ollama_preset["requires_api_key"] is False

    # 2. Local CPU connection detection (including >=27B quantized GGUF staying in Smart Mode) & compact toolset pruning
    assert is_local_basic_cpu_connection({"endpoint": "http://127.0.0.1:11434/v1", "model": "qwen2.5:7b"}) is True
    assert is_local_basic_cpu_connection({"endpoint": "http://127.0.0.1:8081/v1", "model": "qwen2.5-7b-instruct-q4_k_m.gguf"}) is True
    assert is_local_basic_cpu_connection({"endpoint": "http://127.0.0.1:8081/v1", "model": "llama-3.3-70b-instruct-q4_k_m.gguf"}) is False
    assert is_local_basic_cpu_connection({"endpoint": "http://127.0.0.1:11434/v1", "model": "qwen2.5:32b-q4_k_m"}) is False
    assert is_local_basic_cpu_connection({"endpoint": "https://api.openai.com/v1", "model": "gpt-6.2-astra"}) is False

    full_actions = (
        "control_or_read_smart_home",
        "send_camera_photo",
        "discover_tools",
        "use_vault_service",
        "beheer_gezinsbord",
        "beheer_wandscherm",
        "beheer_dagelijkse_automatiseringen",
        "beheer_gezins_kennisbank",
        "toon_interactieve_kaart",
        "aide2_zelfontwikkeling_en_herstel",
        "voer_systeem_en_engineering_uit",
        "bestuur_echte_browser",
        "maak_en_publiceer_creatie",
        "improve_isolated_repository",
        "home_assistant_request",
        "read_home_assistant_inventory",
    )
    many_notes = tuple([f"Achtergrondnotitie {i}" for i in range(10)] + [
        "Huidige gesprekspartner: Oma (rol: familie_extern, stad: Zwolle). Deel geen privégegevens en bedien het huis niet.",
        "Huisbewustzijn: woonkamer 20.5C.",
    ])
    compacted = apply_local_basic_cpu_turn_profile({"available_actions": full_actions, "self_context": many_notes})
    assert set(compacted["available_actions"]).issubset(LOCAL_BASIC_CORE_ACTIONS)
    assert "control_or_read_smart_home" in compacted["available_actions"]
    assert "send_camera_photo" in compacted["available_actions"]
    assert len(compacted["available_actions"]) == 8
    assert any("familie_extern" in n for n in compacted["self_context"])
    assert any("Huisbewustzijn" in n for n in compacted["self_context"])
    assert LOCAL_BASIC_CPU_GUIDANCE_NL in compacted["self_context"]

    # Step 2 after discover_tools unlocks discovered tools so 2-step tool use succeeds
    from eva.application.conversation import ConversationActionCall, ConversationActionReceipt

    disc_receipt = ConversationActionReceipt(
        call=ConversationActionCall(call_id="c_disc", name="discover_tools", arguments={"query": "kaart"}),
        output={"ok": True, "tools": [{"name": "toon_interactieve_kaart"}]},
    )
    step2_compacted = apply_local_basic_cpu_turn_profile({
        "available_actions": (*full_actions, "use_connector_tool"),
        "completed_action": disc_receipt,
    })
    assert "toon_interactieve_kaart" in step2_compacted["available_actions"]

    conn_disc_receipt = ConversationActionReceipt(
        call=ConversationActionCall(call_id="c_cdisc", name="discover_connector_tools", arguments={"query": "agenda"}),
        output={"ok": True, "matches": [{"tool_id": "ext_cal_list"}]},
    )
    step2_conn = apply_local_basic_cpu_turn_profile({
        "available_actions": (*full_actions, "discover_connector_tools", "use_connector_tool"),
        "completed_action": conn_disc_receipt,
    })
    assert "use_connector_tool" in step2_conn["available_actions"]

    # 3. End-to-end keyless local Ollama (`127.0.0.1:11434/v1`) turn through OptionalConversationModel (`€0`)
    seen_bodies: list[dict[str, Any]] = []

    def local_ollama_handler(request: httpx2.Request) -> httpx2.Response:
        body = json.loads(request.content)
        seen_bodies.append(body)
        if not body.get("stream"):
            tname = body["tools"][0]["function"]["name"]
            return httpx2.Response(
                200,
                json={
                    "id": "ollama-chk",
                    "object": "chat.completion",
                    "created": 1,
                    "model": body["model"],
                    "choices": [{
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": None,
                            "tool_calls": [{"id": "c1", "type": "function", "function": {"name": tname, "arguments": '{"echoed":"eva-provider-check"}'}}],
                        },
                        "finish_reason": "tool_calls",
                    }],
                    "usage": {"prompt_tokens": 24, "completion_tokens": 8, "total_tokens": 32},
                },
            )
        has_tool_reply = any(m.get("role") == "tool" for m in body["messages"])
        delta = (
            {"content": "Lokaal op CPU geregeld zonder cloudkosten!"}
            if has_tool_reply
            else {"tool_calls": [{"index": 0, "id": CALL.call_id, "type": "function", "function": {"name": TOOL.name, "arguments": json.dumps(CALL.arguments)}}]}
        )
        c1 = {"id": "ol-1", "object": "chat.completion.chunk", "created": 1, "model": body["model"], "choices": [{"index": 0, "delta": delta, "finish_reason": "stop" if has_tool_reply else "tool_calls"}]}
        c2 = {"id": "ol-1", "object": "chat.completion.chunk", "created": 1, "model": body["model"], "choices": [], "usage": {"prompt_tokens": 28, "completion_tokens": 9, "total_tokens": 37}}
        return httpx2.Response(200, headers={"content-type": "text/event-stream"}, text=f"data: {json.dumps(c1)}\n\ndata: {json.dumps(c2)}\n\ndata: [DONE]\n\n")

    baseline = PydanticConversationModel(auth_file=tmp_path / "no-codex-auth", conversation_tools=(TOOL,))
    mp_dir = tmp_path / "rt" / "work" / "model-providers"
    control = OptionalModelProviders(baseline, mp_dir, transport=httpx2.MockTransport(local_ollama_handler))
    conn_id = control.settings.configure(
        kind="openai_compatible",
        label="Ollama Lokaal CPU",
        model="qwen2.5:7b",
        endpoint="http://127.0.0.1:11434/v1",
        api_key="",  # Keyless €0 local CPU endpoint!
    )
    assert control.check(conn_id)["connections"][0]["check_state"] == "ready"
    control.settings.select(conn_id)

    hybrid_st = build_hybrid_nervous_system_status(tmp_path / "rt")
    assert hybrid_st["brain_socket"]["mode"] == "local_basic_cpu"
    assert hybrid_st["local_cpu_senses_and_reflexes"]["gpu_required"] is False

    model = OptionalConversationModel(baseline, control)
    turn = replace(_turn(), conversation_id="telegram:local_cpu")
    step1 = model.generate(turn, _identity(), _memory(), (), available_actions=(TOOL.name,))
    assert step1.action_call == CALL
    assert "prompt_cache_key" not in seen_bodies[-1]
    sent_max = seen_bodies[-1].get("max_completion_tokens") or seen_bodies[-1].get("max_tokens")
    assert isinstance(sent_max, int) and sent_max <= 1024
    step2 = model.generate(turn, _identity(), _memory(), (), completed_action=RECEIPT, available_actions=(TOOL.name,))
    assert step2.text == "Lokaal op CPU geregeld zonder cloudkosten!"


def test_wizard_hybrid_embodiment_and_estop_api_endpoints(tmp_path: Path) -> None:
    svc = _make_service(tmp_path)
    client = _paired_client(svc)

    st = client.get("/internal/v1/appliance/living/hybrid-embodiment")
    assert st.status_code == 200
    doc = st.json()
    assert doc["contract"] == "EvaHybridNervousSystemStatus/v1"
    assert doc["embodiment"]["emergency_stop_latched"] is False

    # Register an in-process physical driver and verify cross-instance HTTP E-Stop halts it immediately
    halt_calls: list[str] = []

    class ApiAttachedDriver:
        driver_id = "reachy_neck_v1"
        supported_kinds: frozenset[ActuatorKind] = frozenset({"robot_neck_gaze"})

        def execute(self, intent: dict[str, Any]) -> dict[str, Any]:
            return {"ok": True}

        def emergency_stop(self) -> None:
            halt_calls.append("HALTED")

    bus = EmbodimentBus(svc.runtime_root)
    # Pre-LLM /kluis commands must NEVER enter EmbodimentBus
    client.post(
        "/internal/v1/appliance/living/turn",
        headers={"Origin": "http://127.0.0.1:8765"},
        json={"text": "/kluis demo secret123", "surface": "wall"},
    )
    assert bus.status()["frames_ingested"] == 0

    client.post(
        "/internal/v1/appliance/living/turn",
        headers={"Origin": "http://127.0.0.1:8765"},
        json={"text": "doei", "surface": "wall", "room_id": "Grote Woonkamer"},
    )
    assert bus.status()["frames_ingested"] >= 1

    # Doorbell TTS routes through EmbodimentBus only when a speaker entity exists
    from eva.operations.doorbell_reflex import DoorbellReflexController

    db = DoorbellReflexController(
        ha_url="http://127.0.0.1:8123",
        ha_token="fake-token",
        mp_dir=svc.runtime_root / "work" / "model-providers",
    )
    assert db.speak_on_doorbell("", "Hoi!") is False
    assert bus.status()["intents_dispatched"] == 0
    bus.register_driver(ApiAttachedDriver())
    try:
        bad_bool = client.post(
            "/internal/v1/appliance/living/embodiment/estop",
            headers={"Origin": "http://127.0.0.1:8765"},
            json={"engage": "false"},
        )
        assert bad_bool.status_code == 400

        estop = client.post(
            "/internal/v1/appliance/living/embodiment/estop",
            headers={"Origin": "http://127.0.0.1:8765"},
            json={"engage": True, "reason": "test_halt"},
        )
        assert estop.status_code == 200 and estop.json()["emergency_stop_latched"] is True
        assert halt_calls == ["HALTED"]
    finally:
        bus.clear_drivers()

    # Guest mode blocks clearing E-Stop and blocks reading hybrid-embodiment status!
    st_doc = svc._load_state()
    st_doc["guest_mode_active"] = True
    svc._save_state(st_doc)
    assert client.get("/internal/v1/appliance/living/hybrid-embodiment").status_code == 403
    assert client.post(
        "/internal/v1/appliance/living/embodiment/estop",
        headers={"Origin": "http://127.0.0.1:8765"},
        json={"engage": False},
    ).status_code == 403
