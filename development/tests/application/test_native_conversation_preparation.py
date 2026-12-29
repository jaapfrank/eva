"""Native preparation tests through the public conversation boundary."""

from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from eva.application import conversation_preparation as preparation
from eva.application.cancellation import (
    CancellationSignal,
    WorkInterrupted,
    cancellation_scope,
)
from eva.application.conversation import (
    ConversationActionCall as Call,
    ConversationActionReceipt as Receipt,
    ConversationConflict,
    ConversationModelResult,
    ConversationModelUsage,
    ConversationObservationBinding,
    LivingConversation,
    RecentConversationMessage,
    begin_current_model_request,
    silent_completion_scope,
)
from eva.application.voice_context import VoiceContext, voice_context
from tests.application.test_contact_model import (
    Actions as BaseActions,
    IDENTITY,
    Model,
    turn,
)
from tests.application.test_conversation import NOW, _Memory


class Actions(BaseActions):
    def memory_query_hints(self, turn):
        return ("Alex", "regio")


@pytest.fixture
def engine():
    assert preparation.engine.PREPARATION_VERSION == 1


def test_bound_project_photo_overrides_deferred_contact(engine):
    photo = ConversationObservationBinding(
        "photo:fixture", "a" * 64, "b" * 64, "image/jpeg", "telegram:fixture"
    )
    request = replace(turn(), project_id="project", observation_binding=photo)
    memory = _Memory()
    model = Model(lambda *_: "Hoi!")
    LivingConversation(memory, model, IDENTITY, Actions(), contact_model=model).respond(
        request
    )
    assert memory.query is not None
    assert memory.query.scope == {
        "kind": "person_project",
        "project_id": "project",
        "principal_id": request.principal_id,
        "observation_binding_sha256": photo.binding_sha256,
    }
    assert photo.model_context in memory.query.query_text
    assert memory.query.query_text.endswith("Gebonden retrieval-ankers: Alex, regio")


@pytest.mark.parametrize(
    "error", ["invalid pending", "duplicate call IDs", "invalid receipt"]
)
def test_failed_recovery_precedes_effect_and_recall(engine, error):
    receipt = Receipt(Call("first", "inspect_item", {}), {"status": "verified"})
    tools = Mock()
    tools.memory_query_hints.return_value = ()
    tools.pending.return_value = object() if error == "invalid pending" else receipt
    tools.pending_step.return_value = (
        receipt if error == "duplicate call IDs" else object()
    )
    model = Model(lambda *_: pytest.fail("unvalidated recovery reached model"))
    memory = _Memory()
    with silent_completion_scope(), pytest.raises(ConversationConflict, match=error):
        LivingConversation(memory, model, IDENTITY, tools).respond(turn())
    tools.reuse_verified_action.assert_not_called()
    tools.execute.assert_not_called()
    assert memory.query is None
    assert tools.pending_step.call_count == (0 if error == "invalid pending" else 1)


@pytest.mark.parametrize("permit", [1, "yes", False])
def test_read_continuation_needs_literal_permission(engine, permit):
    class Tools(Actions):
        requires_bound_read = True

        def pending(self, turn):
            return Receipt(
                Call("first", "inspect_item", {}),
                {
                    "status": "verified",
                    "recoverable_read_error": True,
                },
            )

        def can_continue_after(self, turn, receipt):
            return permit

        def pending_step(self, turn, *, step_index):
            pytest.fail("continuation must be authorized before recovery")

    model = Model(lambda *_: "Niet gecontroleerd.")
    LivingConversation(_Memory(), model, IDENTITY, Tools()).respond(turn())
    assert model.calls[0][1]["available_actions"] == ()


def test_interim_speech_cancellation_precedes_effect(engine):
    signal = CancellationSignal()
    spoken = []

    def on_event(event):
        spoken.append(event)
        signal.cancel()

    class Speaker:
        def generate(self, *args, **kwargs):
            return ConversationModelResult(
                "Even kijken.",
                "fixture",
                Call("action", "inspect_item", {}),
                text_phase="commentary",
            )

    class Tools(Actions):
        def execute(self, turn, call):
            pytest.fail("revocation during speech must prevent a later effect")

    context = VoiceContext((), (), lambda _: None, on_event)
    with (
        cancellation_scope(signal),
        voice_context(context),
        pytest.raises(WorkInterrupted),
    ):
        LivingConversation(_Memory(), Speaker(), IDENTITY, Tools()).respond(turn())
    assert spoken == [{"type": "spoken_update", "text": "Even kijken."}]


