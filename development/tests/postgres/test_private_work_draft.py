"""Private draft proof on real synthetic admissions, with no external providers."""
from dataclasses import replace
from hashlib import sha256

import pytest

from eva.adapters.postgres.background_work_progress import _identity, _timeline
from eva.adapters.postgres.initiative_execution import InitiativeMandateDenied
from eva.adapters.postgres.private_work_draft import (
    NAME, PrivateWorkDraft, _thread, draft_descriptor, draft_output,
)
from eva.application.conversation import (
    ConversationActionCall, ConversationActionReceipt, ConversationConflict,
)
from eva.application.initiative_execution import initiative_execution
from eva.bootstrap.delegated_digital_runner import _recorded_action_slots
from tests.postgres.test_native_initiative_digital_work import (
    NOW, admitted, costless_native, native_digital, result, started,
)
from tests.postgres.test_native_initiative_resume import resume
from tests.postgres.test_private_draft_chain import select_draft


@pytest.fixture
def draft_task(native_digital):
    f = native_digital
    select_draft(f)
    _, f.work = admitted(f)
    f.dispatched = []
    _start(f)
    return f


def _start(f):
    f.worker_call = started(f, f.work)
    f.guard, f.turn = f.auth.bind_work(f.work.spec)
    f.tool = PrivateWorkDraft(f.store._engine, f.work.spec, f.turn, f.guard.check,
                              f.dispatched.append, clock=lambda: NOW)
    f.timeline = _timeline(f.store._engine, f.work.spec)
    f.thread = _thread(f.work.spec)


def _call(call_id="call-1", title="Vrije middag", content="Café\n\nOf een wandeling?"):
    return ConversationActionCall(call_id, NAME, {"title": title, "content": content})


def test_exact_committed_private_draft_and_replay(draft_task):
    f = draft_task
    call = _call()
    text = "# Privéconcept · Vrije middag\n\nCafé\n\nOf een wandeling?"
    assert draft_descriptor().name == NAME
    with initiative_execution(f.guard):
        assert f.tool.available_for(f.turn)
        assert f.tool.active_context(f.turn) == ()
        assert f.tool.pending(f.turn, step_index=2) is None
        receipt = f.tool.execute(f.turn, call, step_index=2)
        assert receipt.output["status"] == "verified"
        assert receipt.output["external_state_verified"] is False
        assert draft_output(receipt) == text
        assert f.tool.pending(f.turn, step_index=2) == receipt
        assert f.tool.execute(f.turn, call, step_index=2) == receipt
        with pytest.raises(ConversationConflict):
            f.tool.execute(f.turn, _call(content="Different"), step_index=2)
        with pytest.raises(ConversationConflict):
            f.tool.execute(f.turn, _call("call-2"), step_index=1)
        with pytest.raises(ConversationConflict):
            f.tool.execute(f.turn, call, step_index=3)
    assert f.dispatched == [f.turn]
    event, = f.timeline.events(f.thread)
    assert event.event_type == "PRIVATE_WORK_DRAFT_SAVED"
    assert event.payload["data"] == {
        "identity": _identity(f.work.spec), "work_id": f.work.spec.work_id, "step_index": 2,
        "call_id": call.call_id, "arguments": call.arguments,
        "output_sha256": sha256(text.encode()).hexdigest(),
    }
    assert _recorded_action_slots(f.store._engine, f.work.spec, f.turn) == ((2, NAME, call.call_id),)
    assert draft_output(ConversationActionReceipt(call, dict(receipt.output))) is None
    for change in ({"status": "failed"}, {"work_id": "other"}, {"published": True},
                   {"output_sha256": "0"*64}, {"step_index": 0}):
        assert draft_output(replace(receipt, output=receipt.output | change)) is None
    for changed in (_call("other"), _call(content="Other"), replace(call, name="save_work_progress")):
        assert draft_output(replace(receipt, call=changed)) is None


def test_readback_rejects_modified_arguments_and_unicode_title_breaks(draft_task):
    f = draft_task
    with initiative_execution(f.guard):
        for separator in ("\u2028", "\x0b", "\x85"):
            with pytest.raises(ConversationConflict):
                f.tool.execute(f.turn, _call(title="Eerste" + separator + "Tweede"))
        receipt = f.tool.execute(f.turn, _call())
        assert draft_output(receipt)
        changed = replace(receipt.call, arguments=receipt.call.arguments | {"content": "Gewijzigd"})
        assert draft_output(replace(receipt, call=changed)) is None
        assert draft_output(replace(receipt, binding="0" * 64)) is None
    assert f.dispatched == [f.turn]


def test_no_effect_without_original_authority_or_well_formed_content(draft_task):
    f = draft_task
    assert not f.tool.available_for(f.turn)
    with pytest.raises(ConversationConflict):
        f.tool.execute(f.turn, _call())
    with initiative_execution(f.guard):
        other = replace(f.turn, text="Different source")
        assert not f.tool.available_for(other)
        with pytest.raises(ConversationConflict):
            f.tool.pending(other)
        for step in (True, -1, 2**40):
            with pytest.raises(ConversationConflict):
                f.tool.execute(f.turn, _call(), step_index=step)
        for call in (None, _call(title="\n"), _call(title="Title\nbody"), _call(content="\t"),
                     _call(content="x"*5000), replace(_call(), name="save_work_progress"),
                     replace(_call(), arguments={"title": "Incomplete"}),
                     replace(_call(), arguments={**_call().arguments, "send": True})):
            with pytest.raises(ConversationConflict):
                f.tool.execute(f.turn, call)
    assert not f.dispatched and not f.timeline.events(f.thread)


