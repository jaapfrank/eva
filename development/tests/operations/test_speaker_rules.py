"""Synthetic speech policy checks with no accounts, microphones, or outbound requests."""
import json

import pytest

from eva.application.task_runtime import engine
from eva.operations import appliance_realtime_voice as voice


def test_realtime_schema_and_direct_prompt_share_routes_without_conflicting_speech(monkeypatch):
    tools = voice.build_openai_realtime_tools()
    by_name = {item["name"]: item["parameters"] for item in tools}
    assert list(by_name) == [
        "snel_huis_lezen_of_bedienen", "gebruik_eigen_vaardigheid_of_kluis", "raadpleeg_eva_kern_en_huis",
        "open_scherm_paneel", "bekijk_camera_beeld", "zet_visite_modus",
    ]
    for name, schema in by_name.items():
        required = list(schema["properties"])
        if name == "bekijk_camera_beeld":
            required.remove("camera_hint")
        assert schema["required"] == required
    assert by_name["zet_visite_modus"]["properties"]["actief"]["type"] == "boolean"
    wire = json.dumps(tools, ensure_ascii=False, separators=(",", ":"))
    assert "Wacht stil" in wire and "Even induiken" not in wire
    assert len(wire.encode()) < 3400
    tools[0]["parameters"]["required"].clear()
    assert voice.build_openai_realtime_tools()[0]["parameters"]["required"] == [
        "actie", "kamer_of_apparaat", "waarde",
    ]
    monkeypatch.setattr(voice, "_load_owner_person_card_voice_lines", list)
    monkeypatch.setattr(voice, "_voice_profile", lambda _: {})
    prompt = voice.build_realtime_eva_instructions({"household": {"guest_mode_active": False, "language": "nl-NL"}})
    assert "Wacht stil" in prompt
    assert "raadpleeg_eva_kern_en_huis" in prompt and "bekijk_camera_beeld" in prompt


def test_lease_plan_retires_dependent_readers_without_displacing_a_second_input():
    rows = [
        ("one", "a", "", 0., False),
        ("read-one", "read_one", "one", 9., False),
        ("tail-one", "tail_one", "one", 9., False),
        ("two", "b", "", 2., False),
    ]
    plan = engine().speaker_retirements
    assert plan(rows, 10., 10., "reap", "", False) == []
    for operation, client in [("stop", "one"), ("open", "a"), ("open", "c")]:
        assert plan(rows, 10., 10., operation, client, False) == ["one", "read-one", "tail-one"]
    assert plan(rows, 10., 10., "open", "read_one", True) == ["read-one"]
    assert plan(rows, 11., 10., "reap", "", False) == ["one", "read-one", "tail-one"]
    assert plan(rows, 11., 10., "stop", "absent", False) == []


def test_only_authenticated_owner_may_prime_private_profile():
    check = engine().speaker_access
    match = {"status": "household_voice_candidate", "member_id": "owner-a"}
    assert check(match, "wall", None, "", "wall") == ("", "owner-a")
    assert check(match, "other", None, "", "wall")[0] == "other_client"
    assert check(match, "wall", {}, "session", None)[0] == "other_client"
    assert check({**match, "matched": False}, "wall", {}, "", "wall")[0] == "unverified"
    assert check({**match, "member_id": "family-a"}, "wall", {}, "", "wall")[0] == "unverified_audience"


def test_realtime_answer_is_scoped_and_terminal_notification_wins():
    rpc = engine().SpeakerRpc(4, "live")
    event = {"method": "thread/realtime/sdp", "params": {"threadId": "live", "sdp": "example"}}
    assert rpc.receive(event) is None
    assert rpc.receive({**event, "params": {"threadId": "old"}}) is None
    assert rpc.receive({"id": 3, "error": {"message": "other"}}) is None
    assert rpc.receive({"id": 4, "result": {"ready": True}}) == ({"ready": True}, event)
    ending = engine().SpeakerRpc(5, "live")
    assert ending.receive(event) is None
    assert ending.receive({**event, "method": "thread/realtime/closed"}) is None
    with pytest.raises(RuntimeError, match="sloot de verbinding"):
        ending.receive({"id": 5, "result": {}})


def test_over_budget_voice_text_drops_only_history_and_preserves_a_final_negation():
    heard = "Doe het licht " + "é" * 1700 + " niet uit"
    assert engine().speaker_text(heard + "\n[Eerder in dit lopende spraakgesprek:" + "x" * 500) == (heard, heard)
    assert engine().speaker_text("x" * 1801)[1] is None
    assert engine().speaker_text("🎙" * 1025)[1] is None


def test_bootstrap_keeps_the_neutral_worker_unbound_and_provider_config_consistent():
    import tomllib

    api = engine()
    init, local = api.speaker_bootstrap("/fixture", "Neutraal", True)
    assert init["capabilities"]["experimentalApi"] is True
    assert local["dynamicTools"] == local["environments"] == []
    assert local["sandbox"] == "read-only" and local["ephemeral"] is True
    assert "initialItems" not in local
    url = "http://127.0.0.1:1234/v1"
    config = tomllib.loads(api.speaker_worker_config(json.dumps(url), json.dumps("fixture")))
    assert config["model_provider"] == local["modelProvider"] and config["model"] == local["model"]
    provider = config["model_providers"][local["modelProvider"]]
    assert provider["base_url"] == url
    assert provider["http_headers"]["X-Eva-Voice-Bridge"] == "fixture"
    assert provider["stream_max_retries"] == provider["request_max_retries"] == 0
    assert "model_providers" not in tomllib.loads(api.speaker_worker_config("", ""))


def test_model_fallback_never_switches_a_mini_to_a_larger_paid_model():
    api = engine()
    model = "gpt-realtime-2.1-mini"
    assert api.speaker_models(model, False) == [model, "gpt-realtime-mini", "gpt-4o-mini-realtime-preview"]
    assert api.speaker_models(model, True) == [model, "gpt-live-1-codex"]
    assert api.speaker_models("gpt-live-1-codex", True) == ["gpt-live-1-codex"]


def test_live_dialogue_resolves_one_profile_and_does_not_repeat_the_identity(monkeypatch):
    reads = []

    def profile(snapshot):
        reads.append(snapshot)
        return {}

    monkeypatch.setattr(voice, "_voice_profile", profile)
    cue, full = voice.live_dialogue("Nederlands", "Keukenscherm.")
    assert reads == [{}]
    for part in (cue, full):
        assert part.count("Je bent Eva") == 1
        assert part.count("Keukenscherm.") == 1
    assert voice.VOICE_IDENTITY not in cue
    assert full.count(voice.VOICE_IDENTITY) == 1
