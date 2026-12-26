"""Private proposal and one deferred follow-up with real receipts and synthetic transport."""
from datetime import timedelta
import json
import re
from unittest.mock import Mock

import pytest

from eva.adapters.postgres.telegram_ingress import PostgresTelegramIngressStore
from eva.application.conversation_reply import ConversationReplyContext
from eva.application.free_will import FreeWillDecision, ProactiveExpressionWorker
from eva.application.resident_attention import NextAttention
from eva.application.telegram_ingress import (
    TelegramInboundMessage, TelegramPrincipalBinding, TelegramPrincipalBindings,
)
from eva.bootstrap import family_life
from tests.postgres.test_heartbeat_followup import NOW, idle_lane, opening, scope, seed


@pytest.fixture(autouse=True)
def isolated_settings(tmp_path, monkeypatch):
    monkeypatch.delenv("EVA_FAMILY_LIFE_FILE", raising=False)
    monkeypatch.delenv("EVA_SCENE_CONFIRMATION_FILE", raising=False)
    monkeypatch.setenv("EVA_DATA_DIR", str(tmp_path))


@pytest.fixture
def project(opening, tmp_path, monkeypatch):
    state = opening
    owner = state.old.principal_id
    binding = str(state.control._binding)
    prefs = tmp_path / "preferences.json"
    prefs.write_text(json.dumps({"principal": owner, "binding": binding, "openings": [
        {"from": "13:00", "until": "18:00", "topic": "Brug bouwen", "needs_plan": True,
         "terms": ["brug"]}]}))
    monkeypatch.setenv("EVA_FAMILY_LIFE_FILE", str(prefs))
    monkeypatch.setenv("EVA_MODEL_PROVIDER_DIRECTORY", str(tmp_path))
    state.member = {"display_name": "A", "status": "active", "role": "gezin",
                    "principal_id": owner, "principal_binding_id": binding, "telegram_user_id": 101}
    from eva.application.household_head_settings import HouseholdHeadSettings
    monkeypatch.setattr(HouseholdHeadSettings, "status", lambda *a, **kw: {"members": [state.member]})
    state.runtime._owner_memory_sources()._bindings = TelegramPrincipalBindings((
        TelegramPrincipalBinding(101, owner, ("101",), binding),
    ))
    state.board = tmp_path / "family-board.json"
    state.focus = {"for_whom": "A", "label": "Latjes klaarleggen"}
    state.board.write_text(json.dumps({"contract": "EvaFamilyBoard/v1", "focus_items": [
        state.focus, {"for_whom": "B", "label": "PRIVATE_OTHER"}]}))
    state.runtime.private_person_memory_sources = lambda principal: state.runtime._owner_memory_sources()
    state.runtime._private_followup_store = state.store
    state.store._family_reader = family_life.FamilyMoments(owner, lambda: state.runtime)
    state.inbox = PostgresTelegramIngressStore(state.control._engine, tenant_id=state.old.tenant_id,
                                               installation_id=state.old.installation_id)
    text = "Voor de brug bouw ik 3 panelen met elk 4 latjes."
    seed(state.case, "bridge", seconds=8*3600, content=text, ingress_changes={"text": text})
    return state


def _tick(state, at):
    state.now = NOW + timedelta(minutes=at)
    state.tick()
    return state.run()


def _ack(state, index):
    transport = Mock()
    transport.deliver.return_value = f"telegram:101:{index}"
    worker = ProactiveExpressionWorker(state.store, transport, channel="telegram",
        before_send=lambda claim: state.store.authorize_private_expression(claim, now=state.now))
    assert worker.run_once(now=state.now) == "delivered"
    assert worker.run_once(now=state.now) == "idle"
    transport.deliver.assert_called_once()
    claim = transport.deliver.call_args.args[0]
    saved = state.store.delivered_contact(state.old.principal_id, now=state.now)
    assert saved and saved[1] == claim.text and saved[2]["review_cause"] == "private_family_moment"
    state.topic = saved[2]["private_family_source"]["topic_binding"]
    return claim.text


def _feedback(state, index, reply_to, original, text):
    sent = NOW if reply_to == 201 else state.now
    quote = ConversationReplyContext(f"telegram:101:{reply_to}", original, sent.strftime("%Y-%m-%dT%H:%M:%SZ"))
    incoming = TelegramInboundMessage(71000 + index, "101", 201 + index if index < 4 else 206, 101,
        state.now + timedelta(seconds=index), text, reply_context=quote)
    assert state.inbox.admit(incoming, principal_id=state.old.principal_id) is not None


