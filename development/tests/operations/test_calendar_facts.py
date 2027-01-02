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


@pytest.mark.parametrize("framed", [True, False])
def test_repeated_room_measurement_after_calendar_and_screen_exchange(case, monkeypatch, framed):
    from eva.bootstrap import room_facts
    from eva.operations.display_speech import screen_prompt
    from tests.model.test_completed_spoken_knowledge import ANSWER as REPLY, DEVICE, LABEL, USER

    station = Mock()
    station._device_context.room_measurement.side_effect = (19.5, 20.5)
    monkeypatch.setattr(room_facts, "_station", lambda *_: station)
    date_question = replace(USER, text="Welke datum is het morgen?")
    date_reply = replace(REPLY, text="Zaterdag 19 december 2026.", playback_status=None)
    case.journal.recent.return_value = (date_question, date_reply)
    question = "Hoe warm is het in de woonkamer?"
    first = case.run(replace(PRIVATE, text=question))
    assert first.text == "Daar is het nu 19,5 graden."
    assert first.provider == "core:room-measurement"
    words = question.removesuffix("?")
    screen = screen_prompt(DEVICE + LABEL + words, words)
    previous = replace(USER, text=screen, source_turn_sha256="c" * 64)
    reply = replace(REPLY, text=first.text, source_turn_sha256="c" * 64)
    case.journal.recent.return_value += (previous, reply)
    second = case.run(replace(PRIVATE, text=screen if framed else words, message_id="next"))
    assert second.text == "Daar is het nu 20,5 graden."
    assert station._device_context.room_measurement.call_count == 2
    case.model.assert_not_called()


@pytest.mark.parametrize("channel", ["text", "voice", "screen"])
def test_room_history_requires_a_complete_source_pair(channel):
    from eva.operations.display_speech import screen_prompt
    from tests.model.test_completed_spoken_knowledge import ANSWER as REPLY, DEVICE, LABEL, USER

    words = "Hoe hoog is de luchtvochtigheid in de keuken"
    spoken = DEVICE + LABEL + words
    text = {"text": words + "?", "voice": spoken, "screen": screen_prompt(spoken, words)}[channel]
    previous = replace(USER, text=text)
    reply = replace(REPLY, text="De luchtvochtigheid is daar nu 51 procent.")
    check = native_text().prompt_needs_context
    assert not check((previous, reply))
    assert check((previous,))
    assert check((replace(previous, source_turn_sha256=None), reply))
    assert check((previous, replace(reply, source_turn_sha256="c" * 64)))
    assert check((previous, replace(reply, playback_status="interrupted")))
    assert check((previous, replace(reply, playback_status="unconfirmed")))
    assert check((previous, replace(reply, text="Welke kamer bedoel je?")))
    if channel != "text":
        assert check((previous, replace(reply, playback_status=None)))
        assert check((replace(previous, text=text.replace(LABEL, LABEL + UNBOUND_TURN)), reply))


@pytest.mark.parametrize("words", [
    "Hoe warm is het in die kamer?", "Hoe warm is het in de woonkamer en bel mij?",
    "Hoe warm is het in de woonkamer? Zet voortaan de verwarming hoger.",
    "Hoe warm is het in de woonkamer? En morgen?", "En hoe warm is het in de woonkamer?",
])
def test_ambiguous_or_compound_room_history_remains_open(words):
    from tests.model.test_completed_spoken_knowledge import ANSWER as REPLY, LABEL, USER

    check = native_text().prompt_needs_context
    for text in (words, LABEL + words):
        assert check((replace(USER, text=text), REPLY))


def _room_pair(question="Hoe warm is het in de woonkamer?", *, spoken=False):
    at = "2026-12-18T10:00:15Z"
    key = "a" * 64
    return (RecentConversationMessage("Gebruiker", question, at, source_turn_sha256=key),
            RecentConversationMessage("Eva", "Bij Woonkamer is het 19 graden.", at,
                                      "completed" if spoken else None, key, local_answer=True, room_measurement=True))


