"""Fictitious station, scoped public facts and a temporary owner wall."""
from datetime import datetime, timedelta, UTC
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from tests.operations.test_voice_core_session import call as voice_call

from eva.application.conversation import ConversationTurn
from eva.bootstrap.room_facts import room_answer
from eva.operations import spoken_facts, wall_overlay, wall_request
from eva.providers.home_assistant import HomeAssistantProviderSettings
from eva.providers.smart_home_fast_actions import SmartHomeFastActions


def test_read_plan_is_shared_only_for_this_question_and_day(monkeypatch):
    from eva.bootstrap import room_facts
    from eva.operations.public_computation import classify_public

    monkeypatch.setenv("EVA_CONVERSATION_TIMEZONE", "UTC")
    text = "Hoe warm is het in de woonkamer?"
    turn = ConversationTurn.private("tenant", "station", "guest-room-visitor", "household:guest:1",
                                   "guest:2", text, "2026-03-15T10:00:00Z")
    answer, plan = classify_public(text)
    assert answer is None and plan and plan.indoor == {"room": "woonkamer", "humidity": None}
    station = Mock()
    station._device_context.room_measurement.return_value = 19.5
    monkeypatch.setattr(room_facts, "_station", lambda *_: station)
    reader = Mock(wraps=room_facts.read_plan)
    monkeypatch.setattr(room_facts, "read_plan", reader)
    assert room_answer(None, turn, text, (), plan) == "Daar is het nu 19,5 graden."
    reader.assert_not_called()
    station._device_context.room_measurement.return_value = 18.5
    assert room_answer(None, turn, text, (), plan) == "Daar is het nu 18,5 graden."
    assert room_answer(None, turn, "Hoe warm is het in de keuken?", (), plan) == "Daar is het nu 18,5 graden."
    assert station._device_context.room_measurement.call_args.args == ("keuken", False)
    reader.assert_called_once()
    assert room_answer(None, turn, text + " Zet de verwarming hoger.", (), plan) is None
    assert station._device_context.room_measurement.call_count == 3


def test_public_forecast_is_host_bound_and_fresh(monkeypatch):
    monkeypatch.setenv("EVA_CONVERSATION_TIMEZONE", "UTC")
    turn = ConversationTurn.private("tenant", "station", "guest-room-visitor", "household:guest:1",
                                    "guest:2", "Wat wordt het weer morgen?", "2026-03-15T10:00:00Z")
    entity = "weather.forecast_thuis"
    station = {"entity_id": entity, "state": "sunny", "attributes": {
        "temperature_unit": "°C", "friendly_name": "secret", "temperature": 42}}
    catalog = Mock(return_value=[station])
    ha = HomeAssistantProviderSettings("http://test.invalid", "token", False, (), (), (), True)
    provider = SmartHomeFastActions(ha, device_context=SimpleNamespace(catalog=catalog))
    runtime = SimpleNamespace(_conversation_actions=SimpleNamespace(_step_tools=lambda _: (provider,)))
    forecast = [{"datetime": str(datetime.now(UTC).date() + timedelta(days=1)),
                 "condition": "sunny", "temperature": 12}]
    request = Mock(return_value={"service_response": {entity: {"forecast": forecast}}})
    monkeypatch.setattr(spoken_facts, "ha_daily_forecast", request)
    assert room_answer(runtime, turn, turn.text) == "Morgen wordt het zonnig, met een maximum van 12 graden."
    request.assert_called_once_with(ha.endpoint_url, "token", entity)
    forecast[0]["temperature"] = 17
    assert "17 graden" in (room_answer(runtime, turn, "Wat wordt het weer morgen hier thuis?") or "")
    from eva.operations.spoken_fact_request import wall_followup
    now = datetime.now(UTC).date()
    _, previous = wall_followup("Inderdaad, geef mij nu het weer van morgen voor onze woonplaats", None, now)
    assert previous
    forecast[0]["temperature"] = 19
    again, _ = wall_followup("Zoek dat dan op in Home Assistant", previous, now)
    assert "19 graden" in (room_answer(runtime, turn, again) or "")
    assert request.call_count == 3
    for other in ("Doe dat", "Zoek een adres op", "Zoek dat op in Home Assistant en open de deur"):
        assert wall_followup(other, previous, now) == (other, None)
        assert not room_answer(runtime, turn, other + " [Opnieuw lezen uit Home Assistant: het weer morgen]")
    forecast.clear()
    assert room_answer(runtime, turn, turn.text) is None
    catalog.reset_mock()
    for words in ("Wat wordt het weer in Rome morgen?", "Wat wordt het weer morgen en open de deur?",
                  "Waar woon ik?", "Wat is het adres van het weerstation?"):
        assert room_answer(runtime, turn, words) is None
    catalog.assert_not_called()


