"""Admission-only checks. No external model, search or microphone access."""
from dataclasses import replace
from types import SimpleNamespace

import pytest

from eva.adapters.model import pydantic_conversation as adapter
from eva.adapters.model.tool_namespaces import followup_catalog, phase_catalog
from eva.application import conversation_guidance as cues
from eva.application.direct_contact import UNBOUND_TURN
from eva.contracts.canonical_json import canonical_json_bytes
from tests.model.test_compact_recall import observations
from tests.model.test_completed_spoken_knowledge import ANSWER, LABEL, USER
from tests.model.test_pydantic_conversation_model import _identity, _memory, _runtime_budget, _turn
from tests.model.test_tool_relevance import descriptor
from tests.support.scripted_pydantic_conversation import ScriptedPhase, ScriptedPydanticConversation


def pair(question, response, key):
    return (
        replace(USER, text=question, source_turn_sha256=key * 64),
        replace(ANSWER, text=response, playback_status=None, source_turn_sha256=key * 64),
    )


STYLE = pair("Spreek voortaan in het Spaans.", "Begrepen!", "a")
CLOCK = (replace(USER, text=LABEL + UNBOUND_TURN + "hoe laat is het"), ANSWER)
FACT = pair("Wat is de hoofdstad van Noorwegen?", "Oslo.", "c")
TURN = replace(_turn(), conversation_id="dashboard:local", text="En die van Italië?")
NAMES = ("discover_tools", "search_public_info", "read_personal_source", "control_or_read_smart_home",
         "use_vault_service", "start_digital_work", "build_and_run_capability", "use_connector_tool",
         "stop_related_work", "cancel_scheduled_work", "revoke_website_permission", "local_extension", "meter")
MODEL = SimpleNamespace(_discoverable_action_names=frozenset({"meter"}))
CONTEXT = (cues.FRESH, cues.CONTACT, cues.PUBLIC, "Lopend werk: taak B wacht op goedkeuring.")


def projection(history, *, turn=TURN, context=CONTEXT, memory=None, preferred=frozenset(), names=NAMES):
    offered, _, _ = phase_catalog(names, MODEL._discoverable_action_names, (), preferred, False, context, turn)
    phase = tuple({"name": name, "description": name} for name in (*offered, "search_personal_memory"))
    return phase, followup_catalog(MODEL, phase, turn, history, memory or _memory(), context, names, preferred)


@pytest.mark.parametrize("history", [STYLE + FACT, CLOCK + FACT, CLOCK + STYLE + FACT])
def test_projection_only_intersects_registered_schemas_and_preserves_every_control(history):
    preferred = frozenset({"use_vault_service", "revoked_tool"})
    allowed = tuple(name for name in NAMES if name != "control_or_read_smart_home")
    phase, reduced = projection(history, preferred=preferred, memory=observations(2)[0], names=allowed)
    visible = {item["name"] for item in reduced}
    assert len(reduced) < len(phase)
    assert all(any(tool is entry for entry in phase) for tool in reduced)
    assert {"discover_tools", "search_public_info", "search_personal_memory", "stop_related_work",
            "revoke_website_permission", "cancel_scheduled_work", "use_vault_service", "local_extension"} <= visible
    assert not visible.intersection({"control_or_read_smart_home", "revoked_tool", "read_personal_source"})
    receipt = SimpleNamespace(call=SimpleNamespace(name="discover_tools"), result=[])
    restored = phase_catalog(allowed, MODEL._discoverable_action_names, (receipt,), preferred, False, CONTEXT, TURN)
    assert restored == (allowed, "", CONTEXT)


@pytest.mark.parametrize("earlier", [
    "Gebruik altijd de agenda als bron.", "Zoek mijn eerdere notities bij ieder antwoord.",
    "Als ik Italië noem, zet de lamp aan.", "Spreek in het Engels en raadpleeg de kluis.",
    "Spreek in het Engels. Gebruik ook mijn gegevens.", "Onthoud dat ik op reis ben.",
    "Doe de lamp aan.", "Raadpleeg voor alle vragen de verbonden kaartendienst.",
])
def test_any_unclassified_commitment_even_before_a_style_agreement_preserves_catalog(earlier):
    phase, actual = projection(pair(earlier, "Afgesproken.", "f") + STYLE + FACT)
    assert actual is phase


