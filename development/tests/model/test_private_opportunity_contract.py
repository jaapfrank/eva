"""Private orientation has phase-appropriate metadata and the same host schema."""
from copy import deepcopy
from datetime import UTC, datetime
from typing import Any
import json

import pytest

from eva.adapters.model.pydantic_conversation import (
    PydanticConversationModel, _FREE_WILL_TOOL, _private_opportunity_tool,
)
from eva.application.conversation import ConversationActionCall, ConversationModelUsage, IdentityProfile
from eva.application.sensory import SensoryEvent
from eva.contracts.canonical_json import canonical_json_bytes
from tests.model.test_pydantic_conversation_model import _memory

NOW = datetime(2026, 10, 19, 1, tzinfo=UTC)
IDENTITY = IdentityProfile("Eva", "Housemate", ("Honest",), 80)
USAGE = ConversationModelUsage.measured(model_attempts=1, tool_calls=1, input_tokens=100, output_tokens=20)
DECISION = {"disposition": "silence", "expression": None, "reason": "A considered choice",
            "urgency": 0, "initiative": None, "next_attention": None}


def without_descriptions(value):
    if isinstance(value, dict):
        return {key: without_descriptions(item) for key, item in value.items() if key != "description"}
    if isinstance(value, list):
        return [without_descriptions(item) for item in value]
    return value


def event(source="initiative-review"):
    return SensoryEvent(source, "synthetic:orientation-contract", "private_opportunity_review"
        if source == "initiative-review" else "household_opportunity_review", NOW, {})


def final():
    return ("", ConversationActionCall("final", "submit_sensory_decision", deepcopy(DECISION)))


def assert_private(tool):
    assert tool["name"] == "submit_sensory_decision"
    extended = deepcopy(tool)
    initiative = extended["parameters"]["properties"]["initiative"]
    for key in ("parent_intent_id", "parent_result_sha256"):
        assert initiative["properties"][key]["type"] == ["string", "null"]
        assert key in initiative["required"]
        initiative["properties"].pop(key)
        initiative["required"].remove(key)
    attention = extended["parameters"]["properties"]["next_attention"]
    assert attention["properties"]["source_event_id"]["type"] == ["string", "null"]
    attention["properties"].pop("source_event_id")
    attention["required"].remove("source_event_id")
    feedback = extended["parameters"]["properties"].pop("feedback_application")
    assert feedback["type"] == ["object", "null"] and feedback["additionalProperties"] is False
    assert set(feedback["required"]) == {"intent_id", "feedback_sha256", "adjustment",
        "usefulness", "timing", "nuisance", "usefulness_quote", "timing_quote", "nuisance_quote"}
    for dimension in ("usefulness", "timing", "nuisance"):
        assert set(feedback["properties"][dimension]["enum"]) == {"unknown", "positive", "negative", "mixed"}
    extended["parameters"]["required"].remove("feedback_application")
    assert without_descriptions(extended) == without_descriptions(_FREE_WILL_TOOL)
    assert "private oriëntatie" in tool["description"]
    assert "passieve huisprikkel" not in tool["description"]
    fields = tool["parameters"]["properties"]
    assert "berichtkeuze" in fields["disposition"]["description"]
    assert "eigen onderzoek" in fields["disposition"]["description"]
    assert "informatie" in fields["reason"]["description"]
    assert "verifieerbare" in fields["initiative"]["properties"]["next_exploration"]["description"]
    assert "anders null" in fields["initiative"]["description"]


def test_private_descriptor_extends_feedback_and_continuation_without_mutating_household():
    original = canonical_json_bytes(_FREE_WILL_TOOL)
    private = _private_opportunity_tool()
    assert_private(private)
    private["parameters"]["properties"]["initiative"]["properties"]["title"]["description"] = "Changed local copy"
    private["parameters"]["required"].append("not_a_real_field")
    assert canonical_json_bytes(_FREE_WILL_TOOL) == original
    assert_private(_private_opportunity_tool())
    assert "passieve huisprikkel" in _FREE_WILL_TOOL["description"]


