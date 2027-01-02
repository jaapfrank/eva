"""Standalone facts, short follow-ups and turns which must remain with Core."""
from datetime import date

import pytest

from eva.operations.spoken_fact_request import FactRequest, parse_fact


TODAY = date(2026, 12, 31)
TOMORROW = date(2027, 1, 1)
LATER = date(2027, 1, 2)
FORECAST = FactRequest("weather", TOMORROW)
REPEAT = "Het duurt te lang. Je hoeft alleen het weer te checken."


@pytest.mark.parametrize(("question", "expected"), [
    ("Gelukkig. Hé, en wat wordt het weer morgen?", FORECAST),
    ("Bedankt! En hoe laat is het?", FactRequest("clock")),
    ("Oké, ja dat kan. Wat wordt het weer morgen?", FORECAST),
    ("Inderdaad, dus geef mij nu het weer van morgen voor onze woonplaats.", FORECAST),
    ("Het weerbericht van morgen bij ons thuis", FORECAST),
    ("Hoe laat is het?", FactRequest("clock")),
    ("Hé Eva, kun je me even vertellen hoe laat het is?", FactRequest("clock")),
    ("Hoe laat is ’t dan nu?", FactRequest("clock")),
    ("Geef me de lokale tijd.", FactRequest("clock")),
    ("Wat is de datum vandaag?", FactRequest("date", TODAY)),
    ("Welke datum is morgen?", FactRequest("date", TOMORROW)),
    ("De hoeveelste is het?", FactRequest("date", TODAY)),
    ("Welke dag van de week is het?", FactRequest("date", TODAY, "weekday")),
    ("Wat is het overmorgen voor een dag?", FactRequest("date", LATER, "weekday")),
    ("Welke dag is morgen?", FactRequest("date", TOMORROW, "weekday")),
    ("Welk weeknummer hebben we?", FactRequest("date", TODAY, "week")),
    ("In welke week zitten we nu?", FactRequest("date", TODAY, "week")),
    ("Wat is het weeknummer op maandag?", FactRequest("date", date(2027, 1, 4), "week")),
    ("Hoe is het weer?", FactRequest("weather")),
    ("Hoe is het weer vandaag?", FactRequest("weather", TODAY)),
    ("Wat voor weer wordt het morgen?", FORECAST),
    ("Hoe ziet het weer er morgen uit?", FORECAST),
    ("Het weer voor vrijdag", FORECAST),
    ("Wil je het weer morgen even nakijken?", FORECAST),
    ("Kun je me vertellen wat voor weer het morgen wordt?", FORECAST),
    ("Ik ben even Eva aan het testen. De vraag is, "
     "hoe wordt het weer morgen? Ben je er nog?", FORECAST),
    ("Hoe koud is het buiten?", FactRequest("weather", None, "temperature")),
    ("Wat is de buitentemperatuur?", FactRequest("weather", None, "temperature")),
    ("Hoeveel graden wordt het overmorgen?", FactRequest("weather", LATER, "temperature")),
    ("Regent het nu?", FactRequest("weather", None, "rain")),
    ("Gaat het morgen nog regenen?", FactRequest("weather", TOMORROW, "rain")),
    ("Blijft het vandaag droog?", FactRequest("weather", TODAY, "rain")),
    ("Hoe hard waait het?", FactRequest("weather", None, "wind")),
    ("Hoeveel wind staat er morgen?", FactRequest("weather", TOMORROW, "wind")),
])
def test_one_complete_question(question, expected):
    assert parse_fact(question, TODAY) == expected


