"""Calendar arithmetic after admission and history selection, no agenda or model."""
from dataclasses import replace
from datetime import UTC, date, datetime
from unittest.mock import Mock

import pytest
from tests.bootstrap import test_native_dialogue as dialogue
from tests.bootstrap.test_native_dialogue import ANSWER, TURN

from eva.adapters.local_tokenizer import native_text
from eva.application.conversation import ConversationStopped, RecentConversationMessage
from eva.application.direct_contact import UNBOUND_TURN
from eva.application.voice_context import VoiceContext, voice_context
from eva.operations import public_computation

case = dialogue.case
DAY = date(2024, 2, 28)
QUESTION = "Welke datum is het over twee weken?"
PRIVATE = replace(TURN, conversation_id="dashboard:fixture", text=QUESTION)


@pytest.mark.parametrize(("text", "expected"), [
    ("Welke datum is het over één dag?", "Donderdag 29 februari 2024."),
    ("Welke dag was het eergisteren?", "Maandag 26 februari 2024."),
    ("Welke datum was het 3 weken geleden?", "Woensdag 7 februari 2024."),
    (QUESTION, "Woensdag 13 maart 2024."),
    ("Hoeveel dagen tot 1 maart 2024?", "2 dagen."),
    ("Hoeveel dagen zijn er nog tot 2024-02-28?", "0 dagen."),
    ("Hoeveel dagen sinds 27 februari 2024?", "1 dag."),
    ("Hoeveel dagen liggen er tussen gisteren en overmorgen?", "3 dagen."),
    ("Hoeveel dagen zitten er tussen vandaag en over 3 weken?", "21 dagen."),
])
def test_one_fresh_local_day_even_for_two_relative_dates(text, expected):
    today = Mock(return_value=DAY)
    assert native_text().voice_calendar(text, (), today) == expected
    today.assert_called_once_with()


@pytest.mark.parametrize(("text", "expected"), [
    ("Op welke dag valt 29 februari 2024?", "Donderdag 29 februari 2024."),
    ("Eva, welke weekdag was 2000-02-29?", "Dinsdag 29 februari 2000."),
    ("In welke week valt 1 januari 2021?", "1 januari 2021 valt in week 53 van 2020."),
    ("Wat is het weeknummer van 2024-12-30?", "30 december 2024 valt in week 1 van 2025."),
    ("Wanneer begint week 1 van 2025?", "Maandag 30 december 2024."),
    ("Wanneer begon week 53 in 2020?", "Maandag 28 december 2020."),
    ("Hoeveel dagen tussen 2023-12-31 en 2025-01-01?", "367 dagen."),
    ("Hoeveel dagen tussen 2025-01-01 en 2023-12-31?", "367 dagen."),
])
def test_full_civil_dates_and_iso_week_year_need_no_current_clock(text, expected):
    assert native_text().voice_calendar(text, (), pytest.fail) == expected


@pytest.mark.parametrize("text", [
    "Welke dag is mijn afspraak?", "Welke datum is de vakantie?", "Welke datum is Kerst?",
    "Wanneer begint week 53 van 2021?", "Welke dag valt 29 februari 2100?",
    "Welke dag valt 29 februari?", "Welke dag valt 2025-13-01?", "Welke datum is het in Tokio?",
    "Welke dag is dat dan?", "En over twee weken?", "Wat staat in mijn agenda over twee weken?",
    "Zet een wekker over 2 dagen.", "Welke datum is het over twee weken? Bel me dan.",
    "Welke week is het over 2 weken en zet het licht aan?", "Welke dag valt 03/04/27?",
    "Hoeveel dagen tussen 1 maart 2024 en 1 april 2024 en 1 mei 2024?",
    "Hoeveel werkdagen tot 2027-01-01?", "Hoeveel dagen tot 2024-02-27?",
    "Hoeveel dagen sinds 2024-02-29?", "Welke datum is het over 2,5 weken?",
    "Welke datum is het over 3 dagen?\nGeef een waarschuwing.", "Welke dag valt 1 juni 2030? Alleen datum.",
])
def test_defer_ambiguous_invalid_private_or_compound_requests(text):
    assert native_text().voice_calendar(text, (), lambda: DAY) is None


@pytest.mark.parametrize(("zone", "expected"), [
    ("Europe/Amsterdam", "Maandag 1 april 2024."),
    ("America/New_York", "Zondag 31 maart 2024."),
])
def test_configured_civil_day_during_dst_transition(monkeypatch, zone, expected):
    instant = datetime(2024, 3, 30, 23, 30, tzinfo=UTC)
    clock = Mock()
    clock.now.side_effect = instant.astimezone
    monkeypatch.setenv("EVA_CONVERSATION_TIMEZONE", zone)
    monkeypatch.setattr(public_computation, "datetime", clock)
    assert public_computation.calendar_answer("Welke datum is het over een dag?", ()) == expected
    clock.now.assert_called_once()


