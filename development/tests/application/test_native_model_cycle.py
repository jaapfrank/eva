"""Cross-engine tests through LivingConversation, using local synthetic ports."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from eva.application import conversation_cycle as cycle
from eva.application.cancellation import (
    CancellationSignal,
    WorkInterrupted,
    cancellation_scope,
)
from eva.application.conversation import (
    ConversationActionCall as Call,
    ConversationActionReceipt as Receipt,
    ConversationConflict,
    _first_action_receipt,
    ConversationModelUsage,
    LivingConversation,
    MEMORY_SEARCH_ACTION,
)
from tests.application.test_contact_model import Actions as BaseActions, Model, IDENTITY, turn
from tests.application.test_conversation import _Memory


class Actions(BaseActions):
    def memory_query_hints(self, turn):
        return ()


@pytest.fixture(params=["python", "rust"])
def engine(request, monkeypatch):
    if request.param == "python":
        from eva.application.conversation_cycle_compat import run_model_cycle

        monkeypatch.setattr(cycle, "run_model_cycle", run_model_cycle)
    elif cycle.run_model_cycle.__module__ != "eva_dialogue_rs":
        pytest.skip("Build eva-dialogue-rs with MODEL_CYCLE_VERSION=1")


@pytest.mark.parametrize("failure", ["stop", "journal", "tool", "guard"])
def test_failed_effect_is_not_replayed_or_published(engine, failure):
    events = []
    signal = CancellationSignal()

    class Ports(Actions):
        def execute(self, turn, call):
            events.append("effect")
            if failure == "stop":
                signal.cancel()
            if failure == "tool":
                raise OSError("no receipt")
            return Receipt(call, {"status": "verified"})

        def reply_guard(self, turn, receipts):
            if receipts and failure == "guard":

                def deny(text):
                    events.append("guard")
                    raise PermissionError("authority revoked")

                return deny

    def choose(turn, context):
        events.append("model")
        if context["completed_action"] is None:
            return Call("once", "inspect_item", {})
        return "Gereed."

    journal = Mock()
    journal.model_usage.return_value = ConversationModelUsage.unmeasured()
    journal.begin_model_request.side_effect = ["first", "second"]
    if failure == "journal":
        journal.complete_model_request.side_effect = [None, OSError("write failed")]
    subject = LivingConversation(_Memory(), Model(choose), IDENTITY, Ports())
    error = {"stop": WorkInterrupted, "guard": PermissionError}.get(failure, OSError)
    with cancellation_scope(signal), pytest.raises(error):
        subject.respond(turn(), model_journal=journal)
    expected = ["model", "effect"]
    if failure in ("journal", "guard"):
        expected.append("model")
    if failure == "guard":
        expected.append("guard")
    assert events == expected
    assert journal.complete_model_request.call_count == expected.count("model")


def test_memory_search_is_in_history_but_does_not_consume_a_work_slot(engine):
    steps = []

    class Tools(Actions):
        def execute(self, turn, call):
            steps.append((0, call.call_id))
            return Receipt(call, {"status": "verified"})

        def execute_step(self, turn, call, *, step_index):
            steps.append((step_index, call.call_id))
            return Receipt(call, {"status": "verified"})

    def choose(turn, context):
        last = context["completed_action"]
        if last is None:
            return Call("memory", MEMORY_SEARCH_ACTION, {"query_text": "kleur"})
        if last.call.call_id == "memory":
            return Call("first", "inspect_item", {})
        history = [r.call.call_id for r in context["prior_actions"]]
        if last.call.call_id == "first":
            assert history == ["memory"]
            return Call("second", "inspect_item", {})
        assert history == ["memory", "first"]
        return "Bekeken."

    result = LivingConversation(_Memory(), Model(choose), IDENTITY, Tools()).respond(
        turn()
    )
    assert result.text == "Bekeken."
    assert result.model_usage.model_attempts == 4
    assert steps == [(0, "first"), (1, "second")]


@pytest.mark.parametrize("wrong_id,wrong_name", [("other", "inspect_item"), ("one", "other")])
def test_wrong_first_receipt_stops_before_another_model_call(engine, wrong_id, wrong_name):
    class Tools(Actions):
        def execute(self, turn, call):
            return Receipt(Call(wrong_id, wrong_name, {}), {"status": "verified"})

    model = Model(lambda *_: Call("one", "inspect_item", {}))
    with pytest.raises(ConversationConflict, match="another call"):
        LivingConversation(_Memory(), model, IDENTITY, Tools()).respond(turn())
    assert len(model.calls) == 1


def test_first_receipt_cannot_retarget_an_action_even_with_the_same_id(engine):
    class Tools(Actions):
        def execute(self, turn, call):
            return Receipt(Call(call.call_id, call.name, {"target": "other"}), {"status": "verified"})

    model = Model(lambda *_: Call("one", "inspect_item", {"target": "requested"}))
    with pytest.raises(ConversationConflict, match="another call"):
        LivingConversation(_Memory(), model, IDENTITY, Tools()).respond(turn())
    assert len(model.calls) == 1


def test_first_receipt_permits_only_known_field_normalizations():
    call = Call("one", "checkpoint_document_task", {"title": " A ", "content": " data "})
    receipt = Receipt(Call("one", call.name, {"title": "A", "content": " data "}), {})
    assert _first_action_receipt(call, receipt) is receipt
    with pytest.raises(ConversationConflict):
        _first_action_receipt(call, Receipt(Call("one", call.name, {"title": "A", "content": "data"}), {}))


def test_only_durable_personal_interest_replay_can_change_the_original_id():
    call = Call("new", "adopt_personal_interest", {})
    original = Receipt(Call("first", call.name, {}), {
        "contract": "EvaConversationActionReceipt/v1", "durable": True,
        "state": "active", "disposition": "already_adopted", "intent_id": "original",
    })
    assert _first_action_receipt(call, original) is original
    with pytest.raises(ConversationConflict):
        _first_action_receipt(call, Receipt(original.call, {**original.output, "durable": False}))


def test_wrong_continuation_receipt_stops_before_another_model_call(engine):
    class Tools(Actions):
        def execute_step(self, turn, call, *, step_index):
            return Receipt(
                Call("different", "inspect_item", {}), {"status": "verified"}
            )

    ids = iter(("one", "two"))
    model = Model(lambda *_: Call(next(ids), "inspect_item", {}))
    with pytest.raises(ConversationConflict, match="another call"):
        LivingConversation(_Memory(), model, IDENTITY, Tools()).respond(turn())
    assert len(model.calls) == 2


def test_loader_only_accepts_missing_or_known_versions(monkeypatch):
    library = SimpleNamespace(INTERFACE_VERSION=2)
    monkeypatch.setattr(cycle, "import_module", lambda _: library)
    assert cycle._native_cycle() is None
    library.MODEL_CYCLE_VERSION = 3
    with pytest.raises(ImportError):
        cycle._native_cycle()
    monkeypatch.setattr(
        cycle, "import_module", Mock(side_effect=ModuleNotFoundError(name="dependency"))
    )
    with pytest.raises(ModuleNotFoundError):
        cycle._native_cycle()