@pytest.mark.parametrize(("words", "room", "humidity"), [
    ("Wat is daar nu de temperatuur?", "woonkamer", False),
    ("Hoe warm is het daar?", "woonkamer", False),
    ("En de luchtvochtigheid daar?", "woonkamer", True),
    ("Wat is de luchtvochtigheid in die kamer?", "woonkamer", True),
    ("Hoe hoog is de temperatuur in dezelfde kamer?", "woonkamer", False),
    ("Wat is de temperatuur in de keuken?", "keuken", False),
])
def test_local_room_followup_reads_the_current_binding(case, monkeypatch, words, room, humidity):
    from eva.bootstrap import room_facts

    station = Mock()
    station.available_for.return_value = True
    station._device_context.room_measurement.return_value = 47 if humidity else 20.5
    monkeypatch.setattr(room_facts, "_station", lambda *_: station)
    case.journal.recent.return_value = _room_pair()
    result = case.run(replace(PRIVATE, text=words))
    from eva.operations.appliance_core_reply import PublicFact, spoken_result
    assert result.provider == "core:room-measurement"
    assert not isinstance(spoken_result(result.text, result.provider), PublicFact)
    assert result.text == ("De luchtvochtigheid is daar nu 47 procent." if humidity else "Daar is het nu 20,5 graden.")
    station._device_context.room_measurement.assert_called_once_with(room, humidity, allow_sensor=True)
    case.model.assert_not_called()


@pytest.mark.parametrize("provider", [
    "eva:direct-command", "core:public-computation", "core:room-measurement", "core:room-unavailable", "model",
])
def test_room_reference_uses_committed_source_and_never_a_model_guess(provider):
    from eva.application.task_runtime import engine

    turn = replace(PRIVATE, message_id="dashboard:next", text="Wat is daar nu de temperatuur?")
    request, reply = _room_pair()
    rows = _task_rows(request.text, response=reply.text, provider=provider)
    recent = engine().conversation_recent(None, turn, rows, 12, turn.message_id)
    assert not recent[0].local_answer and not recent[0].room_measurement
    verified = provider in ("core:room-measurement", "core:room-unavailable")
    assert recent[1].room_measurement == verified
    expected = ("woonkamer", False) if verified else None
    assert native_text().room_reference(turn, recent, turn.text) == expected


def test_room_series_changes_only_the_named_field_and_reads_each_value_again(case, monkeypatch):
    from eva.application.task_runtime import engine
    from eva.bootstrap import room_facts

    station = Mock()
    station.available_for.return_value = station._principal_in_allowlist.return_value = True
    read = station._device_context.room_measurement
    read.side_effect = (19, 20, 43, 48, 47, 21)
    monkeypatch.setattr(room_facts, "_station", lambda *_: station)
    steps = (
        ("Hoe warm is het in de woonkamer?", "woonkamer", False, "19 graden"),
        ("Wat is daar nu de temperatuur?", "woonkamer", False, "20 graden"),
        ("En de luchtvochtigheid?", "woonkamer", True, "43 procent"),
        ("En in de keuken?", "keuken", True, "48 procent"),
        ("Nee, ik bedoel de woonkamer.", "woonkamer", True, "47 procent"),
        ("Wat is de temperatuur in de hal?", "hal", False, "21 graden"),
    )
    events = ()
    for i, (words, room, humidity, value) in enumerate(steps):
        turn = replace(PRIVATE, message_id=f"dashboard:room{i}", text=words)
        history = engine().conversation_recent(None, turn, events, 12, turn.message_id)
        assert not native_text().prompt_needs_context(history)
        case.journal.recent.return_value = history
        reply = case.run(turn)
        assert reply.provider == "core:room-measurement" and value in reply.text
        assert reply.model_usage.model_attempts == reply.model_usage.input_tokens == 0
        assert read.call_count == i + 1
        read.assert_called_with(room, humidity, allow_sensor=True)
        events = _task_rows(words, message_id=turn.message_id, response=reply.text, provider=reply.provider) + events
    case.model.assert_not_called()


