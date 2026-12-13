"""Capture provider input with the real local SDK, never a live conversation."""

import json
from dataclasses import replace

import pytest
from tests.model.test_pydantic_conversation_model import (
    NOW,
    TOOL,
    _identity,
    _memory,
    _phase_transport_adapter,
    _turn,
)

from eva.application.conversation import (
    DEFERRED_MEMORY_PROJECTION,
    RecentConversationMessage,
)
from eva.contracts.planning import ConfirmedFact


def _partial():
    memory = _memory()
    return replace(memory, recall=memory.recall.model_copy(update={"projection_version": DEFERRED_MEMORY_PROJECTION}),
                   style_mirror="Graag bondig.")


def test_one_greeting_has_character_and_recent_context_without_work_or_phantom_search(tmp_path, monkeypatch):
    monkeypatch.setenv("EVA_MODEL_PROVIDER_DIRECTORY", str(tmp_path))
    (tmp_path / "eva-character-live.json").write_text(json.dumps({"persona_summary": "Droge humor."}))
    model, _, requests, _ = _phase_transport_adapter(tmp_path, monkeypatch, [("final_answer", ("Hoi!",))])
    model.generate(replace(_turn(), text="Hoi, Eva!"), _identity(), _partial(),
                   (RecentConversationMessage("user", "Ik heb net gewonnen!", NOW),))
    request, = requests
    prompt = request["instructions"]
    assert not request.get("tools")
    assert "Droge humor." in prompt and "Graag bondig." in prompt
    assert "Ik heb net gewonnen!" in prompt and "Wees eerlijk." in prompt
    assert "search_personal_memory" not in prompt and "werk inplannen" not in prompt
    assert "aangeboden middelen" not in prompt
    assert len(prompt) < 2500


@pytest.mark.parametrize("text", ["Wat zou jij kiezen?", "Schrijf een kort bericht.", "Maak het hier warmer."])
def test_writing_and_advice_need_no_action_but_requested_effects_keep_the_catalog(tmp_path, monkeypatch, text):
    monkeypatch.delenv("EVA_MODEL_PROVIDER_DIRECTORY", raising=False)
    model, _, requests, _ = _phase_transport_adapter(tmp_path, monkeypatch, [("final_answer", ("Test.",))])
    model.generate(replace(_turn(), text=text), _identity(), _partial(), (), available_actions=(TOOL.name,))
    request, = requests
    assert {tool["name"] for tool in request["tools"] if tool["type"] == "function"} == {
        TOOL.name, "search_personal_memory",
    }
    prompt = request["instructions"]
    assert "advies of uitleg is je antwoord het resultaat" in prompt
    assert "Een concept is geen verzoek om iets op te slaan of te versturen" in prompt
    assert "Verifieer elk gevraagd resultaat" in prompt


def test_partial_context_keeps_source_and_missing_history_distinct(tmp_path, monkeypatch):
    monkeypatch.delenv("EVA_MODEL_PROVIDER_DIRECTORY", raising=False)
    model, _, requests, _ = _phase_transport_adapter(tmp_path, monkeypatch, [("final_answer", ("Test.",))])
    fact = ConfirmedFact(
        fact_id="fixture", subject="person", predicate="preference",
        value={"text": "Ik schilder graag."}, source_ref="msg:test", evidence_ref="msg:test",
        observed_at=NOW, trust="direct_user",
    )
    model.generate(replace(_turn(), text="Welke kleur koos ik?"), _identity(),
                   replace(_partial(), confirmed_facts=(fact,)), ())
    request, = requests
    prompt = request["instructions"]
    assert "nog niet opgehaald" in prompt and "geen lege zoekuitkomst" in prompt
    assert "Ik schilder graag." in prompt and "directe gebruiker" in prompt
    assert "Gebruik dan eerst search_personal_memory" in prompt


@pytest.mark.parametrize("name", ["schedule_digital_work", "schedule_work_resume"])
def test_real_scheduling_tools_do_not_receive_a_blanket_refusal(tmp_path, monkeypatch, name):
    monkeypatch.delenv("EVA_MODEL_PROVIDER_DIRECTORY", raising=False)
    model, _, _, _ = _phase_transport_adapter(tmp_path, monkeypatch, [("final_answer", ("Test.",))])
    prompt = model._instructions(_identity(), _memory(), (), private_dialogue=True, available_actions=(name,))
    assert "kan geen toekomstig werk inplannen" not in prompt
    assert "Beloof geen tijdstip" in prompt
