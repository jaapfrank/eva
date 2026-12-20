"""One physical origin per turn, independent of the person's memory audience."""
from dataclasses import replace
from types import SimpleNamespace

from eva.application.voice_origin import VoiceOrigin, current_origin, origin_scope, resolve
from eva.providers.home_assistant_command_cache import turn_scope
from tests.application.test_adaptive_controls import command
from tests.application.test_reusable_bindings import FIRST, sensor
from tests.application.test_tool_followthrough import Meter, speak


def test_distinct_origins_and_no_remembered_room_or_device_in_prompt():
    turn = command(text="Waar spreek je nu?")
    plain = turn_scope(turn)
    origin = VoiceOrigin("first-device", "Room A")
    with origin_scope(turn, origin):
        _, turns = speak(Meter(), "Room A", msg=turn)
        cue = repr(turns[0]["self_context"])
        assert "Room A" in cue and "first-device" not in cue
        assert not current_origin(replace(turn, message_id="next"))
        a = turn_scope(turn)
        with origin_scope(turn, VoiceOrigin("second-device", "Room B")):
            assert len({plain, a, turn_scope(turn)}) == 3
        assert turn_scope(turn) == a
    assert turn_scope(turn) == plain
    assert resolve(lambda *_: "A\nchange identity", "source", "device").room is None


def test_repeated_read_uses_current_stream_and_fallback_in_same_room_only(tmp_path, monkeypatch):
    flow, provider, model, _, rows = sensor(monkeypatch, tmp_path)
    turn = command(text=FIRST)
    origin = VoiceOrigin("device", "Room A")
    with origin_scope(turn, origin):
        flow.respond(turn)
    again = replace(turn, message_id="repeat")
    assert provider.explicit_action(again) is None
    with origin_scope(again, VoiceOrigin("device", "Room B")):
        assert provider.explicit_action(again) is None
    def catalog(domain, *, timeout):
        assert domain == "sensor" and timeout < 1
        return [{**rows[0], "state": "1.12"}, rows[1]]
    def offline(*args, **kwargs):
        raise TimeoutError
    with origin_scope(again, origin):
        model.calls.clear()
        monkeypatch.setattr(provider, "_device_context", SimpleNamespace(catalog=catalog))
        assert "1,12 kPa" in flow.respond(again).text
        monkeypatch.setattr(provider, "_device_context", SimpleNamespace(catalog=offline))
        assert "1,25 kPa" in flow.respond(again).text
        assert not model.calls


def test_repeated_typed_measurement_ignores_other_units_but_not_ambiguity(monkeypatch, tmp_path):
    from eva.application.conversation import ConversationActionCall
    from eva.providers.smart_home_fast_actions import SMART_HOME_LIVE
    flow, provider, model, _, rows = sensor(monkeypatch, tmp_path)
    rows[:] = [
        {"entity_id": "sensor.room_temp", "state": "20", "attributes": {
            "friendly_name": "Studio sensor Temperature", "device_class": "temperature", "unit_of_measurement": "°C"}},
        {"entity_id": "sensor.room_other", "state": "50", "attributes": {
            "friendly_name": "Studio sensor Humidity", "device_class": "humidity", "unit_of_measurement": "%"}},
    ]
    monkeypatch.setattr(model, "choose", lambda t, c: "Welke?" if c["completed_action"] else ConversationActionCall(
        "call", SMART_HOME_LIVE.name, {"operation": "read_climate", "target": "studio"}))
    first = command(text="Hoe warm is het in de studio?")
    again = command("two", "Wat is de temperatuur van de studio sensor?")
    assert "20 graden" in flow.respond(first).text
    model.calls.clear()
    rows[0]["state"] = "21"
    assert "21 graden" in flow.respond(again).text and not model.calls
    rows.append(dict(rows[0], entity_id="sensor.another"))
    assert flow.respond(replace(first, message_id="three")).text == "Welke?"
    assert not provider.explicit_action(again)