@pytest.mark.parametrize("spoken", [False, True])
def test_missing_quantity_is_a_single_private_lookup_and_can_recover(case, monkeypatch, spoken):
    from eva.adapters.connectors.home_assistant_context import HomeAssistantDeviceContext
    from eva.bootstrap import room_facts
    from eva.operations.appliance_core_reply import RoomReading, spoken_result
    from eva.operations.display_speech import screen_prompt
    from tests.model.test_completed_spoken_knowledge import DEVICE, LABEL

    def frame(words):
        return screen_prompt(DEVICE + LABEL + words, words) if spoken else words

    station = Mock()
    station._device_context = Mock(spec=HomeAssistantDeviceContext)
    station.available_for.return_value = station._principal_in_allowlist.return_value = True
    read = station._device_context.room_reading
    read.side_effect = ((True, None), (True, 20))
    monkeypatch.setattr(room_facts, "_station", lambda *_: station)
    words = "En de luchtvochtigheid?"
    route = native_text()
    explicit = route.room_read_explicit(words, ("woonkamer", False))
    turn = replace(PRIVATE, message_id="dashboard:next", text=frame(explicit if spoken else words))
    recent = _task_history(turn, frame("Hoe warm is het in de woonkamer?"), message_id="dashboard:first",
                           response="Daar is het nu 19 graden.", provider="core:room-measurement")
    assert recent[-1].room_measurement and recent[-1].playback_status is None
    if spoken:
        assert route.room_reference(replace(turn, text=frame(words)), recent, words) is None
    case.journal.recent.return_value = recent
    result = case.run(turn)
    assert result.provider == "core:room-unavailable" and "luchtvochtigheid" in result.text
    assert isinstance(spoken_result(result.text, result.provider), RoomReading)
    assert result.model_usage.input_tokens == result.model_usage.model_attempts == 0
    read.assert_called_once_with("woonkamer", True, allow_sensor=True)
    again = replace(turn, message_id="dashboard:again", text=frame("Wat is de temperatuur in de woonkamer?"))
    case.journal.recent.return_value += _task_history(again, turn.text, message_id=turn.message_id,
                                                     response=result.text, provider=result.provider)
    assert case.run(again).text == "Daar is het nu 20 graden."
    assert read.call_count == 2
    station._fetch_states.assert_not_called()
    case.model.assert_not_called()
    station.available_for.return_value = False
    assert case.run(replace(again, message_id="dashboard:revoked")) == ANSWER
    assert read.call_count == 2
    station._fetch_states.assert_not_called()


def test_room_wall_and_journal_share_the_same_subject_reduction():
    route = native_text()
    previous = None
    history = ()
    for i, (words, room, humidity) in enumerate((
        ("Eva, hoe koud is het in het atelier?", "atelier", False),
        ("En de luchtvochtigheid?", "atelier", True),
        ("En op de zolder?", "zolder", True),
        ("Nee ik bedoelde de keuken.", "keuken", True),
        ("En de temperatuur?", "keuken", False),
    )):
        assert route.room_read_request(words)
        current = route.room_read_subject(words, previous)
        assert current == (room, humidity)
        explicit = route.room_read_explicit(words, previous)
        turn = replace(PRIVATE, text=words)
        reference = route.room_reference(turn, history, words)
        if previous is None:
            assert explicit is None and reference is None
        else:
            assert reference == current and route.room_read_subject(explicit, None) == current
        previous = current
        history += tuple(replace(item, source_turn_sha256=f"{i + 1:064x}") for item in _room_pair(words))
    assert route.room_read_explicit("Hoe warm is het in de hal?", previous) is None
    assert route.room_read_explicit("En de temperatuur?", ("keuken? Stop.", True)) is None
    assert route.room_read_subject("En in de keuken?", None) is None


@pytest.mark.parametrize("words", [
    "Hoe warm is het?", "Hoe warm is het in huis?", "Hoe warm is het binnen?",
    "En in de keuken of de hal?", "En in de andere kamer?", "Nee, ik bedoel buiten.",
    "En in de keuken? Zet de verwarming hoger.", "Nee, ik bedoel de keuken en de garage.",
    "En de temperatuur en de luchtvochtigheid?", "En morgen?", "En op die plek?",
])
def test_room_series_rejects_weather_ambiguous_or_compound_changes(words):
    route = native_text()
    assert not route.room_read_request(words)
    assert route.room_read_subject(words, ("hal", True)) is None
    assert route.room_reference(replace(PRIVATE, text=words), _room_pair(), words) is None


def test_home_read_never_bridges_an_earlier_room_or_standing_instruction(case, monkeypatch):
    from eva.bootstrap import room_facts

    station = Mock()
    station._device_context = Mock(spec=["room_measurement"])
    measure = station._device_context.room_measurement
    measure.return_value = None
    station.available_for.return_value = station._principal_in_allowlist.return_value = True
    monkeypatch.setattr(room_facts, "_station", lambda *_: station)
    home = replace(PRIVATE, text="Hoe warm is het in huis?")
    case.journal.recent.return_value = _room_pair()
    reply = case.run(home)
    assert reply.provider == "core:room-unavailable" and "Welke kamer" in reply.text
    measure.assert_called_once_with("huis", False, allow_sensor=True)
    case.model.assert_not_called()
    history = _room_pair() + tuple(replace(item, source_turn_sha256="b" * 64) for item in _room_pair(home.text))
    followup = replace(PRIVATE, text="Wat is daar nu de temperatuur?")
    assert native_text().room_reference(followup, history, followup.text) is None
    case.journal.recent.return_value = (
        RecentConversationMessage("Gebruiker", "Vertaal mijn volgende vraag.", TURN.occurred_at),
        RecentConversationMessage("Eva", "Prima.", TURN.occurred_at),
    )
    assert case.run(home) == ANSWER
    measure.assert_called_once()
    case.model.assert_called_once()