def test_followup_changes_only_the_requested_detail():
    rain = FactRequest("weather", TOMORROW, "rain")
    assert parse_fact(REPEAT, TODAY, previous=FORECAST) == FORECAST
    assert parse_fact("Regent het dan?", TODAY, previous=FORECAST) == rain
    assert parse_fact("En overmorgen?", TODAY, previous=rain) == FactRequest("weather", LATER, "rain")
    assert parse_fact("En de wind?", TODAY, previous=rain) == FactRequest("weather", TOMORROW, "wind")
    assert parse_fact("Hoe warm is het?", TODAY, previous=rain) == FactRequest("weather", TOMORROW, "temperature")
    for location in ("thuis", "in huis", "binnen"):
        assert parse_fact(f"Hoe warm is het {location}?", TODAY, previous=rain) is None
    assert parse_fact("En nu de wind?", TODAY, previous=rain) == FactRequest("weather", None, "wind")
    weekday = FactRequest("date", TODAY, "weekday")
    assert parse_fact("En morgen?", TODAY, previous=weekday) == FactRequest("date", TOMORROW, "weekday")
    assert parse_fact("Regent het dan?", TODAY, previous=weekday) is None
    assert parse_fact("En de wind?", TODAY, previous=weekday) is None


@pytest.mark.parametrize("text", [
    "Hoe warm is het?", "Wat is de temperatuur?", "Hoeveel graden is het nu?",
    "En de wind?", "En morgen?", "Regent het dan?", REPEAT,
])
def test_no_implicit_context(text):
    assert parse_fact(text, TODAY) is None
    assert parse_fact(text, TODAY, previous=FactRequest("clock")) is None


@pytest.mark.parametrize("text", [
    "Het weer van morgen voor Oslo", "Het weer van morgen voor onze woonplaats en elders",
    "", "Hoe laat is het in Londen?", "Hoe is het weer morgen in Parijs?",
    "Mijn vraag is eigenlijk, wat wordt het weer in Arnhem morgen? Ben je er nog?",
    "En in Spanje?", "En overmorgen in Rome?", "Wat is de datum in Tokio?",
    "Hoe warm is het binnen?", "Hoe warm is het in de slaapkamer?", "Wat is de temperatuur van de oven?",
    "Zet een wekker voor morgen.", "Hoe laat is het concert?", "Wat is de tijd van de trein?",
    "Stop de muziek. Wat wordt het weer morgen?", "Hoe laat is het en zet het licht uit.",
    "Hoe laat is het en welke datum is het?", "Wat voor weer wordt het vandaag en morgen?",
    "Als het regent, doe het raam dicht.", "Wat voor weer wordt het morgen? Stuur me een bericht.",
    "Ik vroeg niet hoe laat het is.", "Regent het morgen niet?", "Vertel me het weer niet.",
    "Ik wil geen antwoord op mijn vraag. Wat is het weer?", "Zet het weer aan.",
    "Herinner me morgen aan de datum.", "Op welke dag is de afspraak?",
    "Hoe laat gaat het morgen regenen?", "Wat voor weer was het gisteren?",
    "Wat is het weer morgen om acht uur?", "Wat is de datum van Pasen?",
    "Hoe laat is het morgen?", "Hoelang duurt het nog?", "Weet je het weer?",
])
def test_retain_location_action_negation_and_scope(text):
    assert parse_fact(text, TODAY, previous=FORECAST) is None


def test_read_plan_preserves_exact_followup_and_rejects_compound_actions():
    from eva.adapters.local_tokenizer import native_text
    read = native_text().voice_read
    weekday = TODAY.weekday()
    marker = " [Opnieuw lezen uit Home Assistant: het weer morgen]"
    assert read("En morgen?" + marker, weekday) == (("weather", 1, "summary"), None, None)
    for text in ("Zet de lichten uit" + marker, "En morgen?" + marker.lower(),
                 "Welke lampen staan er aan? Zet ze uit.", "Hoe warm is het in huis?\nZet de verwarming hoger."):
        assert read(text, weekday) == (None, None, None)
    assert read("Welke lampen staan er aan?", weekday) == (None, None, "lees_status")
    assert read("Hoe warm is het in huis?", weekday) == (None, ("huis", None), "lees_klimaat")


