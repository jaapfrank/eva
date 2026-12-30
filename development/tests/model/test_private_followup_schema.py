"""Private contact uses the ordinary decision contract with impossible branches fixed to null."""
from dataclasses import replace

import pytest

from eva.adapters.model.pydantic_conversation import (
    PydanticConversationModel, _input_tokenizer, _private_opportunity_tool,
)
from eva.contracts.canonical_json import canonical_json_bytes
from tests.model.test_private_opportunity_contract import IDENTITY, USAGE, event, final
from tests.model.test_pydantic_conversation_model import _memory, _runtime_budget


@pytest.mark.parametrize("family,contact,revisit,deadline,timing", [
    (False, True, False, False, True),
    (False, False, False, False, False),
    (False, True, True, False, False),
    (True, True, False, True, True),
    (True, True, False, False, False),
    (True, True, True, True, False),
])
def test_followup_presents_only_permitted_decision_fields(
    monkeypatch, tmp_path, family, contact, revisit, deadline, timing,
):
    monkeypatch.delenv("EVA_MODEL_PROVIDER_DIRECTORY", raising=False)
    monkeypatch.setenv("EVA_TIMEZONE", "UTC")
    model = PydanticConversationModel(auth_file=tmp_path / "unused", resource_budget=_runtime_budget())
    full = _private_opportunity_tool()
    seen = []

    def request(body, *args, **kwargs):
        assert kwargs == {"autonomous": True, "include_usage": True}
        model._admit_request(body, autonomous=True)
        seen.append(body)
        return final(), USAGE

    monkeypatch.setattr(model, "_request_using", request)
    moment = {"review_until": "2026-10-19T14:00:00Z"} if deadline else {}
    context = {
        "contract": "EvaPrivateDayContext/v1", "available": True, "is_execution_permission": False,
        "as_of": "2026-10-19T13:00:00Z", "sources": [{
            "occurred_at": "2026-10-19T12:00:00Z", "truncated": False, "text": "Test.",
            "reply_text": "Antwoord.", "reply_truncated": False,
        }],
        **({"family_moment": moment} if family else {}),
    }
    cause = "private_family_moment" if family else "recent_private_exchange"
    model.evaluate_sensory_event(
        replace(event(), payload={"review_cause": cause, "exchange_revisit": revisit}),
        IDENTITY, _memory(), private_day_context=context, private_contact_allowed=contact,
    )
    body, = seen
    tool, = body["tools"]
    assert full == _private_opportunity_tool()
    assert tool["name"] == full["name"] == body["tool_choice"]["name"]
    assert tool["strict"] is True and tool["parameters"]["additionalProperties"] is False
    fields = tool["parameters"]["properties"]
    assert set(fields) == set(tool["parameters"]["required"]) == set(full["parameters"]["required"])
    assert fields["initiative"] == fields["feedback_application"] == {"type": "null"}
    if timing:
        attention = fields["next_attention"]
        assert attention["properties"]["source_event_id"] == {"type": "null"}
        assert set(attention["required"]) == {"at", "reason", "source_event_id"}
        assert "review_until" in body["input"][0]["content"]
    else:
        assert fields["next_attention"] == {"type": "null"}
    tokens = _input_tokenizer().encode_ordinary
    assert len(tokens(canonical_json_bytes([tool]).decode())) < 400
