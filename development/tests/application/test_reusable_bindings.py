"""Exercise model choice, fresh dispatch and fallback through the real action registry."""
from dataclasses import replace

import pytest

from eva.application.conversation import ConversationActionCall as Call
from eva.providers.smart_home_fast_actions import SMART_HOME_LIVE
from tests.application.test_adaptive_controls import command, home

SPOKEN = "[Stemherkenning: geverifieerde spreker is Tester (86% stemmatch)] "
FIRST = "Wat is de dampdruk in de serre?"
AGAIN = "Welke dampdruk meet de serre?"


def sensor(monkeypatch, tmp_path):
    flow, provider, model, posts, rows = home(monkeypatch, tmp_path)
    rows[0] = {"entity_id": "sensor.p7", "state": "1.25", "attributes": {
        "friendly_name": "Dampdruk Serre", "unit_of_measurement": "kPa"}}
    rows.append({"entity_id": "sensor.p72", "state": "6", "attributes": {
        "friendly_name": "Ander apparaat", "unit_of_measurement": "kPa"}})

    def choose(_turn, ctx):
        if ctx["completed_action"]:
            return "Bron gecontroleerd."
        return Call("chosen", SMART_HOME_LIVE.name, {
            "operation": "read_status", "target": "sensor.p7", "domain": "sensor"})

    monkeypatch.setattr(model, "choose", choose)
    return flow, provider, model, posts, rows


def test_new_vocabulary_from_model_reused_across_channels_and_restart(monkeypatch, tmp_path):
    flow, provider, model, posts, rows = sensor(monkeypatch, tmp_path)
    assert provider._ha is not None
    provider._ha = replace(provider._ha, effects_enabled=False)
    first = flow.respond(command(text=SPOKEN + FIRST))
    assert "1,25 kPa" in first.text and len(model.calls) == 1 and not posts
    raw = (tmp_path / "verified-controls-v1.json").read_text().lower()
    assert all(word not in raw for word in ("1.25", "serre", "dampdruk", "tester", "welke", "sonos"))
    flow, provider, model, posts, rows = sensor(monkeypatch, tmp_path)
    assert provider._ha is not None
    provider._ha = replace(provider._ha, effects_enabled=False)
    rows[0]["state"] = "0.96"
    reply = flow.respond(replace(command("two", AGAIN), conversation_id="second-channel"))
    assert not model.calls and not posts and "0,96 kPa" in reply.text
    assert reply.provider == "eva:direct-command"
    for other in ("Eva, kun je me vertellen wat de dampdruk in de serre is?", "Wat is nu de dampdruk in de serre?"):
        assert provider.explicit_action(command("new", other))
    for other in ("Wat is de dampdruk in de kas?", "Zet Sonos op 50 procent", "Wat is de dampdruk morgen?",
                  "Wat is de dampdruk in de serre en doe de lamp uit?"):
        assert not provider.explicit_action(command("three", other))
    from tests.application.test_contact_model import turn
    assert not provider.explicit_action(turn(principal="other", text=AGAIN))
    for override in (dict(installation_id="other"), dict(tenant_id="other"),
                     dict(conversation_id="household:guest:1"), dict(project_id="other")):
        assert not provider.explicit_action(replace(command("four", AGAIN), **override))


@pytest.mark.parametrize("change", ["other_measurement", "duplicate", "unavailable", "name", "text"])
def test_failed_read_falls_back_without_remembering_the_bad_source(monkeypatch, tmp_path, change):
    flow, provider, model, posts, rows = sensor(monkeypatch, tmp_path)
    flow.respond(command(text=FIRST))
    assert provider.explicit_action(command("two", AGAIN))
    if change == "other_measurement":
        rows[0]["attributes"]["unit_of_measurement"] = "%"
    elif change == "duplicate":
        rows.append(dict(rows[0], entity_id="sensor.p8"))
    elif change == "name":
        rows[0]["attributes"]["friendly_name"] = "Buiten"
    else:
        rows[0]["state"] = "unavailable" if change == "unavailable" else "sensor offline"
    model.calls.clear()
    result = flow.respond(command("two", AGAIN))
    assert model.calls and not posts and result.text == "Bron gecontroleerd."
    assert not provider.explicit_action(command("three", AGAIN))