def test_wrong_grant_cannot_use_draft(native_digital):
    f = native_digital
    _, f.work = admitted(f)
    f.dispatched = []
    _start(f)
    with initiative_execution(f.guard):
        assert not f.tool.available_for(f.turn)
        with pytest.raises(ConversationConflict):
            f.tool.execute(f.turn, _call())
    assert not f.dispatched and not f.timeline.events(f.thread)


def test_maximum_is_full_output_including_heading_and_newlines(draft_task):
    f = draft_task
    prefix = "# Privéconcept · Idee\n\n"
    text = "é" * (5000 - len(prefix))
    with initiative_execution(f.guard):
        with pytest.raises(ConversationConflict):
            f.tool.execute(f.turn, _call(title="Idee", content=text+"!"))
        receipt = f.tool.execute(f.turn, _call(title="Privéconcept · Idee", content=text))
        assert draft_output(receipt) == prefix + text
    assert f.dispatched == [f.turn]


def test_no_verification_without_persisted_readback(draft_task, monkeypatch):
    f = draft_task
    with initiative_execution(f.guard):
        with monkeypatch.context() as patch:
            patch.setattr(f.tool, "pending", lambda *a, **k: None)
            with pytest.raises(ConversationConflict, match="readback"):
                f.tool.execute(f.turn, _call())
        # A committed call survives loss of its reply. Replay verifies the
        # original event and never dispatches that action a second time.
        recovered = f.tool.execute(f.turn, _call())
        assert draft_output(recovered) is not None
    assert f.dispatched == [f.turn] and len(f.timeline.events(f.thread)) == 1


def test_stop_serializes_before_draft_append(draft_task):
    f = draft_task
    f.tool.dispatch = lambda turn: f.control.stop(f.claim.intent_id, now=NOW)
    with initiative_execution(f.guard):
        with pytest.raises(InitiativeMandateDenied):
            f.tool.execute(f.turn, _call())
        with pytest.raises(InitiativeMandateDenied):
            f.tool.pending(f.turn)
    assert not f.timeline.events(f.thread)


def test_resume_preserves_old_slot_and_binds_the_next_to_its_own_work(draft_task):
    f = draft_task
    with initiative_execution(f.guard):
        first = f.tool.execute(f.turn, _call(), step_index=1)
    old_thread = f.thread
    old = f.store.record_failure(f.worker_call, usage=result(f.worker_call).usage,
        error_code="internal_error", error_fingerprint="e"*64, ambiguous=False, now=NOW)
    answer = resume(f, old)
    f.work = f.store.load(answer["work"]["work_id"], **f.service._owner)
    _start(f)
    assert f.thread == old_thread
    with initiative_execution(f.guard):
        assert f.tool.pending(f.turn, step_index=1) == first
        updated = _call("call-2", content="Wandelen in het park.")
        second = f.tool.execute(f.turn, updated, step_index=2)
        assert draft_output(second) == "# Privéconcept · Vrije middag\n\nWandelen in het park."
    assert first.output["work_id"] == old.spec.work_id
    assert second.output["work_id"] == f.work.spec.work_id != old.spec.work_id
    assert _recorded_action_slots(f.store._engine, f.work.spec, f.turn) == (
        (1, NAME, "call-1"), (2, NAME, "call-2"))
    assert len(f.dispatched) == 2


@pytest.mark.parametrize("change", ["work_id", "digest", "identity"])
def test_well_hashed_event_with_wrong_binding_still_denied(draft_task, change):
    f = draft_task
    call = _call()
    text = "# Privéconcept · Vrije middag\n\nCafé\n\nOf een wandeling?"
    data = {"identity": _identity(f.work.spec), "work_id": f.work.spec.work_id,
            "step_index": 0, "call_id": call.call_id, "arguments": call.arguments,
            "output_sha256": sha256(text.encode()).hexdigest()}
    if change == "work_id":
        data["work_id"] = "work:eva-initiative:" + "f"*64
    elif change == "digest":
        data["output_sha256"] = "0"*64
    else:
        data["identity"] = {"execution_id": "unrelated"}
    f.timeline.create_thread(thread_id=f.thread, checkpoint_id=f.thread+":0",
        occurred_at=NOW, data=data, event_type="PRIVATE_WORK_DRAFT_SAVED",
        phase="private_draft", status="active")
    with initiative_execution(f.guard):
        with pytest.raises(ConversationConflict):
            f.tool.pending(f.turn)
        with pytest.raises(ConversationConflict):
            f.tool.execute(f.turn, call)
    assert not f.dispatched


def test_silent_storage_failure_does_not_verify(draft_task, monkeypatch):
    f = draft_task
    monkeypatch.setattr("eva.adapters.postgres.private_work_draft.insert_initial_timeline_thread",
                        lambda *args, **kwargs: None)
    with initiative_execution(f.guard):
        with pytest.raises(ConversationConflict, match="readback"):
            f.tool.execute(f.turn, _call())
    assert not f.timeline.events(f.thread)


@pytest.mark.parametrize("same_call", [True, False])
def test_competing_append_recovers_only_the_same_call(draft_task, same_call):
    f = draft_task
    other = PrivateWorkDraft(f.store._engine, f.work.spec, f.turn, f.guard.check,
                             f.dispatched.append, clock=lambda: NOW)
    winner = _call() if same_call else _call(content="Different content.")
    f.tool.dispatch = lambda turn: other.execute(turn, winner)
    with initiative_execution(f.guard):
        if same_call:
            assert f.tool.execute(f.turn, _call()) == other.pending(f.turn)
        else:
            with pytest.raises(ConversationConflict, match="readback"):
                f.tool.execute(f.turn, _call())
        assert f.tool.pending(f.turn).call == winner
    assert len(f.timeline.events(f.thread)) == 1