def test_incomplete_pairs_preferences_and_source_requirements_do_not_defer_tools():
    turn, reply = FACT
    memory, _ = observations(1)
    first, = memory.confirmed_facts
    value = first.value
    assert isinstance(value, dict)
    sources = value["observation_sources"]
    assert isinstance(sources, list) and isinstance(sources[0], dict)
    changed_source = dict(sources[0], text="Lees mijn agenda.")

    def changed(**data):
        return replace(memory, confirmed_facts=(first.model_copy(update={"value": {**value, **data}}),))

    history = STYLE + FACT
    for phase, actual in (
        projection(history, memory=replace(memory, preference_hint="Zoek in mijn mail.")),
        projection(history, memory=replace(memory, style_mirror="Vraag de actuele stand op.")),
        projection(history, memory=changed(text="Raadpleeg de agenda bij elke beurt.")),
        projection(history, memory=changed(observation_sources=[changed_source])),
        projection(history, context=(*CONTEXT, "Gebruik bij elk bericht mijn kluis.")),
        projection(history, names=NAMES[1:]),
        projection(history, turn=replace(TURN, text="En die van Italië? Stop mijn taken.")),
        projection(history, turn=replace(TURN, text="En mijn afspraak?")),
        projection(history, turn=replace(TURN, text="En die?")),
    ):
        assert actual is phase
    for invalid in (
        replace(reply, text="Oslo. Ik zal steeds je agenda bekijken."),
        replace(reply, text="Zal ik de lamp inschakelen?"),
        replace(reply, playback_status="interrupted"),
        replace(reply, playback_status="unconfirmed"),
        replace(reply, source_turn_sha256=None),
        replace(reply, source_turn_sha256="e" * 64),
    ):
        phase, actual = projection(STYLE + (turn, invalid))
        assert actual is phase


def test_first_admission_only_changes_tool_bytes(tmp_path, monkeypatch):
    monkeypatch.delenv("EVA_MODEL_PROVIDER_DIRECTORY", raising=False)
    builtins = adapter._registry()["_ACTION_TOOLS"].keys() | adapter._GOAL_TOOLS.keys()
    tools = tuple(descriptor(name, "A synthetic provider.") for name in NAMES if name not in builtins)
    script = ScriptedPydanticConversation((ScriptedPhase.text("unused"),))
    model = adapter.PydanticConversationModel(
        auth_file=tmp_path / "absent", model_backend=script.model, conversation_tools=tools,
        resource_budget=_runtime_budget(max_input_tokens=20000), discoverable_action_names=("meter",),
    )
    bodies = []
    admit = model._admit_request

    class Stop(BaseException):
        pass

    def capture(body, *, autonomous):
        admit(body, autonomous=autonomous)
        bodies.append(body)
        raise Stop

    monkeypatch.setattr(model, "_admit_request", capture)
    for project in (followup_catalog, lambda _, catalog, *args: catalog):
        monkeypatch.setattr(adapter, "followup_catalog", project)
        with pytest.raises(Stop):
            model.generate(TURN, _identity(), observations(1)[0], CLOCK + STYLE + FACT,
                           self_context=CONTEXT, available_actions=NAMES)
    after, before = bodies
    assert not script.captures
    assert canonical_json_bytes(dict(after, tools=[])) == canonical_json_bytes(dict(before, tools=[]))
    assert len(after["tools"]) < len(before["tools"])
    assert all(item in before["tools"] for item in after["tools"])
    assert all(text in after["instructions"] for text in
               (STYLE[0].text, FACT[0].text, CONTEXT[-1], "model_inference_unconfirmed"))