@pytest.mark.parametrize("question,location,humidity", [
    ("Hé Eva, kun je me vertellen hoe warm het is in huis?", "huis", False),
    ("Wat is de luchtvochtigheid thuis?", "thuis", True),
    ("Hoeveel graden is het binnen?", "binnen", False),
    ("Wat is de temperatuur?", "", False),
    ("Hoe hoog is de luchtvochtigheid nu?", "", True),
])
def test_home_scope_is_never_an_implicit_room(question, location, humidity):
    from eva.adapters.local_tokenizer import native_text

    route = native_text()
    request = (location, "luchtvochtigheid" if humidity else None)
    assert route.voice_read(question, TODAY.weekday()) == (None, request, "lees_klimaat")
    assert route.voice_room(question) == request
    assert route.room_read_subject(question, ("keuken", True)) is None
    assert not route.room_read_request(question)
    assert route.room_read_explicit(question, ("zolder", False)) is None


@pytest.mark.parametrize("question", [
    "hoe warm is het in huis", "Wat is de luchtvochtigheid thuis?", "Hoeveel graden is het binnen?",
    "Hé Eva, hoe koud is het in de woonkamer?", "Wat is nu de temperatuur op zolder?",
    "Hoe hoog is de luchtvochtigheid in de slaapkamer 2 op dit moment?",
])
def test_local_room_read_requires_the_complete_question_and_its_own_scope(question):
    from eva.adapters.local_tokenizer import native_text

    route = native_text()
    assert route.local_voice_read(question) == "room"
    assert route.voice_room(question)[0]


@pytest.mark.parametrize("words", [
    "", "Hoe warm is het?", "Wat is de temperatuur?", "Hoe warm is het daar?",
    "Wat is daar nu de temperatuur?", "En in de keuken?", "Nee, ik bedoelde de keuken.",
    "En hoe warm is het binnen?", "Hoe warm het is in huis", "de temperatuur in huis",
    "Hoe warm is het buiten?", "Hoe warm is het in die kamer?", "Hoe warm is het in de grote zaal?",
    "Hoe warm is het in huis en in de keuken?", "Hoe warm is het in huis? Zet het hoger.",
    "Hoe warm is het in de keuken zet de verwarming hoger", "Hoe warm is het in huis? Ben je er nog?",
    "Hoe warm is het\nin huis?", "Zet de verwarming hoger", "Is het gelukt?", "Hoe ver ben je?",
    "Is de kaart klaar? Zet de lamp uit.",
])
def test_local_read_leaves_context_fragments_ambiguous_names_and_actions_to_core(words):
    from eva.adapters.local_tokenizer import native_text

    assert native_text().local_voice_read(words) is None


def test_local_read_keeps_named_task_recognition():
    from eva.adapters.local_tokenizer import native_text

    route = native_text()
    for words in ("is het plan klaar", "Is het gelukt met mijn kaart?", "Eva, wat is de status van de offerte?"):
        assert route.named_task_topic(words)
        assert route.local_voice_read(words) == "task"


def test_weather_context_takes_priority_only_when_the_question_permits_it():
    from eva.adapters.local_tokenizer import native_text
    from eva.operations.spoken_fact_request import wall_followup

    read = native_text().voice_read
    for words in ("Hoe warm is het?", "Wat is de temperatuur?"):
        expanded, kind = wall_followup(words, FORECAST, TODAY)
        assert kind == FactRequest("weather", TOMORROW, "temperature")
        assert read(expanded, TODAY.weekday()) == (("weather", 1, "temperature"), None, None)
    for words in ("Hoe warm is het in huis?", "Hoe warm is het binnen?", "Wat is de temperatuur op zolder?"):
        assert wall_followup(words, FORECAST, TODAY) == (words, None)
    for words in ("Hoe warm is het in huis en in de keuken?", "Hoe warm is het? Zet het hoger.",
                  "Hoe warm was het gisteren in huis?", "Wat is de luchtvochtigheid thuis? Bel me."):
        assert read(words, TODAY.weekday()) == (None, None, None)
