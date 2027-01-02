"""One authenticated synthetic HA socket, no live household, network or model."""

from contextlib import nullcontext
from dataclasses import replace
from datetime import UTC, datetime
from hashlib import sha256
import json
from unittest.mock import Mock

import pytest

from eva.application.conversation import ConversationActionCall, ConversationTurn, ConversationModelUsage
from eva.bootstrap.room_facts import room_answer
from eva.bootstrap.runtime import PostgresHindsightMemoryRuntime
from eva.providers.home_assistant import HomeAssistantProviderSettings
from eva.providers.smart_home_fast_actions import SMART_HOME_LIVE, SmartHomeFastActions
from tests.connectors.test_home_assistant_device_context import connected


def turn(text="Hoe warm is het in het atelier?", *, channel="dashboard:fixture", who="owner"):
    return ConversationTurn.private("tenant", "fixture", who, channel, "question", text, "2026-03-15T10:00:00Z")


def _observations(capsys):
    events = [json.loads(line) for line in capsys.readouterr().out.splitlines() if "eva_room_read" in line]
    for event in events:
        assert set(event) == {"event", "source", "status", "checked_at", "before_read_ms", "duration_ms"}
        assert event["event"] == "eva_room_read"
        assert datetime.fromisoformat(event["checked_at"]).tzinfo == UTC
        assert event["duration_ms"] >= 0 and event["before_read_ms"] >= 0
    return [(e["source"], e["status"]) for e in events]


@pytest.fixture
def home(monkeypatch):
    with connected() as (context, socket, errors):
        with context._lock:
            context._registries["areas"] = [{"area_id": "a", "name": "Atelier", "aliases": ["Werkplek"]}]
            context._registries["devices"] = [{"id": "d", "area_id": "a"}]
            context._registries["entities"] = [
                {"entity_id": "sensor.t", "device_id": "d"},
                {"entity_id": "sensor.h", "area_id": "a"},
                {"entity_id": "climate.zone", "area_id": "a"},
            ]
        socket.delta({"a": {
            "sensor.t": {"s": "20.5", "lc": 101, "a": {
                "friendly_name": "Atelier Temperatuur", "device_class": "temperature", "unit_of_measurement": "°C"}},
            "sensor.h": {"s": "51", "lc": 101, "a": {
                "friendly_name": "Luchtvochtigheid", "device_class": "humidity", "unit_of_measurement": "%"}},
        }})
        ha = HomeAssistantProviderSettings("http://test.invalid", "token", False, (),
                                            (sha256(b"owner").hexdigest(),), (), True)
        provider = SmartHomeFastActions(ha, device_context=context)
        monkeypatch.setattr(provider, "_ha_request", lambda *a, **k: pytest.fail("unexpected REST"))
        monkeypatch.setattr(context, "_inventory", lambda: pytest.fail("unexpected full inventory"))
        runtime = Mock()
        runtime._conversation_actions._step_tools.return_value = (provider,)
        yield runtime, provider, context, socket
    assert not errors


@pytest.mark.parametrize("channel", ["dashboard:fixture", "voice:room:owner"])
def test_run_turn_uses_live_reading_before_model_and_checks_stop(home, channel):
    runtime, _, _, socket = home
    journal = runtime._journal.return_value
    journal.execution.return_value = nullcontext()
    journal.committed_reply.return_value = None
    journal.recent.return_value = ()
    journal.model_usage.return_value = ConversationModelUsage.unmeasured()
    journal.commit_reply.side_effect = lambda t, reply: reply
    socket.delta({"c": {"sensor.t": {"+": {"s": "0"}}}})
    request = turn("Hoe warm is het op de werkplek?", channel=channel)
    reply = PostgresHindsightMemoryRuntime._respond_admitted(runtime, request)
    assert reply.provider == "core:room-measurement"
    assert reply.text == "Daar is het nu 0 graden."
    runtime.admit_turn_audience.assert_called_with(request)
    journal.ensure_running.assert_called_once_with(request)
    journal.commit_reply.assert_called_once_with(request, reply)
    runtime._conversation.respond.assert_not_called()


def test_expanded_wall_question_rechecks_authority_before_reading_climate(home, monkeypatch):
    from eva.adapters.local_tokenizer import native_text
    from eva.operations.display_speech import screen_prompt
    from tests.model.test_completed_spoken_knowledge import DEVICE, LABEL

    runtime, provider, context, socket = home
    socket.delta({"r": ["sensor.t"], "a": {"climate.zone": {"s": "heat", "lc": 101,
                  "a": {"current_temperature": 21, "unit_of_measurement": "°C"}}}})
    words = native_text().room_read_explicit("En de temperatuur?", ("atelier", True))
    owner = turn(screen_prompt(DEVICE + LABEL + words, words))
    assert room_answer(runtime, owner, words, (), admitted=True) == "Daar is het nu 21 graden."
    monkeypatch.setattr(provider, "available_for", lambda _: False)
    monkeypatch.setattr(context, "_read", lambda *a, **k: pytest.fail("withdrawn authority"))
    assert room_answer(runtime, owner, words, (), admitted=True) is None


