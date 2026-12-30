"""One ordered stream read per ambient question. No devices, model or network."""
from unittest.mock import patch

import pytest

from eva.adapters.local_tokenizer import native_text
from eva.bootstrap.room_facts import room_answer
from eva.operations.spoken_fact_request import indoor_measurement
from tests.connectors.test_home_assistant_current_reads import home as home, turn


@pytest.mark.parametrize("text, rooms, humidity, compare", [
    ("Hoe warm is het in de woonkamer en de keuken, en waar is het warmer?",
     ["woonkamer", "keuken"], None, "max"),
    ("Eva, waar is het kouder, in de werkkamer of op zolder?", ["werkkamer", "zolder"], None, "min"),
    ("Hoe hoog is de luchtvochtigheid in het atelier en de keuken, en waar is het droger?",
     ["atelier", "keuken"], "luchtvochtigheid", "min"),
    ("Waar is de luchtvochtigheid het hoogst, in de hal, de kamer of de serre?",
     ["hal", "kamer", "serre"], "luchtvochtigheid", "max"),
    ("Hoeveel graden is het in de grote slaapkamer, de keuken, de hal en op zolder?",
     ["grote slaapkamer", "keuken", "hal", "zolder"], None, ""),
])
def test_one_quantity_in_speaker_order(text, rooms, humidity, compare):
    assert indoor_measurement(text) == {
        "room": rooms[0], "rooms": rooms, "humidity": humidity, "compare": compare,
    }


@pytest.mark.parametrize("end", [
    "en maak het warmer", "en zet de lamp aan", "en bellen we later", "en morgen",
    "en de keuken? Bel me", "en de keuken en waar is het droger", "en het atelier",
    "en de tuin en de hal en de keuken en op zolder", "of in de tuin", "en de keuken, wie is daar",
])
def test_ambiguous_mixed_or_action_questions_are_not_room_reads(end):
    assert indoor_measurement(f"Hoe warm is het in het atelier {end}?") is None


def _second_room(context, socket):
    with context._lock:
        context._registries["areas"].append({"area_id": "b", "name": "Keuken"})
        context._registries["entities"].append({"entity_id": "climate.zone2", "area_id": "b"})
    socket.delta({"a": {"climate.zone2": {"s": "heat", "lc": 101, "a": {
        "friendly_name": "Niet tonen", "current_humidity": 43, "current_temperature": 68,
        "temperature_unit": "°F", "temperature": 77,
    }}}})


def test_one_barrier_per_question_current_values_ties_and_no_cached_answer(home):
    runtime, _, context, socket = home
    _second_room(context, socket)
    q = turn("Hoe warm is het in het atelier en de keuken, en waar is het warmer?")
    with patch.object(context, "_send", wraps=context._send) as send:
        assert room_answer(runtime, q, q.text) == (
            "In het atelier is het nu 20,5 graden. In de keuken is het nu 20 graden. "
            "In het atelier is het warmer.")
        send.assert_called_once_with("ping")
        send.reset_mock()
        socket.delta({"c": {"sensor.t": {"+": {"s": "20.04"}}}})
        assert room_answer(runtime, q, q.text) == (
            "In het atelier is het nu 20 graden. In de keuken is het nu 20 graden. Het is er even warm.")
        send.assert_called_once_with("ping")
    assert room_answer(runtime, q, "Waar is het droger, in de keuken of het atelier?") == (
        "In de keuken is de luchtvochtigheid nu 43 procent. "
        "In het atelier is de luchtvochtigheid nu 51 procent. In de keuken is het droger.")


def test_partial_measurements_preserve_sensor_boundary_and_skip_ranking(home):
    runtime, _, context, socket = home
    _second_room(context, socket)
    q = turn("Waar is het warmer, in het atelier of in de keuken?")
    for guest in (turn(channel="household:guest:1"), turn(who="other")):
        assert room_answer(runtime, guest, q.text) == (
            "In het atelier heb ik geen actuele meting. In de keuken is het nu 20 graden.")
    socket.delta({"c": {"climate.zone2": {"+": {"s": "unavailable"}}}})
    assert room_answer(runtime, q, q.text) == (
        "In het atelier is het nu 20,5 graden. In de keuken heb ik geen actuele meting.")
    socket.pongs = False
    assert room_answer(runtime, q, q.text) == (
        "In het atelier heb ik geen actuele meting. In de keuken heb ik geen actuele meting.")


def test_aliases_and_ambiguous_rooms_never_supply_false_comparisons(home):
    _, _, context, socket = home
    _second_room(context, socket)
    assert context.room_measurements(["werkplek", "keuken"], False, allow_sensor=True) == [20.5, 20]
    assert context.room_measurements(["werkplek", "atelier"], False, allow_sensor=True) == [None, None]
    with context._lock:
        context._registries["areas"].append({"area_id": "c", "name": "Bureau", "aliases": ["Atelier"]})
    assert context.room_measurements(["atelier", "keuken"], False, allow_sensor=True) == [None, 20]


def test_one_unbound_climate_entity_cannot_supply_two_values():
    registry = {"areas": [], "entities": [], "devices": []}
    states = {"climate.kamer": {"entity_id": "climate.kamer", "state": "heat", "attributes": {
        "friendly_name": "Keuken", "current_temperature": 18}}}
    assert native_text().ha_room_measurements(registry, states, ["kamer", "keuken"], False, False) == [None, None]
