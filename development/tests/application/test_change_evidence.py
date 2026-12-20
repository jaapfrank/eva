"""No provider, real account, conversation history or private data."""
from dataclasses import replace

import pytest

from tests.application.test_tool_followthrough import (
    FIND, MEASURE, TASK, USE, Call, Meter, Receipt, speak,
)

from eva.application.conversation import stream_conversation_text
from eva.application.direct_contact import UNBOUND_TURN
from eva.application.voice_context import VoiceContext, voice_context

REQUEST = replace(TASK, text="Nee, ik bedoelde om 14.00, pas dat aan.")
WRITE = Call("edit", "adjust_setting", {"value": "14:00"})
READ_BACK = Call("read-back", USE, {})
ANSWER = "De nieuwe waarde is 14.00."
CLAIM = "Ik heb het aangepast."


class Device(Meter):
    action_names = (FIND, USE, WRITE.name, "start_digital_work")
    value = "12:00"

    def execute(self, turn, call):
        if call == WRITE:
            assert self.authorized and call.call_id not in self.jobs
            self.jobs[call.call_id] = call.name
            self.value = call.arguments["value"]
            return Receipt(call, {"status": "verified", "operation_kind": "write"})
        if call == READ_BACK:
            assert list(self.jobs)[-1] == "edit" and self.value == "14:00"
            self.jobs[call.call_id] = call.name
            return Receipt(call, {"status": "verified", "operation_kind": "read",
                                  "result": {"value": self.value}})
        return super().execute(turn, call)


@pytest.mark.parametrize("channel", ["dashboard:fixture", "telegram:42"])
@pytest.mark.parametrize("claim", [
    CLAIM, "Ik pas het meteen aan.", "Prima, ik heb de instelling naar 14.00 verplaatst.",
    "Ik heb het zojuist gewijzigd.", "Ik heb een item toegevoegd.",
])
@pytest.mark.parametrize("read", [True, False])
def test_unbacked_change_uses_one_fresh_choice_and_no_admission(channel, claim, read):
    device, emitted = Device(), []
    steps = (MEASURE,) if read else ()
    if read:
        claim = "De oude waarde is 12.00. " + claim
    with stream_conversation_text(emitted.append):
        result, turns = speak(device, *steps, claim, WRITE, READ_BACK, ANSWER,
                              msg=replace(REQUEST, conversation_id=channel))
    assert result.text == ANSWER and claim not in "".join(emitted)
    retry = turns[len(steps) + 1]
    assert "start_digital_work" not in retry["available_actions"]
    assert WRITE.name in retry["available_actions"] and claim not in repr(retry)
    assert "niets gewijzigd" in repr(retry["self_context"])
    assert list(device.jobs) == [*(["measure"] if read else []), "edit", "read-back"]


def test_repeated_claim_does_not_open_a_third_decision():
    device, emitted = Device(), []
    with stream_conversation_text(emitted.append):
        result, turns = speak(device, MEASURE, CLAIM, CLAIM, msg=REQUEST)
    assert "alleen gekeken" in result.text and CLAIM not in "".join(emitted)
    assert len(turns) == 3 and list(device.jobs) == ["measure"]


def test_no_retry_after_permission_loss():
    class Revoked(Device):
        def continuation_action_names(self, turn):
            names = self.available_action_names(turn)
            self.authorized = False
            return names

    device = Revoked()
    result, _ = speak(device, MEASURE, CLAIM, msg=REQUEST)
    assert "alleen gekeken" in result.text and list(device.jobs) == ["measure"]


def test_no_reopening_after_effect_even_if_last_step_was_a_read():
    result, turns = speak(Device(), WRITE, READ_BACK, CLAIM, msg=REQUEST)
    assert result.text == CLAIM and len(turns) == 3


@pytest.mark.parametrize("text", ["Alleen uitleg, niets aanpassen.", UNBOUND_TURN + "Pas dat aan."])
def test_claim_cannot_supply_a_missing_instruction(text):
    device = Device()
    result, turns = speak(device, CLAIM, msg=replace(REQUEST, text=text))
    assert "niets gewijzigd" in result.text and not device.jobs and len(turns) == 1