def test_only_bound_member_gets_a_single_typed_sensor(home):
    runtime, _, context, socket = home
    question = turn()
    assert room_answer(runtime, question, question.text) == "Daar is het nu 20,5 graden."
    assert room_answer(runtime, question, "Hoe hoog is de luchtvochtigheid in het atelier?") == (
        "De luchtvochtigheid is daar nu 51 procent.")
    for other in (turn(channel="household:guest:1"), turn(who="other")):
        assert room_answer(runtime, other, other.text) is None
    socket.delta({"c": {"sensor.t": {"+": {"s": "68", "a": {"unit_of_measurement": "°F"}}}}})
    assert room_answer(runtime, question, question.text) == "Daar is het nu 20 graden."
    with context._lock:
        context._registries["entities"][0]["area_id"] = "elsewhere"
    assert room_answer(runtime, question, question.text) is None


def test_one_fenced_room_read_distinguishes_no_source_from_unknown_or_ambiguous_area(home, monkeypatch):
    _, _, context, socket = home
    fenced = Mock(wraps=context._read)
    monkeypatch.setattr(context, "_read", fenced)
    assert context.room_reading("werkplek", True, allow_sensor=True) == (True, 51)
    assert context.room_reading("atelier", True, allow_sensor=False) == (True, None)
    socket.delta({"r": ["sensor.h"]})
    assert context.room_reading("atelier", True, allow_sensor=True) == (True, None)
    assert context.room_reading("tuinkamer", True, allow_sensor=True) == (False, None)
    with context._lock:
        context._registries["areas"].append({"area_id": "b", "name": "Bureau", "aliases": ["Werkplek"]})
    assert context.room_reading("werkplek", False, allow_sensor=True) == (False, None)
    assert fenced.call_count == 5


@pytest.mark.parametrize("index, entity, humidity, quantity", [
    (0, "sensor.t", False, "Temperature"),
    (1, "sensor.h", True, "Humidity"),
])
def test_generic_sensor_name_cannot_override_equipment_or_outdoor_label(home, index, entity, humidity, quantity):
    _, _, context, socket = home
    with context._lock:
        context._registries["entities"][index].update(name=quantity, original_name=quantity)
    for location in ("Deursensor", "Oven", "Buitensensor"):
        socket.delta({"c": {entity: {"+": {"a": {"friendly_name": f"{location} {quantity}"}}}}})
        assert context.room_reading("atelier", humidity, allow_sensor=True) == (True, None)
    with context._lock:
        del context._registries["entities"][index]["name"]
    socket.delta({"c": {entity: {"-": {"a": ["friendly_name"]}}}})
    assert context.room_reading("atelier", humidity, allow_sensor=True) == (True, None)


def test_generic_measurements_cannot_override_a_conflicting_device_name(home):
    _, _, context, socket = home
    with context._lock:
        context._registries["entities"][0].update(name="Temperature")
        context._registries["entities"][1].update(name="Humidity", device_id="d")
        device = context._registries["devices"][0]
    socket.delta({"c": {"sensor.t": {"+": {"a": {"friendly_name": "Temperature"}}},
                        "sensor.h": {"+": {"a": {"friendly_name": "Humidity"}}}}})
    for user_label, default, expected in (
        ("Oven", "Atelier", (None, None)),
        ("Buitensensor", "Atelier", (None, None)),
        ("  ", "Deursensor", (None, None)),
        (None, "Atelier", (20.5, 51)),
        ("Atelier", "TH01", (20.5, 51)),
    ):
        with context._lock:
            device.update(name_by_user=user_label, name=default)
        assert context.room_reading("werkplek", False, allow_sensor=True) == (True, expected[0])
        assert context.room_reading("werkplek", True, allow_sensor=True) == (True, expected[1])


@pytest.mark.parametrize("humidity, expected", [(False, 18), (True, 56)])
def test_rest_thermostat_does_not_answer_for_both_old_id_and_current_room(humidity, expected):
    from eva.adapters.local_tokenizer import native_text

    read = native_text().ha_thermostat
    attrs = {"current_temperature": 18, "current_humidity": 56, "friendly_name": "Keuken"}
    data = {"areas": [], "entities": [
        {"entity_id": "climate.woonkamer", "state": "heat", "attributes": attrs},
    ]}
    assert read(data, "woonkamer", humidity) is None
    assert read(data, "keuken", humidity) == expected
    for label in (None, "", "   ", "Woonkamer", "climate.woonkamer"):
        attrs["friendly_name"] = label
        assert read(data, "woonkamer", humidity) == expected


def test_prefer_current_thermostat_never_setpoint_or_ambiguous_source(home):
    runtime, _, context, socket = home
    question = turn()
    socket.delta({"a": {"climate.zone": {"s": "off", "lc": 102, "a": {"temperature": 25}}}})
    assert room_answer(runtime, question, question.text) == "Daar is het nu 20,5 graden."
    socket.delta({"c": {"climate.zone": {"+": {"a": {"current_temperature": 19}}}}})
    assert room_answer(runtime, question, question.text) == "Daar is het nu 19 graden."
    with context._lock:
        context._registries["entities"].append({"entity_id": "climate.two", "area_id": "a"})
    socket.delta({"a": {"climate.two": {"s": "heat", "lc": 103, "a": {"current_temperature": 18}}}})
    assert room_answer(runtime, question, question.text) is None
    socket.delta({"r": ["climate.two", "climate.zone"]})
    with context._lock:
        context._registries["areas"].append({"area_id": "b", "name": "Other", "aliases": ["Atelier"]})
    assert room_answer(runtime, question, question.text) is None