def test_spoken_home_read_closes_without_lending_a_room_to_the_next_turn(case, monkeypatch):
    from eva.bootstrap import room_facts
    from tests.model.test_completed_spoken_knowledge import LABEL

    station = Mock()
    station.available_for.return_value = station._principal_in_allowlist.return_value = True
    measure = station._device_context.room_measurement
    measure.return_value = 19.5
    monkeypatch.setattr(room_facts, "_station", lambda *_: station)
    question = replace(PRIVATE, message_id="dashboard:next", text=LABEL + "Wat is de temperatuur in de keuken?")
    user, reply = _task_history(question, LABEL + "Hoe warm is het in huis?", message_id="dashboard:previous",
                                response="In huis is het nu 21 graden.", provider="core:room-measurement")
    assert reply.local_answer and reply.room_measurement and reply.playback_status is None
    case.journal.recent.return_value = (user, reply)
    route = native_text()
    assert not route.prompt_needs_context((user, reply))
    assert route.prompt_needs_context((user, replace(reply, playback_status="interrupted")))
    result = case.run(question)
    assert result.provider == "core:room-measurement" and result.text == "Daar is het nu 19,5 graden."
    measure.assert_called_once_with("keuken", False, allow_sensor=True)
    case.model.assert_not_called()
    words = "Wat is daar nu de temperatuur?"
    followup = replace(PRIVATE, text=LABEL + words)
    assert route.room_reference(followup, (user, replace(reply, playback_status="completed")), words) is None
    missing = replace(reply, text="Welke kamer bedoel je?")
    assert route.prompt_needs_context((user, missing))
    assert route.prompt_needs_context((user, replace(missing, playback_status="interrupted")), indoor=True)
    assert route.prompt_needs_context((user, replace(missing, room_measurement=False)), indoor=True)
    case.journal.recent.return_value = (user, missing)
    assert case.run(question).provider == "core:room-measurement"
    assert measure.call_count == 2
    case.model.assert_not_called()


def test_closed_room_read_can_leave_history_without_lending_its_missing_subject(case, monkeypatch):
    from eva.bootstrap import room_facts

    station = Mock()
    station.available_for.return_value = station._principal_in_allowlist.return_value = True
    station._device_context.room_measurement.return_value = 18
    monkeypatch.setattr(room_facts, "_station", lambda *_: station)
    turn = replace(PRIVATE, message_id="dashboard:next", text="Hoe warm is het in de hal?")
    pair = _task_history(turn, "Wat is daar nu de temperatuur?", message_id="dashboard:previous",
                         response="Daar is het nu 19 graden.", provider="core:room-measurement")
    route = native_text()
    assert not route.prompt_needs_context(pair)
    assert route.prompt_needs_context((pair[0], replace(pair[1], playback_status="interrupted")))
    assert route.prompt_needs_context((replace(pair[0], text="Vertaal mijn volgende zin."), pair[1]))
    followup = replace(turn, text="En de luchtvochtigheid?")
    assert route.room_reference(followup, pair, followup.text) is None
    case.journal.recent.return_value = pair
    assert case.run(turn).text == "Daar is het nu 18 graden."
    station._device_context.room_measurement.assert_called_once_with("hal", False, allow_sensor=True)
    case.model.assert_not_called()


def test_room_series_requires_a_complete_anchor_and_all_intervening_proofs():
    from tests.model.test_completed_spoken_knowledge import LABEL

    turn = replace(PRIVATE, text="En in de keuken?")
    source = _room_pair()
    user, reply = (replace(item, source_turn_sha256="b" * 64) for item in _room_pair("En de luchtvochtigheid?"))
    for history in (
        (user, reply), source + (user, replace(reply, room_measurement=False)),
        source + (user, replace(reply, playback_status="interrupted")),
        source + (user, replace(reply, source_turn_sha256="d" * 64)),
        source + (replace(user, text=LABEL + user.text), replace(reply, playback_status="completed")),
        source + (replace(user, text="En de planning?"), reply),
        source + (user, reply) * 6,
        (replace(source[0], occurred_at="2026-12-18T09:55:19Z"), source[1], user, reply),
    ):
        assert native_text().room_reference(turn, history, turn.text) is None