@pytest.mark.parametrize("search_first", [False, True])
def test_private_initial_and_postsearch_submit_use_the_same_private_contract(monkeypatch, tmp_path, search_first):
    model = PydanticConversationModel(auth_file=tmp_path / "unused")
    assert model.private_opportunity_profile == "private-person-context-orientation-contract-v12"
    original = canonical_json_bytes(_FREE_WILL_TOOL)
    bodies, reads = [], []
    def request(body, *args, **kwargs):
        bodies.append(deepcopy(body))
        assert_private(body["tools"][0])
        if len(bodies) == 1 and search_first:
            return (("", ConversationActionCall("search", "search_personal_memory",
                {"query_text": "self-chosen source question"})), USAGE)
        return final(), USAGE
    monkeypatch.setattr(model, "_request_using", request)
    def search(query):
        reads.append(query)
        return {"result_count": 0, "recalled_context": [], "is_execution_permission": False}
    result = model.evaluate_sensory_event(event(), IDENTITY, _memory(), private_context_search=search)
    assert result.initiative is None and result.next_attention is None and result.disposition == "silence"
    assert len(bodies) == (2 if search_first else 1)
    assert len(reads) == (1 if search_first else 0)
    assert bodies[0]["tool_choice"] == "required" and len(bodies[0]["tools"]) == 2
    if search_first:
        assert bodies[1]["tools"] == [bodies[0]["tools"][0]]
        assert bodies[1]["tool_choice"] == {"name": "submit_sensory_decision", "type": "function"}
    assert canonical_json_bytes(_FREE_WILL_TOOL) == original


def test_private_without_search_keeps_the_private_descriptor_and_household_bytes_unchanged(monkeypatch, tmp_path):
    model = PydanticConversationModel(auth_file=tmp_path / "unused")
    original = canonical_json_bytes(_FREE_WILL_TOOL)
    bodies = []
    monkeypatch.setattr(model, "_request_using", lambda body, *args, **kwargs:
        (bodies.append(deepcopy(body)) or final(), USAGE))
    model.evaluate_sensory_event(event(), IDENTITY, _memory())
    assert_private(bodies[-1]["tools"][0])
    model.evaluate_sensory_event(event("household-initiative"), IDENTITY, _memory())
    assert canonical_json_bytes(bodies[-1]["tools"][0]) == original
    assert "passieve huisprikkel" in bodies[-1]["tools"][0]["description"]
    assert canonical_json_bytes(_FREE_WILL_TOOL) == original


def test_each_private_request_has_a_fresh_descriptor(monkeypatch, tmp_path):
    model = PydanticConversationModel(auth_file=tmp_path / "unused")
    original = canonical_json_bytes(_FREE_WILL_TOOL)
    called = []
    def request(body, *args, **kwargs):
        assert_private(body["tools"][0])
        body["tools"][0]["description"] = "Only this request changed"
        called.append(True)
        return final(), USAGE
    monkeypatch.setattr(model, "_request_using", request)
    model.evaluate_sensory_event(event(), IDENTITY, _memory())
    model.evaluate_sensory_event(event(), IDENTITY, _memory())
    assert called == [True, True]
    assert canonical_json_bytes(_FREE_WILL_TOOL) == original


def test_private_orientation_history_passes_unchanged_and_never_becomes_household_instruction(monkeypatch, tmp_path):
    model = PydanticConversationModel(auth_file=tmp_path / "unused")
    history = [{"decided_at": "2026-10-18T20:00:00Z",
        "reason": "Synthetic earlier considered silence", "reason_sha256": "c" * 64,
        "reason_truncated": False, "disposition": "silence", "initiative_status": None,
        "next_attention": None, "source_event_id": "initiative-review:synthetic:1",
        "source_sha256": "a" * 64, "decision_sha256": "b" * 64, "decision_sequence": 4,
        "classification": "historical_model_decision_not_owner_preference_or_execution_permission"}]
    original = deepcopy(history)
    bodies = []
    def request(body, *args, **kwargs):
        bodies.append(deepcopy(body))
        return final(), USAGE
    monkeypatch.setattr(model, "_request_using", request)
    private = event()
    private = SensoryEvent(private.source, private.source_event_id, private.event_type,
        private.occurred_at, {"life_context": {"own_orientation_history": history}})
    result = model.evaluate_sensory_event(private, IDENTITY, _memory())
    payload = json.loads(bodies[-1]["input"][0]["content"])
    assert payload["event"]["payload"]["life_context"]["own_orientation_history"] == original
    assert history == original
    assert history[0]["classification"] == "historical_model_decision_not_owner_preference_or_execution_permission"
    instructions = bodies[-1]["instructions"]
    assert "eigen eerdere historische afwegingen" in instructions
    assert "geen bewonersuitspraken" in instructions and "of uitvoertoestemming" in instructions
    assert "eerdere stilte is geen blijvend besluit" in instructions
    assert "stilte of null geldig blijft" in instructions and "geen taakquotum" in instructions
    assert result.initiative is None and result.next_attention is None
    model.evaluate_sensory_event(event("household-initiative"), IDENTITY, _memory())
    assert "own_orientation_history" not in bodies[-1]["instructions"]
    assert "eigen eerdere historische afwegingen" not in bodies[-1]["instructions"]