def test_sensor_ambiguity_units_category_and_missing_data(home):
    runtime, _, context, socket = home
    question = turn()
    with context._lock:
        context._registries["entities"].append({"entity_id": "sensor.extra", "area_id": "a"})
    socket.delta({"a": {"sensor.extra": {"s": "21", "lc": 102, "a": {
        "friendly_name": "Temperatuur", "unit_of_measurement": "°C", "device_class": "temperature"}}}})
    assert room_answer(runtime, question, question.text) is None
    socket.delta({"r": ["sensor.extra"]})
    for key in ("disabled_by", "hidden_by", "entity_category"):
        with context._lock:
            context._registries["entities"][0][key] = "diagnostic"
        assert room_answer(runtime, question, question.text) is None
        with context._lock:
            del context._registries["entities"][0][key]
    for state in ("unknown", "unavailable", "nan", "90"):
        socket.delta({"c": {"sensor.t": {"+": {"s": state}}}})
        assert room_answer(runtime, question, question.text) is None
    for changed in ({"friendly_name": "Oven"}, {"unit_of_measurement": "%"}, {"device_class": "battery"}):
        attrs = {"friendly_name": "Temperatuur", "device_class": "temperature", "unit_of_measurement": "°C"}
        socket.delta({"c": {"sensor.t": {"+": {"s": "24", "a": attrs | changed}}}})
        assert room_answer(runtime, question, question.text) is None


def test_status_and_climate_use_current_stream_then_fresh_rest_on_timeout(home, monkeypatch):
    _, provider, _, socket = home

    def execute(**args):
        return provider.execute(turn(), ConversationActionCall("chosen", SMART_HOME_LIVE.name, args)).output

    assert execute(operation="read_climate", target="atelier")["sensors"][0]["state"] == "20.5"
    socket.delta({"c": {"light.yard": {"+": {"s": "on"}}}})
    assert execute(operation="read_status", domain="light")["entities"][0]["state"] == "on"
    socket.delta({"c": {"light.yard": {"+": {"s": "off"}}}})
    assert execute(operation="read_status", target="light.yard")["entities"][0]["state"] == "off"
    socket.pongs = False
    fresh = Mock(return_value={"entity_id": "light.yard", "state": "on", "attributes": {}})
    monkeypatch.setattr(provider, "_ha_request", fresh)
    assert execute(operation="read_status", target="light.yard")["entities"][0]["state"] == "on"
    fresh.assert_called_once_with("GET", "/api/states/light.yard")


def test_stale_stream_never_supplies_a_room_answer(home, monkeypatch, capsys):
    runtime, provider, _, socket = home
    socket.pongs = False
    fresh = Mock(return_value=[])
    monkeypatch.setattr(provider, "_fetch_states", fresh)
    assert room_answer(runtime, turn(), turn().text) is None
    fresh.assert_called_once_with()
    assert _observations(capsys) == [("ha_subscribe_entities", "timeout"), ("ha_rest_states", "unavailable")]


def test_registered_area_beats_a_thermostat_named_after_another_room(home):
    runtime, _, _, socket = home
    socket.delta({"a": {"climate.zone": {"s": "heat", "lc": 101, "a": {
        "friendly_name": "Slaapkamer", "current_temperature": 18}}}})
    question = turn("Hoe warm is het in de slaapkamer?")
    assert room_answer(runtime, question, question.text) is None
    assert room_answer(runtime, turn(), turn().text) == "Daar is het nu 18 graden."


@pytest.mark.parametrize("question, bound, moved", [
    ("Hoe warm is het in {}", "Daar is het nu 20,5 graden.", "Daar is het nu 18 graden."),
    ("Hoe hoog is de luchtvochtigheid in {}", "De luchtvochtigheid is daar nu 51 procent.",
     "De luchtvochtigheid is daar nu 64 procent."),
])
def test_room_switch_prefers_bound_source_and_ignores_old_thermostat_id(home, capsys, question, bound, moved):
    runtime, _, context, socket = home
    with context._lock:
        context._registries["areas"].append({"area_id": "b", "name": "Keuken"})

    def ask(room):
        request = turn(question.format(room) + "?")
        return room_answer(runtime, request, request.text)

    socket.delta({"a": {"climate.atelier": {"s": "heat", "lc": 101, "a": {
        "friendly_name": "Atelier", "current_temperature": 28, "current_humidity": 78}}}})
    assert ask("het atelier") == bound
    socket.delta({"c": {"climate.atelier": {"+": {"a": {
        "friendly_name": "Keuken", "current_temperature": 18, "current_humidity": 64}}}}})
    assert ask("de keuken") == moved
    socket.delta({"r": ["sensor.t", "sensor.h"]})
    assert ask("het atelier") is None
    with context._lock:
        context._registries["entities"].append({"entity_id": "climate.atelier", "device_id": "removed"})
    assert ask("de keuken") is None
    assert _observations(capsys) == [("ha_subscribe_entities", state) for state in
                                    ("measured", "measured", "unavailable", "unavailable")]


