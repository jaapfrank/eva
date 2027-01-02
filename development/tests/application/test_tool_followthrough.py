"""Private tool selection, continuation, cancellation and synthetic provider boundary."""
from collections import deque
from contextlib import nullcontext
from dataclasses import replace

import pytest
from tests.application.test_contact_model import IDENTITY, Actions, Model, turn
from tests.application.test_conversation import _Memory
from tests.support.scripted_pydantic_conversation import (
    ScriptedCall,
    ScriptedPhase,
    ScriptedPydanticConversation,
)

from eva.adapters.model.pydantic_conversation import PydanticConversationModel
from eva.application.conversation import (
    ConversationActionCall as Call,
)
from eva.application.conversation import (
    ConversationActionReceipt as Receipt,
)
from eva.application.conversation import (
    ConversationConflict,
    ConversationStopped,
    ConversationToolDescriptor,
    LivingConversation,
    publish_conversation_text,
    stream_conversation_text,
)
from eva.application.tool_discovery import INVENTORY_MARKER

FIND, USE = "discover_tools", "zeta_meter"
TASK = replace(turn(text="Wat is de actuele meting?"), conversation_id="dashboard:fixture")
LOOKUP = Call("search", FIND, {"query": "debiet filtratiepomp"})
MEASURE = Call("measure", USE, {})
DENIAL = "Ik heb geen toegang tot die pomp."
PREMATURE = "Ik heb de meting voltooid. Het is 44 liter per seconde."
CORRECT = "Het debiet is 12 liter per seconde."


class Meter(Actions):
    action_names = (FIND, USE)
    def __init__(self):
        super().__init__()
        self.rows = [{"name": USE}]

    saved: Receipt | None = None
    authorized = True

    def memory_query_hints(self, turn):
        return ()

    def pending(self, turn):
        return self.saved

    def available_action_names(self, turn):
        return self.action_names if self.authorized else ()

    def execute(self, turn, call):
        assert self.authorized and call.name in self.action_names
        assert call.call_id not in self.jobs
        self.jobs[call.call_id] = call.name
        data = {"ok": True, "tools": self.rows} if call.name == FIND else {"ok": True, "flow": 12}
        return Receipt(call, {"status": "verified", "operation_kind": "read", "result": data})

    def execute_step(self, turn, call, *, step_index):
        assert step_index >= 1
        return self.execute(turn, call)


def speak(actions, *phases: str | Call, msg=TASK, check=None):
    answers = deque(phases)

    def choose(turn, context):
        assert answers, "unexpected model round"
        answer = answers.popleft()
        if isinstance(answer, str):
            publish_conversation_text(answer, tools_disabled=False, final_answer=True)
        return answer

    model = Model(choose)
    result = LivingConversation(_Memory(), model, IDENTITY, actions, contact_model=model).respond(
        msg, before_step=check)
    assert not answers
    return result, [kwargs for _, kwargs in model.calls]


@pytest.mark.parametrize("reply", [
    "Ik mag dat niet zeggen.", "Dat mag ik hier niet vertellen.",
    "Ik kan je planning hier niet inzien.", "Ik kan er nu niet bij.",
])
def test_unproven_private_access_claim_checked_before_publication(reply):
    actions = Meter()
    emitted = []
    with stream_conversation_text(emitted.append):
        result, turns = speak(actions, reply, LOOKUP, MEASURE, CORRECT)
    assert len(turns) == 4 and result.text == CORRECT
    assert reply not in "".join(emitted)