def test_room_reference_does_not_skip_a_boundary_or_guess_a_room(case, monkeypatch):
    from eva.bootstrap import room_facts
    from tests.model.test_completed_spoken_knowledge import LABEL

    station = Mock()
    monkeypatch.setattr(room_facts, "_station", station)
    user, reply = _room_pair()
    words = "Wat is daar nu de temperatuur?"
    for history in (
        (), (user,), (user, replace(reply, local_answer=False)), (user, replace(reply, room_measurement=False)),
        (user, replace(reply, source_turn_sha256="b" * 64)),
        (user, replace(reply, playback_status="interrupted")),
        (user, replace(reply, playback_status="unconfirmed")),
        (replace(user, text=LABEL + user.text), replace(reply, playback_status="completed")),
        (replace(user, text="Hoe warm is het in de keuken en de garage?"), reply),
        (replace(user, text=UNBOUND_TURN + user.text), reply),
        (user, reply, replace(user, text="En de planning?")),
        (replace(user, occurred_at="2026-12-18T09:00:00Z"), reply),
    ):
        case.journal.recent.return_value = history
        assert case.run(replace(PRIVATE, text=words)) == ANSWER
    case.journal.recent.return_value = (user, reply)
    for change in ({"conversation_id": "household:guest:example"}, {"text": UNBOUND_TURN + words},
                   {"text": "Nee, ik bedoelde buiten."}, {"text": words + " Verhoog die met twee graden."}):
        assert case.run(replace(replace(PRIVATE, text=words), **change)) == ANSWER
    station.assert_not_called()


def test_room_subject_does_not_reuse_withdrawn_authority(case, monkeypatch):
    from eva.bootstrap import room_facts

    station = Mock()
    station.available_for.return_value = False
    monkeypatch.setattr(room_facts, "_station", lambda *_: station)
    case.journal.recent.return_value = _room_pair()
    assert case.run(replace(PRIVATE, text="Hoe warm is het daar?")) == ANSWER
    station._device_context.room_measurement.assert_not_called()


def test_spoken_reference_needs_same_verified_speaker_and_finished_read(case, monkeypatch):
    from eva.bootstrap import room_facts
    from eva.operations.display_speech import screen_prompt
    from tests.model.test_completed_spoken_knowledge import LABEL

    station = Mock()
    station._device_context.room_measurement.return_value = 18
    monkeypatch.setattr(room_facts, "_station", lambda *_: station)
    user, reply = _room_pair(LABEL + "Hoe warm is het in de woonkamer", spoken=True)
    words = "Hoe warm is het daar"
    turn = replace(PRIVATE, text=screen_prompt(LABEL + words, words))
    case.journal.recent.return_value = (user, replace(reply, playback_status=None))
    assert case.run(turn) == ANSWER
    case.journal.recent.return_value = (user, reply)
    assert case.run(replace(turn, text=turn.text.replace("Fictief", "Andere"))) == ANSWER
    assert case.run(turn).text == "Daar is het nu 18 graden."
    station._device_context.room_measurement.assert_called_once()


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


@pytest.mark.parametrize("question", [
    "Is de tekening klaar?", "Hoe staat het met de tekening?",
    "Wat is de status van de tekening?", "Hoe ver ben je met de tekening?",
])
def test_admitted_dashboard_task_uses_one_read_without_model(case, question, monkeypatch):
    from types import SimpleNamespace
    from eva.adapters.postgres import work_reply
    from eva.application.private_voice_effects import private_voice_effect_scope

    rt = case.runtime
    service = rt._delegated_work_owner_service
    service.owner_principal_id = rt._dashboard_owner_principal_id = PRIVATE.principal_id
    service.principal_binding_id = rt._dashboard_principal_binding_id = "fixture"
    reader = rt.private_person_memory_sources.return_value
    reader._owner, reader._binding = PRIVATE.principal_id, "fixture"
    reader._private_channels.return_value = (PRIVATE.conversation_id,)
    work = SimpleNamespace(state="succeeded", stop_requested_at=None, result=SimpleNamespace(output="Tekening gecontroleerd."))
    lookup = Mock(return_value=work)
    monkeypatch.setattr(work_reply, "named_owner_work", lookup)
    turn = replace(PRIVATE, message_id="dashboard:typed", text=question)
    reply = case.run(turn)
    assert reply.provider == "core:private-task" and reply.text == work.result.output
    assert reply.model_usage.model_attempts == reply.model_usage.input_tokens == reply.model_usage.output_tokens == 0
    case.model.assert_not_called()
    lookup.assert_called_once_with(service, turn, "tekening", (PRIVATE.conversation_id,), before=None)
    case.journal.commit_reply.assert_called_once_with(turn, reply)
    with private_voice_effect_scope(turn, lambda: None):
        assert case.run(turn) == ANSWER
    assert case.run(replace(turn, text=question + " Stuur die door.")) == ANSWER
    assert lookup.call_count == 1