def test_restored_values_need_a_current_update_even_on_a_fresh_socket(home, capsys):
    runtime, _, _, socket = home
    socket.delta({"a": {"climate.zone": {"s": "heat", "lc": 102, "a": {
        "current_temperature": 25, "current_humidity": 40, "restored": True}}},
        "c": {key: {"+": {"a": {"restored": True}}} for key in ("sensor.t", "sensor.h")}})
    humidity = turn("Hoe hoog is de luchtvochtigheid in het atelier?")
    assert room_answer(runtime, turn(), turn().text) is None
    assert room_answer(runtime, humidity, humidity.text) is None
    socket.delta({"c": {"sensor.t": {"+": {"s": "17"}, "-": {"a": ["restored"]}},
                        "sensor.h": {"+": {"s": "60", "a": {"restored": False}}}}})
    assert room_answer(runtime, turn(), turn().text) == "Daar is het nu 17 graden."
    assert room_answer(runtime, humidity, humidity.text) == "De luchtvochtigheid is daar nu 60 procent."
    assert _observations(capsys) == [("ha_subscribe_entities", state) for state in
                                    ("unavailable", "unavailable", "measured", "measured")]


def test_restored_thermostat_never_supplies_current_readings_via_inventory_or_rest():
    from eva.adapters.local_tokenizer import native_text

    native = native_text()
    row = {"entity_id": "climate.atelier", "state": "heat", "attributes": {
        "current_temperature": 21, "current_humidity": 63, "temperature": 23, "restored": True}}
    inventory = native.ha_inventory([], [], [], [row], "2026-03-15T10:00:00Z")
    assert inventory["entities"][0]["attributes"] == {"temperature": 23}
    for data in (inventory, {"areas": [], "entities": [row]}):
        assert native.ha_thermostat(data, "atelier", False) is None
        assert native.ha_thermostat(data, "atelier", True) is None


def test_climate_temperature_units_match_in_stream_and_rest(home, monkeypatch):
    runtime, provider, _, socket = home
    question = turn()
    attrs = {"friendly_name": "Atelier", "current_temperature": 50, "temperature_unit": "°F"}
    row = {"entity_id": "climate.zone", "state": "off", "attributes": attrs}
    socket.delta({"r": ["sensor.t"], "a": {"climate.zone": {"s": "off", "lc": 101, "a": attrs}}})
    for source in ("stream", "rest"):
        if source == "rest":
            provider._device_context = None
            monkeypatch.setattr(provider, "_fetch_states", lambda: [row])
        for extra, expected in (
            ({}, "Daar is het nu 10 graden."),
            ({"unit_of_measurement": "°F"}, "Daar is het nu 10 graden."),
            ({"unit_of_measurement": "°C"}, None),
            ({"temperature_unit": "K"}, None),
            ({"temperature_unit": None}, None),
        ):
            row["attributes"] = attrs | extra
            if source == "stream" and extra:
                socket.delta({"c": {"climate.zone": {"+": {"a": extra}}}})
            assert room_answer(runtime, question, question.text) == expected


def test_climate_receipts_do_not_label_fahrenheit_as_celsius(home):
    _, provider, _, socket = home
    socket.delta({"a": {"climate.zone": {"s": "heat", "lc": 101, "a": {
        "temperature_unit": "°F", "current_temperature": 50, "temperature": 68}}}})
    call = ConversationActionCall("chosen", SMART_HOME_LIVE.name, {
        "operation": "read_climate", "target": "climate.zone",
    })
    climate = provider.execute(turn(), call).output["climate_zones"][0]
    assert climate["current_temperature_c"] == "10"
    assert climate["target_temperature_c"] == "20"
    socket.delta({"c": {"climate.zone": {"+": {"a": {"unit_of_measurement": "°C"}}}}})
    climate = provider.execute(turn(), call).output["climate_zones"][0]
    assert climate["current_temperature_c"] is None and climate["target_temperature_c"] is None


_CELSIUS = {"temperature_unit": "°C"}
_FAHRENHEIT = {"temperature_unit": "°F"}
_TENTHS = _FAHRENHEIT | {"target_temp_step": 0.1, "temperature": 69.0}
_WHOLE = _FAHRENHEIT | {"target_temp_step": 1}
_CONFLICT = {"temperature_unit": "°F", "unit_of_measurement": "°C"}


