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


def test_guest_calculation_has_no_private_state_or_device_access():
    from unittest.mock import Mock
    from eva.operations.appliance_setup import ApplianceSetupService
    service = Mock()
    service._load_state.return_value = {"guest_mode_active": True}
    text = "Hoeveel is 12 maal 4? Antwoord met alleen het getal. Gebruik geen hulpmiddelen en sla niets op."
    reply = ApplianceSetupService._guest_stage_reply(service, {}, text)
    assert reply["reply_text"] == "48"
    assert reply["stage"] is None and reply["applied_changes"] == []
    service._runtime_health.assert_not_called()
    service._try_core_conversation_turn.assert_not_called()
    service._fastpath.try_fast_conversational_turn.assert_not_called()
    service._try_core_conversation_turn.return_value = ("gast", None)
    second = ApplianceSetupService._guest_stage_reply(service, {}, "12 maal 4 en doe de lamp aan")
    assert second["reply_text"] == "gast"
    service._try_core_conversation_turn.assert_called_once_with("12 maal 4 en doe de lamp aan", audience_mode="guest")


@pytest.mark.parametrize(("text", "answer"), [
    ("Wat is 0,1 plus 0,2?", "Dat is 0,3."),
    ("Wat is 1 gedeeld door 64?", "Dat is ongeveer 0,01562."),
    ("Wat is 3 gedeeld door 64?", "Dat is ongeveer 0,04688."),
    ("Wat is -1 gedeeld door 3? Alleen het getal.", "Dat is ongeveer -0,33333."),
    ("Wat is 0 gedeeld door -1?", "Dat is -0."),
    ("99999999,9999 maal 99999999,9999", "Dat is ongeveer 9999999999980000."),
    ("Hoeveel seconden zitten er in 1 dag?", "Dat is 86400 seconden."),
    ("Hoeveel dagen zijn 24 uur?", "Dat is 1 dag."),
    ("Wat is -1 minuut naar seconden?", "Dat is -60 seconden."),
    ("Wat is １２ plus ٣?", "Dat is 15."),
    ("0,0001 maal 0,0001", None),
    ("1 gram in ml", None),
    ("100000000 plus 1", None),
    ("0,00001 maal 2", None),
    ("3 / 4 en 5", None),
    ("1 plus 2? Gebruik geen tools.", None),
])
def test_spoken_calculation_boundaries(text, answer):
    assert spoken_numbers(text) == answer