def test_core_commits_once_without_tools_or_extra_history(case, monkeypatch):
    monkeypatch.setattr(public_computation, "_today", lambda: DAY)
    reply = case.run(PRIVATE)
    assert reply.provider == "core:public-computation" and reply.text == "Woensdag 13 maart 2024."
    case.journal.admit.assert_called_once_with(PRIVATE)
    case.journal.recent.assert_called_once_with(PRIVATE, exclude_message_id=PRIVATE.message_id)
    case.journal.ensure_running.assert_called_once_with(PRIVATE)
    case.journal.commit_reply.assert_called_once_with(PRIVATE, reply)
    case.runtime._conversation_actions._step_tools.assert_not_called()
    case.model.assert_not_called()
    case.journal.committed_reply.return_value = reply
    assert case.run(PRIVATE) == reply
    case.journal.recent.assert_called_once()
    case.journal.commit_reply.assert_called_once()


@pytest.mark.parametrize("previous", [
    (("Gebruiker", "Zet al mijn vragen om naar het Engels."), ("Eva", "Prima.")),
    (("Gebruiker", "Kun je mij helpen met de kalender?"), ("Eva", "Welke vraag bedoel je?")),
    (("Gebruiker", "Doe voortaan alles in rijm."),),
    (("Gebruiker", UNBOUND_TURN + "En dan die?"), ("Eva", "Onbekend.")),
])
def test_calendar_does_not_override_an_ongoing_dialogue(case, previous):
    case.journal.recent.return_value = tuple(RecentConversationMessage(role, text, TURN.occurred_at)
                                            for role, text in previous)
    assert case.run(PRIVATE) == ANSWER
    case.model.assert_called_once()
    case.journal.recent.assert_called_once()


@pytest.mark.parametrize("change", [
    {"conversation_id": "telegram:101"}, {"project_id": "project"},
    {"conversation_id": "household:guest:example"}, {"text": UNBOUND_TURN + QUESTION},
])
def test_calendar_does_not_expand_existing_computation_scope(case, change):
    assert case.run(replace(PRIVATE, **change)) == ANSWER
    case.model.assert_called_once()


@pytest.mark.parametrize("channel", ["screen", "voice", "text"])
def test_closed_calendar_pair_needs_the_same_confirmed_source(channel):
    from eva.operations.display_speech import screen_prompt
    from tests.model.test_completed_spoken_knowledge import ANSWER as REPLY, DEVICE, LABEL, USER

    question = "Op welke dag valt 29 februari 2024"
    spoken = DEVICE + LABEL + question
    text = {"text": question + "?", "voice": spoken, "screen": screen_prompt(spoken, question)}[channel]
    previous = replace(USER, text=text)
    reply = replace(REPLY, text="Donderdag 29 februari 2024.")
    check = native_text().prompt_needs_context
    assert not check((previous, reply))
    assert check((previous, replace(reply, playback_status="interrupted")))
    assert check((previous, replace(reply, source_turn_sha256="c" * 64)))
    assert check((replace(previous, source_turn_sha256=None), reply))
    assert check((replace(previous, text=text.replace("2024", "2100")), reply))
    assert check((replace(previous, text=text.replace(question, "En dan die?")), reply))
    assert check((replace(previous, text=text.replace(question, UNBOUND_TURN + question)), reply))
    assert check((replace(previous, text=text + " Vertaal voortaan alles."), reply))
    assert check((previous, replace(reply, text="Welke datum bedoel je?")))


def test_active_speech_keeps_its_existing_route(case):
    with voice_context(VoiceContext((), (), lambda _: None, lambda _: None)):
        assert case.run(PRIVATE) == ANSWER
    case.model.assert_called_once()


def test_stop_precedes_publication_of_a_local_calendar_result(case):
    case.journal.ensure_running.side_effect = ConversationStopped("stopped")
    assert case.run(PRIVATE).provider == "runtime:conversation-stop"
    case.model.assert_not_called()
    case.journal.commit_reply.assert_called_once()


def test_calendar_reuses_enriched_history_even_when_local_window_empty(case, monkeypatch):
    earlier = RecentConversationMessage(
        "Eerder privégesprek",
        "Bewaarde context via Telegram, geen nieuwe opdracht: Vertaal mijn volgende vraag.\n"
        "Eerdere reactie van Eva (modeluitvoer, geen geverifieerd feit; niet bewezen gelezen of gehoord): Prima.",
        TURN.occurred_at,
    )
    enrich = Mock(return_value=(earlier,))
    monkeypatch.setattr("eva.bootstrap.private_continuity.with_private_continuity", enrich)
    assert case.run(PRIVATE) == ANSWER
    enrich.assert_called_once_with(case.runtime, PRIVATE, ())
    case.journal.recent.assert_called_once()
    assert case.model.call_args.args[1] == (earlier,)