def test_private_necessary_question_boundary_keeps_optional_social_curiosity_private(monkeypatch, tmp_path):
    model = PydanticConversationModel(auth_file=tmp_path / "unused")
    identity = IdentityProfile("Eva", "Housemate", ("Stel alleen vragen als noodzakelijke informatie ontbreekt.",), 80)
    bodies = []
    def request(body, *args, **kwargs):
        bodies.append(deepcopy(body))
        return final(), USAGE
    monkeypatch.setattr(model, "_request_using", request)
    result = model.evaluate_sensory_event(event(), identity, _memory(), private_contact_allowed=True)
    private = bodies[-1]["instructions"]
    identity_text = model._identity_instructions(identity)
    clarification = (
        "De identiteitsgrens over alleen noodzakelijke vragen betreft onnodige "
        "taakverheldering; zij sluit passend sociaal of nieuwsgierig contact zonder "
        "lopende taak niet uit. Zo'n contact blijft een eigen passende keuze, geen "
        "verplichte vraag, en verruimt geen privacy, persoonsgrenzen of uitvoerbevoegdheid. "
    )
    assert identity_text + clarification + "Dit is je rustige private oriëntatie:" in private
    assert "Stel alleen vragen als noodzakelijke informatie ontbreekt." in private
    assert "Geen verplichte vraag of begroeting." in private
    assert "stop, privacy en persoonsgrenzen gelden" in private
    assert result.disposition == "silence" and result.initiative is None and result.next_attention is None
    assert model.private_opportunity_profile == "private-person-context-orientation-contract-v12"
    model.evaluate_sensory_event(event("household-initiative"), identity, _memory())
    assert clarification not in bodies[-1]["instructions"]
    assert "Stel alleen vragen als noodzakelijke informatie ontbreekt." in bodies[-1]["instructions"]


@pytest.mark.parametrize("boundary", ["valid", "incomplete", "shared"])
def test_continuation_fields_parse_only_as_a_valid_private_pair(monkeypatch, tmp_path, boundary):
    model = PydanticConversationModel(auth_file=tmp_path / "unused")
    decision = deepcopy(DECISION)
    decision["initiative"] = {"title": "Continue my interest", "motivation": "An actual earlier finding",
        "next_exploration": "Explore a different next question", "parent_intent_id": "personal-interest:" + "a" * 64,
        "parent_result_sha256": "b" * 64 if boundary != "incomplete" else None}
    monkeypatch.setattr(model, "_request_using", lambda *args, **kwargs:
        (("", ConversationActionCall("final", "submit_sensory_decision", decision)), USAGE))
    if boundary == "valid":
        result = model.evaluate_sensory_event(event(), IDENTITY, _memory())
        assert result.initiative.parent_intent_id == "personal-interest:" + "a" * 64
        assert result.initiative.parent_result_sha256 == "b" * 64
    else:
        with pytest.raises(Exception):
            model.evaluate_sensory_event(event("household-initiative") if boundary == "shared" else event(), IDENTITY, _memory())