def test_action_start_interrupt_stops_before_execution(engine):
    signal = CancellationSignal()
    events = []

    def on_event(event):
        events.append(event["type"])
        if event["type"] == "action_started":
            signal.cancel()

    class Tools(Actions):
        def execute(self, turn, call):
            pytest.fail("the start callback already interrupted the action")

    model = Model(lambda *_: Call("action", "inspect_item", {}))
    context = VoiceContext((), (), lambda _: None, on_event)
    with (
        cancellation_scope(signal),
        voice_context(context),
        pytest.raises(WorkInterrupted),
    ):
        LivingConversation(_Memory(), model, IDENTITY, Tools()).respond(turn())
    assert events == ["action_started"]


def test_guest_never_reuses_history_or_identity_confirmation(engine):
    memory = _Memory()
    actions = Mock()
    model = Model(lambda *_: "Hoi!")
    service = LivingConversation(memory, model, IDENTITY, actions)
    voice = VoiceContext(
        (), (("other", "privé"),), Mock(), Mock(), request_identity=Mock()
    )
    request = replace(turn(), conversation_id="household:guest:temporary")
    with voice_context(voice), silent_completion_scope():
        service.respond(request, (RecentConversationMessage("user", "privé", NOW),))
    assert memory.query is None and not actions.mock_calls
    ((args, kwargs),) = model.calls
    assert not args[3] and not kwargs["available_actions"]
    assert "privé" not in repr(kwargs)


@pytest.mark.parametrize("individual", [True, False])
def test_provider_failure_never_reopens_a_request(engine, individual):
    requests = []
    journal = Mock()
    journal.model_usage.return_value = ConversationModelUsage.unmeasured()
    journal.begin_model_request.return_value = "unique"

    class Failing:
        journals_provider_requests = individual

        def generate(self, *args, **kwargs):
            requests.append(begin_current_model_request())
            raise OSError("provider unavailable")

    with pytest.raises(OSError, match="provider unavailable"):
        LivingConversation(_Memory(), Failing(), IDENTITY).respond(
            turn(), model_journal=journal
        )
    assert requests == ["unique" if individual else None]
    journal.begin_model_request.assert_called_once()
    journal.complete_model_request.assert_not_called()
    assert begin_current_model_request() is None


def test_partial_module_is_rejected_before_receipt_recovery(monkeypatch):
    library = SimpleNamespace(
        INTERFACE_VERSION=2, MODEL_CYCLE_VERSION=1, PREPARATION_VERSION=1, DIRECT_CYCLE_VERSION=1
    )
    monkeypatch.setattr(preparation, "import_module", lambda _: library)
    with pytest.raises(ImportError, match="Incomplete"):
        preparation._load()


def test_previous_library_requiring_the_retired_cycle_is_rejected(monkeypatch):
    legacy = Mock(wraps=preparation.engine, spec=preparation.engine)
    legacy.INTERFACE_VERSION = 2
    legacy.MODEL_CYCLE_VERSION = legacy.PREPARATION_VERSION = 1
    del legacy.DIRECT_CYCLE_VERSION
    monkeypatch.setattr(preparation, "import_module", lambda _: legacy)
    with pytest.raises(ImportError, match="Incomplete"):
        preparation._load()
    legacy.prepare_conversation.assert_not_called()


def test_checkpoint_reuses_measurement_but_never_skips_authority_or_final_read():
    runtime, journal, check = Mock(), Mock(), Mock()
    first = ConversationModelUsage.unmeasured()
    second = ConversationModelUsage.measured(tool_calls=0, input_tokens=20, output_tokens=3)
    journal.model_usage.side_effect = [first, second, second, second]
    ports = preparation.TurnPorts(runtime, turn(), (), check, journal)
    ports.checkpoint()
    ports.checkpoint()
    assert journal.model_usage.call_count == 1
    ports.usages.append(second)
    ports.checkpoint()
    ports.receipts.append(Mock())
    ports.checkpoint()
    assert check.call_count == runtime._before_step.call_count == 4
    assert [call.args[1] for call in check.call_args_list] == [first, first, second, second]
    assert ports.total_usage() == second
    assert journal.model_usage.call_count == 4
