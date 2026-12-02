"""Real turn API boundary preserves the user's words and reply reference."""

from __future__ import annotations

from typing import Any

from fastapi.testclient import TestClient
import pytest

from eva.adapters.api.app import create_app
from eva.application.conversation import (
    ConversationTurn,
    GroundedReply,
    publish_conversation_text,
)


class _Runtime:
    def __init__(self) -> None:
        self.turns: list[ConversationTurn] = []

    def admit_turn_audience(self, turn: ConversationTurn) -> None:
        return None

    def respond(self, turn: ConversationTurn, recent_messages=()):  # type: ignore[no-untyped-def]
        _ = recent_messages
        self.turns.append(turn)
        text = "Veilig antwoord."
        publish_conversation_text(text, tools_disabled=True, final_answer=True)
        return GroundedReply(
            turn.conversation_id,
            turn.message_id,
            text,
            (),
            turn.occurred_at,
            "test-model",
        )

    def after_response(self, turn: ConversationTurn, reply: GroundedReply) -> None:
        _ = (turn, reply)


def _turn_payload(*, message_id: int = 20) -> dict[str, Any]:
    return {
        "audience": {
            "audience_id": "person:telegram:7",
            "kind": "private_person",
            "principal_id": "telegram:7",
        },
        "conversation_id": "telegram:7",
        "installation_id": "home",
        "message_id": f"telegram:7:{message_id}",
        "occurred_at": "2026-08-28T10:00:00Z",
        "principal_id": "telegram:7",
        "tenant_id": "family",
        "text": "Dit is je laatste bericht!",
    }


@pytest.mark.parametrize("streaming", [False, True])
def test_private_reply_context_reaches_the_turn_without_becoming_user_text(streaming: bool) -> None:
    runtime = _Runtime()
    payload = _turn_payload(message_id=20)
    payload["reply_context"] = {
        "source_ref": "telegram:7:9",
        "text": "PHP disclosure timeline",
        "occurred_at": "2026-08-27T10:00:00Z",
    }
    response = TestClient(create_app(runtime)).post(  # type: ignore[arg-type]
        "/internal/v1/turns/respond",
        json=payload,
        headers={"accept": "application/x-ndjson"} if streaming else {},
    )
    assert response.status_code == 200
    assert runtime.turns[-1].text == payload["text"]
    assert runtime.turns[-1].reply_context is not None
    assert runtime.turns[-1].reply_context.text == "PHP disclosure timeline"
    assert "PHP disclosure timeline" in runtime.turns[-1].grounded_text


@pytest.mark.parametrize("source", ["telegram:8:9", "telegram:7:20"])
def test_inconsistent_private_reply_reference_is_rejected(source: str) -> None:
    payload = _turn_payload(message_id=20)
    payload["reply_context"] = {
        "source_ref": source,
        "text": "Quoted data",
        "occurred_at": "2026-08-27T10:00:00Z",
    }
    assert (
        TestClient(create_app(_Runtime())).post(  # type: ignore[arg-type]
            "/internal/v1/turns/respond",
            json=payload,
        ).status_code
        == 422
    )
