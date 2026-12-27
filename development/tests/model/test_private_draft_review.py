"""Only the two draft-only decisions get a reduced private review."""
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
import json

import pytest

from eva.adapters.model import private_draft_review as draft
from eva.adapters.model.contracts import ConversationModelError
from eva.adapters.model.pydantic_conversation import PydanticConversationModel, _input_tokenizer
from eva.application.conversation import ConversationActionCall, ConversationModelUsage, IdentityProfile
from eva.application.sensory import SensoryEvent
from tests.model.test_conversation_model import _memory


def run(monkeypatch, mode, *, contact=False, extra=None, choice=None, changed=False, omitted=None, search=None):
    bodies = []
    model = PydanticConversationModel(auth_file=Path("unused"))
    history = tuple({"intent_id": f"plan-{i}", "title": f"Ordered {i}", "phase": "initiative_completed",
        "question": "Een eerdere uitwerking. " * 34,
        "recorded_result": {"content": f"Result {i}", "content_sha256": str(i) * 64}}
        for i in range(16)) + (
        {"intent_id": "prior", "phase": "completed", "question": "Niet herhalen", "followup_stopped": True},
        {"intent_id": "owner", "phase": "completed", "question": "Eerste vraag", "owner_feedback": "Later"},
        {"kind": "private_contact", "expression": "Eerder contact", "question": "Eerder contact"},
    )
    trigger = {"work_id": "work-1", "spec_sha256": "a"*64, "result_sha256": "b"*64}
    output = {"text": "Restant", "output_sha256": "1"*64, "truncated": True, "semantic_verification": False}
    outcomes = () if mode == "prepare" else ({**trigger, "reported_output": output,
        "work_outcome": {"state": "verified"}, "source_question": {"text": "Welke maat?"},
        "verified_reads": [], "unavailable_reads": [],
        "coverage": {"context_truncated": False, "more_reads_omitted": False, **(omitted or {})}},)
    payload: dict[str, Any] = {"life_context": {"observations": ["Unrelated"] * 100, "ordinary_work": {"available": False}},
        "private_capability_context": {"contract": "PrivateCapabilityContext/v1",
            "source_mandate_sha256": "f"*64, "is_execution_permission": False, "capabilities": [
                {"name": "save_private_draft", "routes": ["digital_work"]}]}}
    if mode == "prepare":
        payload.update(review_cause="private_draft_opportunity", private_draft_source={"mandate_sha256": "f"*64})
    else:
        payload.update(native_completion_source=dict(trigger, spec_sha256="c"*64) if changed else trigger)
    payload.update(extra or {})
    event = SensoryEvent("initiative-review", "draft", "private_opportunity_review",
                         datetime(2026, 12, 1, 13, tzinfo=UTC), payload)
    def request(body, *args, **kwargs):
        bodies.append(body)
        values = {"disposition": "silence", "expression": None, "urgency": 0, "reason": "Geen aanleiding"}
        values.update(choice or {})
        return (("", ConversationActionCall("decision", "submit_sensory_decision", values)),
            ConversationModelUsage.measured(model_attempts=1, tool_calls=1, input_tokens=100, output_tokens=20))
    monkeypatch.setattr(model, "_request_using", request)
    result = model.evaluate_sensory_event(event, IdentityProfile("Eva", "Housemate", ("Honest",), 80),
        _memory(), initiative_history=history, initiative_source_outcomes=outcomes,
        private_contact_allowed=contact, private_context_search=search)
    assert result.usage and result.usage.input_tokens == 100
    assert history[0]["question"] and len(payload["life_context"]["observations"]) == 100
    return bodies[0]


@pytest.mark.parametrize("mode", ["prepare", "result"])
def test_scoped_decision_keeps_proof_and_rejects_unrelated_history(monkeypatch, mode):
    with monkeypatch.context() as old:
        old.setattr(draft, "prepare_draft_review", lambda *_: None)
        baseline = run(old, mode)
    current = run(monkeypatch, mode)
    view = json.loads(current["input"][0]["content"])
    assert "Unrelated" not in str(view)
    assert view["event"]["payload"]["life_context"]["ordinary_work"] == {"available": False}
    history = view["prior_private_initiatives"]
    assert history[-3]["followup_stopped"] and history[-3]["question"] == "Niet herhalen"
    assert history[-2]["owner_feedback"] == "Later" and history[-1]["expression"] == "Eerder contact"
    assert history[1]["recorded_result"]["content"] == "Result 1"
    if mode == "result":
        assert "recorded_result" not in history[0] and history[0]["partial"]
        assert view["native_source_outcomes"] == json.loads(baseline["input"][0]["content"])["native_source_outcomes"]
    else:
        assert history[0]["question"] and history[0]["recorded_result"]["content"] == "Result 0"
    assert current["prompt_cache_key"] == baseline["prompt_cache_key"]
    assert current["tools"] == baseline["tools"]
    def size(body):
        return len(_input_tokenizer().encode_ordinary(json.dumps(body, separators=(",", ":"), ensure_ascii=False)))
    before, after = size(baseline), size(current)
    print(mode, before, after)
    assert after < before - 1500


@pytest.mark.parametrize("changed, extra", [(True, {}), (False, {"feedback_source": {}}),
    (False, {"attention_origin": {}}), (False, {"private_capability_context": {}})])
def test_other_reviews_keep_their_own_context(monkeypatch, changed, extra):
    body = run(monkeypatch, "result", extra=extra, changed=changed)
    assert "Unrelated" in body["input"][0]["content"]


def test_new_work_timer_and_unapproved_contact_are_rejected(monkeypatch):
    expression = {"disposition": "respond", "expression": "De kleine maat.", "urgency": 1}
    for mode, choice in [("prepare", expression), ("result", expression),
                         ("prepare", {"next_attention": {}}), ("result", {"initiative": {}})]:
        with pytest.raises(ConversationModelError, match="draft review exceeds"):
            run(monkeypatch, mode, choice=choice)
    run(monkeypatch, "result", choice=expression, contact=True)


@pytest.mark.parametrize("flag", ["context_truncated", "more_reads_omitted"])
def test_missing_evidence_still_uses_full_review(monkeypatch, flag):
    body = run(monkeypatch, "result", omitted={flag: True}, search=lambda _: {})
    assert "Unrelated" in body["input"][0]["content"]
    assert len(body["tools"]) == 2


@pytest.mark.parametrize("mode", ["prepare", "result"])
def test_draft_does_not_offer_a_second_search_or_new_goals(monkeypatch, mode):
    body = run(monkeypatch, mode, search=lambda _: pytest.fail("unexpected second search"))
    assert [tool["name"] for tool in body["tools"]] == ["submit_sensory_decision"]
    assert "search_personal_memory" not in body["instructions"]
    assert "positive niet hinderlijk" in body["instructions"]