@pytest.mark.parametrize("source,wire,readback,value,status", [
    (_CELSIUS, 20.5, _CELSIUS, 20.5, "verified"),
    ({}, 20.5, {}, 20.5, "verified"),
    (_FAHRENHEIT, 68.9, _FAHRENHEIT, 69, "verified"),
    (_WHOLE, 68.9, _WHOLE, 69, "verified"),
    (_TENTHS, 68.9, _TENTHS, 68.9, "verified"),
    (_TENTHS, 68.9, _TENTHS, 69.0, "effect_unconfirmed"),
    (_TENTHS, 68.9, _FAHRENHEIT, 69.0, "effect_unconfirmed"),
    (_WHOLE, 68.9, _TENTHS, 69.0, "effect_unconfirmed"),
    ({"unit_of_measurement": "°F"}, 68.9, _FAHRENHEIT, 68.9, "verified"),
    (_FAHRENHEIT, 68.9, _CELSIUS, 20.5, "verified"),
    (_CELSIUS, 20.5, _FAHRENHEIT, 68.9, "verified"),
    (_FAHRENHEIT, 68.9, _FAHRENHEIT, 68, "effect_unconfirmed"),
    (_FAHRENHEIT, 68.9, _CELSIUS, 68.9, "effect_unconfirmed"),
    (_CELSIUS, 20.5, _FAHRENHEIT, 20.5, "effect_unconfirmed"),
    (_FAHRENHEIT, 68.9, {}, 20.5, "effect_unconfirmed"),
    (_CELSIUS, 20.5, _CONFLICT, 20.5, "effect_unconfirmed"),
    (_CONFLICT, None, {}, 20.5, "unavailable"),
])
def test_climate_write_and_independent_readback_units(home, monkeypatch, source, wire, readback, value, status):
    _, provider, _, _ = home
    provider._ha = replace(provider._ha, effects_enabled=True)
    identity = {"entity_id": "climate.zone", "state": "heat"}
    posts = []
    reads = []

    def request(method, path, payload=None):
        if method == "POST":
            posts.append((path, payload))
            return []
        assert method == "GET"
        reads.append(path)
        attrs = (readback | {"temperature": value}) if posts else source
        row = identity | {"attributes": attrs}
        if path == "/api/states":
            return [row]
        assert path == "/api/states/climate.zone" and posts
        return row

    monkeypatch.setattr(provider, "_ha_request", request)
    call = ConversationActionCall("chosen", SMART_HOME_LIVE.name, {
        "operation": "set_climate", "target": "climate.zone", "temperature_c": "20,5",
    })
    output = provider.execute(turn(), call).output
    assert output["status"] == status
    if wire is None:
        assert not posts and output["action_admitted"] is False
    else:
        assert posts == [("/api/services/climate/set_temperature", {"entity_id": "climate.zone", "temperature": wire})]
        assert reads[:2] == ["/api/states", "/api/states/climate.zone"]
    if status == "verified":
        celsius = (value - 32) / 1.8 if readback.get("temperature_unit") == "°F" else value
        assert float(output["climate"]["target_temperature_c"]) == pytest.approx(celsius, abs=0.0001)


@pytest.mark.parametrize("channel", ["dashboard:fixture", "voice:room:owner"])
def test_room_followup_fences_new_measurement_and_never_reuses_previous_value(home, channel, capsys, monkeypatch):
    from eva.application.conversation import RecentConversationMessage
    from tests.model.test_completed_spoken_knowledge import LABEL

    runtime, _, context, socket = home
    fenced = Mock(wraps=context._read)
    monkeypatch.setattr(context, "_read", fenced)
    label = LABEL if channel.startswith("voice:") else ""
    first = "Hoe warm is het in het atelier?"
    request = turn(label + first, channel=channel)
    answer = room_answer(runtime, request, first, ())
    assert answer == "Daar is het nu 20,5 graden."
    at, key = request.occurred_at, "a" * 64
    recent = (
        RecentConversationMessage("Gebruiker", request.text, at, source_turn_sha256=key),
        RecentConversationMessage("Eva", answer, at, "completed" if label else None, key,
                                  local_answer=True, room_measurement=True),
    )
    words = "Wat is daar nu de temperatuur?"
    followup = replace(request, message_id="next", text=label + words, occurred_at="2026-03-15T10:00:02Z")
    socket.delta({"c": {"sensor.t": {"+": {"s": "19"}}}})
    assert room_answer(runtime, followup, words, recent) == "Daar is het nu 19 graden."
    guest = turn(words, channel="household:guest:1", who="guest-room-visitor")
    assert room_answer(runtime, guest, words, recent) is None
    if label:
        changed = replace(followup, text=followup.text.replace("Fictief", "Andere"))
        assert room_answer(runtime, changed, words, recent) is None
    socket.delta({"r": ["sensor.t"]})
    assert room_answer(runtime, followup, words, recent) is None
    assert fenced.call_count == 3  # Neither a guest nor a speaker switch reads another turn's room.
    assert _observations(capsys) == [("ha_subscribe_entities", "measured")] * 2 + [
        ("ha_subscribe_entities", "unavailable")]