def test_empty_static_lookup_finds_current_descriptor_and_runs_it_once(tmp_path):
    # The metric itself is not in the original text. The model must learn about
    # the current tool through its own search. No production service or model.
    actions = Meter()
    actions.rows = []
    descriptor = ConversationToolDescriptor(FIND, "Zoek beschikbare tools.", {
        "type": "object", "properties": {"query": {"type": "string"}},
        "required": ["query"], "additionalProperties": False})
    meter = ConversationToolDescriptor(USE, "Meet het debiet van de filtratiepomp.", {
        "type": "object", "properties": {}, "required": [], "additionalProperties": False})
    script = ScriptedPydanticConversation((
        ScriptedPhase.text(DENIAL),
        ScriptedPhase.deferred(ScriptedCall("look", FIND, {**LOOKUP.arguments})),
        ScriptedPhase.text(PREMATURE),
        ScriptedPhase.deferred(ScriptedCall("real", USE, {})),
        ScriptedPhase.text(CORRECT),
    ))
    model = PydanticConversationModel(auth_file=tmp_path / "absent", model_backend=script.model,
                                     conversation_tools=(descriptor, meter), discoverable_action_names=(USE,))
    answer = LivingConversation(_Memory(), model, IDENTITY, actions, contact_model=model).respond(TASK)
    assert not script.remaining_phases
    assert answer.text == CORRECT and list(actions.jobs.values()) == [FIND, USE]
    assert script.captures[1].offered_tool_names == (FIND,)
    assert USE in script.captures[2].offered_tool_names and USE in script.captures[3].offered_tool_names


def test_catalog_is_not_evidence_and_unverified_draft_is_not_streamed():
    actions = Meter()
    stream = []
    with stream_conversation_text(stream.append):
        answer, requests = speak(actions, LOOKUP, PREMATURE, MEASURE, CORRECT)
    assert stream == [CORRECT] and answer.text == CORRECT
    assert len(requests) == 4 and answer.model_usage.input_tokens == 40
    assert list(actions.jobs.values()) == [FIND, USE]
    assert PREMATURE not in repr(requests)


def test_discovery_only_claim_has_one_reconsideration_and_no_false_execution():
    actions = Meter()
    result, requests = speak(actions, LOOKUP, PREMATURE, PREMATURE)
    assert list(actions.jobs.values()) == [FIND] and len(requests) == 3
    assert "44" not in result.text and "niet bevestigd" in result.text


def test_inventory_and_clarification_do_not_invoke_the_tool():
    for text in (INVENTORY_MARKER, "Welke van de twee pompen bedoel je?"):
        actions = Meter()
        result, requests = speak(actions, LOOKUP, text)
        assert list(actions.jobs.values()) == [FIND] and len(requests) == 2
        assert INVENTORY_MARKER not in result.text
        assert (USE in result.text if text == INVENTORY_MARKER else result.text == text)


def test_stopped_or_revoked_while_considering_new_decision():
    actions = Meter()

    def stop_after_search(current, usage):
        if usage.input_tokens == 20:
            raise ConversationStopped

    with pytest.raises(ConversationStopped):
        speak(actions, LOOKUP, PREMATURE, check=stop_after_search)
    assert list(actions.jobs.values()) == [FIND]

    actions = Meter()

    def revoke(current, usage):
        actions.authorized = False

    result, requests = speak(actions, DENIAL, check=revoke)
    assert result.text == DENIAL and len(requests) == 1 and not actions.jobs


def test_search_recovered_from_journal_can_continue_without_replaying_search():
    actions = Meter()
    actions.saved = actions.execute(TASK, LOOKUP)
    result, requests = speak(actions, PREMATURE, MEASURE, CORRECT)
    assert list(actions.jobs.values()) == [FIND, USE]
    assert len(requests) == 3 and result.text == CORRECT


@pytest.mark.parametrize("channel", ("voice:abc", "telegram:-234", "other"))
def test_access_reconsideration_is_scoped(channel):
    actions = Meter()
    result, requests = speak(actions, DENIAL, msg=replace(TASK, conversation_id=channel))
    assert result.text == DENIAL and len(requests) == 1 and not actions.jobs


def test_initiative_without_authorization_cannot_trigger_discovery():
    actions = Meter()
    with pytest.raises(ConversationConflict):
        speak(actions, DENIAL, msg=replace(TASK, conversation_id="initiative-task:one"))
    assert not actions.jobs


