"""An assistant's draft is neither an admission receipt nor authority to act."""
from dataclasses import replace

import pytest

from tests.application.test_contact_model import IDENTITY, Model
from tests.application.test_conversation import _Memory
from tests.application.test_tool_followthrough import (
    CLAIM, FIND, MEASURE, TASK, USE, Call, Meter, Receipt, speak,
)

from eva.application.conversation import (
    LivingConversation, MEMORY_SEARCH_ACTION, publish_conversation_text, stream_conversation_text,
)

SCHEDULE = "schedule_digital_work"
SUBMIT = "start_digital_work"
REQUEST = replace(TASK, text="Zoek eerst de laatste waarde op en plan voor morgen een nieuwe meting.")
PLAN = Call("plan", SCHEDULE, {"schedule": {"task": "Nieuwe meting", "run_at": "2027-01-03T14:00:00Z"}})
ADMITTED = "Ik heb de meting voor morgen ingepland."
FUTURE = "Ik ga het voor je uitzoeken en stuur je straks een verslag."


class Queue(Meter):
    action_names = (FIND, USE, SCHEDULE, SUBMIT, "send_now")

    def execute_step(self, turn, call, *, step_index):
        if call.name == SCHEDULE:
            assert step_index == 1 and call == PLAN
            assert list(self.jobs.values()) == [USE]
            self.jobs[call.call_id] = call.name
            return Receipt(call, {"status": "verified", "operation_result": {"schedule_id": "s1"}})
        return super().execute_step(turn, call, step_index=step_index)


@pytest.mark.parametrize("channel", ["dashboard:board", "telegram:42"])
@pytest.mark.parametrize("draft", [
    FUTURE,
    "Prima, ik ga nu aan de slag met de vergelijking.",
    "Ik zal die gegevens voor je controleren en kom er straks op terug.",
    "Ik plan dat morgen voor je in.",
    "Ik houd dit voor je in de gaten.",
    "Ik laat je weten zodra er iets verandert.",
    "Ik onderzoek dat en mail je de uitkomst.",
    "Ik heb je opdracht voor morgen ingepland.",
    "Ik heb het ingepland voor morgen.",
])
def test_unbacked_undertaking_reconsiders_once_without_publishing_a_single_fragment(channel, draft):
    actions, stream = Queue(), []

    def choose(turn, context):
        if len(model.calls) == 1:
            for part in draft:
                publish_conversation_text(part, tools_disabled=False, final_answer=True)
            return draft
        assert context["available_actions"] == (FIND,)
        assert draft not in repr(context)
        return "Welke gegevens bedoel je?"

    model = Model(choose)
    with stream_conversation_text(stream.append):
        answer = LivingConversation(_Memory(), model, IDENTITY, actions, contact_model=model).respond(
            replace(REQUEST, conversation_id=channel))
    assert answer.text == "Welke gegevens bedoel je?" and not stream
    assert len(model.calls) == 2 and not actions.jobs


@pytest.mark.parametrize("resumed", [False, True])
def test_read_does_not_authorize_a_promise_but_model_can_submit_once_after_review(resumed):
    actions, stream = Queue(), []
    discovery = "De laatste waarde was 12. Ik plan een nieuwe meting voor morgen in."
    if resumed:
        actions.saved = actions.execute(REQUEST, MEASURE)
    with stream_conversation_text(stream.append):
        answer, calls = speak(actions, *((MEASURE,) if not resumed else ()), discovery, PLAN, ADMITTED, msg=REQUEST)
    retry = calls[-2]
    assert set(retry["available_actions"]) == {FIND, SUBMIT, SCHEDULE}
    assert "Lezen is geen uitvoering" in " ".join(retry["self_context"])
    assert retry["completed_action"].call == MEASURE
    assert discovery not in repr(calls)
    assert answer.text == ADMITTED and stream == [ADMITTED]
    assert list(actions.jobs.values()) == [USE, SCHEDULE]


def test_two_promises_after_lookup_cannot_become_a_calendar_entry():
    actions, stream = Queue(), []
    with stream_conversation_text(stream.append):
        answer, calls = speak(actions, MEASURE, CLAIM, FUTURE, msg=REQUEST)
    assert "geen vervolgtaak" in answer.text
    assert not stream and len(calls) == 3 and list(actions.jobs.values()) == [USE]