def test_fallback_thermostat_requires_unique_binding_and_never_admits_sensors(home, capsys):
    from types import SimpleNamespace

    runtime, provider, _, _ = home
    request = turn("Hoe warm is het op de werkplek?")
    sensor = {"entity_id": "sensor.t", "area_id": "a", "state": "22", "attributes": {
        "device_class": "temperature", "unit_of_measurement": "°C", "friendly_name": "Temperatuur"}}
    rows = [sensor]
    data = {"areas": [{"area_id": "a", "name": "Atelier"}], "entities": rows,
            "_search_aliases": {"areas": {"a": ["Werkplek"]}}}
    provider._device_context = SimpleNamespace(inventory=lambda: data)
    assert room_answer(runtime, request, request.text) is None
    rows.append({"entity_id": "climate.zone", "area_id": "a", "state": "heat",
                 "attributes": {"current_temperature": 18}})
    assert room_answer(runtime, request, request.text) == "Daar is het nu 18 graden."
    rows.append(dict(rows[-1]))
    assert room_answer(runtime, request, request.text) is None
    rows.pop()
    rows[-1]["state"] = " Unavailable "
    assert room_answer(runtime, request, request.text) is None
    rows[-1]["state"] = "heat"
    data["_search_aliases"]["areas"].clear()
    assert room_answer(runtime, request, request.text) is None
    assert _observations(capsys) == [("ha_inventory", status) for status in
        ("unavailable", "measured", "unavailable", "unavailable", "unavailable")]


@pytest.mark.parametrize("units, expected", [
    ({}, 50),
    ({"temperature_unit": "°F"}, 10),
    ({"temperature_unit": "°F", "unit_of_measurement": "°F"}, 10),
    ({"temperature_unit": "°F", "unit_of_measurement": "°C"}, None),
    ({"temperature_unit": "°F", "unit_of_measurement": None}, None),
    ({"temperature_unit": "K"}, None),
    ({"temperature_unit": None}, None),
    ({"temperature_unit": {"private": "omit"}}, None),
    ({"unit_of_measurement": None}, None),
])
def test_inventory_thermostat_preserves_declared_units_before_fallback(units, expected):
    from eva.adapters.local_tokenizer import native_text
    from eva.bootstrap.room_facts import _thermostat

    data = native_text().ha_inventory(
        [{"area_id": "a", "name": "Atelier"}], [],
        [{"entity_id": "climate.zone", "area_id": "a"}],
        [{"entity_id": "climate.zone", "state": "heat", "attributes": {
            "current_temperature": 50, "current_humidity": 47, **units}}],
        "2026-03-15T10:00:00Z",
    )
    attrs = data["entities"][0]["attributes"]
    for key, value in units.items():
        assert attrs[key] == (value if isinstance(value, str) else None)
    assert _thermostat(None, "atelier", False, lambda: data) == expected
    assert _thermostat(None, "atelier", True, lambda: data) == 47


def test_room_timeout_separates_preparation_from_one_fresh_rest_read(home, capsys, monkeypatch):
    from eva.bootstrap import room_facts

    runtime, provider, context, _ = home
    stale = Mock(side_effect=TimeoutError("private source detail"))
    fresh = Mock(return_value=[{"entity_id": "climate.atelier", "state": "off",
                                "attributes": {"current_temperature": 0}}])
    monkeypatch.setattr(context, "room_measurement", stale)
    monkeypatch.setattr(provider, "_fetch_states", fresh)
    monkeypatch.setattr(room_facts, "monotonic", iter([1., 1.1, 1.75, 1.75, 1.81]).__next__)
    assert room_answer(runtime, turn(), turn().text) == "Daar is het nu 0 graden."
    stale.assert_called_once()
    fresh.assert_called_once_with()
    events = [json.loads(line) for line in capsys.readouterr().out.splitlines() if "eva_room_read" in line]
    assert [(e["source"], e["status"], e["before_read_ms"], e["duration_ms"]) for e in events] == [
        ("ha_subscribe_entities", "timeout", 100, 650), ("ha_rest_states", "measured", 750, 60)]
    assert "private source detail" not in repr(events)


def test_interrupted_room_read_never_counts_as_a_measurement_or_retries(home, monkeypatch, capsys):
    from eva.application.cancellation import WorkInterrupted
    from eva.application.conversation import ConversationConflict

    runtime, _, context, _ = home
    for error in (WorkInterrupted, ConversationConflict):
        read = Mock(side_effect=error("private"))
        monkeypatch.setattr(context, "room_measurement", read)
        with pytest.raises(error):
            room_answer(runtime, turn(), turn().text)
        read.assert_called_once()
        assert _observations(capsys) == [("ha_subscribe_entities", "interrupted")]


def test_invalid_live_area_identity_cannot_fall_back_to_a_label(home, capsys, monkeypatch):
    runtime, provider, context, _ = home
    with context._lock:
        context._registries["areas"].append({"area_id": "a", "name": "Andere"})
    rest = Mock(return_value=[{"entity_id": "climate.atelier", "state": "off",
                               "attributes": {"current_temperature": 20}}])
    monkeypatch.setattr(provider, "_fetch_states", rest)
    assert room_answer(runtime, turn(), turn().text) is None
    rest.assert_not_called()
    assert _observations(capsys) == [("ha_subscribe_entities", "failed")]


