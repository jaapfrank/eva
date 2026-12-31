"""Check task continuity at the actual model boundary without external calls."""

import json
from dataclasses import replace

import pytest
from tests.model.test_pydantic_conversation_model import (
    _adapter_type,
    _identity,
    _memory,
    _phase_transport_adapter,
    _turn,
)

from eva.adapters.model.private_contact import reference_focus
from eva.adapters.postgres.delegated_work_actions import PostgresDelegatedWorkActions
from eva.application.conversation import (
    ConversationActionCall,
    ConversationActionReceipt,
)

READS = ("list_delegated_work", "search_delegated_work", "get_delegated_work")
WORK = (*READS, "start_digital_work")


@pytest.mark.parametrize("channel", ["dashboard:fixture", "telegram:123"])
def test_private_research_continuation_keeps_lookup_and_verified_source_in_request(tmp_path, monkeypatch, channel):
    monkeypatch.delenv("EVA_MODEL_PROVIDER_DIRECTORY", raising=False)
    _, _, requests, _ = _phase_transport_adapter(tmp_path, monkeypatch, [("final_answer", ("Test.",))])
    tools = PostgresDelegatedWorkActions.conversation_tools(include_digital=True)
    model = _adapter_type()(auth_file=tmp_path / "unused.json", model="gpt-6-astra",
                            conversation_tools=tuple(t for t in tools if t.name in WORK))
    turn = replace(_turn(), conversation_id=channel,
                   text="Breid je laatste onderzoek voor de lampenwinkel uit. Alleen lezen.")
    read = ConversationActionReceipt(
        ConversationActionCall("get-1", "get_delegated_work", {"work_id": "work:fixture"}),
        {"status": "verified", "operation_result": {"work": {
            "work_id": "work:fixture", "state": "succeeded", "result": {"output": "Drie winkels."}}}},
    )
    for completed in (None, read):
        model.generate(turn, _identity(), _memory(), (), available_actions=WORK, completed_action=completed)
    first, after = requests
    for request in (first, after):
        prompt = request["instructions"]
        assert "search_delegated_work op de bedrijfsnaam" in prompt
        assert "list_delegated_work voor de laatste opdracht" in prompt
        assert "Lees de passende taak via get_delegated_work" in prompt
        assert "start_digital_work de echte work_id" in prompt and "geldende beperkingen" in prompt
        assert "in start_digital_work prior_work_id op null" in prompt and "privépakket" in prompt
        assert "Kies nooit alleen op recentheid" in prompt and "gericht welke bedoeld is" in prompt
        assert "Een terugblik start geen werk" in prompt and "project of sessie te koppelen" in prompt
        assert "Alleen lezen" in json.dumps(request["input"])
        # The SDK groups immediately callable functions ahead of deferred ones.
        offered = [t["name"] for t in request["tools"] if t.get("name") in WORK]
        assert sorted(offered) == sorted(WORK)
    selected = next(t for t in after["tools"] if t.get("name") == "get_delegated_work")
    assert not selected.get("defer_loading", False)
    assert "work:fixture" not in json.dumps(first)
    assert "work:fixture" in json.dumps(after["input"]) and "Drie winkels" in json.dumps(after["input"])


def test_lookup_guidance_cannot_expand_catalog_or_reach_other_contexts(monkeypatch):
    turn = replace(_turn(), conversation_id="telegram:123", text="Wat kwam eruit?")
    assert reference_focus(turn, (), ("get_delegated_work",)) == ""
    assert reference_focus(replace(turn, project_id="project:fixture"), (), WORK) == ""
    guest = replace(turn, principal_id="guest-room-visitor",
                    audience=turn.audience.private_person(principal_id="guest-room-visitor"))
    assert reference_focus(guest, (), WORK) == ""
    read_only = reference_focus(turn, (), READS[1:])
    assert "get_delegated_work" in read_only
    assert "start_digital_work" not in read_only and "list_delegated_work" not in read_only
    for channel in ("telegram:-123", "voice:fixture", "household:guest:fixture", "initiative-task:fixture"):
        assert "search_delegated_work" not in reference_focus(replace(turn, conversation_id=channel), (), WORK)
    monkeypatch.setattr("eva.application.voice_context.current_voice_context", lambda: object())
    assert "search_delegated_work" not in reference_focus(replace(turn, conversation_id="dashboard:fixture"), (), WORK)
