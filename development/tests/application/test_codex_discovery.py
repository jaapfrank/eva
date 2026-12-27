"""Owner discovery through Eva's actual conversation loop, with a fictional local index."""
from contextlib import nullcontext
from contextvars import copy_context
from dataclasses import replace
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest

from eva.adapters.connectors.codex_catalog import Catalog, Session
from eva.adapters.model.pydantic_conversation import PydanticConversationModel
from eva.adapters.postgres.conversation_actions import PostgresConversationActions
from eva.adapters.postgres.delegated_work_actions import PostgresDelegatedWorkActions
from eva.application.conversation import (
    ConversationActionCall, ConversationConflict, ConversationTurn, LivingConversation,
)
from eva.application.conversation_reply import ConversationReplyContext
from eva.application.voice_context import VoiceContext, voice_context
from eva.bootstrap import codex_work
from eva.bootstrap.codex_work import CODEX_TOOLS, CONTINUE, FIND, CodexSessionActions, codex_scope
from eva.contracts.delegated_digital_work import CODEX_SESSION
from tests.application.test_contact_model import IDENTITY
from tests.application.test_conversation import NOW, _Memory
from tests.support.scripted_pydantic_conversation import (
    ScriptedCall, ScriptedPhase, ScriptedPydanticConversation, tool_returns,
)


@pytest.fixture
def owner(monkeypatch, tmp_path):
    principal, binding = uuid4(), uuid4()
    member = (None, str(principal), "Owner", "telegram:101", str(binding))
    service = Mock(
        owner_principal_id=principal, principal_binding_id=binding, research_profile=None,
        now=lambda: datetime.fromisoformat(NOW),
        available_for=lambda turn: turn.principal_id == str(principal),
        validate_authority=Mock(), digital_profile=SimpleNamespace(capability_ids=(CODEX_SESSION,)),
        execute=Mock(return_value={"work": {"work_id": str(uuid4()), "state": "admitted"}}),
    )
    runtime = SimpleNamespace(_delegated_work_owner_service=service)
    sessions = tuple(Session(str(uuid4()), f"C:\\PrivateRootForTest\\{i}\\{folder}", title, None)
                     for i, (folder, title) in enumerate((
                         ("Garden", "Water geven"), ("Garden", "Bollen planten"),
                         ("Atlas", "Kaarten tekenen"), ("Kite", "Nieuwe vlieger"),
                     )))
    read = Mock(return_value=Catalog(sessions, truncated=False))
    monkeypatch.setattr(codex_work, "read_catalog", read)
    monkeypatch.setattr(codex_work, "_member", lambda runtime, principal, now, turn: member)
    monkeypatch.setattr(codex_work, "guest_present", lambda: False)
    provider = CodexSessionActions(lambda: runtime)
    delegated = PostgresDelegatedWorkActions(Mock(), service)
    actions = PostgresConversationActions(Mock(), external_tools=(provider, delegated))
    tools = CODEX_TOOLS + delegated.conversation_tools(include_digital=True)

    def message(text):
        return ConversationTurn.private("tenant", "installation", str(principal),
                                        "dashboard:" + str(binding), str(uuid4()), text, NOW)

    def ask(turn, *phases, find=True):
        lookup = (ScriptedPhase.deferred(ScriptedCall("find", FIND, {})),) if find else ()
        script = ScriptedPydanticConversation((*lookup, *phases))
        model = PydanticConversationModel(
            auth_file=tmp_path / "absent.json", model_backend=script.model, conversation_tools=tools,
        )
        chat = LivingConversation(_Memory(), model, IDENTITY, actions, contact_model=model)
        with codex_scope(turn):
            assert actions.available_action_names(turn) == (FIND,)
            reply = chat.respond(turn)
        assert not provider.available_action_names(turn)
        assert "start_digital_work" in actions.available_action_names(turn)
        assert not script.remaining_phases
        assert script.captures[0].offered_tool_names == (FIND,)
        assert "find_codex_sessions" in (script.captures[0].instructions or "")
        if find:
            assert not script.captures[-1].offered_tool_names
            assert not script.captures[-1].native_tool_kinds
        seen = repr(script.captures)
        assert "PrivateRootForTest" not in seen
        assert all(session.thread_id not in seen for session in sessions)
        return reply.text, script.captures

    return SimpleNamespace(message=message, ask=ask, read=read, execute=service.execute,
                           provider=provider, actions=actions, delegated=delegated)


def _output(capture, name):
    receipt, = (r for r in tool_returns(capture.messages) if r.tool_name == name)
    assert isinstance(receipt.content, dict)
    return receipt.content


def test_general_codex_question_can_be_answered_without_discovery(owner):
    answer = "Codex helpt je bij het schrijven en testen van code."
    reply, _ = owner.ask(owner.message("Wat is Codex?"), ScriptedPhase.text(answer), find=False)
    assert reply == answer
    owner.read.assert_not_called()
    owner.execute.assert_not_called()