def test_no_retry_after_real_action_or_simple_conversation():
    for phases in ((MEASURE, DENIAL), ("Dat klinkt goed.",)):
        result, requests = speak(Meter(), *phases)
        assert len(requests) == len(phases) and result.text == phases[-1]

@pytest.mark.parametrize("channel", ("dashboard:fixture", "telegram:123"))
def test_streamed_denial_stays_private_and_recovers(channel):
    stream = []
    actions = Meter()
    with stream_conversation_text(stream.append):
        result, requests = speak(actions, DENIAL, LOOKUP, MEASURE, CORRECT,
                                 msg=replace(TASK, conversation_id=channel))
    assert stream == [CORRECT] and result.text == CORRECT and len(requests) == 4
    assert requests[1]["available_actions"] == (FIND,)
    assert list(actions.jobs.values()) == [FIND, USE]


def test_question_mark_does_not_make_an_unverified_claim_true():
    bad = "Ik heb alle lampen uitgezet, kan ik verder?"
    result, _ = speak(Meter(), LOOKUP, bad, bad)
    assert "uitgezet" not in result.text


@pytest.mark.parametrize("channel", ["dashboard:fixture", "telegram:42"])
def test_conditional_silence_preserves_available_tools_and_real_prohibitions(channel):
    from eva.application.tool_followthrough import ToolReview
    request = replace(TASK, conversation_id=channel,
                      text="Controleer de bron. Alleen als de waarde verandert wil ik het horen. Anders niets doen.")
    assert ToolReview.for_turn(request, private=True).authorized((FIND, USE)) == (FIND, USE)
    for extra in ("Alleen uitleggen.", "Niets starten.", "Nog niets uitvoeren."):
        explain = replace(request, text=request.text + " " + extra)
        assert ToolReview.for_turn(explain, private=True).authorized((FIND, USE)) == (FIND,)


def test_only_the_inactive_conditional_branch_can_be_ignored():
    from eva.application.tool_followthrough import ToolReview

    rights = (FIND, USE)
    for text, expected in (
        ("Één controle als de pomp draait, anders niets doen.", rights),
        ("If active, inspect it; otherwise do nothing.", rights),
        ("Één controle als de pomp draait, anders niets doen. Niets wijzigen.", (FIND,)),
        ("Controleer de bron, anders niets doen.", (FIND,)),
    ):
        review = ToolReview.for_turn(replace(TASK, text=text), private=True)
        assert review.authorized(rights) == expected


def test_rejected_build_is_decoded_once_and_can_only_retry_once(monkeypatch):
    from eva.application import skill_evidence, skill_sources
    from eva.application.conversation import ConversationModelResult
    from eva.application.tool_followthrough import ToolReview

    name = "build_and_run_capability"
    args = {"action": "create_or_update", "service_id": "", "capability_id": "test",
            "params_json": '{"value":1}', "python_code": "def run_capability(ctx, params): return {}"}
    first = Receipt(Call("first", name, {**args}), {"status": "verified",
        "result": {"ok": False, "status": "checks_required", "capability_id": "test", "retry_safe": True}})
    candidate = Call("next", name, {**args, "python_code": args["python_code"] + "\n"})
    review = ToolReview(True)
    review.instructions(first, [first])
    assert review.gap and review.gap.retry_safe
    decoded = []
    original = skill_sources._request

    def counted(call):
        if call is candidate:
            decoded.append(call)
        return original(call)

    monkeypatch.setattr(skill_sources, "_request", counted)
    monkeypatch.setattr(skill_evidence, "_request", counted)
    assert not review.allows([first], candidate)
    assert decoded == [candidate] and review.retry_source()
    assert not review.allows([first], candidate)
    assert decoded == [candidate, candidate] and not review.retry_source()
    result = review.unconfirmed(ConversationModelResult(None, "fixture", candidate))
    assert result.action_call is None and result.text_phase is None
    assert "geen betrouwbare uitkomst" in result.text


