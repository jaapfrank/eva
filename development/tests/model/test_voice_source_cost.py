"""Private voice presentation and exact reuse of a still-visible source."""
import json
from dataclasses import replace

import pytest
from tests.model.test_compact_recall import observations
from tests.model.test_pydantic_conversation_model import NOW, _identity, _turn
from tests.model.test_tool_relevance import DISCOVERY, METER
from tests.support.scripted_pydantic_conversation import (
    ScriptedPhase,
    ScriptedPydanticConversation,
)

from eva.adapters.local_tokenizer import native_text
from eva.adapters.model.pydantic_conversation import (
    PydanticConversationModel,
    _input_tokenizer,
)
from eva.application.conversation import RecentConversationMessage
from eva.application.human_understanding import person_projection
from eva.application.voice_context import SPEAK_DESCRIPTOR, VoiceContext, voice_context
from eva.contracts.canonical_json import canonical_sha256


def size(value):
    return len(_input_tokenizer().encode_ordinary(json.dumps(value, ensure_ascii=False, separators=(",", ":"))))


@pytest.mark.parametrize("extended", [False, True])
def test_private_voice_keeps_all_history_active_and_finished_work_and_catalog(tmp_path, monkeypatch, extended):
    monkeypatch.delenv("EVA_MODEL_PROVIDER_DIRECTORY", raising=False)
    turn = replace(_turn(), conversation_id="dashboard:sample", text="Wat deed je gisteren voor mij?")
    recent = tuple(RecentConversationMessage(
        "Gebruiker" if i % 2 == 0 else "Eva",
        f"Historie-{i} " + ("Eerdere gebeurtenis. " * (21 if extended else 2)), NOW,
        playback_status="interrupted" if i == 1 else None,
    ) for i in range(12))
    context = VoiceContext(
        recent, (("task-1", "Actief werk"),) if extended else (), lambda _: None, lambda _: None,
        known_results=(("task-2", "Bekende uitkomst"),) if extended else (),
    )
    memory, sources = observations(3 if extended else 1)

    def request(before):
        script = ScriptedPydanticConversation((ScriptedPhase.text("Fictief antwoord."),))
        model = PydanticConversationModel(
            auth_file=tmp_path / "absent", model_backend=script.model,
            conversation_tools=(DISCOVERY, METER), discoverable_action_names=(METER.name,),
        )
        envelopes = []
        admit, render = model._admit_request, model._instructions

        def capture(body, *, autonomous):
            envelopes.append(body)
            return admit(body, autonomous=autonomous)

        def original(*args, **kwargs):
            return render(*args, **{**kwargs, "compact": False})

        model._admit_request = capture
        if before:
            model._instructions = original
        with voice_context(context):
            model.generate(turn, _identity(), memory, recent, self_context=context.instructions(),
                           available_actions=(DISCOVERY.name, METER.name, SPEAK_DESCRIPTOR.name))
        assert len(script.captures) == 1
        return envelopes[0]

    old, new = request(True), request(False)
    assert old["tools"] == new["tools"] and old["input"] == new["input"]
    instruction = new["instructions"]
    assert instruction.count(context.spoken_instructions()) == 1
    assert "afspelen onderbroken" in instruction
    assert all(f"Historie-{i} " in instruction for i in range(12))
    assert all(line in instruction for line in context.instructions())
    assert all(instruction.count(row["text"]) == 1 for row in sources)
    assert all(term in str(new["tools"]) for term in (DISCOVERY.name, SPEAK_DESCRIPTOR.name, "search_personal_memory"))
    print("synthetic voice envelope", extended, size(old), size(new))
    assert size(new) + 300 < size(old)


def test_reuse_only_the_same_complete_visible_source_and_keep_provenance():
    memory, sources = observations(1)
    original = sources[0]
    context, ids = person_projection(memory)
    digest = canonical_sha256({"conversation_id": memory.recall.conversation_id, "message_id": original["source_ref"]})
    message = RecentConversationMessage(
        "Gebruiker", original["text"], original["occurred_at"], source_turn_sha256=digest,
    )
    other = RecentConversationMessage("Eva", "Ander bericht", NOW, source_turn_sha256="b" * 64)

    def render(*items):
        lines, projected = native_text().prompt_recall(memory, ids, context, True, items)
        return "\n".join(lines) + projected + native_text().prompt_recent(items)

    actual = render(other, message)
    assert '"text_same_as_user_turn":2' in actual and "Gebruiker [beurt 2]" in actual
    assert actual.count(original["text"]) == 1
    for key in ("source_ref", "evidence_ref", "principal_id", "occurred_at"):
        assert original[key] in actual
    assert context["entries"][0]["source_refs"][0]["source_text_sha256"] in actual
    assert "model_inference_unconfirmed" in actual
    assert '"text_same_as_user_turn":1' in render(message)
    for items in (
        (), (other,), (message, message), (replace(message, source_turn_sha256="c" * 64),),
        (replace(message, role="Eva"),), (replace(message, occurred_at=NOW),),
        (replace(message, text=original["text"] + "!"),), (message,) + (other,) * 12,
    ):
        full = render(*items)
        assert "text_same_as_user_turn" not in full and original["text"] in full
    before = render(replace(message, source_turn_sha256=None))
    after = render(message)
    print("synthetic text source", size(before), size(after))
    assert size(after) + 100 < size(before)


def test_voice_window_requires_ordinary_private_scope_and_never_uses_history_limit():
    native = native_text()
    recent = tuple(RecentConversationMessage(
        "Gebruiker" if i % 2 == 0 else "Eva", "Lang gesprek. " * 120, NOW,
    ) for i in range(12))
    starts = native.model_history(recent)
    turn = replace(_turn(), conversation_id="voice:private")
    voice = VoiceContext(recent, (), lambda _: None, lambda _: None)

    assert native.prompt_window(turn, recent, starts, True)[1] > 0
    assert native.prompt_window(turn, recent, starts, True, voice) == (True, 0)
    assert native.prompt_window(turn, recent, starts, False, voice) == (False, 0)
    assert native.prompt_window(turn, recent, starts, True, replace(voice, request_identity=dict)) == (False, 0)
    assert native.prompt_window(replace(turn, project_id="project"), recent, starts, True, voice) == (False, 0)
    assert native.prompt_window(_turn(), recent, starts, True, voice) == (False, 0)


@pytest.mark.parametrize("change", [
    {"truncated": True}, {"project_id": "elsewhere"}, {"principal_id": "other"},
    {"conversation_id": "another"}, {"source_ref": "another-message"},
])
def test_same_words_from_a_different_source_never_link_to_the_journal(change):
    memory, sources = observations(1)
    first, second = sources
    fact, = memory.confirmed_facts
    assert isinstance(fact.value, dict)
    fact = fact.model_copy(update={"value": {**fact.value, "observation_sources": [{**first, **change}, second]}})
    memory = replace(memory, confirmed_facts=(fact,))
    context, ids = person_projection(memory)
    digest = canonical_sha256({"conversation_id": memory.recall.conversation_id, "message_id": first["source_ref"]})
    message = RecentConversationMessage(
        "Gebruiker", first["text"], first["occurred_at"], source_turn_sha256=digest,
    )
    lines, _ = native_text().prompt_recall(memory, ids, context, True, (message,))
    assert first["text"] in "\n".join(lines)
    assert "text_same_as_user_turn" not in "\n".join(lines)