def test_different_verb_same_device_and_fresh_value(monkeypatch, tmp_path):
    flow, provider, model, posts, rows = home(monkeypatch, tmp_path)
    rows[0] = {"entity_id": "media_player.p", "state": "playing",
               "attributes": {"friendly_name": "Sonos", "volume_level": .10}}

    def request(method, path, body=None):
        if method == "POST":
            assert body is not None
            posts.append(body)
            rows[0]["attributes"]["volume_level"] = body["volume_level"]
            return []
        return rows[0] if path.startswith("/api/states/") else rows

    monkeypatch.setattr(provider, "_ha_request", request)
    monkeypatch.setattr(model, "choose", lambda t, c: "Gelukt." if c["completed_action"] else Call(
        "chosen", SMART_HOME_LIVE.name, {"operation": "control_media", "target": "media_player.p",
                                        "media_action": "volume_set", "volume_pct": 35}))
    flow.respond(command(text="Zet Sonos op 35 procent."))
    model.calls.clear()
    response = flow.respond(command("two", "Wil je even Sonos op 19% zetten?"))
    assert [p["volume_level"] for p in posts] == [.35, .19]
    assert not model.calls and "19 procent" in response.text
    for other in ("Zet Sonos niet op 40 procent", "Zet Sonos op 40 procent als ik thuiskom",
                  "Zet Sonos op 40 procent en doe de lamp uit", "Dim Sonos naar 40 procent"):
        assert not provider.explicit_action(command("three", other))
    assert provider._ha is not None
    provider._ha = replace(provider._ha, effects_enabled=False)
    assert not provider.explicit_action(command("three", "Zet Sonos op 35 procent"))
    provider._ha = replace(provider._ha, effects_enabled=True)
    rows.append({"entity_id": "light.other", "state": "off", "attributes": {"friendly_name": "Sonos"}})
    monkeypatch.setattr(model, "choose", lambda *_: "Licht of geluid?")
    flow.respond(command("four", "Zet Sonos op 22 procent"))
    assert len(posts) == 2


def test_one_light_cannot_grow_to_two_or_reverse_polarity(monkeypatch, tmp_path):
    flow, provider, model, posts, rows = home(monkeypatch, tmp_path)
    flow.respond(command())
    assert provider.explicit_action(command("two", "Doe de bureaulamp uit"))
    assert not provider.explicit_action(command("two", "Doe de bureaulamp aan"))
    rows.append(dict(rows[0], entity_id="light.other"))
    monkeypatch.setattr(model, "choose", lambda t, c: "Welke bedoel je?")
    flow.respond(command("two", "Wil je de bureaulamp uitdoen?"))
    assert len(posts) == 1


@pytest.mark.parametrize("attrs,eid", [
    ({"friendly_name": "Temperatuur Keuken", "unit_of_measurement": "°C"}, "sensor.k"),
    ({"unit_of_measurement": "°C"}, "sensor.keuken"),
    ({"friendly_name": "Keuken", "current_temperature": 0}, "climate.k"),
])
def test_reading_from_same_verified_source_can_be_zero(monkeypatch, tmp_path, attrs, eid):
    flow, provider, model, posts, rows = home(monkeypatch, tmp_path)
    rows[0] = {"entity_id": eid, "state": "heat" if eid.startswith("climate.") else "0",
               "attributes": attrs}
    monkeypatch.setattr(model, "choose", lambda t, c: "Prima." if c["completed_action"] else Call(
        "chosen", SMART_HOME_LIVE.name, {"operation": "read_climate", "target": eid}))
    flow.respond(command(text="Hoe warm is het in de keuken?"))
    model.calls.clear()
    response = flow.respond(command("two", "Wat is de temperatuur van de keuken?"))
    assert "0 graden" in response.text and not model.calls and not posts


@pytest.mark.parametrize("entity,unit,state", [("sensor.k", "%", "21"), ("light.k", None, "on")])
def test_unrelated_quantity_is_never_an_answer(monkeypatch, tmp_path, entity, unit, state):
    flow, provider, model, _, rows = home(monkeypatch, tmp_path)
    rows[0] = {"entity_id": entity, "state": state,
               "attributes": {"friendly_name": "Berging", "unit_of_measurement": unit}}
    monkeypatch.setattr(model, "choose", lambda t, c: "Geen temperatuur." if c["completed_action"] else Call(
        "chosen", SMART_HOME_LIVE.name, {"operation": "read_status", "target": entity}))
    text = "Hoe warm is het in de berging?"
    assert flow.respond(command(text=text)).text == "Geen temperatuur."
    assert not provider.explicit_action(command("two", text))


def test_model_selected_forecast_learns_day_slot_and_forgets_missing_source(monkeypatch, tmp_path):
    from datetime import date, timedelta
    from eva.operations import spoken_facts
    flow, provider, model, _, rows = home(monkeypatch, tmp_path)
    rows[0] = {"entity_id": "weather.home", "state": "sunny", "attributes": {"temperature_unit": "°C"}}
    days = [{"datetime": (date.today() + timedelta(days=n)).isoformat(),
             "condition": "sunny", "temperature": n + 4} for n in (1, 2)]
    monkeypatch.setattr(spoken_facts, "ha_daily_forecast",
                        lambda *args: {"service_response": {"weather.home": {"forecast": days}}})
    monkeypatch.setattr(model, "choose", lambda t, c: "Alternatief." if c["completed_action"] else Call(
        "chosen", SMART_HOME_LIVE.name, {"operation": "read_local_fact", "target": "weather"}))
    first = "Wat voorspellen de weergoden voor morgen?"
    assert "5 graden" in flow.respond(command(text=first)).text
    assert len(model.calls) == 1
    model.calls.clear()
    text = first.replace("morgen", "overmorgen")
    assert "6 graden" in flow.respond(command("two", text)).text
    assert not model.calls
    days.clear()
    assert flow.respond(command("three", text)).text == "Alternatief."
    assert not provider.explicit_action(command("four", text))