def test_explanation_stays_read_only_even_during_reconsideration():
    task = replace(TASK, text="Kan je de pomp bedienen? Niets doen, alleen uitleggen.")
    actions = Meter()
    result, requests = speak(actions, DENIAL, LOOKUP, INVENTORY_MARKER, msg=task)
    assert list(actions.jobs.values()) == [FIND]
    assert all(USE not in row["available_actions"] for row in requests)
    assert INVENTORY_MARKER not in result.text
    actions = Meter()
    with pytest.raises(RuntimeError, match="unavailable action"):
        speak(actions, DENIAL, LOOKUP, MEASURE, msg=task)
    assert list(actions.jobs.values()) == [FIND]


PROMISE = "Ik ga ermee aan de slag en kom erop terug."
CLAIM = "Ik heb de opdracht ingepland."


@pytest.mark.parametrize("channel", ("dashboard:fixture", "telegram:123"))
def test_bare_commitment_reconsiders_only_the_catalog_then_admits_one_job(channel):
    class Queue(Meter):
        action_names = (FIND, "start_delegated_work")

        def execute_step(self, turn, call, *, step_index):
            assert step_index == 1 and call.name == "start_delegated_work"
            self.jobs[turn.message_id] = "admitted"
            return Receipt(call, {"status": "verified", "acceptance_message": PROMISE})

        def reply_guard(self, turn, receipts):
            if len(receipts) == 2:
                return lambda text: text if self.jobs.get(turn.message_id) == "admitted" else "Gestopt."

    actions = Queue()
    actions.rows = [{"name": "start_delegated_work"}]
    stream = []
    task = replace(TASK, conversation_id=channel, text="Laat een analyse op de achtergrond uitvoeren.")
    submit = Call("start", "start_delegated_work", {"task": "Vergelijk twee opties."})
    with stream_conversation_text(stream.append):
        answer, requests = speak(actions, PROMISE, LOOKUP, submit, msg=task)
    assert not stream
    assert len(requests) == 3 and requests[1]["available_actions"] == (FIND,)
    assert PROMISE not in repr(requests)
    assert list(actions.jobs.values()) == [FIND, "admitted"]
    assert answer.text == PROMISE


def test_repeated_unconfirmed_text_is_not_streamed_in_fragments_or_saved_as_success():
    actions, stream = Meter(), []
    phases = iter((PROMISE, CLAIM))

    def choose(turn, context):
        text = next(phases)
        for part in text:
            publish_conversation_text(part, tools_disabled=False, final_answer=True)
        return text

    model = Model(choose)
    with stream_conversation_text(stream.append):
        answer = LivingConversation(_Memory(), model, IDENTITY, actions, contact_model=model).respond(TASK)
    assert len(model.calls) == 2 and not actions.jobs and not stream
    assert "geen opdracht gestart" in answer.text


def test_claim_not_published_if_catalog_disappears_or_was_absent():
    for permitted in (True, False):
        actions = Meter()
        actions.authorized = permitted
        stream = []

        def revoke(current, usage):
            if usage.input_tokens:
                actions.authorized = False

        with stream_conversation_text(stream.append):
            answer, requests = speak(actions, CLAIM, check=revoke)
        assert not actions.jobs and not stream and len(requests) == 1
        assert "geen opdracht gestart" in answer.text


@pytest.mark.parametrize(("draft", "task"), [
    ("Ik heb het werk afgerond. Dit is mijn advies voor je tekst.", TASK),
    ("Ik pak het anders op als je dat wilt.", TASK),
    ("Ik ga ermee aan de slag.", replace(TASK, text="Alleen een voorbeeld, niets doen.")),
    (CLAIM, replace(TASK, conversation_id="voice:test")),
    (CLAIM, replace(TASK, conversation_id="telegram:-13")),
])
def test_ordinary_or_out_of_scope_prose_keeps_streaming(draft, task):
    stream = []
    with stream_conversation_text(stream.append):
        answer, requests = speak(Meter(), draft, msg=task)
    assert stream == [draft] and len(requests) == 1 and answer.text == draft


