"""All prompt shortcuts must agree on whether a previous question was answered."""
from dataclasses import replace

import pytest

from eva.adapters.local_tokenizer import native_text
from eva.adapters.model.tool_namespaces import catalog_question
from eva.application.conversation import RecentConversationMessage as Line
from tests.model.test_knowledge_prompt import QUESTION, minimal
from tests.model.test_pydantic_conversation_model import NOW, _turn


USER = Line("Gebruiker", QUESTION, NOW, source_turn_sha256="b" * 64)
ANSWER = Line("Eva", "Helsinki.", NOW, source_turn_sha256="b" * 64)
NOTE = Line("Gezinscontext", "Een tussentijdse notitie.", NOW)
NEXT = "En die van Canada?"


@pytest.mark.parametrize("history", [
    (USER, replace(ANSWER, playback_status="interrupted")),
    (USER, replace(ANSWER, playback_status="unconfirmed")),
    (USER, replace(ANSWER, source_turn_sha256="a" * 64)),
    (USER, replace(ANSWER, source_turn_sha256=None)),
    (replace(USER, source_turn_sha256=None), ANSWER),
    (USER, replace(ANSWER, occurred_at="2001-01-01T00:00:00Z")),
    (USER, replace(ANSWER, text="Helsinki [Fragment; overige tekst niet opgenomen.]")),
    (USER, NOTE, replace(ANSWER, playback_status="interrupted")),
    (USER, NOTE), (USER, USER, ANSWER),
    (replace(USER, text="Waar woon ik?"), USER, ANSWER),
    (replace(ANSWER, text="Welke plaats?"), USER, ANSWER),
    (USER, replace(ANSWER, text="Wil je nog meer weten?"), USER, ANSWER),
])
def test_unfinished_or_mismatched_history_keeps_original_request_and_sources(history):
    turn = replace(_turn(), text=NEXT)
    assert native_text().prompt_needs_context(history)
    assert catalog_question(turn, history, None, ()) is turn
    assert minimal(NEXT, history) is None
    assert minimal("Hoe werkt verdamping?", history) is None


@pytest.mark.parametrize("history", [
    (USER, ANSWER), (USER, replace(ANSWER, playback_status="completed")),
    (replace(USER, source_turn_sha256=None), replace(ANSWER, source_turn_sha256=None)),
    (USER, NOTE, ANSWER),
])
def test_text_and_metadata_are_preserved_without_weakening_reference_binding(history, monkeypatch):
    monkeypatch.delenv("EVA_MODEL_PROVIDER_DIRECTORY", raising=False)
    assert not native_text().prompt_needs_context(history)
    assert minimal("Hoe werkt verdamping?", history)
    # A topic substitution still requires the final two messages to be local.
    assert bool(minimal(NEXT, history)) is (len(history) == 2)
