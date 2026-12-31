"""Follow-up decisions operate on current evidence, never a cached permission."""
from copy import deepcopy
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from eva.adapters.model.private_conversation_followup import (
    allowed_followup, prepare_family_contact, prepare_followup,
)
from eva.application import outcome_learning
from eva.application.conversation import ConversationActionCall, ConversationActionReceipt, ConversationModelResult
from eva.application.tool_followthrough import ToolReview


def test_a_verified_read_is_checked_once_before_draft_assessment(monkeypatch):
    checks = Mock(return_value=())
    monkeypatch.setattr(outcome_learning, "receipt_failures", checks)
    read = ConversationActionReceipt(
        ConversationActionCall("office", "read_status", {}),
        {"status": "verified", "operation_kind": "read"})
    review = ToolReview(False, check_changes=True)
    assert review.instructions(read, [read]) == ()
    assert review.read_context and not review.failed_change
    checks.assert_called_once_with(read)


def test_reconsideration_intersects_original_and_current_authority_and_stops():
    review = ToolReview(True)
    available = ("start_digital_work", "start_background_research")
    draft = ConversationModelResult("Ik ga ermee aan de slag.", "fixture")
    assert review.assess(draft, None, [], available, published=0) is None
    current = SimpleNamespace(available_action_names=lambda _: ("start_delegated_work", available[1]))
    assert review.revalidated(available, None, current, object()) == (available[1],)
    assert not review.revalidated(available, (available[0] + "_revoked",), current, object())
    assert review.assess(draft, None, [], available, published=0).text == (
        "Ik heb voor dit bericht geen opdracht gestart.")


@pytest.mark.parametrize("family", [False, True])
def test_same_window_for_disclosure_and_next_attention(monkeypatch, family):
    monkeypatch.setenv("EVA_CONVERSATION_TIMEZONE", "Europe/Amsterdam")
    source = {"occurred_at": "2026-12-14T19:00:00Z", "text": "Vandaag", "truncated": False,
              "reply_text": "Goed.", "reply_partial": False, "reply_truncated": False,
              "document_id": "unrelated-private-source"}
    context = {"as_of": "2026-12-14T19:30:00Z", "available": True, "sources": [source],
               "is_execution_permission": False}
    if family:
        context["family_moment"] = {"review_until": "2026-12-15T00:00:00Z", "asked_later": True}
    original, body = deepcopy(context), {}
    if family:
        prepare_family_contact(body, "Eva", "", context)
    else:
        prepare_followup(body, "Eva", "", True, context)
    assert context == original
    assert "unrelated-private-source" not in str(body)
    request = json.loads(body["input"][0]["content"])
    assert request.get("family", request)["review_until"] == "2026-12-14T21:30:00Z"
    decision = {"disposition": "silence", "expression": None, "urgency": 0}
    for clock, allowed in (("19:30:00", False), ("21:29:59", True), ("21:30:00", False)):
        choice = {"at": f"2026-12-14T{clock}Z", "reason": "Later"}
        answer = dict(decision, next_attention=choice)
        assert allowed_followup(answer, True, context=context) is allowed
        assert not allowed_followup(answer, False, context=context)
        assert not allowed_followup(answer, True, context=context, revisit=True)