def _task_rows(request, *, message_id="dashboard:status", response="De opdracht staat in de wachtrij.",
               provider="core:private-task", ingress_change=None, reply_change=None):
    """Two committed events in the order selected by the private dashboard."""
    from uuid import uuid4
    from eva.adapters.postgres.operational_timeline import CheckpointState, TimelineEvent
    from eva.application.conversation import ConversationModelUsage, GroundedReply
    from eva.application.task_runtime import engine
    from eva.contracts.canonical_json import canonical_sha256

    at = "2026-12-18T10:00:15Z"
    prior = replace(PRIVATE, message_id=message_id, text=request, occurred_at=at)
    reply = GroundedReply(prior.conversation_id, prior.message_id, response, (), at, provider,
                          ConversationModelUsage("measured", 0, 0, 0, 0))
    native = engine()
    thread = f"conversation:{message_id}"
    stamp = datetime.fromisoformat(at)

    def event(sequence, kind, suffix, phase, status, value, change):
        checkpoint = f"{thread}:{suffix}"
        state = CheckpointState(thread, checkpoint, None, phase, status, 0, None, None, sequence, stamp)
        payload = native.timeline_payload(state, native.conversation_journal_data(prior, value) | (change or {}))
        return TimelineEvent(uuid4(), thread, sequence, checkpoint, None, kind, payload, canonical_sha256(payload), stamp)

    return (event(2, "REPLY_COMMITTED", "reply", "reply_committed", "completed", reply, reply_change),
            event(1, "INGRESS_COMMITTED", "ingress", "admitted", "active", None, ingress_change))


def _task_history(turn, request, *, message_id="status", **changes):
    from eva.application.task_runtime import engine
    rows = _task_rows(request, message_id=message_id, **changes)
    return engine().conversation_recent(None, turn, rows, 12, turn.message_id)


def test_previous_task_requires_the_same_dashboard_modality_and_speaker():
    from eva.application.private_voice_effects import private_voice_effect_scope
    from eva.application.task_runtime import engine
    from tests.model.test_completed_spoken_knowledge import DEVICE, LABEL

    resolve = engine().conversation_previous_task
    question = "Hoe staat het met de begroting?"
    turn = replace(PRIVATE, message_id="dashboard:next", text="Is het al gelukt?")
    spoken = replace(turn, text=DEVICE + LABEL.replace("83%", "95%") + turn.text)
    typed_rows = _task_rows(question, response="De andere opdracht heet ontwerp.")
    voice_rows = _task_rows(DEVICE + LABEL + question)
    assert resolve(turn, typed_rows) == resolve(spoken, voice_rows) == "begroting"
    assert resolve(turn, voice_rows) is None and resolve(spoken, typed_rows) is None
    assert resolve(replace(spoken, text=spoken.text.replace("Fictief", "Andere")), voice_rows) is None
    assert resolve(spoken, _task_rows(DEVICE + LABEL + UNBOUND_TURN + question)) is None
    with private_voice_effect_scope(turn, lambda: None):
        assert resolve(turn, typed_rows) is None
    assert resolve(replace(turn, occurred_at="2026-12-18T10:05:15Z"), typed_rows) == "begroting"
    for changed in (
        replace(turn, occurred_at="2026-12-18T10:05:16Z"), replace(turn, occurred_at="2026-12-18T10:00:15Z"),
        replace(turn, conversation_id="household:guest:example"), replace(turn, conversation_id="telegram:101"),
        replace(turn, message_id="dashboard:status"), replace(turn, message_id="other:next"),
        replace(turn, text=UNBOUND_TURN + turn.text), replace(turn, text="Is de planning al klaar?"),
        replace(turn, text=turn.text + " Stuur die door."), replace(turn, text="Nee, ik bedoelde de planning."),
    ):
        assert resolve(changed, typed_rows) is None


