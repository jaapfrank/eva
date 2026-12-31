"""One interpretation per admitted turn, with fresh authority and source checks."""
from dataclasses import replace
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import Mock
from zoneinfo import ZoneInfo

import pytest

from eva.adapters.local_tokenizer import native_text
from eva.application.conversation import ConversationStopped
from eva.application.voice_context import VoiceContext, voice_context
from eva.bootstrap import room_facts
from eva.operations import public_computation, spoken_facts
from tests.bootstrap import test_native_dialogue as dialogue

case = dialogue.case
ROOM = replace(dialogue.TURN, conversation_id="dashboard:fixture", text="Hoe warm is het in het atelier?")


@pytest.fixture
def parsers(monkeypatch):
    native = native_text()
    fact, room = Mock(wraps=native.voice_fact), Mock(wraps=native.voice_room)
    monkeypatch.setattr(native, "voice_fact", fact)
    monkeypatch.setattr(native, "voice_room", room)
    return fact, room


def test_measurement_is_parsed_once_and_read_once_per_new_message(case, monkeypatch, parsers):
    measure = Mock(side_effect=[20, 21])
    provider = SimpleNamespace(_device_context=SimpleNamespace(room_measurement=measure),
                               _principal_in_allowlist=lambda _: True, available_for=lambda _: True)
    station = Mock(return_value=provider)
    monkeypatch.setattr(room_facts, "_station", station)
    for i, temp in enumerate((20, 21), 1):
        turn = replace(ROOM, message_id=str(i))
        reply = case.run(turn)
        assert reply.provider == "core:public-computation" and f"{temp} graden" in reply.text
        assert all(parser.call_count == i for parser in parsers)
        assert station.call_count == measure.call_count == case.journal.commit_reply.call_count == i
        assert measure.call_args.kwargs == {"allow_sensor": True}
    case.model.assert_not_called()


COMPARISON = replace(ROOM, text="Hoe warm is het in de woonkamer en de keuken, en waar is het warmer?")


@pytest.mark.parametrize("values", [[21, 20.5], [21, None], OSError("offline")])
def test_comparison_uses_one_snapshot_or_reports_missing_measurements(case, monkeypatch, parsers, values):
    measure = Mock(side_effect=[values])
    context = SimpleNamespace(room_measurements=measure,
                              room_measurement=Mock(side_effect=AssertionError("second read")))
    provider = SimpleNamespace(_device_context=context, _principal_in_allowlist=lambda _: True,
                               available_for=lambda _: True, _fetch_states=Mock())
    monkeypatch.setattr(room_facts, "_station", lambda *_: provider)
    reply = case.run(COMPARISON)
    assert reply.provider == "core:public-computation"
    measure.assert_called_once_with(["woonkamer", "keuken"], False, allow_sensor=True)
    provider._fetch_states.assert_not_called()
    if values == [21, 20.5]:
        assert reply.text == ("In de woonkamer is het nu 21 graden. In de keuken is het nu 20,5 graden. "
                              "In de woonkamer is het warmer.")
    else:
        assert "geen actuele" in reply.text and "warmer" not in reply.text
    assert all(parser.call_count == 1 for parser in parsers)
    case.model.assert_not_called()


def test_completed_negative_parse_does_not_dispatch_room_reads(case, monkeypatch, parsers):
    room = Mock(side_effect=AssertionError("unexpected room lookup"))
    monkeypatch.setattr(room_facts, "room_answer", room)
    assert case.run(replace(ROOM, text="Beschrijf de kleuren van een regenboog.")) == dialogue.ANSWER
    assert all(parser.call_count == 1 for parser in parsers)
    room.assert_not_called()
    case.model.assert_called_once()


@pytest.mark.parametrize("changed", ["words", "zone", "day", "none"])
def test_only_unchanged_weather_question_keeps_its_interpretation(monkeypatch, parsers, changed):
    text = "Wat wordt het weer morgen?"
    when = datetime(2026, 12, 31, 23, 30, tzinfo=ZoneInfo("UTC"))
    monkeypatch.setattr(public_computation, "datetime", SimpleNamespace(now=lambda zone: when))
    _, facts = public_computation.plan_public(text)
    assert facts and facts.request and facts.request.kind == "weather"
    if changed == "words":
        text = "Wat wordt het weer overmorgen?"
    if changed == "zone":
        when = when.astimezone(ZoneInfo("America/New_York"))
    if changed == "day":
        when = when.replace(year=2027, month=1, day=1, hour=0)
    monkeypatch.setattr(room_facts, "datetime", SimpleNamespace(now=lambda zone: when))
    monkeypatch.setattr(room_facts, "_station", lambda *_: object())
    weather = Mock(return_value="Verwachting")
    monkeypatch.setattr(spoken_facts, "_weather", weather)
    assert room_facts.room_answer(None, replace(ROOM, text=text), text, (), facts) == "Verwachting"
    assert parsers[0].call_count == (1 if changed == "none" else 2)
    assert weather.call_count == 1
    request = weather.call_args.args[1]
    assert (request is facts.request) == (changed == "none")
    assert request.day.isoformat() == ("2027-01-02" if changed in {"day", "words"} else "2027-01-01")


def test_arithmetic_uses_no_facts_or_history_but_honors_previous_usage(case, parsers):
    turn = replace(ROOM, text="Hoeveel is 431 maal 7?")
    assert case.run(turn).text == "Dat is 3017."
    case.journal.recent.assert_not_called()
    case.model.assert_not_called()
    case.journal.model_usage.return_value = dialogue.DURABLE
    assert case.run(replace(turn, message_id="resumed")) == dialogue.ANSWER
    case.model.assert_called_once()
    assert all(not parser.called for parser in parsers)


@pytest.mark.parametrize("text,answer", [
    ("Hoeveel is 431 maal 7?", "Dat is 3017."),
    ("Hoeveel dagen tussen 2023-12-31 en 2025-01-01?", "367 dagen."),
])
def test_admitted_voice_stream_and_display_share_public_answers(case, text, answer):
    turn = replace(ROOM, conversation_id="voice:lease", message_id="voice:lease:one", text=text)
    with voice_context(VoiceContext((), (), Mock(), Mock())):
        reply = case.run(turn)
    assert (reply.text, reply.provider, reply.model_usage.model_attempts) == (answer, "core:public-computation", 0)
    case.model.assert_not_called()
    case.journal.recent.assert_not_called()


@pytest.mark.parametrize("fields", [
    {"active_work": (("id", "Bezig"),)}, {"known_results": (("id", "Klaar"),)},
    {"request_identity": Mock()}, {"literal_speech": True},
])
def test_live_selection_never_discards_session_obligations(case, fields):
    turn = replace(ROOM, conversation_id="voice:lease", message_id="voice:lease:one", text="Hoeveel is 431 maal 7?")
    with voice_context(replace(VoiceContext((), (), Mock(), Mock()), **fields)):
        case.run(turn)
    case.model.assert_called_once()


def test_stop_after_room_read_prevents_publication(case, monkeypatch):
    monkeypatch.setattr(room_facts, "_station", lambda *_: object())
    monkeypatch.setattr(room_facts, "_ambient", lambda *_: "De temperatuur is 21 graden.")
    case.journal.ensure_running.side_effect = ConversationStopped("halt")
    assert case.run(ROOM).provider == "runtime:conversation-stop"
    case.journal.commit_reply.assert_called_once()
    case.model.assert_not_called()