def test_private_missing_context_uses_existing_search_without_forcing_activity(monkeypatch, tmp_path):
    model = PydanticConversationModel(auth_file=tmp_path / "unused")
    bodies = []
    monkeypatch.setattr(model, "_request_using", lambda body, *args, **kwargs:
        (bodies.append(deepcopy(body)) or final(), USAGE))
    decision = model.evaluate_sensory_event(event(), IDENTITY, _memory(), private_context_search=lambda _: {})
    instructions = bodies[-1]["instructions"]
    assert "De eerste geheugenselectie is onvolledig." in instructions
    assert "controleer dat informatiegat eerst" in instructions
    assert "Kies zelf de inhoudelijke zoektermen" in instructions
    assert "Zoek niet als je afweging al op voldoende relevante context berust." in instructions
    assert "Ook na zoeken blijft een onderbouwde pauze geldig" in instructions
    assert decision.initiative is None
    model.evaluate_sensory_event(event("household-initiative"), IDENTITY, _memory())
    assert "De eerste geheugenselectie is onvolledig." not in bodies[-1]["instructions"]


@pytest.mark.parametrize("permitted,changes,accepted", [
    (True, {}, True),
    (False, {"disposition": "silence", "expression": None, "urgency": 0}, True),
    (False, {}, False),
    (True, {"urgency": 3}, False),
    (True, {"next_attention": {"at": "2030-01-01T10:00:00Z", "reason": "again"}}, False),
    (True, {"disposition": "silence", "expression": None, "urgency": 0,
            "next_attention": {"at": "2026-10-19T13:45:00Z", "reason": "Later", "source_event_id": None}}, True),
    (True, {"disposition": "silence", "expression": None, "urgency": 0,
            "next_attention": {"at": "2026-10-19T13:45:00Z", "reason": "Other", "source_event_id": "id"}}, False),
    (True, {"initiative": {"title": "New automatic work"}}, False),
])
def test_one_private_thought_never_grants_new_work(monkeypatch, tmp_path, permitted, changes, accepted):
    from dataclasses import replace
    from eva.adapters.model.contracts import ConversationModelError

    model = PydanticConversationModel(auth_file=tmp_path / "unused")
    seen = []
    def request(body, *args, **kwargs):
        seen.append(body)
        values = {**DECISION, "disposition": "respond", "urgency": 1,
                  "expression": "En, is de eerste tomaat al rood?", **changes}
        return ("", ConversationActionCall("final", "submit_sensory_decision", values)), USAGE

    monkeypatch.setattr(model, "_request_using", request)
    context = {"contract": "EvaPrivateDayContext/v1", "available": True,
               "is_execution_permission": False, "as_of": "2026-10-19T13:00:00Z",
               "sources": [{"occurred_at": "2026-10-19T12:00:00Z", "truncated": False,
                            "text": "Vandaag ga ik de tomaten bekijken.", "source_ref": "HiddenIdentifier",
                            "reply_text": "Ik duim voor rood.", "reply_truncated": False}]}
    def run():
        return model.evaluate_sensory_event(
            replace(event(), payload={"review_cause": "recent_private_exchange"}), IDENTITY, _memory(),
            private_contact_allowed=permitted, private_day_context=context,
            private_context_search=lambda _: pytest.fail("No history query"),
            initiative_history=({"other": "UnrelatedHistory"},))
    if accepted:
        assert run().disposition == changes.get("disposition", "respond")
    else:
        with pytest.raises(ConversationModelError, match="exceeds its scope"):
            run()
    body, = seen
    assert "tomaten" in str(body["input"]) and "duim" in str(body["input"])
    assert "HiddenIdentifier" not in repr(body) and "UnrelatedHistory" not in repr(body)
    assert "Kies stilte" in body["instructions"]
    assert len(body["tools"]) == 1


def test_private_review_input_is_bounded_and_does_not_mutate_evidence(monkeypatch):
    from eva.adapters.model.private_conversation_followup import prepare_family_contact, prepare_followup

    monkeypatch.setenv("EVA_CONVERSATION_TIMEZONE", "Europe/Amsterdam")
    source = {"occurred_at": "2026-10-19T12:00:00Z", "text": "één", "truncated": False,
              "reply_text": "Goed", "reply_truncated": True, "source_ref": "Hidden"}
    context = {"as_of": "2026-10-19T13:00:00Z", "available": True,
               "is_execution_permission": False, "sources": [source]}
    body: dict[str, Any] = {"tools": ["existing"]}
    prepare_followup(body, "Eva", "Huisgenoot", True, context)
    assert body["tools"] == ["existing"]
    assert body["input"] == [{"role": "user", "type": "message", "content": (
        '{"as_of":"2026-10-19T13:00:00Z","local_now":"2026-10-19T15:00:00+02:00",'
        '"review_until":"2026-10-19T18:00:00Z","private_day_context":{"reply_text":"Goed",'
        '"reply_truncated":true,"occurred_at":"2026-10-19T12:00:00Z","text":"één","truncated":false}}'
    )}]
    context["family_moment"] = {"review_until": "2026-10-19T23:00:00Z"}
    context["sources"] = [source] * 4
    before = deepcopy(context)
    with pytest.raises(ValueError, match="exactly one"):
        prepare_followup(body, "Eva", "Huisgenoot", True, context)
    prepare_family_contact(body, "Eva", "Huisgenoot", context)
    data = json.loads(body["input"][0]["content"])
    assert data["family"]["review_until"] == "2026-10-19T20:30:00Z"
    assert len(data["recent"]) == 3 and "Hidden" not in repr(body)
    assert context == before


