'''Private wall speech retains real sources, discovery and the entire session.'''
from dataclasses import replace

import pytest

from eva.adapters.model.tool_namespaces import phase_catalog
from eva.application.conversation import ConversationActionCall, ConversationActionReceipt
from eva.application.direct_contact import UNBOUND_TURN
from eva.application.voice_context import VoiceContext, voice_context
from eva.contracts.base import JsonValue
from tests.model.test_completed_spoken_knowledge import DEVICE, LABEL
from tests.model.test_pydantic_conversation_model import _turn

WORK = (
    "start_background_research", "start_digital_work", "start_delegated_work",
    "connect_service", "manage_connected_services", "create_bounded_durable_goal",
)
DIRECT = (
    "search_public_info", "search_personal_memory", "read_personal_source", "use_vault_service",
    "discover_connector_tools", "use_connector_tool", "request_owner_connection",
    "record_human_understanding", "stop_related_work", "stop_spoken_task", "speak_and_continue",
    "control_or_read_smart_home", "cancel_work_chain", "revoke_website_permission",
    "custom_extension", "build_and_run_capability",
)
NAMES = ("discover_tools", *DIRECT, *WORK, "meter")
SESSION = VoiceContext((), (), lambda _: None, lambda _: None)
TURN = replace(_turn(), conversation_id="dashboard:screen", text="Hoe ontstaat wind?")


def present(turn=TURN, *, session=SESSION, names: tuple[str, ...] = NAMES,
            preferred: frozenset[str] | None = frozenset(),
            receipts: tuple[ConversationActionReceipt, ...] = (), background: bool = False):
    with voice_context(session):
        return phase_catalog(names, frozenset({"meter"}), receipts, preferred, background, (), turn)


@pytest.mark.parametrize("line", [
    "Waarom valt sneeuw?", DEVICE + LABEL + "Hoe ontstaan vulkanen?",
    LABEL + "Iets korter graag.", "Nee, ik bedoelde de kleur van sneeuw.",
])
def test_only_unranked_starts_wait_for_real_discovery(line):
    turn = replace(TURN, text=line)
    names = tuple(n for n in NAMES if n not in {"connect_service", "use_vault_service"})
    offered, guide, _ = present(turn, names=names, preferred=frozenset({"start_delegated_work", "connect_service"}))
    assert set(offered) == {"discover_tools", "start_delegated_work", *DIRECT} - {"use_vault_service"}
    assert "connect_service" not in guide and "use_vault_service" not in guide
    assert "discover_tools" in guide and "start_background_research" in guide
    results: tuple[dict[str, JsonValue], ...] = (
        {"tools": []}, {"tools": [{"name": "connect_service"}]}, {"error": "temporarily unavailable"},
    )
    for result in results:
        receipt = ConversationActionReceipt(ConversationActionCall("call_1", "discover_tools", {"query": "work"}), result)
        assert present(turn, names=names, receipts=(receipt,)) == (names, "", ())


@pytest.mark.parametrize("line", [
    "Wat is mijn volgende taak?", "Hoe koppel ik de agenda?", "Hoe werkt een koppeling?",
    "Wat is de status?", "Nee, ik bedoel de opdracht voor morgen.",
    "Nee, start het onderzoek opnieuw.", "Korter graag en mail dit door.",
    "Hoe ontstaat wind? Doe ook de lamp uit.", LABEL + UNBOUND_TURN + "Hoe ontstaat wind?",
    "Wat is 12 maal 12?", "Ja.", "Stop alles.", "Herhaal dat en maak een taak.",
])
def test_unknown_actions_and_unbound_requests_keep_the_regular_catalog(line):
    assert set(WORK) <= set(present(replace(TURN, text=line))[0])


def test_session_ownership_and_discovery_are_required():
    for session in (
        replace(SESSION, request_identity=dict), replace(SESSION, literal_speech=True),
        replace(SESSION, active_work=(("m", "bezig"),)), replace(SESSION, known_results=(("m", "klaar"),)),
    ):
        assert set(WORK) <= set(present(session=session)[0])
    for turn in (replace(TURN, project_id="p"), replace(TURN, conversation_id="voice:elsewhere")):
        assert set(WORK) <= set(present(turn)[0])
    assert set(WORK) <= set(present(preferred=None)[0])
    assert set(WORK) <= set(present(names=NAMES[1:])[0])
    assert set(WORK) <= set(present(background=True)[0])


@pytest.mark.parametrize("prefix", [LABEL, DEVICE + LABEL])
def test_dashboard_http_without_voice_context_preserves_sources_and_restrictions(prefix):
    names = tuple(n for n in NAMES if n not in {"speak_and_continue", "stop_spoken_task", "connect_service"})
    sources = set(DIRECT).intersection(names)
    assert "use_connector_tool" in sources
    for phrase in ("Iets korter graag.", "Ik bedoelde de kleur van sneeuw."):
        turn = replace(TURN, text=prefix + phrase)
        shown, guide, _ = phase_catalog(names, frozenset({"meter"}), (), frozenset(), False, (), turn)
        assert set(shown) == sources | {"discover_tools"}
        assert "connect_service" not in guide
        receipt = ConversationActionReceipt(ConversationActionCall("call_1", "discover_tools", {"query": "start"}), {"tools": []})
        expanded = phase_catalog(names, frozenset({"meter"}), (receipt,), frozenset(), False, (), turn)
        assert expanded == (names, "", ())
        separate = replace(turn, text=prefix + UNBOUND_TURN + phrase)
        original = phase_catalog(names, frozenset({"meter"}), (), frozenset(), False, (), separate)
        assert set(original[0]) == set(names) - {"meter"}


def test_unbound_device_question_has_to_stand_alone():
    def catalog(phrase):
        turn = replace(TURN, text=DEVICE + LABEL + UNBOUND_TURN + phrase)
        return phase_catalog(NAMES, frozenset({"meter"}), (), frozenset(), False, (), turn)[0]

    assert set(catalog("Wat is de hoofdstad van Noorwegen?")) == {"discover_tools", *DIRECT}
    for words in ("Wat is de status?", "Waarom is dat?", "Herhaal dat.", "Wat bedoelde je daarmee?"):
        assert set(catalog(words)) == set(NAMES) - {"meter"}