def test_only_confirmed_current_camera_on_authorized_wall(monkeypatch, tmp_path):
    rows = [{"entity_id": "camera.demo", "state": "recording",
             "attributes": {"friendly_name": "Test erf High resolution channel"}}]
    fetch = Mock(return_value=rows)
    service = SimpleNamespace(runtime_root=tmp_path, _load_state=dict, _fastpath=SimpleNamespace(
        _ha_connection_params=lambda: ("host", "token", False), _fetch_ha_states=fetch))
    guest = Mock(return_value=False)
    monkeypatch.setattr(wall_request, "wall_guest", guest)
    command = "Laat de camera in het erf zien."
    for words in ("Laat de camera in het erf niet zien", "Laat het plan zien", "Zet de camera uit",
                  "Laat de camera van gisteren zien"):
        assert wall_request.camera_view(service, words, Mock()) is None
    guest.return_value = True
    assert "dicht" in (wall_request.camera_view(service, command, Mock()) or "")
    fetch.assert_not_called()
    guest.return_value = False
    rows.append({**rows[0], "entity_id": "camera.second"})
    assert "Welke" in (wall_request.camera_view(service, command, Mock()) or "")
    assert wall_overlay.get_active_wall_overlay(tmp_path) is None
    rows.pop()
    def frame(root, key):
        current = wall_overlay.get_active_wall_overlay(root)
        assert current and current["camera_entity_id"] == "camera.demo" and current["overlay_id"] == key
        return "direct-video"
    monkeypatch.setattr(wall_overlay, "wait_for_frame", frame)
    from eva.adapters.api import wall_media
    from eva.adapters.api.appliance_wizard import _SESSION_COOKIE
    from eva.operations import wall_dashboard
    monkeypatch.setattr(wall_dashboard, "wall_guest", guest)
    from fastapi import Request
    def screen(value: str):
        return Request({"type": "http", "headers": [(b"cookie", f"{_SESSION_COOKIE}={value}".encode())]})
    here, other = screen("alpha"), screen("beta")
    src = wall_media._screen(here)
    assert "ontvangen" in (wall_request.camera_view(service, command, lambda: src) or "")
    live = wall_media.visible_overlay(tmp_path, service, Mock(), here)
    assert live and wall_media._active(tmp_path, service, live["overlay_id"], here) == "camera.demo"
    assert not wall_media.visible_overlay(tmp_path, service, Mock(), other)
    with pytest.raises(wall_media.HTTPException):
        wall_media._active(tmp_path, service, live["overlay_id"], other)
    with pytest.raises(RuntimeError):
        wall_request.camera_view(service, command, Mock(side_effect=[src, src, RuntimeError()]))
    assert wall_overlay.get_active_wall_overlay(tmp_path) is None


def test_owner_request_opens_only_video_and_never_a_second_document(voice_call, monkeypatch, tmp_path):
    from fastapi import Request
    from eva.adapters.api import wall_media
    from eva.adapters.api.appliance_wizard import _SESSION_COOKIE
    from eva.operations import appliance_realtime_voice as voice, voice_speaker_routing as routing
    from eva.operations.voice_core_session import microphone

    service, payload, _ = voice_call
    _, turns = microphone(service._realtime_hub, payload)
    turns.bind_speaker_turn = turns.server_audio = True
    service.private_pocket_handoff = None
    service.runtime_root = tmp_path
    service._foreground_work = Mock()
    service._load_state = dict
    service._fastpath = Mock()
    service._fastpath._ha_connection_params.return_value = ("host", "token", False)
    service._fastpath._fetch_ha_states.return_value = [{"entity_id": "camera.demo", "state": "idle",
        "attributes": {"friendly_name": "Example tuin HD"}}]
    monkeypatch.setattr(wall_request, "wall_guest", lambda *_: False)
    monkeypatch.setattr(wall_overlay, "wait_for_frame", lambda *_: None)
    who = ["guest"]
    def execute(text):
        call = voice.current_codex_voice_call()
        return routing.live_codex_reply(service, call, text, lambda *a, **k: (text, who[0], None), timeout=1)
    service._execute_codex_voice_delegation = execute
    body = dict(payload, show_on_wall=True, transcript="Laat de camera in de tuin zien")
    req = Request({"type": "http", "headers": [(b"cookie", f"{_SESSION_COOKIE}=demo".encode())]})
    wall_media.submit_wall_turn(service, body, req, Mock())
    assert wall_overlay.get_active_wall_overlay(tmp_path) is None
    who[0] = "owner"
    reply = wall_media.submit_wall_turn(service, dict(body, turn_id="next"), req, Mock())
    assert "screen_text" not in reply and "nog geen beeld bevestigd" in reply["text"]
    assert wall_request.destination.get() is None
    active = wall_overlay.get_active_wall_overlay(tmp_path)
    assert active and active["source"] == wall_media._screen(req)


