"""Protect the next real action slot across provider refusals and restarts."""
from dataclasses import replace
from typing import cast

import pytest

from eva.application.conversation import (
    ConversationActionCall as Call, ConversationActionReceipt as Receipt,
    ConversationActionPort, ConversationStopped, LivingConversation,
)
from tests.application.test_contact_model import Actions, IDENTITY, Model, turn
from tests.application.test_conversation import _Memory

JOB = {"action": "add", "execution_mode": "agent", "trigger_kind": "one_shot",
       "prompt": "Maak een dagoverzicht", "fire_at": "2026-08-24T11:00:00+02:00"}


class Timers(Actions):
    action_names = ("cronjob_manage", "schedule_digital_work")
    allowed = True
    saved = None

    def pending(self, t):
        return self.saved

    def can_continue_after(self, t, receipt):
        return self.allowed and receipt.call.name == "cronjob_manage"

    def execute(self, t, call):
        if call.name == "cronjob_manage":
            return Receipt(call, {"status": "invalid_input", "action_admitted": False})
        assert self.allowed and call.name == "schedule_digital_work"
        assert not self.jobs
        self.jobs[call.call_id] = call.arguments
        self.saved = Receipt(call, {"status": "verified", "scheduled": True})
        return self.saved


def _conversation(actions, args):
    def choose(t, context):
        last = context["completed_action"]
        if last is None:
            return Call("timer", "cronjob_manage", args)
        assert last.output["scheduled"] and not context.get("prior_actions")
        return "Het staat ingepland."

    model = Model(choose)
    return LivingConversation(_Memory(), model, IDENTITY, actions, contact_model=model), model


def test_rejected_timer_uses_real_work_slot_without_an_extra_model_request_and_replays_once(monkeypatch):
    from eva.application import turn_recovery

    def reject_second_classifier(*args):
        pytest.fail("the native turn must carry its own recovery decision through dispatch")

    monkeypatch.setattr(turn_recovery, "rejected_timer", reject_second_classifier, raising=False)
    monkeypatch.setattr(turn_recovery, "next_action", reject_second_classifier, raising=False)
    actions = Timers()
    conversation, model = _conversation(actions, JOB)
    request = turn(text="Maak morgen om elf uur een dagoverzicht")
    assert conversation.respond(request).text == "Het staat ingepland."
    assert len(model.calls) == 2
    assert list(actions.jobs.values()) == [{"schedule": {"task": JOB["prompt"], "run_at": "2026-08-24T09:00:00Z"}}]
    assert conversation.respond(request).text == "Het staat ingepland."
    assert len(actions.jobs) == 1


@pytest.mark.parametrize("admitted", [True, None, 0])
def test_uncertain_timer_cannot_be_replaced_by_a_new_job(admitted):
    class Uncertain(Timers):
        def execute(self, t, call):
            assert call.name == "cronjob_manage"
            return Receipt(call, {"status": "invalid_input", "action_admitted": admitted})

    def choose(t, context):
        if context["completed_action"] is None:
            return Call("timer", "cronjob_manage", dict(JOB))
        return "Ik kan de planning niet bevestigen."

    actions = Uncertain()
    model = Model(choose)
    flow = LivingConversation(_Memory(), model, IDENTITY, cast(ConversationActionPort, actions), contact_model=model)
    result = flow.respond(turn())
    assert result.text == "Ik kan de planning niet bevestigen."
    assert len(model.calls) == 2 and not actions.jobs


@pytest.mark.parametrize("change", [
    {"fire_at": "2026-08-24T11:00:00"}, {"fire_at": "2023-08-24T11:00:00Z"},
    {"fire_at": "2028-08-24T11:00:00Z"}, {"trigger_kind": "cron"}, {"message": "Herinner me"},
    {"target_member": "ander"}, {"timezone_name": "UTC"}, {"unsupported": 1}, {"execution_mode": "deterministic"}, {"max_tokens": 70},
])
def test_no_guessing_or_losing_limits(change):
    actions = Timers()
    conversation, model = _conversation(actions, dict(JOB, **change))
    result = conversation.respond(turn())
    assert result.text and "ingepland" not in result.text
    assert not actions.jobs and len(model.calls) == 1


def test_revoked_authority_and_stop_win_before_work_admission():
    actions = Timers()
    actions.allowed = False
    conversation, _ = _conversation(actions, JOB)
    assert "niet beschikbaar" in conversation.respond(turn()).text
    actions.allowed = True
    stopped = False

    def stop_after_timer(t, usage):
        if stopped:
            raise ConversationStopped

    class Stop(Timers):
        def execute(self, t, call):
            nonlocal stopped
            result = super().execute(t, call)
            stopped = True
            return result

    flow, _ = _conversation(Stop(), JOB)
    with pytest.raises(ConversationStopped):
        flow.respond(turn(), before_step=stop_after_timer)
    assert not actions.jobs


def test_quiet_timer_reaches_the_conversation_even_for_another_recipient():
    class Quiet(Timers):
        def execute(self, t, call):
            return Receipt(call, {"status": "invalid_input", "action_admitted": False,
                "time_conflict": "quiet", "answer": "Zal ik de herinnering op 15-12 om 07.30 zetten?"})
    actions = Quiet()
    flow, model = _conversation(actions, {"action": "add", "target_member": "B", "fire_at": "2026-12-15T05:30:00Z"})
    assert flow.respond(turn()).text == "Zal ik de herinnering op 15-12 om 07.30 zetten?"
    assert not actions.jobs and len(model.calls) == 1