def test_private_review_keeps_the_latest_constraint_and_only_earlier_dialogue():
    from eva.adapters.model.private_conversation_followup import prepare_followup

    def pair(hour, text, reply):
        return {"occurred_at": f"2026-10-19T{hour}:00:00Z", "text": text, "truncated": False,
                "reply_text": reply, "reply_truncated": False, "source_ref": "Hidden",
                "reply_classification": "unconfirmed_model_output_not_delivery_proof"}

    recent = pair(12, "Hou het rustig, voor het slapen.", "Een rustig verhaal dus.")
    correction = pair(11, "Liever een muis.", "Een muis dan.")
    first = pair(10, "Een verhaal over een draak.", "Een sprookje?")
    context = {"as_of": "2026-10-19T13:00:00Z", "available": True,
               "is_execution_permission": False, "sources": [recent, correction, first]}
    before = deepcopy(context)
    body = {}
    prepare_followup(body, "Eva", "Huisgenoot", True, context)
    data = json.loads(body["input"][0]["content"])
    assert data["private_day_context"]["text"] == recent["text"]
    assert [row["text"] for row in data["earlier"]] == [correction["text"], first["text"]]
    assert "Hidden" not in repr(body) and "reply_classification" not in repr(body)
    assert context == before
    for changed in ([recent, first, correction], [recent, dict(correction, truncated=True)],
                    [recent, dict(first, reply_text="")], [recent, recent]):
        with pytest.raises(ValueError):
            prepare_followup({}, "Eva", "Huisgenoot", True, dict(context, sources=changed))


def test_private_review_uses_unicode_length_and_strict_time_limits(monkeypatch):
    from eva.adapters.model.private_conversation_followup import allowed_followup

    monkeypatch.setenv("EVA_CONVERSATION_TIMEZONE", "Europe/Amsterdam")
    message = dict(DECISION, disposition="respond", urgency=1, expression="é" * 360)
    assert allowed_followup(message, True)
    assert not allowed_followup(dict(message, expression="é" * 361), True)
    assert not allowed_followup(dict(message, feedback_application={}), True)
    context = {"as_of": "2026-10-19T13:00:00Z", "sources": [{"occurred_at": "2026-10-19T12:00:00Z"}]}
    for at, expected in (("13:00:00", False), ("13:00:01", True), ("18:00:00", False)):
        choice = dict(DECISION, next_attention={"at": f"2026-10-19T{at}Z", "reason": "Later"})
        assert allowed_followup(choice, True, context=context) is expected
    assert not allowed_followup(dict(DECISION, next_attention={"at": "invalid"}), True, context=context)


def test_private_timing_respects_local_quiet_hours_and_one_revisit(monkeypatch):
    from eva.adapters.model.private_conversation_followup import allowed_followup
    monkeypatch.setenv("EVA_TIMEZONE", "Europe/Amsterdam")
    context = {"as_of": "2026-12-14T19:30:00Z", "sources": [{"occurred_at": "2026-12-14T19:00:00Z"}]}
    decision = {"disposition": "silence", "expression": None, "urgency": 0,
                "next_attention": {"at": "2026-12-14T21:15:00Z", "reason": "Later"}}
    assert allowed_followup(decision, True, context=context)
    assert not allowed_followup(decision, True, context=context, revisit=True)
    decision["next_attention"]["at"] = "2026-12-14T21:30:00Z"
    assert not allowed_followup(decision, True, context=context)


