"""Tests for Eva's Bio-Homeostatic Pulse and Theory-of-Mind Engine."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from eva.application.living_entity_pulse import (
    HomeostaticDrives,
    LivingEntityPulseEngine,
    ResidentMindState,
)


def test_only_measured_input_changes_the_facade_and_outputs_stay_bounded() -> None:
    engine = LivingEntityPulseEngine(initial_drives=HomeostaticDrives(anticipation=0.25))
    before = engine.snapshot()
    engine.evolve(now=datetime.now(UTC) + timedelta(days=1))
    assert engine.snapshot().drives == before.drives
    for level, expected in ((10.0, 1.0), (-10.0, 0.0)):
        engine.evolve(sensory_input={"arousal": level})
        assert engine.snapshot().drives.anticipation == expected


def test_stimulus_alone_does_not_invent_people_or_start_an_analysis() -> None:
    engine = LivingEntityPulseEngine()
    initial = engine.snapshot()
    engine.apply_sensory_stimulus(kind="conversation_turn", intensity=0.85)
    after = engine.snapshot()
    assert after.drives.anticipation > initial.drives.anticipation
    assert after.synaptic_memory.updates_count == 1
    assert not after.residents and not after.jarvis_staged_actions
    assert after.causal_graph is None and after.last_analysis is None


def test_resident_feedback_updates_only_the_matching_person() -> None:
    engine = LivingEntityPulseEngine()
    first = engine.upsert_resident(ResidentMindState("resident:first", "First"))
    engine.record_resident_signal(principal_id="resident:second", actual_receptivity=0.2, observed_mood="druk")
    one, two = engine.snapshot().residents
    assert one == first and two.social_receptivity == 0.2 and two.perceived_mood == "druk"
    assert engine.record_resident_signal(principal_id=two.principal_id, actual_receptivity=1.5).social_receptivity == 1


def test_dashboard_reports_only_active_engines_and_keeps_v1_routes(tmp_path, monkeypatch) -> None:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from eva.adapters.api.dashboard_access import DashboardAccess
    from eva.adapters.api.dashboard_cortex import install_dashboard_cortex

    monkeypatch.setenv("EVA_MODEL_PROVIDER_DIRECTORY", str(tmp_path))
    monkeypatch.setenv("EVA_SUBSCRIPTION_STATE_FILE", str(tmp_path / "subscription-llm-state.json"))

    class DummyRuntime:
        pass

    app = FastAPI()
    install_dashboard_cortex(app, access=DashboardAccess(None), runtime=DummyRuntime())
    client = TestClient(app)

    res_html = client.get("/internal/v1/dashboard/cortex")
    assert res_html.status_code == 200
    assert "Eva — Living Entity Cortex" in res_html.text

    res_state = client.get("/internal/v1/dashboard/cortex/state")
    assert res_state.status_code == 200
    body = res_state.json()
    assert body["contract"] == "EvaLivingCortexState/v1"
    assert body["architecture"]["native_c_simd_fastpath"] is False
    assert body["architecture"]["pydantic_v2_rust_core"] is True
    assert body["subscriptions"]["api_keys_required"] is False
    assert len(body["subscriptions"]["providers"]) == 3

    res_sub = client.post(
        "/internal/v1/dashboard/cortex/subscription",
        json={"provider_id": "claude_subscription", "auto_fallback": True},
    )
    assert res_sub.status_code == 200
    assert res_sub.json()["subscriptions"]["selected_provider"] == "claude_subscription"

    res_stim = client.post(
        "/internal/v1/dashboard/cortex/stimulus",
        json={
            "kind": "resident_feedback",
            "actual_receptivity": 0.2,
            "observed_mood": "druk",
            "context_hypothesis": "In vergadering",
        },
    )
    assert res_stim.status_code == 200
    assert "residents" not in res_stim.json()["pulse"]
    assert "druk" not in str(res_stim.json()["pulse"])


def test_real_neural_provider_two_phase_hindsight_recall_and_no_scripted_fallback(tmp_path) -> None:
    import json
    from dataclasses import replace
    from types import SimpleNamespace
    import httpx2
    import pytest
    from eva.adapters.model.contracts import ConversationModelError
    from eva.adapters.model.pydantic_conversation import PydanticConversationModel
    from eva.application.conversation import (
        DEFERRED_MEMORY_PROJECTION,
        MEMORY_SEARCH_ACTION,
        ConversationActionReceipt,
    )
    from eva.bootstrap.optional_model_providers import OptionalConversationModel, OptionalModelProviders
    from tests.model.test_pydantic_conversation_model import TOOL, _identity, _memory, _turn

    sub_dir = tmp_path / "model-providers"
    sub_dir.mkdir(parents=True, mode=0o700)
    (sub_dir / "subscription-llm-state.json").write_text(
        json.dumps({"selected_provider": "gemini_argon", "auto_fallback": True}),
        encoding="utf-8",
    )

    # Without any real configured/working LLM credentials, OptionalConversationModel MUST raise
    # a real ConversationModelError and NEVER emit fake scripted strings!
    unconfigured_baseline = PydanticConversationModel(
        auth_file=tmp_path / "no-key",
        conversation_tools=(TOOL,),
    )
    unconfigured_control = OptionalModelProviders(unconfigured_baseline, sub_dir)
    unconfigured_model = OptionalConversationModel(unconfigured_baseline, unconfigured_control)
    turn = replace(_turn(), conversation_id="dashboard:owner", text="Wat weet je over Lola en gezond eten op maandag?")
    with pytest.raises(ConversationModelError):
        unconfigured_model.generate(turn, _identity(), _memory(), ())

    # Now wire a real OpenAI-compatible SDK stream over MockTransport (including keyless local Ollama preset!)
    def neural_handler(request):
        body = json.loads(request.content)
        if not body.get("stream"):
            name = body["tools"][0]["function"]["name"]
            return httpx2.Response(
                200,
                json={
                    "id": "chk-local",
                    "object": "chat.completion",
                    "created": 1,
                    "model": body["model"],
                    "choices": [
                        {
                            "index": 0,
                            "message": {
                                "role": "assistant",
                                "content": None,
                                "tool_calls": [
                                    {
                                        "id": "call_chk",
                                        "type": "function",
                                        "function": {"name": name, "arguments": '{"echoed":"eva-provider-check"}'},
                                    }
                                ],
                            },
                            "finish_reason": "tool_calls",
                        }
                    ],
                    "usage": {"prompt_tokens": 18, "completion_tokens": 7, "total_tokens": 25},
                },
            )
        has_tool_result = any(m.get("role") == "tool" for m in body.get("messages", []))
        if not has_tool_result:
            delta = {
                "tool_calls": [
                    {
                        "index": 0,
                        "id": "call_mem_1",
                        "type": "function",
                        "function": {
                            "name": MEMORY_SEARCH_ACTION,
                            "arguments": json.dumps({"query_text": "Lola maandag gezond eten"}),
                        },
                    }
                ]
            }
            finish = "tool_calls"
        else:
            delta = {"content": "Op maandag en dinsdag kook je graag iets gezonds samen met Lola."}
            finish = "stop"
        chunk = {
            "id": "chat-1",
            "object": "chat.completion.chunk",
            "created": 1,
            "model": body["model"],
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
        }
        usage = {
            "id": "chat-1",
            "object": "chat.completion.chunk",
            "created": 1,
            "model": body["model"],
            "choices": [],
            "usage": {"prompt_tokens": 44, "completion_tokens": 16, "total_tokens": 60},
        }
        wire = f"data: {json.dumps(chunk)}\n\ndata: {json.dumps(usage)}\n\ndata: [DONE]\n\n"
        return httpx2.Response(200, headers={"content-type": "text/event-stream"}, text=wire)

    real_dir = tmp_path / "real-providers"
    control = OptionalModelProviders(
        unconfigured_baseline,
        real_dir,
        transport=httpx2.MockTransport(neural_handler),
    )
    assert len(control.status()["presets"]) >= 14
    local_id = control.settings.configure(
        kind="openai_compatible",
        label="Ollama Lokaal",
        model="qwen2.5:14b",
        endpoint="http://host.docker.internal:11434/v1",
        api_key="",
    )
    assert control.check(local_id)["connections"][0]["check_state"] == "ready"
    control.settings.select(local_id)
    model = OptionalConversationModel(unconfigured_baseline, control)

    deferred_mem = replace(
        _memory(),
        recall=_memory().recall.model_copy(update={"projection_version": DEFERRED_MEMORY_PROJECTION}),
        confirmed_facts=(),
    )
    phase0 = model.generate(
        turn,
        _identity(),
        deferred_mem,
        (),
    )
    assert phase0.action_call is not None
    assert phase0.action_call.name == MEMORY_SEARCH_ACTION
    assert phase0.provider == "openai_compatible:qwen2.5:14b"

    recalled_mem = _memory()
    mem_receipt = ConversationActionReceipt(
        call=phase0.action_call,
        output={"result_count": 1, "conversation_exchanges": []},
    )
    phase1 = model.generate(
        turn,
        _identity(),
        recalled_mem,
        (),
        completed_action=mem_receipt,
    )
    assert phase1.action_call is None
    assert "Lola" in (phase1.text or "") and "maandag" in (phase1.text or "")
    assert phase1.provider == "openai_compatible:qwen2.5:14b"


def test_retired_controls_never_report_success_or_increment_any_counter(tmp_path, monkeypatch) -> None:
    from types import SimpleNamespace
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from eva.adapters.api.dashboard_access import DashboardAccess
    from eva.adapters.api.dashboard_cortex import install_dashboard_cortex

    monkeypatch.setenv("EVA_MODEL_PROVIDER_DIRECTORY", str(tmp_path))
    engine = LivingEntityPulseEngine()
    runtime = SimpleNamespace(_living_pulse_engine=engine)
    app = FastAPI()
    install_dashboard_cortex(app, access=DashboardAccess(), runtime=runtime)
    base = "/internal/v1/dashboard/cortex/"
    with TestClient(app) as client:
        for route, payload in (("routine", {"is_exception": True}),
                               ("source-watch", {"watch_id": "test", "access_available": False}),
                               *(("responsibility", {"action": action})
                                 for action in ("adopt", "pause", "resume", "rollback", "take_over", "retire"))):
            response = client.post(base + route, json=payload)
            assert response.status_code == 410 and "niets gewijzigd" in response.json()["detail"]
            assert client.post(base + route, json={"unexpected": True}).status_code == 422
        assert engine.snapshot().synaptic_memory.updates_count == 0
        assert engine.snapshot().jarvis_staged_actions == ()
        assert len(client.get(base + "state").json()["cloud_providers"]["presets"]) >= 14


def test_sleep_consolidation_and_cloud_failover(
    tmp_path, monkeypatch
) -> None:
    import json
    from dataclasses import replace
    import httpx2
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from eva.adapters.api.dashboard_access import DashboardAccess
    from eva.adapters.api.dashboard_cortex import install_dashboard_cortex
    from eva.adapters.model.contracts import ConversationModelError
    from eva.adapters.model.pydantic_conversation import PydanticConversationModel
    from eva.bootstrap.optional_model_providers import OptionalConversationModel, OptionalModelProviders
    from tests.model.test_pydantic_conversation_model import _identity, _memory, _turn

    # Sleep Consolidation ("Dromen"), Jarvis Staged Actions & Persistence
    persist_file = tmp_path / "living-cortex-jarvis.json"
    engine = LivingEntityPulseEngine(persist_path=persist_file)
    engine.record_turn(principal_id="person:jaap", user_text="Hoe is het?")
    sleep_summary = engine.run_sleep_consolidation()
    assert sleep_summary.cycles_completed == 1
    assert sleep_summary.causal_edges_discovered == 0
    assert engine.decide_jarvis_staged_action("jarvis-stage-mon-tue-menu") is None
    reloaded = LivingEntityPulseEngine(persist_path=persist_file).snapshot()
    assert reloaded.last_analysis is None and reloaded.jarvis_staged_actions == ()

    # Cortex Cockpit UI & Endpoints (no fake "1-Klik Zonder API-Key" text, real Cloud Configurator)
    mp_dir = tmp_path / "mp-cortex"
    monkeypatch.setenv("EVA_MODEL_PROVIDER_DIRECTORY", str(mp_dir))
    monkeypatch.setenv("EVA_SUBSCRIPTION_STATE_FILE", str(mp_dir / "subscription-llm-state.json"))

    class DummyRuntime:
        _living_pulse_engine = engine

    app = FastAPI()
    install_dashboard_cortex(app, access=DashboardAccess(None), runtime=DummyRuntime())
    client = TestClient(app)

    html = client.get("/internal/v1/dashboard/cortex").text
    assert "Van context naar actie." in html
    assert "Multi-Brein Cloud &amp; Optioneel Lokaal LLM Beheer" in html or "Multi-Brein Cloud & Optioneel Lokaal LLM Beheer" in html
    assert "Onderzochte signalen" in html and "Geobserveerde stemming" not in html
    assert "1-Klik Zonder API-Key" not in html
    assert "1-Klik Abonnements-LLM Kiezer" not in html

    res_glb = client.get("/internal/v1/dashboard/cortex/assets/eva.glb")
    assert res_glb.status_code == 200
    assert res_glb.headers["content-type"] == "model/gltf-binary"
    assert len(res_glb.content) > 5_000_000

    for js_asset in ("three.core.min.js", "three.module.min.js", "BufferGeometryUtils.js", "GLTFLoader.js"):
        res_js = client.get(f"/internal/v1/dashboard/cortex/assets/{js_asset}")
        assert res_js.status_code == 200
        assert "javascript" in res_js.headers["content-type"]

    assert client.get("/internal/v1/dashboard/cortex/assets/unknown.txt").status_code == 404

    res_cp = client.post(
        "/internal/v1/dashboard/cortex/cloud-provider",
        json={
            "action": "configure_and_activate",
            "kind": "gemini",
            "label": "Google Gemini Cloud",
            "model": "gemini-2.5-pro",
            "endpoint": "https://generativelanguage.googleapis.com/v1beta/openai",
            "api_key": "synthetic-gemini-key-never-echoed",
            "connection_id": "",
        },
    )
    assert res_cp.status_code == 200
    cp_json_str = json.dumps(res_cp.json())
    assert "synthetic-gemini-key-never-echoed" not in cp_json_str
    assert any(c["kind"] == "gemini" for c in res_cp.json()["cloud_providers"]["connections"])

    res_sleep = client.post("/internal/v1/dashboard/cortex/sleep-consolidate", json={})
    assert res_sleep.status_code == 200
    assert res_sleep.json()["pulse"]["last_sleep_consolidation"]["cycles_completed"] == 2

    res_jarvis = client.post(
        "/internal/v1/dashboard/cortex/jarvis-action",
        json={"action_id": "jarvis-stage-cloud-failover-guard", "decision": "confirm"},
    )
    assert res_jarvis.status_code == 409

    # Multi-Brain Cloud Failover: when primary OpenAI Codex hits 429, fail over to verified Gemini Cloud!
    gemini_calls = []

    def gemini_mock_handler(request):
        body = json.loads(request.content)
        gemini_calls.append(body)
        if not body.get("stream"):
            name = body["tools"][0]["function"]["name"]
            return httpx2.Response(
                200,
                json={
                    "id": "chk-1",
                    "object": "chat.completion",
                    "created": 1,
                    "model": body["model"],
                    "choices": [
                        {
                            "index": 0,
                            "message": {
                                "role": "assistant",
                                "content": None,
                                "tool_calls": [
                                    {
                                        "id": "call_chk",
                                        "type": "function",
                                        "function": {"name": name, "arguments": '{"echoed":"eva-provider-check"}'},
                                    }
                                ],
                            },
                            "finish_reason": "tool_calls",
                        }
                    ],
                    "usage": {"prompt_tokens": 20, "completion_tokens": 8, "total_tokens": 28},
                },
            )
        chunk = {
            "id": "gem-stream-1",
            "object": "chat.completion.chunk",
            "created": 1,
            "model": body["model"],
            "choices": [
                {
                    "index": 0,
                    "delta": {"content": "Hoi Jaap! Ik draai nu naadloos via Google Gemini Cloud."},
                    "finish_reason": "stop",
                }
            ],
        }
        usage = {
            "id": "gem-stream-1",
            "object": "chat.completion.chunk",
            "created": 1,
            "model": body["model"],
            "choices": [],
            "usage": {"prompt_tokens": 42, "completion_tokens": 14, "total_tokens": 56},
        }
        wire = f"data: {json.dumps(chunk)}\n\ndata: {json.dumps(usage)}\n\ndata: [DONE]\n\n"
        return httpx2.Response(200, headers={"content-type": "text/event-stream"}, text=wire)

    failover_dir = tmp_path / "failover-providers"
    failover_dir.mkdir(parents=True, mode=0o700)
    (failover_dir / "subscription-llm-state.json").write_text(
        json.dumps({"selected_provider": "openai_codex", "auto_fallback": True}),
        encoding="utf-8",
    )
    baseline = PydanticConversationModel(auth_file=tmp_path / "no-codex")
    control = OptionalModelProviders(
        baseline,
        failover_dir,
        transport=httpx2.MockTransport(gemini_mock_handler),
    )
    gem_id = control.settings.configure(
        kind="gemini",
        label="Gemini Cloud Backup",
        model="gemini-2.5-pro",
        endpoint="",
        api_key="synthetic-gemini-backup-key",
    )
    chk_status = control.check(gem_id)
    assert chk_status["connections"][0]["check_state"] == "ready"

    # Simulate primary OpenAI Codex being selected as default (`selected_id == None`) and hitting HTTP 429:
    from eva.adapters.model.contracts import ConversationModelRateLimited
    from types import SimpleNamespace
    monkeypatch.setattr(baseline, "credential_status", lambda: SimpleNamespace(ready=True, state="ready"))
    orig_cls_gen = PydanticConversationModel.generate

    def conditional_gen(self_model, turn_arg, *a, **kw):
        if self_model is baseline:
            raise ConversationModelRateLimited("HTTP 429 usage_limit_reached")
        return orig_cls_gen(self_model, turn_arg, *a, **kw)

    monkeypatch.setattr(PydanticConversationModel, "generate", conditional_gen)

    multi_brain = OptionalConversationModel(baseline, control)
    failover_turn = replace(_turn(), conversation_id="telegram:6034485735", text="Hoi Eva, hoe gaat het?")
    failover_res = multi_brain.generate(failover_turn, _identity(), _memory(), ())
    assert failover_res.provider == "gemini:gemini-2.5-pro"
    assert "Google Gemini Cloud" in failover_res.text


def test_household_head_regie_end_to_end(tmp_path) -> None:
    import json
    from dataclasses import replace
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from eva.adapters.api.dashboard_access import DashboardAccess
    from eva.adapters.api.dashboard_cortex import install_dashboard_cortex
    from eva.application.household_head_settings import (
        DEFAULT_LOLA_TELEGRAM_ID,
        DEFAULT_OWNER_TELEGRAM_ID,
        HouseholdHeadSettings,
    )
    from eva.operations.model_provider_settings import ModelProviderSettings

    persist_file = tmp_path / "living-ode.json"
    engine1 = LivingEntityPulseEngine(persist_path=persist_file)
    engine1.apply_sensory_stimulus(kind="conversation_turn", intensity=0.85)
    snap1 = engine1.snapshot().to_payload()
    assert "liquid_ode" in snap1
    assert snap1["liquid_ode"]["native_c_active"] is False
    engine2 = LivingEntityPulseEngine(persist_path=persist_file)
    assert engine2.snapshot().synaptic_memory.updates_count == 0

    # Unprovisioned read-only invariant (must NOT create storage directory!)
    unprov_dir = tmp_path / "unprovisioned-hh"
    hh_ro = HouseholdHeadSettings(unprov_dir)
    ro_status = hh_ro.status()
    assert not unprov_dir.exists()
    member_names = [m["display_name"] for m in ro_status["members"]]
    assert member_names == ["Jaap", "Lola"]

    # 256-bit single-use Telegram invite: sha256-only on disk, single-use burn, guest privacy boundary
    hh_dir = tmp_path / "provisioned-hh"
    hh = HouseholdHeadSettings(hh_dir)
    hh.register_bot_username("EvaThuisBot")
    inv = hh.create_invite(label="Sanne", role="gast", notes="Buurvrouw")
    assert inv["deep_link"].startswith("https://t.me/EvaThuisBot?start=inv_")
    raw_token = inv["start_command"].split(" ", 1)[1]

    disk_text = (hh_dir / "household-head-state.json").read_text(encoding="utf-8")
    assert raw_token not in disk_text
    assert "token_sha256" in disk_text

    # Stranger with wrong token -> None
    assert hh.redeem_telegram_invite(raw_token="inv_" + "A" * 43, telegram_user_id=999111222) is None

    # Valid redemption -> admitted once as gast
    redeemed = hh.redeem_telegram_invite(
        raw_token=raw_token,
        telegram_user_id=888777666,
        first_name="Sanne",
        username="sanne_nl",
    )
    assert redeemed is not None and redeemed["admitted"] is True
    assert redeemed["member"]["role"] == "gast"

    # Replay of exact same token -> burned (returns None)
    assert hh.redeem_telegram_invite(raw_token=raw_token, telegram_user_id=888777666) is None

    # Guest turn context enforces strict privacy separation from Jaap & Lola (no rule/guest leakage)
    henk_inv = hh.create_invite(label="BuurmanHenk", role="gast")
    hh.redeem_telegram_invite(
        raw_token=henk_inv["start_command"].split(" ", 1)[1],
        telegram_user_id=777666555,
        first_name="Henk",
    )
    guest_ctx = hh.build_turn_context(
        principal_id="telegram:888777666",
        conversation_id="telegram:888777666",
    )
    assert guest_ctx["allowed"] is True
    assert guest_ctx["speaker_role"] == "gast"
    assert "deel NOOIT" in guest_ctx["self_context_note"]
    assert "BuurmanHenk" not in guest_ctx["self_context_note"]
    assert "Vaste huisregels" not in guest_ctx["self_context_note"]

    # Unknown Telegram user is strictly denied once household state is provisioned
    stranger_ctx = hh.build_turn_context(
        principal_id="telegram:123123123",
        conversation_id="telegram:123123123",
    )
    assert stranger_ctx["allowed"] is False
    assert hh.resolve_telegram_sender(123123123)["admitted"] is False

    # Hard runtime tool stripping for guests + no household resident pollution
    from eva.adapters.model.pydantic_conversation import PydanticConversationModel
    from eva.application.memory_audience import MemoryAudience
    from eva.bootstrap.optional_model_providers import OptionalConversationModel, OptionalModelProviders
    from tests.model.test_pydantic_conversation_model import _identity, _memory, _turn

    guest_ctrl = OptionalModelProviders(PydanticConversationModel(auth_file=tmp_path / "no-auth"), hh_dir)
    guest_opt = OptionalConversationModel(guest_ctrl.baseline, guest_ctrl)
    guest_turn = replace(
        _turn(),
        principal_id="telegram:888777666",
        audience=MemoryAudience.private_person(principal_id="telegram:888777666"),
        conversation_id="telegram:888777666",
        text="Welke lampen staan er aan in huis?",
    )
    _, filtered_kw = guest_opt._prepare_household_and_pulse(
        guest_turn,
        (_identity(), _memory(), ()),
        {"available_actions": ("memory_search", "read_home_assistant_state", "set_home_assistant_light")},
    )
    assert filtered_kw["available_actions"] == ("memory_search",)
    resident_ids = {r.principal_id for r in LivingEntityPulseEngine.get().snapshot().residents}
    assert "telegram:888777666" not in resident_ids

    # Owner slash-commands work ONLY for Jaap (DEFAULT_OWNER_TELEGRAM_ID) in his private DM
    assert (
        hh.handle_owner_telegram_command(
            telegram_user_id=DEFAULT_LOLA_TELEGRAM_ID,
            chat_id=str(DEFAULT_LOLA_TELEGRAM_ID),
            text="/uitnodigen Test gast",
        )
        is None
    )
    owner_reply = hh.handle_owner_telegram_command(
        telegram_user_id=DEFAULT_OWNER_TELEGRAM_ID,
        chat_id=str(DEFAULT_OWNER_TELEGRAM_ID),
        text="/eva stijl Kort, warm, scherp en met droge humor.",
    )
    assert owner_reply is not None and "bijgewerkt" in owner_reply.lower()
    assert "droge humor" in hh.status()["eva_profile"]["tone_guidelines"]

    rb_reply = hh.handle_owner_telegram_command(
        telegram_user_id=DEFAULT_OWNER_TELEGRAM_ID,
        chat_id=str(DEFAULT_OWNER_TELEGRAM_ID),
        text="/eva herstel",
    )
    assert rb_reply is not None and "teruggezet" in rb_reply.lower()

    # Dashboard Cortex Household-Head API endpoint
    class DummyControl:
        def __init__(self, directory):
            self.settings = ModelProviderSettings(directory)

    class DummyRuntime:
        _living_pulse_engine = engine1
        _optional_model_providers = DummyControl(hh_dir)

    app = FastAPI()
    install_dashboard_cortex(app, access=DashboardAccess(None), runtime=DummyRuntime())
    client = TestClient(app)

    st_res = client.get("/internal/v1/dashboard/cortex/state")
    assert st_res.status_code == 200
    st_json = st_res.json()
    assert st_json["household_head"]["contract"] == "EvaHouseholdHeadView/v1"
    assert "liquid_ode" not in st_json["pulse"] and "inner_monologue_nl" not in st_json["pulse"]

    upd_res = client.post(
        "/internal/v1/dashboard/cortex/household-head",
        json={
            "action": "update_profile",
            "display_name": "Eva",
            "persona_summary": "Scherpe, warme huisgenoot van Jaap en Lola.",
            "tone_guidelines": "Vlot en natuurlijk Nederlands.",
            "household_rules": ["Alleen Jaap en Lola horen bij het gezin."],
        },
    )
    assert upd_res.status_code == 200
    assert (
        upd_res.json()["cortex"]["household_head"]["eva_profile"]["persona_summary"]
        == "Scherpe, warme huisgenoot van Jaap en Lola."
    )

    inv_res = client.post(
        "/internal/v1/dashboard/cortex/household-head",
        json={"action": "create_invite", "label": "Oma Marjan", "role": "gast", "ttl_hours": 24},
    )
    assert inv_res.status_code == 200
    assert inv_res.json()["created_invite"]["label"] == "Oma Marjan"
    assert "start=inv_" in inv_res.json()["created_invite"]["deep_link"]







