"""A closed calendar exchange must not force a new question through the model."""
from dataclasses import replace

import pytest

from eva.adapters.local_tokenizer import native_text
from eva.application.conversation import RecentConversationMessage as Line
from eva.application.direct_contact import UNBOUND_TURN
from eva.bootstrap.room_facts import room_answer
from eva.operations.public_computation import calendar_answer
from tests.connectors import test_home_assistant_current_reads as rooms
from tests.model.test_completed_spoken_knowledge import LABEL
from tests.model.test_knowledge_prompt import QUESTION, minimal
from tests.operations import test_calendar_facts as calendar

case = calendar.case
home = rooms.home
STAMP = "2026-03-01T10:00:00Z"
WEEK = Line("Gebruiker", "In welke week valt 1 januari 2021?", STAMP)
ANSWER = Line("Eva", "1 januari 2021 valt in week 53 van 2020.", STAMP)
DAYS = "Hoeveel dagen tussen 2023-12-31 en 2025-01-01?"
SPOKEN = replace(WEEK, text=LABEL + WEEK.text.rstrip("?"), source_turn_sha256="b" * 64)
PLAYED = replace(ANSWER, playback_status="completed", source_turn_sha256="b" * 64)


def test_second_calendar_question_uses_core_without_model_or_tool(case):
    turn = replace(calendar.PRIVATE, text=DAYS)
    case.journal.recent.return_value = (WEEK, ANSWER)
    reply = case.run(turn)
    assert (reply.provider, reply.text) == ("core:public-computation", "367 dagen.")
    case.journal.commit_reply.assert_called_once_with(turn, reply)
    case.model.assert_not_called()
    case.runtime._conversation_actions._step_tools.assert_not_called()


@pytest.mark.parametrize("history", [
    (WEEK, ANSWER),
    (SPOKEN, PLAYED),
    (replace(WEEK, text="Op welke dag valt 29 februari 2024?"), replace(ANSWER, text="Donderdag.")),
    (replace(WEEK, text="Welk weeknummer heeft 2024-12-30?"), replace(ANSWER, text="Week 1.")),
    (replace(WEEK, text="Wanneer begint week 1 van 2025?"), replace(ANSWER, text="30 december 2024.")),
    (replace(WEEK, text=DAYS), replace(ANSWER, text="367 dagen.")),
])
def test_completed_fact_is_no_longer_a_pending_instruction(history, monkeypatch):
    monkeypatch.delenv("EVA_MODEL_PROVIDER_DIRECTORY", raising=False)
    assert not native_text().prompt_needs_context(history)
    assert native_text().voice_calendar(DAYS, history, pytest.fail) == "367 dagen."
    assert minimal(QUESTION, history)


def test_room_reading_still_needs_its_own_authority(home):
    runtime, *_ = home
    turn = rooms.turn()
    assert room_answer(runtime, turn, turn.text, (WEEK, ANSWER)) == "Daar is het nu 20,5 graden."
    assert room_answer(runtime, rooms.turn(who="other"), turn.text, (WEEK, ANSWER)) is None


@pytest.mark.parametrize("history", [
    (WEEK,), (WEEK, WEEK, ANSWER),
    (WEEK, replace(ANSWER, text="Welk jaar bedoel je? 🙂")),
    (WEEK, replace(ANSWER, text="[Fragment; overige tekst niet opgenomen.]")),
    (WEEK, replace(ANSWER, occurred_at="2026-02-28T10:00:00Z")),
    (replace(WEEK, text="In welke week valt 29 februari 2100?"), ANSWER),
    (replace(WEEK, text="Wanneer begint week 53 van 2021?"), ANSWER),
    (replace(WEEK, text="In welke week valt mijn afspraak?"), ANSWER),
    (replace(WEEK, text="In welke week valt 2025-01-01? Geef voortaan alleen nummers."), ANSWER),
    (replace(WEEK, text="Vertaal alle vragen naar het Engels."), ANSWER, WEEK, ANSWER),
    (replace(WEEK, text=UNBOUND_TURN + WEEK.text), ANSWER),
    (WEEK, PLAYED), (SPOKEN, ANSWER),
    (SPOKEN, replace(PLAYED, source_turn_sha256="a" * 64)),
    (SPOKEN, replace(PLAYED, playback_status="interrupted")),
    (SPOKEN, replace(PLAYED, playback_status="unconfirmed")),
])
def test_uncertain_or_continuing_history_keeps_normal_route(history):
    assert native_text().prompt_needs_context(history)
    assert calendar_answer(DAYS, history) is None
    assert minimal(QUESTION, history) is None
