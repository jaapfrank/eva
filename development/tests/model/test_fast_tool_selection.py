"""Only filter schemas in the model's existing authorized catalog."""
from dataclasses import replace

import pytest

from eva.adapters.connectors.home_assistant_api import HomeAssistantApiTool
from eva.adapters.model.pydantic_conversation import PydanticConversationModel
from eva.adapters.model.tool_namespaces import direct_candidates, preference_for_turn
from eva.application.conversation import ConversationActionCall as Call, ConversationActionReceipt as Receipt
from eva.application.tool_vocabulary import RecentToolHint
from eva.application.voice_context import VoiceContext, voice_context
from eva.providers.smart_home_fast_actions import SMART_HOME_LIVE
from tests.model.test_pydantic_conversation_model import _identity, _memory, _turn
from tests.model.test_tool_relevance import DISCOVERY, METER, descriptor
from tests.support.scripted_pydantic_conversation import ScriptedPhase, ScriptedPydanticConversation

SERVICE = "home_assistant_request"
PERSONAL = descriptor("read_personal_source", "Agenda of privémail.")
EXTRA = replace(descriptor("machine", "Beheer de werkplaats."), input_schema={
    "type": "object", "properties": {"operation": {"type": "string", "enum": ["read_vloeistofmeter"]}},
    "required": ["operation"], "additionalProperties": False,
})
TOOLS = (DISCOVERY, METER, EXTRA, PERSONAL, SMART_HOME_LIVE, *HomeAssistantApiTool.conversation_tools())
CATALOG = {t.name: t for t in TOOLS}
DEFERRED = (SERVICE, EXTRA.name, METER.name)
HINT = RecentToolHint("Eerder gebruikt", METER.name)


def test_offer_at_the_first_model_call(tmp_path):
    def offered(text, history=(), exclude=""):
        script = ScriptedPydanticConversation((ScriptedPhase.text("Fictief antwoord."),))
        model = PydanticConversationModel(auth_file=tmp_path / "unused", model_backend=script.model,
            conversation_tools=TOOLS, discoverable_action_names=DEFERRED)
        turn = replace(_turn(), conversation_id="dashboard:sample", text=text)
        model.generate(turn, _identity(), _memory(), (), self_context=history,
                       available_actions=tuple(name for name in CATALOG if name != exclude))
        capture, = script.captures
        return set(capture.offered_tool_names) & set(DEFERRED)

    assert offered("Hoe hoog staan de vloeistofmeters?") == {EXTRA.name}
    for text in ("Vertel een grap", "Wat bedoel je?", "Bedankt voor gisteren"):
        assert not offered(text)
    assert offered("Voeg dit toe aan mijn agenda") == {SERVICE}
    question = "Wat is de uitslag?"
    assert offered(question, (HINT,)) == {METER.name}
    assert not offered(question, (str(HINT) + METER.name,))
    assert not offered(question, (HINT,), METER.name)


def test_verified_read_can_expose_a_followup_service():
    reading = Call("read", SMART_HOME_LIVE.name, {"operation": "read_status", "target": "sensor.p7"})
    def preferred(receipt):
        return direct_candidates("En nu?", CATALOG, tuple(CATALOG), receipt, deferred=DEFERRED)
    assert SERVICE in preferred(Receipt(reading, {"status": "verified"}))
    assert SERVICE not in preferred(Receipt(reading, {"status": "failed"}))
    assert SERVICE not in preferred(Receipt(replace(reading, arguments={"operation": "control_lights"}),
                                           {"status": "verified"}))
    assert PERSONAL.name in direct_candidates("Wat staat er in mijn agenda?", CATALOG, tuple(CATALOG), None,
                                               deferred=DEFERRED)


def test_handoff_filters_current_terms_only():
    def preference(text):
        turn = replace(_turn(), conversation_id="dashboard:sample", text=text)
        return preference_for_turn(turn, _memory(), CATALOG, tuple(CATALOG), None, (), (HINT,), DEFERRED)[0]
    context = VoiceContext((), (), lambda _: None, lambda _: None)
    with voice_context(context):
        assert preference("Lees de vloeistofmeter") == {EXTRA.name}
        assert not preference("Wat is de uitslag?")
    with voice_context(replace(context, request_identity=lambda: {})):
        assert preference("Lees de vloeistofmeter") is None


def test_proven_tool_survives_an_unrelated_word_match():
    names = direct_candidates("Wat staat er in mijn agenda?", CATALOG, tuple(CATALOG), None,
                              conversation_id="dashboard:sample", history=(HINT,), deferred=DEFERRED)
    assert METER.name in names and PERSONAL.name in names