@pytest.mark.parametrize("pong", [True, False])
def test_registry_move_during_room_read_prevents_rest_by_old_label(home, capsys, monkeypatch, pong):
    runtime, provider, context, socket = home
    old = {"entity_id": "climate.atelier", "state": "heat", "attributes": {"current_temperature": 20}}
    rest = Mock(return_value=[old])
    monkeypatch.setattr(provider, "_fetch_states", rest)
    with context._lock:
        context._registries["entities"].append({"entity_id": old["entity_id"], "area_id": "a"})
    socket.results["config/area_registry/list"] = [{"area_id": "a", "name": "Atelier"},
                                                   {"area_id": "b", "name": "Andere"}]
    socket.results["config/entity_registry/list"] = [{"entity_id": old["entity_id"], "area_id": "b"}]
    socket.pongs = pong

    def send(raw):
        if json.loads(raw)["type"] == "ping":
            socket.push({"id": 5, "type": "event", "event": {}})
        socket.send(raw)

    monkeypatch.setattr(context, "_sender", send)
    assert room_answer(runtime, turn(), turn().text) is None
    rest.assert_not_called()
    assert _observations(capsys) == [("ha_subscribe_entities", "unavailable")]


@pytest.mark.parametrize("channel,who", [
    ("dashboard:fixture", "owner"), ("voice:room:owner", "owner"),
    ("household:guest:1", "guest-room-visitor"),
])
def test_whole_home_needs_its_own_current_source_and_never_uses_another_room(home, capsys, channel, who):
    runtime, _, context, socket = home
    journal = runtime._journal.return_value
    journal.execution.return_value = nullcontext()
    journal.committed_reply.return_value = None
    journal.recent.return_value = ()
    journal.model_usage.return_value = ConversationModelUsage.unmeasured()
    journal.commit_reply.side_effect = lambda t, reply: reply

    def ask(question):
        request = replace(turn(question, channel=channel, who=who), message_id=f"q{journal.admit.call_count}")
        reply = PostgresHindsightMemoryRuntime._respond_admitted(runtime, request)
        assert reply.model_usage.model_attempts == reply.model_usage.input_tokens == reply.model_usage.output_tokens == 0
        runtime._conversation.respond.assert_not_called()
        return reply

    assert ask("Hoeveel graden is het nu?").text.endswith("?")
    assert ask("Wat is de luchtvochtigheid?").text.endswith("?")
    assert not _observations(capsys)
    socket.delta({"a": {"climate.zone": {"s": "heat", "lc": 101, "a": {
        "current_temperature": 26, "temperature": 27, "friendly_name": "Atelier"}}}})
    reply = ask("Hoe warm is het in huis?")
    if who == "owner":
        assert reply.text == "De thermostaat meet nu 26 graden."
    else:
        assert reply.provider == "core:room-unavailable" and "Welke kamer" in reply.text and "26" not in reply.text
    socket.delta({"a": {"climate.second": {"s": "heat", "lc": 101, "a": {
        "current_temperature": 19.5, "temperature": 28}}}})
    reply = ask("Hoe warm is het binnen?")
    if who == "owner":
        assert reply.text == "De thermostaten meten tussen 19,5 en 26 graden."
    else:
        assert "19" not in reply.text and "26" not in reply.text
    assert _observations(capsys) == [("ha_subscribe_entities", "measured" if who == "owner" else "unavailable")] * 2
    with context._lock:
        context._registries["areas"].append({"area_id": "b", "name": "Huis"})
        context._registries["entities"].append({"entity_id": "sensor.home", "area_id": "b"})
    socket.delta({"a": {"sensor.home": {"s": "48", "lc": 101, "a": {
        "device_class": "humidity", "unit_of_measurement": "%", "friendly_name": "Luchtvochtigheid"}}}})
    humidity = ask("Hoe hoog is de luchtvochtigheid in huis?")
    if who == "owner":
        assert humidity.text == "De luchtvochtigheid in huis is nu 48 procent."
    else:
        assert humidity.provider == "core:room-unavailable" and "48" not in humidity.text
    with context._lock:
        context._registries["entities"].append({"entity_id": "climate.home", "area_id": "b"})
    socket.delta({"a": {"climate.home": {"s": "heat", "lc": 101, "a": {
        "current_temperature": 18, "temperature": 25, "friendly_name": "Privé"}}}})
    assert ask("Hoe warm is het in huis?").text == "In huis is het nu 18 graden."
    socket.delta({"c": {"climate.home": {"+": {"a": {"current_temperature": 19.5}}}}})
    assert ask("Hé Eva, wat is nu de temperatuur in huis?").text == "In huis is het nu 19,5 graden."
    assert _observations(capsys) == [
        ("ha_subscribe_entities", "measured" if who == "owner" else "unavailable"),
        ("ha_subscribe_entities", "measured"), ("ha_subscribe_entities", "measured"),
    ]
    with context._lock:
        context._registries["areas"].append({"area_id": "b", "name": "Kantoor"})
    assert ask("Hoe warm is het in huis?").provider == "core:room-unavailable"