@pytest.mark.parametrize("mode", ("authorized", "revoked", "unregistered"))
def test_before_discovery_no_other_tool_can_start_or_restore_work(owner, monkeypatch, mode):
    turn = owner.message("Welke gesprekken heb ik in Codex?")
    actions = (PostgresConversationActions(Mock(), external_tools=(owner.delegated,))
               if mode == "unregistered" else owner.actions)
    outside = copy_context()
    reuse = Mock()
    monkeypatch.setattr(owner.delegated, "reuse_verified_action", reuse, raising=False)
    with codex_scope(turn):
        if mode == "revoked":
            assert actions.available_action_names(turn) == (FIND,)
            monkeypatch.setattr(codex_work, "guest_present", lambda: True)
        assert actions.available_action_names(turn) == ((FIND,) if mode == "authorized" else ())
        assert "start_digital_work" in outside.run(actions.available_action_names, turn)
        assert actions.pending(turn) is None
        assert actions.reuse_verified_action(turn) is None
        for name in ("start_digital_work", "start_delegated_work", "adopt_personal_interest", CONTINUE):
            with pytest.raises(ConversationConflict):
                actions.execute(turn, ConversationActionCall("bypass", name, {}))
    assert "start_digital_work" in actions.available_action_names(turn)
    reuse.assert_not_called()
    owner.read.assert_not_called()
    owner.execute.assert_not_called()


def test_quoted_codex_messages_cannot_authorize_work_but_stop_is_still_available(owner):
    turn = owner.message("Ga in Codex verder met Kite.")
    quote = ConversationReplyContext(turn.conversation_id + ":earlier", "Een Codex-gesprek", NOW)
    reply = replace(turn, reply_context=quote)
    for blocked in (reply, owner.message("/codex")):
        with codex_scope(blocked):
            assert not owner.actions.available_action_names(blocked)
    stop = replace(reply, text="/stop")
    with codex_scope(stop):
        assert "stop_delegated_work" in owner.actions.available_action_names(stop)
        assert not owner.provider.available_action_names(stop)
    owner.read.assert_not_called()
    owner.execute.assert_not_called()


@pytest.mark.parametrize("text", (
    "Welke projecten heb ik in Codex?",
    "Ga in Codex verder met Garden.",
    "Ga in Codex niet verder met Kite.",
    "Kun je de Codexsessie van Kite voortzetten?",
))
def test_discovery_is_read_only_for_questions_negation_and_ambiguous_names(owner, text):
    answer = "Ik zie ook Kite. Welk gesprek in Garden bedoel je?"
    reply, (_, final) = owner.ask(owner.message(text), ScriptedPhase.text(answer))
    assert reply == answer
    output = _output(final, FIND)
    assert output["work_started"] is False
    assert output["eligible_refs"] == []
    sessions = output["sessions"]
    assert {row["folder"] for row in sessions} == {"Garden", "Atlas", "Kite"}
    assert {row["title"] for row in sessions if row["folder"] == "Garden"} == {"Water geven", "Bollen planten"}
    assert len({row["ref"] for row in sessions}) == 4
    owner.read.assert_called_once_with()
    owner.execute.assert_not_called()


def test_explicit_followup_refreshes_the_index_and_continues_only_the_chosen_thread(owner):
    _, (_, choices) = owner.ask(owner.message("Welke Codex-gesprekken gaan over Garden?"),
                                ScriptedPhase.text("Welk gesprek bedoel je?"))
    output = _output(choices, FIND)
    ref, = (s["ref"] for s in output["sessions"] if s["title"] == "Bollen planten")
    turn = owner.message(f"Ga in Codex verder met {ref} en controleer het plan.")
    reply, (_, decision, final) = owner.ask(turn,
        ScriptedPhase.deferred(ScriptedCall("continue", CONTINUE, {"refs": [ref]})),
        ScriptedPhase.text("Ik heb de controle ingepland."))
    assert owner.read.call_count == 2
    assert decision.offered_tool_names == (CONTINUE,)
    assert not decision.native_tool_kinds
    assert _output(decision, FIND)["eligible_refs"] == [ref]
    assert _output(final, CONTINUE)["status"] == "admitted"
    assert reply == "Ik heb de controle ingepland."
    owner.execute.assert_called_once()
    assert owner.execute.call_args.args == ("bound_codex", turn)
    assert turn.text in owner.execute.call_args.kwargs["task"]


def test_removed_session_is_not_bound_by_a_past_choice(owner):
    _, (_, choices) = owner.ask(owner.message("Welke Codex-gesprekken gaan over Kite?"),
                                ScriptedPhase.text("Ik zie een vliegerproject."))
    ref, = (s["ref"] for s in _output(choices, FIND)["sessions"] if s["folder"] == "Kite")
    owner.read.return_value = Catalog((), truncated=False)
    _, (_, final) = owner.ask(owner.message(f"Ga in Codex verder met {ref}."),
                              ScriptedPhase.text("Dat gesprek zie ik niet meer."))
    assert not _output(final, FIND)["sessions"]
    assert owner.read.call_count == 2
    owner.execute.assert_not_called()


@pytest.mark.parametrize("scenario", ("guest", "voice", "ordinary"))
def test_guest_voice_and_unrelated_turns_never_open_the_index(owner, monkeypatch, scenario):
    turn = owner.message("Ga verder met Kite." if scenario == "ordinary" else "Ga in Codex verder met Kite.")
    monkeypatch.setattr(codex_work, "guest_present", lambda: scenario == "guest")
    voice = voice_context(VoiceContext((), (), lambda _: None, lambda _: None))
    with (voice if scenario == "voice" else nullcontext()), codex_scope(turn):
        assert not owner.provider.available_action_names(turn)
        if scenario != "guest":
            assert "start_digital_work" in owner.actions.available_action_names(turn)
        with pytest.raises(ConversationConflict):
            owner.provider.execute(turn, ConversationActionCall("find", FIND, {}))
    owner.read.assert_not_called()
    owner.execute.assert_not_called()