def test_deferred_private_contact_keeps_only_authorized_hints_until_discovery():
    from eva.adapters.model.tool_namespaces import phase_catalog
    from eva.application.conversation import DEFERRED_MEMORY_PROJECTION
    from tests.model.test_tool_relevance import discovery

    turn = replace(_turn(), conversation_id="dashboard:sample", text="Wat staat er in mijn agenda?")
    memory = _memory()
    memory = replace(memory, recall=memory.recall.model_copy(
        update={"projection_version": DEFERRED_MEMORY_PROJECTION}))
    names = (DISCOVERY.name, PERSONAL.name, METER.name, "custom_extension")
    history = (HINT, RecentToolHint("Eerder gebruikt", EXTRA.name))
    preferred, choose = preference_for_turn(turn, memory, CATALOG, names, None, (), history, DEFERRED)
    assert choose
    assert preferred == {METER.name}

    offered, _, _ = phase_catalog(names, frozenset(DEFERRED), (), preferred, False, history, turn,
                                  model_choice=choose)
    assert offered == names
    other = replace(turn, text="Waarom is de lucht blauw?")
    assert preference_for_turn(other, memory, CATALOG, names, None, (), (), DEFERRED) == (frozenset(), True)
    assert preference_for_turn(turn, memory, CATALOG, names, None, (), (), DEFERRED) == (frozenset(), True)
    assert phase_catalog(names, frozenset(DEFERRED), (), frozenset(), False, (), turn,
                         model_choice=choose)[0] == (DISCOVERY.name, PERSONAL.name, "custom_extension")

    with voice_context(VoiceContext((), (), lambda _: None, lambda _: None)):
        assert preference_for_turn(turn, memory, CATALOG, names, None, (), history, DEFERRED) == (frozenset(), True)
    changed = (DISCOVERY.name, PERSONAL.name, EXTRA.name, "custom_extension")
    receipt = discovery("agenda", [])
    assert phase_catalog(changed, frozenset(DEFERRED), (receipt,), preferred, False, history, turn,
                         model_choice=choose)[0] == changed


@pytest.mark.parametrize("native_search", [True, False])
def test_private_opening_offers_household_schemas_without_a_search(tmp_path, monkeypatch, native_search):
    from eva.application.conversation import DEFERRED_MEMORY_PROJECTION
    from tests.support.scripted_pydantic_conversation import ScriptedCall

    monkeypatch.delenv("EVA_EXTERNAL_PROVIDERS_DISABLED", raising=False)
    board = descriptor("beheer_gezinsbord", "Gezinsbord.")
    tools = (DISCOVERY, board, SMART_HOME_LIVE, METER, PERSONAL, EXTRA)
    script = ScriptedPydanticConversation((
        ScriptedPhase.deferred(ScriptedCall("board", board.name, {})),
    ))
    monkeypatch.setattr(type(script.model), "supports_deferred_loading", native_search, raising=False)
    model = PydanticConversationModel(auth_file=tmp_path / "unused", model_backend=script.model,
        conversation_tools=tools, discoverable_action_names=DEFERRED)
    memory = _memory()
    memory = replace(memory, recall=memory.recall.model_copy(
        update={"projection_version": DEFERRED_MEMORY_PROJECTION}))
    turn = replace(_turn(), conversation_id="dashboard:sample", text="Hoe zit het daar nu mee?")
    result = model.generate(turn, _identity(), memory, (),
                            available_actions=tuple(item.name for item in tools[:-1]))
    capture, = script.captures
    assert result.model_selected_memory and result.action_call is not None
    assert result.action_call.name == board.name
    assert capture.instructions is not None
    assert {board.name, SMART_HOME_LIVE.name} <= set(capture.offered_tool_names)
    assert (PERSONAL.name in capture.offered_tool_names) == (not native_search)
    assert ("tool_search" in capture.native_tool_kinds) == native_search
    assert METER.name not in capture.offered_tool_names and METER.name in capture.instructions
    assert EXTRA.name not in capture.instructions and EXTRA.name not in capture.offered_tool_names


def test_model_choice_followup_uses_proof_and_only_indexes_live_tools():
    from eva.adapters.model.tool_namespaces import phase_catalog
    from tests.model.test_tool_relevance import measured

    turn = replace(_turn(), conversation_id="dashboard:sample", text="En nu?")
    names = (DISCOVERY.name, "beheer_gezinsbord", METER.name, "read_workspace_document")
    offered, guidance, _, followup = phase_catalog(
        names, frozenset(DEFERRED), (measured("beheer_gezinsbord"),), frozenset(), False, (), turn,
        model_choice=True, with_followup=True)
    assert followup and offered == names[:2]
    assert "Do not repeat" in guidance and "needs no second lookup" in guidance
    assert all(name in guidance for name in names[2:])
    assert EXTRA.name not in guidance and SMART_HOME_LIVE.name not in guidance

    offered, guidance, _, followup = phase_catalog(
        names[:2], frozenset(DEFERRED), (measured("beheer_gezinsbord"),), frozenset(), False, (), turn,
        model_choice=True, with_followup=True)
    assert followup and offered == names[:2]
    assert "needs no second lookup" in guidance and METER.name not in guidance


def test_source_contract_is_exposed_only_to_admitted_turns(monkeypatch):
    from eva.adapters.model.tool_namespaces import phase_catalog

    turn = replace(_turn(), conversation_id="dashboard:sample", text="En daar?")
    names = (DISCOVERY.name, METER.name, SMART_HOME_LIVE.name)

    def guidance(available):
        return phase_catalog(available, frozenset(DEFERRED), (), frozenset(), False, (), turn,
                             model_choice=True)[1]

    monkeypatch.delenv("EVA_EXTERNAL_PROVIDERS_DISABLED", raising=False)
    assert "read_local_fact is voor deze beurt niet beschikbaar" in guidance(names)
    assert "read_climate" not in guidance(names[:-1])
    monkeypatch.setenv("EVA_EXTERNAL_PROVIDERS_DISABLED", "home_assistant")
    assert "read_climate" not in guidance(names)