def test_local_spoken_room_rechecks_owner_and_source_without_starting_a_turn(home, monkeypatch):
    from uuid import UUID
    from eva.application.conversation import RecentConversationMessage
    from eva.bootstrap.room_facts import spoken_room_answer

    runtime, provider, _, socket = home
    service = runtime._delegated_work_owner_service
    runtime._runtime_tenant_id, runtime._runtime_installation_id = "tenant", "fixture"
    owner = runtime._dashboard_owner_principal_id = service.owner_principal_id = UUID(int=1)
    runtime._dashboard_principal_binding_id = service.principal_binding_id = UUID(int=2)
    provider._ha = replace(provider._ha, effect_principal_sha256_allowlist=(sha256(str(owner).encode()).hexdigest(),))
    runtime.private_person_memory_sources.return_value.recent_channel_exchanges.return_value = ()
    monkeypatch.setattr("eva.bootstrap.family_life._member", lambda *a, **k: None)
    journal = runtime._journal.return_value
    journal.recent.return_value = ()
    for words in ("Wat is daar nu de temperatuur?", "Hoe warm is het in huis? Zet de lamp uit.", "Is het plan klaar?"):
        assert spoken_room_answer(runtime, words, "owner") is None
    runtime._journal.assert_not_called()
    runtime._conversation_actions._step_tools.assert_not_called()

    question = "Hoe warm is het in het atelier?"
    assert spoken_room_answer(runtime, question, "owner") == "Daar is het nu 20,5 graden."
    assert service.validate_authority.call_count == 2
    socket.delta({"c": {"sensor.t": {"+": {"s": "19"}}}})
    assert spoken_room_answer(runtime, question, "owner") == "Daar is het nu 19 graden."
    journal.recent.return_value = (
        RecentConversationMessage("Gebruiker", "Vertaal mijn volgende vraag in het Engels.", "2026-03-15T10:00:00Z"),
        RecentConversationMessage("Eva", "Prima.", "2026-03-15T10:00:00Z"),
    )
    assert spoken_room_answer(runtime, question, "owner") is None
    assert runtime._conversation_actions._step_tools.call_count == 2
    journal.recent.return_value = ()
    service.validate_authority.side_effect = [None, RuntimeError("binding changed")]
    with pytest.raises(RuntimeError, match="binding changed"):
        spoken_room_answer(runtime, question, "owner")
    journal.admit.assert_not_called()
    journal.commit_reply.assert_not_called()
    runtime._conversation.respond.assert_not_called()
    runtime._conversation_actions.execute_step.assert_not_called()


def test_local_spoken_guest_gets_only_an_exact_current_thermostat(home):
    from functools import partial
    from eva.bootstrap.room_facts import RoomUnavailable, spoken_room_answer

    runtime, _, context, socket = home
    runtime._runtime_tenant_id, runtime._runtime_installation_id = "tenant", "fixture"
    runtime.build_shared_room_turn = partial(PostgresHindsightMemoryRuntime.build_shared_room_turn, runtime)
    words = "hoe warm is het in huis"
    assert spoken_room_answer(runtime, "Hoe warm is het in het atelier?", "guest") is None
    socket.delta({"a": {"climate.zone": {"s": "heat", "lc": 101, "a": {
        "current_temperature": 26, "temperature": 27, "friendly_name": "Atelier"}}}})
    reply = spoken_room_answer(runtime, words, "guest")
    assert isinstance(reply, RoomUnavailable)
    assert reply == "Ik heb geen eenduidige meting voor het hele huis. Welke kamer bedoel je?"
    with context._lock:
        context._registries["areas"].append({"area_id": "b", "name": "Huis"})
        context._registries["entities"].append({"entity_id": "climate.home", "area_id": "b"})
    socket.delta({"a": {"climate.home": {"s": "heat", "lc": 101, "a": {
        "current_temperature": 18, "temperature": 25, "friendly_name": "Privé"}}}})
    assert spoken_room_answer(runtime, words, "guest") == "In huis is het nu 18 graden."
    turns = [call.args[0] for call in runtime.admit_turn_audience.call_args_list]
    assert len({t.conversation_id for t in turns}) == 3
    assert all(t.principal_id == "guest-room-visitor" for t in turns)
    runtime._journal.assert_not_called()
    runtime.private_person_memory_sources.assert_not_called()
    runtime._delegated_work_owner_service.validate_authority.assert_not_called()
    runtime._conversation.respond.assert_not_called()


@pytest.mark.parametrize("reason", ["missing_device", "restored", "unavailable", "setpoint_only"])
def test_thermostat_range_never_uses_a_partial_snapshot(home, reason):
    _, _, context, socket = home
    with context._lock:
        context._registries["entities"].append({
            "entity_id": "climate.second", "device_id": "missing" if reason == "missing_device" else "d",
        })
    attrs = {"temperature": 19} if reason == "setpoint_only" else {"current_temperature": 15}
    if reason == "restored":
        attrs["restored"] = True
    socket.delta({"a": {
        "climate.zone": {"s": "heat", "lc": 101, "a": {"current_temperature": 21}},
        "climate.second": {"s": "unavailable" if reason == "unavailable" else "heat", "lc": 101, "a": attrs},
    }})
    assert context.home_temperature("huis") == (None, None)