def test_memory_search_is_not_a_background_job():
    actions = Queue()
    memory = Call("mem", MEMORY_SEARCH_ACTION, {"query_text": "metingen"})
    answer, calls = speak(actions, memory, FUTURE, "Welke periode bedoel je?", msg=REQUEST)
    assert answer.text == "Welke periode bedoel je?"
    assert not actions.jobs and calls[-1]["completed_action"].call == memory
    assert set(calls[-1]["available_actions"]) == {FIND, SCHEDULE, SUBMIT}


@pytest.mark.parametrize("evidence", [
    {"status": "ambiguous", "operation_kind": "read"},
    {"status": "verified", "result": {"operation_kind": "read"}},
    {"status": "verified", "operation_kind": "read", "proof": {"evidence": {"operation_kind": "write"}}},
    {"status": "verified", "operation_kind": "invoke"},
])
def test_unknown_or_effectful_receipts_never_reopen_execution(evidence):
    actions = Queue()
    actions.saved = Receipt(MEASURE, evidence)
    _, calls = speak(actions, FUTURE)
    assert len(calls) == 1 and not actions.jobs


def test_recheck_uses_current_permissions_and_cannot_repeat_the_read():
    actions = Queue()

    def revoke(turn, usage):
        if (usage.input_tokens or 0) >= 20:
            actions.authorized = False

    answer, calls = speak(actions, MEASURE, FUTURE, msg=REQUEST, check=revoke)
    assert len(calls) == 2 and list(actions.jobs.values()) == [USE]
    assert "geen vervolgtaak" in answer.text
    with pytest.raises(RuntimeError, match="unavailable action"):
        speak(Queue(), MEASURE, FUTURE, Call("again", USE, {}), msg=REQUEST)


@pytest.mark.parametrize("draft", [
    "Ik zou die meting morgen plannen.",
    "Ik pak dit op als je dat wilt.",
    "Ik ga uit van dezelfde waarde.",
    "Ik heb geen opdracht gestart.",
    "Ik zal het kort houden. De waarde is twaalf.",
    "Zal ik de resultaten naar je sturen?",
    "Je kunt schrijven ‘Ik ga het uitzoeken’.",
    "Ik kom uit een andere tijdzone.",
])
def test_advice_questions_and_conditional_offers_do_not_initiate_work(draft):
    actions, stream = Queue(), []
    with stream_conversation_text(stream.append):
        answer, calls = speak(actions, MEASURE, draft)
    assert len(calls) == 2 and answer.text == draft and stream == [draft]
    assert list(actions.jobs.values()) == [USE]


def test_status_update_of_a_live_task_does_not_start_a_second_job():
    actions = Queue()
    actions.saved = Receipt(Call("work", "get_delegated_work", {"work_id": "work:1"}), {
        "status": "verified", "operation_result": {"work": {"work_id": "work:1", "state": "call_started"}}})
    answer, calls = speak(actions, "Ik ben ermee bezig.", msg=replace(TASK, text="Ben je nog bezig?"))
    assert answer.text == "Ik ben ermee bezig." and not actions.jobs and len(calls) == 1


def test_a_write_followed_by_a_read_never_reopens_a_planning_decision():
    actions = Queue()
    actions.saved = Receipt(Call("sent", "send_now", {}), {"status": "verified", "operation_kind": "write"})
    answer, calls = speak(actions, MEASURE, CLAIM)
    assert answer.text == CLAIM and len(calls) == 2 and list(actions.jobs.values()) == [USE]


def test_rejected_plan_does_not_confirm_or_repeat_the_proposed_action():
    actions, stream = Queue(), []
    actions.saved = Receipt(PLAN, {"status": "invalid_input", "action_admitted": False})
    with stream_conversation_text(stream.append):
        answer, calls = speak(actions, CLAIM, msg=REQUEST)
    assert not stream and len(calls) == 1 and not actions.jobs
    assert "niet gestart" in answer.text


def test_reconsidering_without_a_catalog_offers_only_existing_admission_tools():
    class DirectQueue(Queue):
        action_names = (SCHEDULE, USE, "send_now")

    actions = DirectQueue()
    answer, calls = speak(actions, FUTURE, "Voor welke dag?", msg=REQUEST)
    assert answer.text == "Voor welke dag?" and not actions.jobs
    assert calls[-1]["available_actions"] == (SCHEDULE,)