@pytest.mark.parametrize("reply", [
    "Ik heb niets aangepast.", "Ik heb het gisteren gewijzigd.",
    "Ik pas het aan als je dat wilt.", "Ik heb een voorbeeld toegevoegd aan mijn uitleg.",
    "Ik heb de gegevens op een rij gezet.", "Zal ik het aanpassen?",
])
def test_offers_and_negations_do_not_cause_a_second_model_call(reply):
    result, turns = speak(Device(), reply, msg=REQUEST)
    assert result.text == reply and len(turns) == 1


def test_authenticated_handoff_uses_same_read_only_check():
    voice = VoiceContext((), (), lambda _: None, lambda _: None, allow_interim_speech=False)
    with voice_context(voice):
        result, turns = speak(Device(), MEASURE, CLAIM, WRITE, READ_BACK, ANSWER,
                              msg=replace(REQUEST, conversation_id="voice:fixture"))
    assert result.text == ANSWER and len(turns) == 5


@pytest.mark.parametrize("output", [
    {"status": "failed", "verification_conflict": True},
    {"status": "verified", "operation_kind": "read", "result": {"success": False}},
    {"status": "timed_out"},
])
def test_failure_never_licenses_a_retry_or_success_claim(output):
    class Failed(Device):
        def execute(self, turn, call):
            super().execute(turn, call)
            return Receipt(call, output)

    device, emitted = Failed(), []
    with stream_conversation_text(emitted.append):
        result, turns = speak(device, WRITE, CLAIM, msg=REQUEST)
    assert CLAIM not in result.text and CLAIM not in "".join(emitted)
    assert len(turns) == 2 and list(device.jobs) == ["edit"]
    assert ("wijkt af" in result.text) == bool(output.get("verification_conflict"))


def test_a_harmless_opener_cannot_release_an_unproven_second_sentence():
    emitted = []
    with stream_conversation_text(emitted.append):
        result, turns = speak(Device(), "Duidelijk. " + CLAIM, msg=REQUEST)
    assert "".join(emitted) == "Duidelijk." and CLAIM not in result.text
    assert len(turns) == 1


@pytest.mark.parametrize("extra", [(), (MEASURE,)])
@pytest.mark.parametrize("success", [True, False])
def test_invocation_is_not_a_change_receipt_even_followed_by_an_unrelated_read(success, extra):
    class Attempt(Device):
        def execute(self, turn, call):
            if call == WRITE:
                return Receipt(call, {"status": "verified", "operation_kind": "invoke",
                                      "external_state_verified": False, "result": {"success": success}})
            return super().execute(turn, call)

    emitted = []
    with stream_conversation_text(emitted.append):
        result, turns = speak(Attempt(), WRITE, *extra, CLAIM, msg=REQUEST)
    assert CLAIM not in result.text and CLAIM not in "".join(emitted)
    assert len(turns) == 2 + len(extra)


def test_voice_channel_label_without_a_live_session_never_reopens_work():
    device = Device()
    _, turns = speak(device, CLAIM, msg=replace(REQUEST, conversation_id="voice:fixture"))
    assert not device.jobs and len(turns) == 1


@pytest.mark.parametrize("actual", ["on", "off"])
def test_foreground_recognizes_same_rest_evidence_as_worker(actual):
    from tests.application.test_delegated_rest_evidence import rest, STATE

    sent = rest("POST", STATE, body={"state": "on"})
    observed = rest("GET", STATE, value={"entity_id": "switch.sample", "state": actual})

    class Source(Meter):
        action_names = ("home_assistant_request",)

        def execute(self, turn, call):
            row = sent if call == sent.call else observed
            return Receipt(call, {**row.output, "operation_kind": "invoke", "external_state_verified": False})

    emitted = []
    with stream_conversation_text(emitted.append):
        result, turns = speak(Source(), sent.call, observed.call, CLAIM, msg=REQUEST)
    assert (result.text == CLAIM) == (actual == "on")
    assert len(turns) == 3 and not emitted


def test_retained_provider_read_is_rechecked_without_replaying_it():
    from tests.application.test_delegated_rest_evidence import rest, STATE

    observed = rest("GET", STATE, value={"entity_id": "switch.sample", "state": "off"})

    class Source(Device):
        action_names = (*Device.action_names, "home_assistant_request")

        def execute(self, turn, call):
            if call == observed.call:
                return Receipt(call, {**observed.output, "operation_kind": "invoke", "external_state_verified": False,
                                      "contract": "EvaConversationActionReceipt/v1", "durable": True,
                                      "proof": {"evidence": {"observation": observed.output["result"]}}})
            return super().execute(turn, call)

    result, turns = speak(Source(), observed.call, "Aangepast.", WRITE, READ_BACK, ANSWER, msg=REQUEST)
    assert len(turns) == 5 and result.text == ANSWER


