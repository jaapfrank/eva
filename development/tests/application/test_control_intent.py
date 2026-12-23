"""Only a request naming one explicit target can reuse its verified control."""
import pytest

from eva.providers.control_intent import control_intent


@pytest.mark.parametrize("text", [
    "Zet de bureaulamp uit.",
    "Doe BUREAULAMP uit!",
    "Schakel de bureaulamp even uit.",
    "Hé Eva, kun je alsjeblieft de bureaulamp uitzetten?",
    "Eva, wil jij de bureaulamp uit doen?",
    "Kunt u de bureaulamp uitschakelen?",
    "Zou je de bureaulamp willen uitzetten?",
    "Kun je de bureaulamp voor mij uit zetten?",
    "Graag, zet de bureaulamp uit.",
    "Wil je even de bureaulamp uitdoen, alsjeblieft?",
])
def test_polite_power_variants_share_the_same_explicit_target(text):
    assert control_intent(text) == ("off", "bureaulamp", None)


@pytest.mark.parametrize(("text", "expected"), [
    ("Doe de STAANLAMP 2 aan", ("on", "staanlamp 2", None)),
    ("Wil je het leeslicht aanzetten?", ("on", "leeslicht", None)),
    ("Zou je de leeslamp willen inschakelen?", ("on", "leeslamp", None)),
    ("Schakel de leeslamp in", ("on", "leeslamp", None)),
    ("Eva, schakel even de café-lamp aan.", ("on", "café-lamp", None)),
    ("Zet de Sonos One SL op 35 procent", ("percent", "sonos one sl", 35)),
    ("Kan je Sonos op 44% zetten?", ("percent", "sonos", 44)),
    ("Zet het volume van de Sonos op 35 procent.", ("volume", "sonos", 35)),
    ("Kun je het volume van Sonos naar 0% zetten?", ("volume", "sonos", 0)),
    ("Dim de keukenlamp naar 40%", ("dim", "keukenlamp", 40)),
    ("Wil je de keukenlamp tot 1 procent dimmen?", ("dim", "keukenlamp", 1)),
    ("Zet de helderheid van de keukenlamp op 100 %", ("dim", "keukenlamp", 100)),
    ("Zet de verwarming op 20 graden.", ("temperature", "verwarming", 20)),
    ("Kan je de verwarming op 22°C zetten?", ("temperature", "verwarming", 22)),
    ("Zou je de temperatuur van de werkkamer op 21 graden Celsius willen zetten?",
     ("temperature", "werkkamer", 21)),
    ("Pauzeer even de Sonos.", ("pause", "sonos", None)),
    ("Zet Sonos op pauze", ("pause", "sonos", None)),
    ("Zou je de Sonos kunnen pauzeren?", ("pause", "sonos", None)),
])
def test_new_value_requires_the_requested_unit_and_keeps_the_label(text, expected):
    assert control_intent(text) == expected


@pytest.mark.parametrize("text", [
    "", "Bureaulamp aan", "Staat de bureaulamp aan?", "Zet de bureaulamp aan?",
    "Zet je de bureaulamp aan", "Zet jij de bureaulamp aan?", "Kan de bureaulamp aan?",
    "Kun je zien of de bureaulamp aan staat?", "Kun je me vertellen hoe je de bureaulamp uitzet?",
    "Kun je de bureaulamp aan?", "Hoe zet ik de bureaulamp aan?", "Hoe warm is de woonkamer?",
    "Zet de bureaulamp niet aan", "Zet níet de bureaulamp aan", "Nee, doe de bureaulamp uit",
    "Doe geen lamp aan", "Kun je Sonos nooit pauzeren?", "Doe de lamp aan tenzij het licht is",
    "Doe de lamp aan en de spots uit", "Zet de lamp en de spots aan", "Zet A of B uit",
    "Doe de lamp uit. Zet de andere aan.", "Wil je de lamp aan of uit zetten?",
    "Zet de lamp uit, doe Sonos aan", 'Zeg "Zet de bureaulamp aan"', "‘Zet de lamp aan’.",
    "Zet 'de lamp' aan", "Zet de lamp\nuit", "Doe even het licht daar aan",
    "Zet de andere lamp aan", "Zet een lamp uit", "Zet de lamp zo uit",
    "Zet die lamp aan", "Zet hem uit", "Zet het aan", "Pauzeer die", "Pauzeer ze",
    "Zet weer de lamp aan", "Zet alle lampen uit", "Doe alles aan", "Zet ook de lamp uit",
    "Als het donker is zet de lamp aan", "Zet de lamp zo meteen uit", "Doe straks de lamp uit",
    "Zet de lamp over 5 min uit", "Zet Sonos om acht uur op pauze", "Zet de lamp aan om 8 uur",
    "Zet de lamp op maandag uit", "Zet de verwarming morgen op 20 graden",
    "Zet de verwarming op 9 graden", "Zet de verwarming op 27 graden",
    "Zet de verwarming op 20,5 graden", "Zet de verwarming op -20 graden",
    "Zet de verwarming 2 graden hoger", "Zet Sonos op 20", "Zet het volume op 20 procent",
    "Dim de lamp", "Dim de lamp naar 0%", "Dim de lamp naar 101%", "Dim de lamp naar -1%",
    "Dim de lamp naar 12,5%", "Dim de lamp naar 20 graden", "Zet de lamp op 25 procent minder",
    "Zet de lamp op 20% of 40%", "Zet Sonos op 40% en pauzeer hem",
])
def test_fall_back_on_any_other_meaning_or_extra_instruction(text):
    assert control_intent(text) is None
