"""Lost effect replies require new evidence, not another write."""
from dataclasses import replace

import pytest

from eva.adapters.postgres.conversation_actions import PostgresConversationActions
from eva.adapters.postgres.conversation_journal import PostgresConversationJournal
from eva.adapters.postgres.operational_timeline import external_timeline_scope
from eva.application.conversation import ConversationActionCall, LivingConversation
from eva.providers.smart_home_fast_actions import SMART_HOME_LIVE
from tests.application.test_contact_model import IDENTITY, Model
from tests.application.test_conversation import _Memory
from tests.application.test_fast_smart_home_and_stage_show import _private_turn
from tests.application.test_home_effect_recovery import home as home, _row
from tests.postgres.test_operational_timeline import timeline_engine as timeline_engine


@pytest.mark.parametrize("confirmation", ["correct", "other", "unreachable"])
def test_correct_only_before_dispatch_and_reconcile_a_lost_reply(timeline_engine, home, monkeypatch, confirmation):
    turn = replace(_private_turn("Schakel de bureaulamp in.", conv_id="effect:" + confirmation),
                   conversation_id="telegram:101")
    journal = PostgresConversationJournal(timeline_engine,
        external_timeline_scope(turn.tenant_id, turn.installation_id, "missing scope"))
    journal.admit(turn)
    requests = []
    states = {"light.study": "off", "light.other": "on"}

    def request(method, path, body=None):
        requests.append((method, path))
        if method == "POST":
            assert path == "/api/services/light/turn_on"
            assert body is not None and body["entity_id"] in ("light.study", ["light.study"])
            states["light.study"] = "on"
            raise TimeoutError("write accepted, response lost")
        if path == "/api/states/light.study":
            raise TimeoutError("direct read unavailable")
        assert path == "/api/states"
        if len(requests) > 1 and confirmation == "unreachable":
            raise TimeoutError("inventory unavailable")
        return [_row(key, value) for key, value in states.items()
                if len(requests) == 1 or confirmation == "correct" or key != "light.study"]

    monkeypatch.setattr(home, "_ha_request", request)
    actions = PostgresConversationActions(timeline_engine, external_tools=(home,))
    name = SMART_HOME_LIVE.name
    receipts = []

    def choose(source, context):
        assert source == turn
        last = context["completed_action"]
        if last is None:
            return ConversationActionCall("invalid", name, {"operation": "switch", "target": "light.study"})
        receipts.append(last)
        if last.output["status"] == "invalid_input":
            assert last.output["action_admitted"] is False and not requests
            assert name in context["available_actions"]
            return ConversationActionCall("fixed", name, {
                "operation": "control_lights", "target": "light.study", "state": "on"})
        if confirmation != "correct":
            assert name not in context["available_actions"]
        return "De bureaulamp staat aan."

    conversation = LivingConversation(_Memory(), Model(choose), IDENTITY, actions)
    reply = conversation.respond(turn, model_journal=journal)
    journal.commit_reply(turn, reply)
    assert journal.committed_reply(turn) == reply
    assert requests == [("GET", "/api/states"), ("POST", "/api/services/light/turn_on"),
                        ("GET", "/api/states/light.study"), ("GET", "/api/states")]
    assert states["light.study"] == "on"
    rejected, final = receipts
    assert rejected.output["status"] == "invalid_input"
    if confirmation == "correct":
        assert final.output["status"] == "verified"
        assert reply.text == "De bureaulamp staat aan."
    else:
        assert final.output["status"] == "effect_unconfirmed"
        assert final.output["external_state_verified"] is False
        assert "niet bevestigd" in reply.text and "staat aan" not in reply.text


