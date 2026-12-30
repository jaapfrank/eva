"""Private text that still needs earlier instructions. No remote model call."""
import json
from dataclasses import replace

import pytest
from tests.model.test_compact_recall import observations, unpack
from tests.model.test_completed_spoken_knowledge import ANSWER, LABEL, USER
from tests.model.test_knowledge_prompt import QUESTION
from tests.model.test_pydantic_conversation_model import (
    _identity,
    _runtime_budget,
    _turn,
)
from tests.model.test_tool_relevance import DISCOVERY, METER, descriptor
from tests.support.scripted_pydantic_conversation import (
    ScriptedPhase,
    ScriptedPydanticConversation,
)

from eva.adapters.local_tokenizer import native_text
from eva.adapters.model import pydantic_conversation as adapter
from eva.adapters.model.tool_namespaces import (
    admission_registry,
    brief_tools,
    direct_tool_hints,
)
from eva.adapters.postgres.delegated_work_actions import (
    PostgresDelegatedWorkActions as Work,
)
from eva.application import conversation_guidance as cues
from eva.application.direct_contact import UNBOUND_TURN
from eva.bootstrap.public_lookup import PUBLIC_LOOKUP
from eva.contracts.canonical_json import canonical_json_bytes

CONTROLS = {
    "stop_related_work", "cancel_work_chain", "stop_own_initiative",
    "cancel_scheduled_work", "stop_delegated_work", "revoke_website_permission",
}


def size(body):
    return len(adapter._input_tokenizer().encode_ordinary(canonical_json_bytes(body).decode()))


@pytest.mark.parametrize("text", [QUESTION, "Wat weet je nog over mijn plannen?"])
def test_scoped_text_keeps_private_history_and_every_control(tmp_path, monkeypatch, text):
    monkeypatch.delenv("EVA_MODEL_PROVIDER_DIRECTORY", raising=False)
    script = ScriptedPydanticConversation((ScriptedPhase.text("Fictief"),))
    tools = [t for t in Work.conversation_tools(include_digital=True, include_research=True) if t.name in CONTROLS]
    tools.extend([DISCOVERY, METER, PUBLIC_LOOKUP, descriptor("read_personal_source", "Vind privémail.")])
    model = adapter.PydanticConversationModel(
        auth_file=tmp_path / "unused", model_backend=script.model, conversation_tools=tuple(tools),
        discoverable_action_names=(METER.name,), resource_budget=_runtime_budget(max_input_tokens=20000),
    )
    prior = "Zet al mijn volgende vragen om naar het Engels."
    recent = (
        replace(USER, text=LABEL + UNBOUND_TURN + "hoe laat is het"), ANSWER,
        replace(USER, text=prior, source_turn_sha256="c" * 64),
        replace(ANSWER, text="Afgesproken.", source_turn_sha256="c" * 64, playback_status=None),
    )
    turn = replace(_turn(), text=text, conversation_id="dashboard:fixture")
    assert native_text().prompt_knowledge(turn, text, recent, _identity(), (DISCOVERY.name,), None) is None
    original = model._conversation_tools.copy()
    memory, sources = observations(1)
    captured = []
    admit = model._admit_request

    def capture(body, *, autonomous):
        admit(body, autonomous=autonomous)
        captured.append(body)
        changed = [dict(t, description="changed") if t.get("name") == "stop_related_work" else t
                   for t in body["tools"]]
        with pytest.raises(adapter.ConversationModelError, match="catalog is invalid"):
            admit(dict(body, tools=changed), autonomous=autonomous)

    monkeypatch.setattr(model, "_admit_request", capture)
    model.generate(turn, _identity(), memory, recent, available_actions=tuple(t.name for t in tools),
                   self_context=(cues.FRESH, cues.CONTACT, cues.PUBLIC, "Lopend werk: taak A wacht op akkoord."))
    assert captured[0] == captured[1]
    body = captured[0]
    content = body["instructions"]
    assert all(term in content for term in (prior, "Afgesproken.", UNBOUND_TURN, ANSWER.text,
               "taak A wacht op akkoord", "model_inference_unconfirmed", "discover_tools"))
    assert all(source["text"] in content for source in sources)
    offered = {t["name"]: t for t in body["tools"] if "name" in t}
    assert CONTROLS | {DISCOVERY.name, PUBLIC_LOOKUP.name, "search_personal_memory"} <= offered.keys()
    for name in CONTROLS | {PUBLIC_LOOKUP.name}:
        item = offered[name]
        assert item == dict(original[name], defer_loading=item["defer_loading"], description=item["description"])
    print("synthetic private history", text == QUESTION, size(body), size(body["tools"]))
    # Same fixture at 2d1d720d3 used 3520/3516 tokens, including 1183 for tools.
    assert size(body) < 3340 and size(body["tools"]) < 1010
    assert "list_scheduled_work" in offered["cancel_work_chain"]["description"]
    assert "get_related_work" in offered["stop_related_work"]["description"]
    assert "give_initiative_feedback" in offered["stop_own_initiative"]["description"]
    assert model._conversation_tools == original and admission_registry(model) is model._conversation_tools