def test_no_extra_work_after_a_real_receipt():
    class Applied(Meter):
        def execute(self, turn, call):
            receipt = super().execute(turn, call)
            return Receipt(call, {"status": "verified", "operation_kind": "invoke",
                                  "result": receipt.output["result"]})

    actions = Applied()
    answer, requests = speak(actions, MEASURE, CLAIM)
    assert answer.text == CLAIM and len(requests) == 2 and list(actions.jobs.values()) == [USE]


def test_admitted_voice_reconsiders_before_speaking_and_checks_an_empty_catalog():
    from eva.application.voice_context import VoiceContext, voice_context
    actions = Meter()
    actions.rows = []
    msg = replace(TASK, conversation_id="voice:fixture")
    emitted = []
    with voice_context(VoiceContext((), (), lambda _: None, lambda _: None, allow_interim_speech=False)), \
            stream_conversation_text(emitted.append):
        reply, requests = speak(actions, "Ik kan dit scherm niet bedienen.", LOOKUP, MEASURE, CORRECT, msg=msg)
    assert reply.text == CORRECT and emitted == [CORRECT]
    assert requests[1]["available_actions"] == (FIND,)
    assert "geen uitvoerbare tool" in " ".join(requests[2]["self_context"])
    assert list(actions.jobs.values()) == [FIND, USE]


def test_unverified_voice_or_active_work_does_not_gain_discovery():
    from eva.application.voice_context import VoiceContext, voice_context
    for extra in ({"request_identity": lambda: {}}, {"active_work": (("existing", "test"),)}):
        ctx = VoiceContext((), (), lambda _: None, lambda _: None)
        with voice_context(replace(ctx, **extra)):
            actions = Meter()
            answer, _ = speak(actions, DENIAL, msg=replace(TASK, conversation_id="voice:fixture"))
            assert answer.text == DENIAL and not actions.jobs


@pytest.mark.parametrize("channel", ["dashboard:fixture", "telegram:123", "voice:fixture"])
def test_memory_search_is_not_a_check_of_available_services(channel):
    from eva.application.voice_context import VoiceContext, voice_context

    emitted = []
    actions = Meter()
    recall = Call("memory", "search_personal_memory", {"query_text": "mijn pomp"})
    context = voice_context(VoiceContext((), (), lambda _: None, lambda _: None)) if channel.startswith("voice:") else nullcontext()
    with context, stream_conversation_text(emitted.append):
        answer, requests = speak(actions, recall, DENIAL, LOOKUP, MEASURE, CORRECT,
                                 msg=replace(TASK, conversation_id=channel))
    assert answer.text == CORRECT and emitted == [CORRECT]
    assert requests[2]["completed_action"].call == recall
    assert requests[2]["available_actions"] == (FIND,)
    assert "nog niet gecontroleerd" in " ".join(requests[2]["self_context"])
    assert list(actions.jobs.values()) == [FIND, USE]


@pytest.mark.parametrize("position", ["before", "after", "alone"])
def test_spoken_progress_neither_authorizes_work_nor_proves_a_source_check(position):
    from eva.application.voice_context import VoiceContext, voice_context

    actions, events, emitted = Meter(), [], []
    recall = Call("memory", "search_personal_memory", {"query_text": "mijn pomp"})
    spoken = Call("speak", "speak_and_continue", {"text": "Ik kijk even."})
    steps = {"before": (spoken, recall), "after": (recall, spoken), "alone": (spoken,)}[position]
    with voice_context(VoiceContext((), (), lambda _: None, events.append)), stream_conversation_text(emitted.append):
        answer, requests = speak(actions, *steps, DENIAL, LOOKUP, PREMATURE, MEASURE, CORRECT,
                                 msg=replace(TASK, conversation_id="voice:fixture"))
    assert answer.text == CORRECT and emitted == [CORRECT]
    assert requests[len(steps) + 1]["available_actions"] == (FIND,)
    assert list(actions.jobs.values()) == [FIND, USE]
    assert len([e for e in events if e["type"] == "spoken_update"]) == 1