@pytest.mark.parametrize("outcome", ["on", "other", "revoked", "stop", "changed"])
def test_restart_after_light_write_rechecks_without_writing_again(timeline_engine, home, monkeypatch, outcome):
    from unittest.mock import Mock
    from eva.application.cancellation import CancellationSignal, WorkInterrupted, cancellation_scope
    from eva.application.conversation import ConversationConflict
    from eva.bootstrap.runtime import PostgresHindsightMemoryRuntime
    from eva.providers.smart_home_fast_actions import SmartHomeFastActions
    from eva.providers.home_assistant import HomeAssistantProviderFactory

    class ProcessLost(BaseException):
        pass

    from datetime import UTC, datetime, timedelta
    import hashlib
    from eva.application.telegram_ingress import (
        TelegramCoreReply, TelegramInboundMessage, TelegramIngressWorker,
        TelegramPrincipalBinding, TelegramPrincipalBindings,
    )
    from eva.adapters.postgres.telegram_ingress import PostgresTelegramIngressStore

    index = ["on", "other", "revoked", "stop", "changed"].index(outcome)
    now = datetime(2026, 11, 15, 0, 30, tzinfo=UTC)
    incoming = TelegramInboundMessage(101 + index, "101", 41 + index, 101, now, "Schakel de bureaulamp in.")
    turn = replace(_private_turn("Schakel de bureaulamp in.", conv_id=f"telegram:101:{incoming.message_id}"),
                   conversation_id="telegram:101", installation_id="install-" + outcome)
    api = Mock()
    api.poll.return_value = (incoming,)
    api.send_reply.return_value = f"telegram:101:{501 + index}"
    bindings = TelegramPrincipalBindings((TelegramPrincipalBinding(101, turn.principal_id, ("101",)),))
    store = PostgresTelegramIngressStore(timeline_engine, tenant_id=turn.tenant_id,
        installation_id=turn.installation_id)
    name = SMART_HOME_LIVE.name
    call = ConversationActionCall("switch", name, {
        "operation": "control_lights", "target": "light.study", "state": "on"})
    requests = []
    state = {"light.study": "off", "light.other": "on"}

    def request(method, path, body=None):
        requests.append(method)
        if method == "POST":
            assert path == "/api/services/light/turn_on"
            assert body == {"entity_id": ["light.study"]}
            state["light.study"] = "on"
            raise ProcessLost()
        assert path == "/api/states"
        if len(requests) == 3:
            raise ProcessLost()
        return [_row(key, value) for key, value in state.items()]

    def restart(settings):
        contribution = HomeAssistantProviderFactory.build(settings, timeline_engine)
        provider, = [item for item in contribution.external_tools if isinstance(item, SmartHomeFastActions)]
        monkeypatch.setattr(provider, "_ha_request", request)
        actions = PostgresConversationActions(timeline_engine, external_tools=(provider,))
        def choose(_, context):
            if context["completed_action"] is None:
                return call
            assert name not in context["available_actions"]
            return "Alles staat aan."
        model = Model(choose)
        runtime = PostgresHindsightMemoryRuntime(timeline_engine, Mock(),
            LivingConversation(_Memory(), model, IDENTITY, actions), Mock(), actions, background_work_enabled=False)
        return provider, runtime, model

    def poll(core, seconds):
        def answer(message, *, principal_id, audience):
            assert message == incoming and principal_id == turn.principal_id and audience == turn.audience
            reply = core._respond_admitted(turn)
            return TelegramCoreReply(reply.conversation_id, reply.message_id, reply.text,
                hashlib.sha256(reply.text.encode()).hexdigest())

        class Core:
            respond = staticmethod(answer)

            def stop_pending(self, message, *, stop_message, principal_id, audience):
                raise AssertionError("Unexpected cancellation")

        worker = TelegramIngressWorker(api, Core(), store, bindings)
        monkeypatch.setattr(worker, "_now", lambda: now + timedelta(seconds=seconds))
        return worker.run_once()

    _, first, _ = restart(home._ha)
    with pytest.raises(ProcessLost):
        poll(first, 0)
    assert api.send_reply.call_count == 0
    assert requests == ["GET", "POST"]
    assert first._journal(turn).committed_reply(turn) is None
    if outcome == "stop":
        signal = CancellationSignal()
        signal.cancel()
        with cancellation_scope(signal), pytest.raises(WorkInterrupted):
            restart(home._ha)[1]._respond_admitted(turn)
        assert first.request_turn_stop(turn) == turn.message_id
        stopped = restart(home._ha)[1]._respond_admitted(turn)
        assert stopped.provider == "runtime:conversation-stop"
        assert restart(home._ha)[1]._respond_admitted(turn) == stopped
        assert requests == ["GET", "POST"]
        return
    if outcome in ("revoked", "changed"):
        changed = replace(home._ha, effects_enabled=False) if outcome == "revoked" else replace(
            home._ha, endpoint_url="https://different.example")
        with pytest.raises(ConversationConflict):
            restart(changed)[1]._respond_admitted(turn)
        assert requests == ["GET", "POST"]
        return
    with pytest.raises(ProcessLost):
        poll(restart(home._ha)[1], 120)
    assert api.send_reply.call_count == 0
    assert requests == ["GET", "POST", "GET"]
    if outcome == "other":
        del state["light.study"]
    _, current, _ = restart(home._ha)
    assert poll(current, 240) == "processed"
    result = current._journal(turn).committed_reply(turn)
    assert result is not None
    assert poll(restart(home._ha)[1], 360) == "processed"
    api.send_reply.assert_called_once_with(incoming, result.text)
    events = store._timeline.events(f"telegram-inbound:{incoming.update_id}")
    delivered, = [e for e in events if e.event_type == "TELEGRAM_REPLY_DELIVERED"]
    assert delivered.payload["data"] == {
        "provider_message_id": api.send_reply.return_value, "update_id": incoming.update_id}
    assert ("niet bevestigd" in result.text) == (outcome == "other")
    assert result.text != "Alles staat aan."
    assert requests == ["GET", "POST", "GET", "GET"]
    assert restart(home._ha)[1]._respond_admitted(turn) == result
    assert current._respond_admitted(turn) == result
    assert requests == ["GET", "POST", "GET", "GET"]


