"""Shared voice replay and memory orchestration harness with an in-memory helper."""

from contextlib import nullcontext
from threading import Event
from types import SimpleNamespace
from typing import cast
from unittest.mock import create_autospec

from sqlalchemy.engine import Engine
from tests.application.test_conversation import _Memory
from tests.bootstrap.test_delegated_work_commands import BINDING, NOW, OWNER, FakeStore

from eva.adapters.postgres import delegated_work_actions as delegated_module
from eva.adapters.postgres.conversation_actions import PostgresConversationActions
from eva.adapters.postgres.delegated_work import PostgresDelegatedWorkStore
from eva.adapters.postgres.operational_timeline import external_timeline_scope
from eva.application.conversation import (
    ConversationActionCall,
    ConversationModelResult,
    ConversationModelUsage,
    IdentityProfile,
    LivingConversation,
    publish_conversation_text,
)
from eva.application.memory import SemanticMemoryProviderPort
from eva.application.memory_background import SemanticMemoryColdPathWorker
from eva.application.telegram_ingress import (
    TelegramPrincipalBinding,
    TelegramPrincipalBindings,
)
from eva.bootstrap.delegated_work_commands import DelegatedWorkConversationCommands
from eva.bootstrap.delegated_work_owner_service import DelegatedWorkOwnerService
from eva.bootstrap.runtime import PostgresHindsightMemoryRuntime


def helper_race_runtime(monkeypatch):
    events = {}
    model_waiting = Event()
    release_model = Event()

    class Timeline:
        def __init__(self, *_args):
            pass

        def events(self, key):
            return tuple(events.get(key, ()))

        def create_thread(self, *, thread_id, data, event_type, **_):
            events[thread_id] = [SimpleNamespace(event_type=event_type, payload={"data": data})]

        def transition(self, *, thread_id, data, event_type, **_):
            events[thread_id].append(SimpleNamespace(event_type=event_type, payload={"data": data}))

    monkeypatch.setattr(delegated_module, "PostgresOperationalTimeline", Timeline)

    class Store(FakeStore):
        def admit(self, **values):
            result = super().admit(**values)
            work = result.work
            work.state = "call_started"
            work.call_id = "helper-call"
            self.owned_work.insert(0, work)
            self.active_work_id = work.spec.work_id
            return result

    engine = create_autospec(Engine, instance=True, spec_set=True)
    store = Store()
    bindings = TelegramPrincipalBindings(
        (
            TelegramPrincipalBinding(
                telegram_user_id=7,
                principal_id=str(OWNER),
                allowed_chat_ids=("7",),
                principal_binding_id=str(BINDING),
            ),
        )
    )
    service = DelegatedWorkOwnerService(
        cast(PostgresDelegatedWorkStore, store),
        owner_principal_id=OWNER,
        principal_binding_id=BINDING,
        clock=lambda: NOW,
        conversation_scope=external_timeline_scope("family", "home", "test"),
        private_bridge_principal_loader=lambda: bindings.private_bridge_principal(
            principal_id=str(OWNER), principal_binding_id=BINDING
        ),
    )
    provider = delegated_module.PostgresDelegatedWorkActions(engine, service)

    class Actions(PostgresConversationActions):
        def pending(self, turn):
            return provider.pending(turn)

        def pending_step(self, turn, *, step_index):
            return provider.pending(turn, step_index=step_index)

        def available_action_names(self, turn):
            return provider.action_names if provider.available_for(turn) else ()

        def continuation_action_names(self, turn):
            return self.available_action_names(turn)

        def active_context(self, turn):
            return ()

        def memory_query_hints(self, turn):
            return ()

        def execute(self, turn, call):
            return provider.execute(turn, call)

        def execute_step(self, turn, call, *, step_index):
            return provider.execute(turn, call, step_index=step_index)

    class Model:
        def generate(self, turn, *_args, completed_action=None, **_kwargs):
            if completed_action is None:
                return ConversationModelResult(
                    None,
                    "test-model",
                    action_call=ConversationActionCall(
                        "start-call", "start_delegated_work", {"task": "Schrijf een gezinsvoorstel"}
                    ),
                )
            model_waiting.set()
            assert release_model.wait(5)
            text = "De hulpagent is nu bezig."
            publish_conversation_text(text, tools_disabled=True, final_answer=True)
            return ConversationModelResult(text, "test-model")

    class Runtime(PostgresHindsightMemoryRuntime):
        def __init__(self):
            actions = Actions(engine, external_tools=(provider,))
            memory = cast(SemanticMemoryProviderPort, _Memory())
            super().__init__(
                engine=engine,
                memory=memory,
                cold_path=SemanticMemoryColdPathWorker(memory),
                conversation=LivingConversation(
                    memory,
                    Model(),
                    IdentityProfile("Eva", "Direct", ("Eerlijk",)),
                    actions,
                ),
                conversation_actions=actions,
                runtime_tenant_id="family",
                runtime_installation_id="home",
                telegram_principal_bindings=bindings,
                telegram_principal_bindings_loader=lambda: bindings,
                delegated_work_commands=DelegatedWorkConversationCommands(service=service),
            )
            self.saved = {}

        def _journal(self, turn):
            return SimpleNamespace(
                execution=lambda _: nullcontext(),
                admit=lambda _: None,
                admit_voice_ingress=lambda turn: turn,
                committed_reply=lambda t: self.saved.get(t.message_id),
                recent=lambda *_a, **_k: (),
                begin_model_request=lambda _: "request",
                complete_model_request=lambda *_: None,
                model_usage=lambda _: ConversationModelUsage.unmeasured(),
                ensure_running=lambda _: None,
                commit_reply=self.commit,
            )

        def commit(self, turn, reply):
            self.saved[turn.message_id] = reply
            return reply

    return Runtime(), store, model_waiting, release_model