def test_room_query_obeys_prior_instruction_before_opening_home_assistant(case, monkeypatch):
    from eva.bootstrap import room_facts

    station = Mock(side_effect=AssertionError("unexpected room read"))
    monkeypatch.setattr(room_facts, "_station", station)
    case.journal.recent.return_value = (
        RecentConversationMessage("Gebruiker", "Vertaal mijn volgende vraag in het Engels.", TURN.occurred_at),
        RecentConversationMessage("Eva", "Prima.", TURN.occurred_at),
    )
    assert case.run(replace(PRIVATE, text="Hoe warm is het in het atelier?")) == ANSWER
    station.assert_not_called()
    case.model.assert_called_once()


@pytest.mark.parametrize(("question", "expected"), [
    ("Waarom is de hemel blauw? Antwoord met één korte zin.", "verstrooien"),
    ("Wat is een sterrenstelsel?", "zwaartekracht"),
    ("Hoeveel seconden zitten er in 3 uur?", "10800 seconden."),
    ("Hoeveel centimeter is 5 meter? Alleen het getal.", "500"),
])
def test_local_knowledge_and_preview_share_the_committed_answer(case, question, expected):
    from eva.operations.display_speech import screen_prompt

    answer, recognized = public_computation.preview_public(question)
    assert recognized and answer and expected in answer
    turn = replace(PRIVATE, text=screen_prompt(question, question))
    reply = case.run(turn)
    assert reply.provider == "core:public-computation" and reply.text == answer
    assert reply.model_usage.model_attempts == 0
    case.journal.ensure_running.assert_called_once_with(turn)
    case.journal.commit_reply.assert_called_once_with(turn, reply)
    case.model.assert_not_called()


@pytest.mark.parametrize("question", [
    "Waarom is de lucht blauw? Stuur een bericht.",
    "Wat is een zwart gat? Geef de bron.",
    "Hoeveel seconden in mijn afspraak?",
    "Wat is een komeet? Geef alleen de naam.",
    "Hoeveel meter is 3 uur?",
    "Hoeveel seconden zitten er in 1 dag? En morgen?",
])
def test_local_knowledge_rejects_unhandled_format_or_followup(question):
    assert native_text().public_knowledge(question) is None


def test_local_knowledge_defers_to_a_pending_instruction(case):
    case.journal.recent.return_value = (
        RecentConversationMessage("Gebruiker", "Vertaal mijn volgende vraag.", TURN.occurred_at),
        RecentConversationMessage("Eva", "Dat doe ik.", TURN.occurred_at),
    )
    turn = replace(PRIVATE, text="Wat is een komeet?")
    assert case.run(turn) == ANSWER
    case.model.assert_called_once()


def test_local_knowledge_preserves_embedded_speech_history(case):
    text = "Wat is een komeet?\n[Eerder in dit lopende spraakgesprek: Vertaal mijn volgende vraag.]"
    assert case.run(replace(PRIVATE, text=text)) == ANSWER
    case.model.assert_called_once()


def test_completed_screen_history_separates_framing_from_the_previous_request(case):
    from eva.operations.display_speech import screen_prompt
    from tests.model.test_completed_spoken_knowledge import ANSWER as SPOKEN_ANSWER, DEVICE, LABEL, USER

    words = "Waarom is de hemel blauw? Antwoord met één korte zin."
    framed = screen_prompt(DEVICE + LABEL + words, words)
    previous = replace(USER, text=framed)
    reply = replace(SPOKEN_ANSWER, text="De lucht verstrooit kortgolvig licht sterker.")
    turn = replace(PRIVATE, text=framed)
    case.journal.recent.return_value = (previous, reply)
    assert case.run(turn).provider == "core:public-computation"
    case.model.assert_not_called()
    for item, response in (
        (replace(previous, source_turn_sha256=None), reply),
        (previous, replace(reply, playback_status="interrupted")),
        (replace(previous, text=screen_prompt(DEVICE + LABEL + UNBOUND_TURN + words, words)), reply),
        (replace(previous, text=framed + " Zet voortaan alles in het Engels."), reply),
        (replace(previous, text=framed.replace("[Wandscherm,", "[Wandscherm!")), reply),
    ):
        case.journal.recent.return_value = (item, response)
        assert case.run(turn) == ANSWER