def test_previous_task_never_skips_an_uncertain_erased_or_mismatched_exchange():
    from eva.application.task_runtime import engine
    from eva.application.work_result_presentation import UNCONFIRMED_WORK

    resolve = engine().conversation_previous_task
    turn = replace(PRIVATE, message_id="dashboard:next", text="Hoe ver ben je?")
    question = "Is de offerte klaar?"
    reply, ingress = _task_rows(question)
    assert resolve(turn, (reply, ingress)) == "offerte"
    for rows in (
        (), (reply,), (ingress, reply), (reply, ingress, ingress),
        (replace(reply, payload_sha256="b" * 64), ingress), (reply, replace(ingress, payload_sha256="a" * 64)),
        (replace(reply, thread_id="conversation:other"), ingress), (reply, replace(ingress, sequence=3)),
        (replace(reply, event_type="DRAFT"), ingress), (reply, replace(ingress, event_type="DRAFT")),
        (replace(reply, occurred_at=datetime.fromisoformat("2026-12-18T10:00:14Z")), ingress),
        _task_rows(question, response=UNCONFIRMED_WORK), _task_rows(question, response="Welke? Kies een versie."),
        _task_rows(question, response="Deel [Fragment; overige tekst niet opgenomen.]"),
        _task_rows(question, provider="model"), _task_rows(question, message_id="other"),
        _task_rows(question, ingress_change={"content_erasure": {}}),
        _task_rows(question, reply_change={"content_compaction": {}}),
        _task_rows(question, reply_change={"response_mode": "silent"}),
        _task_rows(question, reply_change={"text_sha256": "c" * 64}),
        _task_rows(question, ingress_change={"principal_id": "other"}),
        _task_rows(question, ingress_change={"media_context_sha256": "c" * 64}),
        _task_rows(question, reply_change={"message_id": "other"}),
        _task_rows("Is het gelukt?"), _task_rows("Nee, ik bedoel de planning."), _task_rows(question + " Stop die."),
    ):
        assert resolve(turn, rows) is None


@pytest.mark.parametrize("question, framed", [
    ("Is de begroting gelukt?", False),
    ("Is het klaar met het ontwerp", True),
    ("Is onze planning al uitgevoerd", False),
    ("Is het nu gelukt?", False),
    ("En hoe ver ben je?", True),
])
def test_closed_status_question_permits_independent_fresh_room_read(case, monkeypatch, question, framed):
    from eva.bootstrap import room_facts
    from eva.operations.display_speech import screen_prompt
    from tests.model.test_completed_spoken_knowledge import DEVICE, LABEL

    previous = DEVICE + LABEL + question
    words = "Hoe warm is het in het atelier?"
    if framed:
        previous = screen_prompt(previous, question)
        words = screen_prompt(DEVICE + LABEL.replace("83%", "91%") + words, words)
    turn = replace(PRIVATE, text=words)
    user, reply = _task_history(turn, previous)
    assert not user.private_task_status and reply.private_task_status and not reply.local_answer
    assert reply.playback_status is None
    case.journal.recent.return_value = (user, reply)
    station = Mock()
    station._principal_in_allowlist.return_value = True
    station.available_for.return_value = True
    station._device_context.room_measurement.return_value = 19.5
    monkeypatch.setattr(room_facts, "_station", lambda *_: station)
    result = case.run(turn)
    assert result.provider == "core:room-measurement" and result.text == "Daar is het nu 19,5 graden."
    assert result.model_usage.model_attempts == 0
    station._device_context.room_measurement.assert_called_once_with("atelier", False, allow_sensor=True)
    case.model.assert_not_called()


def test_status_history_marker_requires_matching_private_source_and_speaker():
    from eva.operations.display_speech import screen_prompt
    from tests.model.test_completed_spoken_knowledge import DEVICE, LABEL

    task = "Is de planning gereed?"
    question = LABEL + task
    words = "Hoe warm is het in het atelier?"
    turn = replace(PRIVATE, text=words)
    explicit = _task_history(turn, question, reply_change={"response_mode": "reply"})
    assert explicit[-1].private_task_status and not native_text().prompt_needs_context(explicit)
    from typing import Any
    invalid: tuple[dict[str, Any], ...] = (
        {"provider": "model"}, {"provider": "eva:direct-command"},
        {"ingress_change": {"kind": "other"}}, {"reply_change": {"kind": "other"}},
        {"reply_change": {"response_mode": "draft"}}, {"reply_change": {"response_mode": None}},
        {"ingress_change": {"reply_context_sha256": "a" * 64}},
        {"ingress_change": {"media_context_sha256": "a" * 64}},
        {"ingress_change": {"observation_binding": {"observation_id": "sample"}}},
        {"ingress_change": {"principal_id": "someone"}}, {"reply_change": {"conversation_id": "dashboard:other"}},
        {"reply_change": {"message_id": "other"}}, {"reply_change": {"text_sha256": "c" * 64}},
    )
    for wrong in invalid:
        recent = _task_history(turn, question, **wrong)
        assert not recent[-1].private_task_status
        assert native_text().prompt_needs_context(recent)
    for other in (replace(turn, conversation_id="household:guest:example"),
                  replace(turn, occurred_at="2026-12-18T10:00:10Z"),
                  replace(turn, text=UNBOUND_TURN + words),
                  replace(turn, text=screen_prompt(DEVICE + LABEL.replace("Fictief", "Andere") + words, words))):
        recent = _task_history(other, question)
        assert not recent[-1].private_task_status
        assert native_text().prompt_needs_context(recent)
    for prior in (DEVICE + task, screen_prompt(task, task), LABEL + UNBOUND_TURN + task,
                  LABEL + task + " Doe voortaan alles in het Engels.", LABEL + "Nee, ik bedoelde de planning."):
        assert native_text().prompt_needs_context(_task_history(turn, prior))