def test_recheck_registered_definition_and_never_share_brief_state():
    from types import SimpleNamespace
    tool = adapter._descriptor_tool(PUBLIC_LOOKUP)
    name = tool["name"]
    host = SimpleNamespace(_conversation_tools={name: tool})
    other = SimpleNamespace(_conversation_tools={name: tool})
    changed = dict(tool, description=tool["description"] + " Critical new warning.")
    with direct_tool_hints(frozenset()):
        rendered, = brief_tools(host, (tool,), knowledge=False)
        assert len(rendered["description"]) < len(tool["description"])
        assert admission_registry(host)[name] == rendered
        assert admission_registry(other) is other._conversation_tools
        with direct_tool_hints(frozenset()):
            assert admission_registry(host) is host._conversation_tools
        assert admission_registry(host)[name] == rendered
        host._conversation_tools[name] = changed
        assert admission_registry(host)[name] == changed
    with direct_tool_hints(frozenset()):
        assert brief_tools(host, (changed,), knowledge=False) == (changed,)
        assert admission_registry(host) is host._conversation_tools


def test_mixed_person_records_are_lossless_in_original_order():
    memory, _ = observations(0)
    entries: list[dict[str, object]] = [{"kind": "anchor", "text": "first"}]
    entries.extend({"kind": "hypothesis", "fact_id": str(i), "is_execution_permission": False,
                    "epistemic_status": "model_inference_unconfirmed", "review_due": True,
                    "outcome": None, "source_refs": [{"source_ref": str(i)}]} for i in range(5))
    entries.append({"kind": "note", "text": "last", "outcome": None})
    context = {"entries": entries, "limited": True}
    _, projected = native_text().prompt_recall(memory, set(), context, True)
    packed = json.loads(projected)
    groups = packed["entries"]["consecutive_row_groups"]
    packed["entries"] = [row for group in groups for row in unpack(group)]
    assert packed == context
    assert size(json.loads(projected)) < size(context)


def test_provider_groups_check_current_metadata_without_granting_actions():
    from types import SimpleNamespace
    module = SimpleNamespace(TOOL_GROUPS=(("optional", "Optional provider.", ("read_one", "read_two")),),
                             DIRECT_ACTIONS=("local", "local"))
    rules = native_text().model_presentation
    assert rules((), (module,)) == ({"read_one": ("optional", "Optional provider."),
                                     "read_two": ("optional", "Optional provider.")}, frozenset({"local"}))
    assert rules((), ()) == ({}, frozenset())
    with pytest.raises(ValueError, match="duplicated"):
        rules((("other", "Other provider", ("read_two",)),), (module,))
