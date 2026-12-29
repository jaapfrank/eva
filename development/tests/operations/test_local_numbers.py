"""Typed and streamed turns share the local calculation route."""
import pytest

from eva.operations.appliance_fastpath import ApplianceFastPathEngine
from eva.operations.spoken_numbers import spoken_numbers


@pytest.mark.parametrize(("text", "answer"), [
    ("Hoeveel is 38 plus 17?", "Dat is 55."),
    ("Hoeveel is 12 maal 3? Antwoord met alleen het getal.", "36"),
    ("Wat is 4,25 min 2,5? Alleen het antwoord.", "1,75"),
    ("Wat is 12 plus 28? Geef alleen het getal. Gebruik geen tools en sla niets op.", "40"),
    ("Bereken 8 procent van 350.", "Dat is 28."),
    ("Hoeveel minuten zijn 2 uur?", "Dat is 120 minuten."),
])
def test_local_number_without_model_or_devices(text, answer):
    result = ApplianceFastPathEngine.try_fast_conversational_turn(None, text)
    assert result["fastpath_kind"] == "local_number"
    assert result["reply_text"] == answer


@pytest.mark.parametrize("text", [
    "17-12", "24/12", "Wat is 1 gedeeld door 0?",
    "Wat is 3 plus 5? Leg het uit.", "Bereken 2 plus 2 en zet de lamp aan.",
    "Wat is 2 plus 2? Alleen het getal. Bel me daarna.",
])
def test_no_partial_calculation(text):
    assert spoken_numbers(text) is None