def test_access_denial_after_recall_stops_on_revocation():
    actions = Meter()
    recall = Call("memory", "search_personal_memory", {"query_text": "mijn pomp"})

    def revoke(turn, usage):
        if usage.input_tokens == 20:
            actions.authorized = False

    answer, requests = speak(actions, recall, DENIAL, check=revoke)
    assert answer.text == DENIAL and len(requests) == 2 and not actions.jobs
    assert not actions.authorized


@pytest.mark.parametrize("draft", [DENIAL, PROMISE, "Ik heb het aangepast."])
def test_unbound_speaker_cannot_reopen_a_previous_task_after_recall(draft):
    from eva.application.direct_contact import UNBOUND_TURN

    actions = Meter()
    recall = Call("memory", "search_personal_memory", {"query_text": "mijn pomp"})
    task = replace(TASK, text=UNBOUND_TURN + "Doe die dan maar.")
    answer, requests = speak(actions, recall, draft, msg=task)
    assert len(requests) == 2 and not actions.jobs
    assert (answer.text == draft) == (draft == DENIAL)


def test_interim_speech_does_not_confirm_a_change_or_mask_an_actual_write():
    from eva.application.voice_context import VoiceContext, voice_context
    from tests.application.test_change_evidence import CLAIM, Device, REQUEST, WRITE

    spoken = Call("speak", "speak_and_continue", {"text": "Ik kijk even."})
    for steps in ((spoken, CLAIM, WRITE, CLAIM), (spoken, WRITE, CLAIM)):
        actions, stream = Device(), []
        with voice_context(VoiceContext((), (), lambda _: None, lambda _: None)), stream_conversation_text(stream.append):
            answer, requests = speak(actions, *steps, msg=replace(REQUEST, conversation_id="voice:fixture"))
        assert answer.text == CLAIM and stream == [CLAIM]
        assert len(requests) == len(steps) and list(actions.jobs) == [WRITE.call_id]


@pytest.mark.parametrize("draft", ["Ik heb de taak gestart.", "Ik heb het aangepast.", DENIAL])
@pytest.mark.parametrize("via_tool", [True, False])
def test_unverified_interim_claim_is_never_spoken_or_counted_as_a_real_step(draft, via_tool):
    from eva.application.conversation import ConversationModelResult
    from eva.application.voice_context import VoiceContext, voice_context

    actions, events = Meter(), []

    class Script:
        calls = 0

        def generate(self, *args, **context):
            self.calls += 1
            if self.calls == 1 and via_tool:
                speech = Call("speech", "speak_and_continue", {"text": draft})
                return ConversationModelResult(None, "fixture", speech)
            if not context["completed_action"]:
                if via_tool:
                    assert "speak_and_continue" not in context["available_actions"]
                return ConversationModelResult(draft, "fixture", MEASURE, text_phase="commentary")
            assert context["completed_action"].call == MEASURE
            return ConversationModelResult(CORRECT, "fixture")

    script = Script()
    with voice_context(VoiceContext((), (), lambda _: None, events.append)):
        answer = LivingConversation(_Memory(), script, IDENTITY, actions, contact_model=script).respond(
            replace(TASK, conversation_id="voice:fixture"))
    assert not [event for event in events if event["type"] == "spoken_update"]
    assert answer.text == CORRECT and list(actions.jobs) == ["measure"]
    assert script.calls == (3 if via_tool else 2)