@pytest.mark.parametrize("first", ["read", "write"])
def test_check_all_light_steps_after_an_ephemeral_read_or_completed_write(timeline_engine, home, monkeypatch, first):
    from eva.application.conversation import ConversationConflict
    from eva.providers.smart_home_fast_actions import SmartHomeFastActions

    turn = _private_turn("Controleer de studeerkamer en schakel de hal.",
                         conv_id="multi:" + first)
    states = {"light.study": "off", "light.hall": "off"}
    posts = []

    def request(method, path, body=None):
        if method == "POST":
            assert body is not None
            entity, = body["entity_id"]
            posts.append(entity)
            states[entity] = "on"
            return []
        if path == "/api/states":
            return [_row(k, v) for k, v in states.items()]
        key = path.split("/")[-1]
        return _row(key, states[key])

    def restart():
        provider = SmartHomeFastActions(home._ha, effect_engine=timeline_engine)
        monkeypatch.setattr(provider, "_ha_request", request)
        return provider

    provider = restart()
    name = SMART_HOME_LIVE.name
    from eva.contracts.base import JsonValue
    args: dict[str, JsonValue] = {"operation": "read_status", "target": "light.study"} if first == "read" else {
        "operation": "control_lights", "target": "light.study", "state": "on"}
    provider.execute(turn, ConversationActionCall("initial", name, args))
    toggle = ConversationActionCall("toggle", name, {
        "operation": "control_lights", "target": "light.hall", "state": "toggle"})
    assert provider.execute(turn, toggle, step_index=1).output["status"] == "verified"
    before = posts.copy()
    recovered = restart()
    receipt = recovered.pending(turn)
    assert receipt is not None and receipt.output["external_state_verified"] is True
    states["light.hall"] = "off"
    receipt = restart().pending(turn)
    assert receipt is not None and receipt.output["external_state_verified"] is False
    with pytest.raises(ConversationConflict):
        recovered.execute(turn, toggle)
    with pytest.raises(ConversationConflict):
        recovered.execute(turn, toggle, step_index=1)
    assert posts == before and posts.count("light.hall") == 1