@pytest.mark.parametrize("change", ["return", "done", "cancel", "muted", "revoked", "rebound"])
def test_one_proposal_derived_from_project_then_recheck_before_return(project, change):
    state = project
    # Controlled decisions use only the actual admitted context. No remote model or bot.
    def decide(event, *args, **kwargs):
        context = kwargs["private_day_context"]
        assert context["is_execution_permission"] is False
        assert "PRIVATE_OTHER" not in str(context)
        moment = context["family_moment"]
        assert moment["prepare"] and "Latjes klaarleggen" in str(moment["facts"])
        source, = context["sources"]
        count, pieces = map(int, re.findall(r"[0-9]+", source["text"]))
        assert source["reply_text"].startswith("Synthetic answer bridge")
        if moment.get("asked_later"):
            if not event.payload.get("exchange_revisit"):
                return FreeWillDecision("silence", "Later gevraagd", 0, "test",
                    next_attention=NextAttention(state.now + timedelta(minutes=15), "Controleer het bord"))
            return FreeWillDecision("respond", "Eenmaal terugkomen", 1, "test",
                expression=f"Heb je de {count * pieces} latjes voor de brug al?")
        return FreeWillDecision("respond", "Gesprek en open bordtaak", 1, "test",
            expression=f"Zal ik de {count * pieces} latjes per paneel verdelen op een lijstje?")

    state.model.evaluate_sensory_event.side_effect = decide
    assert _tick(state, 0) == "respond"
    original = _ack(state, 201)
    assert "12 latjes" in original
    _feedback(state, 1, 201, original, "Liever later")
    assert _tick(state, 25) == "silence"
    assert state.store.claim_next_expression(now=state.now) is None
    assert _tick(state, 39) == "idle"
    if change == "done":
        state.board.write_text(json.dumps({"contract": "EvaFamilyBoard/v1", "focus_items": [
            dict(state.focus, done=True)]}))
    elif change == "revoked":
        state.auth.revoke()
    elif change == "rebound":
        state.member["telegram_user_id"] = 102
    elif change == "cancel":
        _feedback(state, 2, 201, original, "Hoeft niet meer")
        _feedback(state, 3, 201, original, "Dat hoeft niet meer.")
    elif change == "muted":
        _feedback(state, 2, 201, original, "Begin hier niet meer over")
        _feedback(state, 3, 201, original, "Nu niet")
    assert _tick(state, 40) == ("respond" if change == "return" else "idle")
    if change == "return":
        answer = _ack(state, 205)
        assert answer == "Heb je de 12 latjes voor de brug al?"
        _feedback(state, 4, 205, answer, "Al geregeld")
    state.store._family_reader = family_life.FamilyMoments(state.old.principal_id, lambda: state.runtime)
    for minute in (70, 120):
        assert _tick(state, minute) == "idle"
        assert state.store.claim_next_expression(now=state.now) is None
    assert state.model.evaluate_sensory_event.call_count == (3 if change == "return" else 2)
    state.memory.recall_for_presence.assert_not_called()
    feedback = state.store.family_responses(state.old.principal_id, "telegram:101", (state.topic,), now=state.now)
    if change == "revoked":
        assert feedback == {}
    else:
        expected = {"muted": "mute", "done": "later", "rebound": "later"}.get(change, "dismiss")
        assert feedback[state.topic][1] == expected
        assert not state.store.family_responses(state.old.principal_id, "telegram:102", (state.topic,), now=state.now)


def test_deferred_project_runs_on_next_household_tick_not_on_a_second_timer(project):
    state = project
    due = NOW + timedelta(minutes=150)
    state.model.evaluate_sensory_event.side_effect = [
        FreeWillDecision("respond", "Open plan", 1, "test", expression="Drie stapeltjes van vier latjes?"),
        FreeWillDecision("silence", "Later", 0, "test", next_attention=NextAttention(due, "Vraag later")),
        FreeWillDecision("respond", "Nog open", 1, "test", expression="Hoe gaat het met de brug?"),
    ]
    assert _tick(state, 0) == "respond"
    _feedback(state, 1, 201, _ack(state, 201), "Liever later")
    assert _tick(state, 25) == "silence"
    assert _tick(state, 149.5) == "idle"
    assert _tick(state, 150) == "idle"  # only thirty seconds since the last check
    assert _tick(state, 150.5) == "respond"
    assert state.model.evaluate_sensory_event.call_args.args[0].payload["exchange_revisit"] is True
    _feedback(state, 4, 205, _ack(state, 205), "Al geregeld")
    assert state.store.family_responses(state.old.principal_id, "telegram:101", (state.topic,),
        now=state.now + timedelta(minutes=1))[state.topic][1] == "dismiss"
    assert _tick(state, 190) == "idle"
    assert state.model.evaluate_sensory_event.call_count == 3
