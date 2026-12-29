"""Only independently repeatable readings may share an interpretation."""
import pytest

from eva.providers.reading_intent import mentions_source, reading_intent


@pytest.mark.parametrize("text", [
    "Hoe warm is het in de keuken?",
    "Eva, hoe koud is de keuken?",
    "Hé Eva, kun je me even vertellen hoeveel graden het is in de keuken?",
    "Weet jij wat de temperatuur is in de keuken?",
    "Wat is de huidige temperatuur van de keuken?",
    "Hoeveel graden is het in de keuken?",
    "Hoe hoog is de temperatuur in de keuken?",
    "Kun je me vertellen hoe warm het in de keuken is?",
    "[Stemherkenning: geverifieerde spreker is Tester (85% stemmatch)] "
    "Hoe warm is het nu in de keuken?\n[Eerder in dit lopende spraakgesprek: andere kamer]",
])
def test_temperature_surfaces(text):
    assert reading_intent(text) == "temperatuur keuken"


def test_whole_label_includes_room_and_modifiers():
    intent = reading_intent("Hoe koud is het in de keuken?")
    assert intent
    for label in ("Temperatuur Keuken", "Keuken (Temperatuur)", "temperatuur_keuken", "Keuken"):
        assert mentions_source(intent, label)
    for label in ("Temperatuur Badkamer", "badkamer.temperatuur", "Keuken Zuid", "Keuk", "Luchtvochtigheid Keuken", "de", ""):
        assert not mentions_source(intent, label)


def test_same_observation_different_surface():
    same = reading_intent("Staat de bureaulamp aan?")
    assert same and same == reading_intent("Brandt de bureaulamp?")
    assert same == reading_intent("Eva, is de bureaulamp nu aan, alsjeblieft?")
    assert same != reading_intent("Staat de bureaulamp uit?")
    assert not mentions_source(same, "lamp")


@pytest.mark.parametrize("text,label", [
    ("Wat geeft de stralingsmeter in de kas aan?", "Kas stralingsmeter"),
    ("Hoe hoog is de dampdruk in de loods?", "Dampdruk Loods"),
    ("Hoeveel millibar meet de XJ-42?", "XJ-42"),
    ("Welke vochtindex registreert de orangerie?", "orangerie vochtindex"),
])
def test_new_source_vocabulary(text, label):
    intent = reading_intent(text)
    assert intent and mentions_source(intent, label)
    assert not mentions_source(intent, label + " noord")


@pytest.mark.parametrize("text", [
    "Schakel de bureaulamp uit", "Kan je de bureaulamp aanzetten?",
    "Brandt de bureaulamp niet?", "Staat die aan?", "Hoe warm is het daar?",
    "Hoe warm was het gisteren in de keuken?", "Hoe warm is het morgen in de keuken?",
    "Hoe warm is het in de keuken en slaapkamer?", "Wat meet de kas of de serre?",
    "Wat is de temperatuur in de keuken? Zet de lamp uit.",
    "Hoe warm is de keuken als de oven aanstaat?", "Hoe warm moet de keuken zijn?",
    "Wat is de beste temperatuur voor de keuken?", "Wat is het verschil met vorige week?",
    "Is de keuken warmer dan de slaapkamer?", "Hoe warm is het?", "Hoe werkt de meter?",
    "Wat is de temperatuur?", "Is hij aan?", "Hoe warm is het in de keuken maandag?",
    "Brandt de bureaulamp níet?", "Wat is de ideale waarde in de kas?", "Hoe lang brandt de bureaulamp?",
    "Wat is dat?", "Wanneer brandt de bureaulamp?", "Wat is de temperatuur om 12 uur?",
    "Hoe warm is de keuken, wat meet de kas?", "Wat is de temperatuur in de keuken straks?",
    "Wat is de temperatuur van de keuken en zet de verwarming uit",
])
def test_ambiguous_or_non_current_requests_stay_with_model(text):
    assert reading_intent(text) is None


def test_quantity_label_requires_a_declared_class_unit_and_word_boundary():
    from eva.providers.reading_intent import measurement_label

    label = "Kas Temperature / temperature_bias / temperatuur"
    assert measurement_label(label, "temperature", "°C") == "Kas temperatuur / temperature_bias / temperatuur"
    assert measurement_label(label, "temperature", "°F") == label
    assert measurement_label(label, None, "°C") == label
    assert mentions_source("temperatuur cafe\u0301", "Café temperatuur")


def test_namesake_read_requires_an_account_of_every_source():
    from eva.application.conversation import ConversationActionCall, ConversationActionReceipt
    from eva.providers.learned_controls import first_read_result

    call = ConversationActionCall("eva_source_live_multi_1", "home", {"operation": "read_status", "target": "Kas"})
    from eva.contracts.base import JsonValue
    data: dict[str, JsonValue] = {"status": "partial", "operation": "read_status", "matched_count": 2, "unknown_count": 1,
            "entities": [{"name": "Kas", "state": "on"}], "sources_unavailable": ["kas"]}
    assert first_read_result(None, ConversationActionReceipt(call, data), "home") == (
        "Ik zie Kas dubbel. Eén bron meldt aan, de andere is onbereikbaar."
    )
    changes: list[dict[str, JsonValue]] = [{"matched_count": 3}, {"unknown_count": 0}, {"sources_unavailable": ["kas noord"]}]
    for change in changes:
        changed: dict[str, JsonValue] = {**data, **change}
        assert first_read_result(None, ConversationActionReceipt(call, changed), "home") is None