def _durable(row):
    return Receipt(row.call, {**row.output, "contract": "EvaConversationActionReceipt/v1", "durable": True,
                             "operation_kind": "invoke", "external_state_verified": False,
                             "proof": {"evidence": {"observation": row.output["result"],
                                                   "source": "home_assistant_api_response"}}})


@pytest.mark.parametrize("target,params", [
    ("/api/states/switch.sample", {"state": "on"}),
    ("/api/services/switch/turn_on", {"entity_id": "switch.sample"}),
    ("/api/config/automation/config/example", {"alias": "test"}),
    ("/api/services/climate/set_temperature", {"entity_id": "climate.example", "temperature": 20.5}),
    ("/api/services/media_player/volume_set", {"entity_id": "media_player.example", "volume_level": 0.25}),
])
@pytest.mark.parametrize("matches", [True, False])
def test_host_reads_exact_target_without_a_model_lookup(target, params, matches):
    from tests.application.test_delegated_rest_evidence import rest, STATE

    sent = _durable(rest("POST", target, body=params))
    if "alias" in params:
        path, observed = target, {"alias": "test" if matches else "other"}
    elif "temperature" in params or "volume_level" in params:
        key = "temperature" if "temperature" in params else "volume_level"
        path = "/api/states/" + params["entity_id"]
        observed = {"entity_id": params["entity_id"], "state": "heat" if key == "temperature" else "playing",
                    "attributes": {key: params[key] if matches else 0}}
    else:
        path, observed = STATE, {"entity_id": "switch.sample", "state": "on" if matches else "off"}

    class Source(Meter):
        action_names = ("home_assistant_request",)

        def execute(self, turn, call):
            assert not self.jobs and call == sent.call
            self.jobs[0] = call
            return sent

        def execute_step(self, turn, call, *, step_index):
            assert step_index == 1 and call.call_id.startswith("eva_check_")
            actual = _durable(rest("GET", path, value=observed))
            assert call.arguments == actual.call.arguments
            self.jobs[step_index] = call
            return Receipt(call, actual.output)

    provider = Source()
    result, turns = speak(provider, sent.call, CLAIM, msg=REQUEST)
    assert (result.text == CLAIM) == matches
    assert len(turns) == 2 and list(provider.jobs) == [0, 1]
    assert turns[-1]["completed_action"].call == provider.jobs[1]


def test_fresh_permission_required_for_readback_and_no_replay_after_restart():
    from tests.application.test_delegated_rest_evidence import rest, STATE
    from eva.application.read_alternative import verification_read, recheck_alternative
    from eva.application.conversation import ConversationConflict

    change = _durable(rest("POST", STATE, body={"state": "on"}))
    names = (change.call.name,)
    check = verification_read(REQUEST, [change], names)
    assert check and check.arguments["method"] == "GET"
    assert not verification_read(REQUEST, [change], ())
    assert not verification_read(REQUEST, [change, Receipt(check, {"status": "failed"})], names)
    assert not verification_read(replace(REQUEST, text=UNBOUND_TURN + "Nee."), [change], names)
    assert not verification_read(replace(REQUEST, conversation_id="telegram:-1"), [change], names)
    with pytest.raises(ConversationConflict):
        recheck_alternative(Meter(), REQUEST, [change], check)


@pytest.mark.parametrize("path", [
    "/api/states/switch.sample?debug=1", "/api/states/switch.sample/other",
    "/api/config/automation/config/../other", "/api/config/automation/config/foo%2fother",
    "/api/services/switch/toggle", "https://example.invalid/api/states/switch.sample",
])
def test_verification_does_not_follow_unbound_paths(path):
    from tests.application.test_delegated_rest_evidence import rest
    from eva.application.read_alternative import verification_read

    change = _durable(rest("POST", path, body={"state": "on"}))
    assert verification_read(REQUEST, [change], (change.call.name,)) is None