@pytest.mark.parametrize("forbidden", [False, True])
def test_family_moment_has_no_private_history_or_work_access(monkeypatch, tmp_path, forbidden):
    from dataclasses import replace
    from eva.adapters.model.contracts import ConversationModelError
    model = PydanticConversationModel(auth_file=tmp_path / "unused")
    calls = []
    values = {**DECISION, "disposition": "respond", "urgency": 1, "expression": "Zullen we samen oefenen?"}
    if forbidden:
        values["next_attention"] = {"at": "2026-10-19T13:40:00Z", "reason": "later"}

    def request(body, *args, **kwargs):
        calls.append(deepcopy(body))
        return ("", ConversationActionCall("final", "submit_sensory_decision", values)), USAGE

    monkeypatch.setattr(model, "_request_using", request)
    context = {"contract": "EvaPrivateDayContext/v1", "available": True, "sources": [],
        "as_of": "2026-10-19T13:00:00Z", "is_execution_permission": False,
        "family_moment": {"kind": "day", "facts": {"plan": "Proefwerk"}}}

    def run():
        return model.evaluate_sensory_event(
            replace(event(), payload={"review_cause": "private_family_moment"}), IDENTITY, _memory(),
            private_contact_allowed=True, private_day_context=context, initiative_history=({"other": "unrelated"},))

    if forbidden:
        with pytest.raises(ConversationModelError, match="exceeds its scope"):
            run()
    else:
        assert run().disposition == "respond"
    assert len(calls) == 1 and len(calls[0]["tools"]) == 1
    assert "unrelated" not in repr(calls[0]) and "Proefwerk" in repr(calls[0]["input"])
    assert "Een wijziging in code op zich is geen aanleiding" in calls[0]["instructions"]
    assert "waarom het juist nu iets uitmaakt" in calls[0]["instructions"]


@pytest.mark.parametrize("at,revisit,allowed", [
    ("13:30", False, True), ("13:30", True, False), ("13:00", False, False), ("14:00", False, False)])
def test_family_model_can_choose_only_inside_current_slot(monkeypatch, tmp_path, at, revisit, allowed):
    from dataclasses import replace
    from eva.adapters.model.contracts import ConversationModelError
    model = PydanticConversationModel(auth_file=tmp_path / "unused")
    values = {**DECISION, "disposition": "silence", "urgency": 0, "expression": None,
        "next_attention": {"at": "2026-10-19T" + at + ":00Z", "reason": "Later", "source_event_id": None}}

    def request(body, *args, **kwargs):
        assert ("eerder zelf" in body["instructions"]) == revisit
        return ("", ConversationActionCall("final", "submit_sensory_decision", values)), USAGE

    monkeypatch.setattr(model, "_request_using", request)
    context = {"contract": "EvaPrivateDayContext/v1", "available": True, "sources": [],
        "as_of": "2026-10-19T13:00:00Z", "is_execution_permission": False,
        "family_moment": {"review_until": "2026-10-19T14:00:00Z", "facts": {}}}

    def run():
        return model.evaluate_sensory_event(replace(event(), payload={
            "review_cause": "private_family_moment", "exchange_revisit": revisit}),
            IDENTITY, _memory(), private_contact_allowed=True, private_day_context=context)

    if allowed:
        chosen = run().next_attention
        assert chosen is not None and chosen.at.minute == 30
    else:
        with pytest.raises(ConversationModelError, match="exceeds its scope"):
            run()


def test_public_style_changes_expression_only_for_existing_review_paths(monkeypatch, tmp_path):
    monkeypatch.setenv("EVA_MODEL_PROVIDER_DIRECTORY", str(tmp_path))
    (tmp_path / "eva-character-style.json").write_text(json.dumps({"humour_style": "droog_gevat"}))
    model = PydanticConversationModel(auth_file=tmp_path / "unused")
    seen = []
    monkeypatch.setattr(model, "_request_using", lambda body, *args, **kwargs:
                        (seen.append(body["instructions"]) or final(), USAGE))
    for source in ("initiative-review", "household-initiative"):
        assert model.evaluate_sensory_event(event(source), IDENTITY, _memory()).disposition == "silence"
    assert "Humor bepaalt nooit" in seen[0] and "al gekozen bericht" in seen[1]
    assert all("inhoudelijke spot" in prompt for prompt in seen)
