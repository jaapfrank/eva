"""A failure after a verified write must not duplicate the write or its answer."""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Event
import hashlib
from unittest.mock import Mock

from eva.adapters.postgres.conversation_actions import PostgresConversationActions
from eva.adapters.postgres.external_conversation_tools import PostgresExternalConversationTools
from eva.adapters.postgres.telegram_ingress import PostgresTelegramIngressStore
from eva.application.conversation import (
    ConversationActionCall, ConversationToolPreparation, ConversationTurn, LivingConversation,
)
from eva.application.orchestration import ToolDispatchResult, ToolProofObservation
from eva.application.telegram_ingress import (
    TelegramCoreReply, TelegramInboundMessage, TelegramIngressWorker,
    TelegramPrincipalBinding, TelegramPrincipalBindings,
)
from eva.bootstrap.runtime import PostgresHindsightMemoryRuntime
from tests.application.test_contact_model import IDENTITY, Model
from tests.application.test_conversation import _Memory
from tests.postgres.test_operational_timeline import NOW, timeline_engine as timeline_engine


def test_ten_private_writes_with_failed_empty_and_delayed_followups(timeline_engine, tmp_path, monkeypatch):
    monkeypatch.delenv("EVA_MODEL_PROVIDER_DIRECTORY", raising=False)
    destination = tmp_path / "list.txt"
    api = Mock()
    items = ("peren", "brood", "appels", "kaas", "rijst", "melk", "thee", "noten", "meel", "eieren")
    writes = []
    for index, item in enumerate(items):
        _one_turn(timeline_engine, monkeypatch, destination, api, index, item, writes)
        assert len(writes) == len(set(writes)) == index + 1
        assert destination.read_text(encoding="utf-8").splitlines() == list(items[:index + 1])


def _one_turn(timeline_engine, monkeypatch, destination, api, index, item, writes):
    now = NOW + timedelta(minutes=index)
    message = TelegramInboundMessage(95 + index, "101", 45 + index, 101, now, f"Voeg {item} toe aan mijn lijst.")
    assert message.text is not None
    turn = ConversationTurn.private("tenant", "recovery", "person:test", "telegram:101",
        f"telegram:101:{message.message_id}", message.text, now.strftime("%Y-%m-%dT%H:%M:%SZ"))
    api.poll.side_effect = lambda offset: (message,) if offset <= message.update_id else ()
    api.send_reply.return_value = f"telegram:101:{501 + index}"
    bindings = TelegramPrincipalBindings((TelegramPrincipalBinding(101, turn.principal_id, ("101",)),))
    waiting, release = Event(), Event()

    expected_turn = turn

    class ListTool:
        action_names = ("append_item",)

        async def prepare(self, turn, call):
            assert turn == expected_turn
            return ConversationToolPreparation("fixture.append", call.arguments,
                {"item": item}, {}, observation_output_key="saved")

        async def execute(self, request):
            writes.append(request.operation_id)
            with destination.open("a", encoding="utf-8") as entries:
                entries.write(request.arguments["item"] + "\n")
            return ToolDispatchResult(True, request.operation_id, {})

        async def observe(self, request, dispatch):
            if not destination.exists() or len(writes) == index:
                return ToolProofObservation("safe_to_execute", {}, {})
            value = {"item": destination.read_text(encoding="utf-8").splitlines()[-1]}
            return ToolProofObservation("verified", value, {"observation": value})

    class Core(PostgresHindsightMemoryRuntime):
        def __init__(self, choose):
            tool = ListTool()
            self.external = PostgresExternalConversationTools(timeline_engine, tool, tool)
            actions = PostgresConversationActions(timeline_engine, external_tools=(self.external,))
            self.model = Model(choose)
            memory = _Memory()
            conversation = LivingConversation(memory, self.model, IDENTITY, actions)
            super().__init__(timeline_engine, Mock(), conversation, Mock(), actions,
                runtime_tenant_id=turn.tenant_id, runtime_installation_id=turn.installation_id,
                background_work_enabled=False)

        def private_person_memory_sources(self, principal):
            return None

        def respond(self, incoming, *, principal_id, audience):
            assert incoming == message and principal_id == turn.principal_id and audience == turn.audience
            reply = self._respond_admitted(turn)
            return TelegramCoreReply(reply.conversation_id, reply.message_id, reply.text,
                hashlib.sha256(reply.text.encode()).hexdigest())

    def poll(core, seconds):
        store = PostgresTelegramIngressStore(timeline_engine, tenant_id=turn.tenant_id,
            installation_id=turn.installation_id)
        worker = TelegramIngressWorker(api, core, store, bindings)
        monkeypatch.setattr(worker, "_now", lambda: now + timedelta(seconds=seconds))
        return worker.run_once()

    def answer(receipt):
        assert receipt.output["status"] == "verified"
        return f'Ik heb {receipt.output["saved"]["item"]} op je lijst gezet.'

    def choose(source, context):
        assert source == turn
        receipt = context["completed_action"]
        if receipt is None:
            return ConversationActionCall("append", "append_item", {"item": item})
        if index == 0:
            raise TimeoutError("provider unavailable after verification")
        if index == 1:
            return ""  # ConversationModelResult rejects blank output.
        if index == 2:
            waiting.set()
            assert release.wait(10)
        return answer(receipt)

    core = Core(choose)
    if index < 2:
        assert poll(core, 0) == "processing_failed"
        assert len(core.model.calls) == 2 and len(writes) == index + 1
        assert api.send_reply.call_count == index
        original = core.external.pending(turn)
        assert original is not None and original.output["status"] == "verified"
        assert core.model.calls[-1][1]["completed_action"] == original
        assert core._journal(turn).committed_reply(turn) is None

        def recover(source, context):
            assert source == turn and context["completed_action"] == original
            return answer(context["completed_action"])

        core = Core(recover)
        assert poll(core, 10) == "processed"
        assert core.external.pending(turn) == original
        usage = core._journal(turn).model_usage(turn)
        assert usage.measurement == "partial" and usage.model_attempts == 3
    elif index == 2:
        with ThreadPoolExecutor(max_workers=1) as executor:
            pending = executor.submit(poll, core, 0)
            try:
                assert waiting.wait(10)
                assert len(writes) == index + 1 and api.send_reply.call_count == index
                assert core._journal(turn).committed_reply(turn) is None
            finally:
                release.set()
            assert pending.result(timeout=10) == "processed"
    else:
        assert poll(core, 0) == "processed"

    assert poll(core, 11) == "idle"
    api.poll.side_effect = lambda offset: (message,)  # Provider ignores the acknowledged offset.
    assert poll(core, 12) == "processed"
    store = PostgresTelegramIngressStore(timeline_engine, tenant_id=turn.tenant_id,
        installation_id=turn.installation_id)
    events = store._timeline.events(f"telegram-inbound:{message.update_id}")
    delivered, = [event for event in events if event.event_type == "TELEGRAM_REPLY_DELIVERED"]
    assert delivered.payload["data"] == {
        "provider_message_id": api.send_reply.return_value, "update_id": message.update_id,
    }
    committed = core._journal(turn).committed_reply(turn)
    assert committed is not None and committed.text == f"Ik heb {item} op je lijst gezet."
    assert core._respond_admitted(turn) == committed
    assert len(core.model.calls) == (1 if index < 2 else 2)
    assert api.send_reply.call_count == index + 1
    api.send_reply.assert_called_with(message, committed.text)