def test_unverified_visitor_only_gets_current_room_measurements(monkeypatch):
    turn = ConversationTurn.private("tenant", "station", "guest-room-visitor", "household:guest:1",
                                    "guest:2", "Hoe warm is het in de leeszaal?", "2026-03-15T10:00:00Z")
    ha = HomeAssistantProviderSettings("http://test.invalid", "token", False, (), (), (), True)
    row = {"entity_id": "climate.geheim", "area_id": "a", "state": "off", "attributes": {
        "current_temperature": 20.5, "temperature": 24, "current_humidity": 51, "friendly_name": "geheim"}}
    data = {"areas": [{"area_id": "a", "name": "Leeszaal"}], "entities": [row]}
    inventory = Mock(return_value=data)
    provider = SmartHomeFastActions(ha, device_context=SimpleNamespace(inventory=inventory))
    runtime = SimpleNamespace(_conversation_actions=SimpleNamespace(_step_tools=lambda _: (provider,)))

    def ask(words):
        return room_answer(runtime, turn, words)

    assert ask(turn.text) == "Daar is het nu 20,5 graden."
    assert ask("Hé Eva, wat is nu de temperatuur in de leeszaal?") == "Daar is het nu 20,5 graden."
    assert ask("Hoe hoog is de luchtvochtigheid in de leeszaal?") == "De luchtvochtigheid is daar nu 51 procent."
    from eva.operations.public_computation import preview_public
    for words in ("Gelukkig. Hé, en wat is de temperatuur in de leeszaal",
                  "Oké, bedankt! En kun je me vertellen hoe warm het is in de leeszaal?"):
        assert preview_public(words) == (None, True)
        assert ask(words) == "Daar is het nu 20,5 graden."
    row["attributes"]["current_temperature"] = 21.5
    assert ask("Prima. En hoe warm is het in de leeszaal?") == "Daar is het nu 21,5 graden."
    row["attributes"]["current_temperature"] = 20.5
    inventory.reset_mock()
    combined = "Hoe warm is het in de leeszaal? Bel mij."
    assert preview_public(combined) == (None, False)
    assert ask(combined) is None
    for words in ("Gelukkig niet. Hoe warm is het in de leeszaal?",
                  "Vertel me waarom de temperatuur in de leeszaal zo traag is.",
                  "Doe het raam dicht. Hé, en wat is de temperatuur in de leeszaal?",
                  "Hoe warm is het in de leeszaal? En morgen?", "Wie is er in de leeszaal?", "Zet de verwarming in de leeszaal op twintig.",
                  "Hoe warm is het in de leeszaal en zet de lamp aan?", "Wat is de temperatuur van de oven?",
                  "Hoe warm wordt het in de leeszaal morgen?", "Waar staat de thermostaat in de leeszaal op?"):
        assert ask(words) is None
    inventory.assert_not_called()
    assert ask("Hoe warm is het in de zaal?") is None
    data["entities"].append({**row, "entity_id": "climate.andere"})
    assert ask(turn.text) is None
    data["entities"].pop()
    row["attributes"].pop("current_temperature")
    assert ask(turn.text) is None
    row["attributes"].update(current_temperature=68, unit_of_measurement="°F")
    row["entity_id"] = "climate.leeszaal"
    provider = SmartHomeFastActions(ha)
    fetch = Mock(return_value=[row])
    monkeypatch.setattr(provider, "_fetch_states", fetch)
    assert ask(turn.text) is None  # The old ID conflicts with the current name.
    row["attributes"].pop("friendly_name")
    assert ask(turn.text) == "Daar is het nu 20 graden."
    row["state"] = "unavailable"
    assert ask(turn.text) is None