@pytest.mark.parametrize("question", [
    "Is de planning gereed?", "Hoe staat het met de begroting?",
    "Wat is de status van de offerte?", "Hoe ver ben je met de plattegrond?",
    "Is het nu gelukt?", "En hoe staat het ermee?",
])
def test_typed_status_needs_a_bound_read_before_omitting_private_context(question, monkeypatch):
    from eva.application.work_result_presentation import UNCONFIRMED_WORK
    from tests.model.test_completed_spoken_knowledge import LABEL
    from tests.model.test_knowledge_prompt import QUESTION as general, minimal

    monkeypatch.delenv("EVA_MODEL_PROVIDER_DIRECTORY", raising=False)
    turn = replace(PRIVATE, text=general)
    result = "De fictieve tekening staat klaar."
    user, reply = _task_history(turn, question, response=result, message_id="dashboard:status")
    assert reply.private_task_status and not reply.local_answer
    prompt = minimal(general, (user, reply))
    assert prompt and question not in prompt and result not in prompt
    assert minimal("En de andere versie?", (user, reply)) is None
    assert minimal("Nee, ik bedoel de bijlage.", (user, reply)) is None

    for prior in (question, LABEL + question):
        for history in (
            _task_history(turn, prior, message_id="dashboard:status", provider="model"),
            _task_history(turn, prior, message_id="dashboard:status", reply_change={"text_sha256": "b" * 64}),
            _task_history(turn, prior, message_id="dashboard:status", response=UNCONFIRMED_WORK),
            _task_history(turn, prior, message_id="dashboard:status", response="Welke bedoel je? Kies een versie."),
        ):
            assert native_text().prompt_needs_context(history)
    for other in (replace(turn, text=LABEL + general), replace(turn, text=UNBOUND_TURN + general),
                  replace(turn, conversation_id="household:guest:example")):
        history = _task_history(other, question, message_id="dashboard:status")
        assert not history[-1].private_task_status
        assert native_text().prompt_needs_context(history)
    assert native_text().prompt_needs_context((user, replace(reply, source_turn_sha256="b" * 64)))


def test_task_status_does_not_close_an_instruction_or_supply_a_room(case, monkeypatch):
    from eva.bootstrap import room_facts
    from tests.model.test_completed_spoken_knowledge import LABEL

    station = Mock(side_effect=AssertionError("unexpected room read"))
    monkeypatch.setattr(room_facts, "_station", station)
    turn = replace(PRIVATE, text="Hoe warm is het in het atelier?")
    user, reply = _task_history(turn, LABEL + "Is het gelukt met de offerte?")
    instruction = RecentConversationMessage("Gebruiker", "Vertaal voortaan al mijn vragen.", user.occurred_at)
    confirmed = RecentConversationMessage("Eva", "Prima.", user.occurred_at)
    clarification = _task_history(turn, user.text, response="Welke bedoel je? Kies een ontwerp.")
    for history in ((instruction, confirmed, user, reply), (user,), clarification,
                    (user, replace(reply, text="Welke bedoel je?")),
                    (user, replace(reply, playback_status="interrupted")),
                    (user, replace(reply, playback_status="unconfirmed")),
                    (replace(user, source_turn_sha256=None), reply),
                    (user, replace(reply, source_turn_sha256="b" * 64))):
        case.journal.recent.return_value = history
        assert case.run(turn) == ANSWER
    case.journal.recent.return_value = (user, reply)
    for words in ("Wat is daar nu de temperatuur?", "Nee, ik bedoelde de keuken.",
                  "Hoe warm is het in het atelier? Zet de verwarming hoger."):
        assert case.run(replace(turn, text=words)) == ANSWER
    station.assert_not_called()
