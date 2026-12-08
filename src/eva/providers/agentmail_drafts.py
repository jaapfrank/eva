"""Model-facing draft and separately approved AgentMail submission."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any
from uuid import NAMESPACE_URL, UUID, uuid5

from eva.adapters.connectors.agentmail import AgentMailConfig
from eva.adapters.connectors.agentmail_send import AgentMailSendAdapter, AgentMailSubmissionUncertain, OutboundEmail
from eva.adapters.postgres.agentmail_drafts import PostgresAgentMailDrafts
from eva.application.conversation import (
    ConversationActionCall, ConversationActionReceipt, ConversationConflict,
    ConversationToolDescriptor, ConversationTurn,
)
from eva.application.private_voice_effects import require_current_private_voice_effect
from eva.contracts.canonical_json import canonical_sha256


DRAFT_ACTION = "prepare_eva_email"
MAIL_REVIEW_PATH = "/internal/v1/dashboard/conversation#eva-email-review-"
DRAFT_DESCRIPTOR = ConversationToolDescriptor(
    DRAFT_ACTION,
    "Maak bij een expliciet verzoek om e-mail van Eva een concept. Deze tool verzendt niets. "
    "Gebruik nooit persoonlijke SMTP voor ‘mail mij’; de eigenaar kiest het exacte Aan-adres in de Cockpit.",
    {"type": "object", "additionalProperties": False,
     "properties": {"subject": {"type": "string", "maxLength": 200},
                    "text": {"type": "string", "maxLength": 8000},
                    "request_quote": {"type": "string", "description": "Letterlijk citaat uit de huidige opdracht."}},
     "required": ["subject", "text", "request_quote"]},
    "Meld dat er een concept klaarstaat en nog niets is verstuurd. "
    "Geef de exacte eigenaarspagina uit review_path; laat de eigenaar Van, Aan, onderwerp en tekst zien "
    "en in de Cockpit bevestigen. Zeg niet dat een mondeling ja de mail verstuurt.",
)


def sender_binding(config: AgentMailConfig) -> str:
    return canonical_sha256({"inbox": config.inbox_id, "endpoint": config.base_url,
                             "credential": canonical_sha256(config.api_key)})


class AgentMailDraftConversation:
    action_names = (DRAFT_ACTION,)

    def __init__(self, ledger: PostgresAgentMailDrafts, config: AgentMailConfig,
                 authorize_turn: Callable[[ConversationTurn], None]) -> None:
        self.ledger = ledger
        self.config = config
        self.authorize_turn = authorize_turn

    def _authorize(self, turn: ConversationTurn) -> None:
        if turn.observation_binding is not None or not turn.conversation_id.startswith(("voice:", "dashboard:")):
            raise ConversationConflict("Only verified owner chat can prepare an e-mail")
        self.authorize_turn(turn)
        if turn.conversation_id.startswith("voice:"):
            require_current_private_voice_effect(turn)

    def available_for(self, turn: ConversationTurn) -> bool:
        try:
            self._authorize(turn)
        except ConversationConflict:
            return False
        return True

    def pending(self, turn: ConversationTurn) -> None:
        return None

    @staticmethod
    def contact_reply_allowed(turn: ConversationTurn, receipt: ConversationActionReceipt) -> bool:
        return receipt.call.name == DRAFT_ACTION and receipt.output.get("status") == "draft_ready"

    def execute(self, turn: ConversationTurn, call: ConversationActionCall) -> ConversationActionReceipt:
        self._authorize(turn)
        args = call.arguments
        quote, subject, text = (args.get(k) for k in ("request_quote", "subject", "text"))
        if (call.name != DRAFT_ACTION or set(args) != {"request_quote", "subject", "text"}
                or not isinstance(quote, str) or not quote.strip() or quote not in turn.text
                or not isinstance(subject, str) or not isinstance(text, str)):
            raise ConversationConflict("Invalid e-mail draft or missing current request")
        # No model-selected recipient. Validate the text before any storage using a
        # placeholder that is never persisted, displayed or submitted.
        try:
            message = OutboundEmail("placeholder@example.invalid", subject, text)
        except ValueError:
            raise ConversationConflict("Invalid e-mail draft content") from None
        turn_hash = canonical_sha256([turn.tenant_id, turn.installation_id,
                                      turn.principal_id, turn.conversation_id, turn.message_id])
        row = self.ledger.stage(
            draft_id=uuid5(NAMESPACE_URL, "eva-agentmail-draft:"+turn_hash), turn_sha256=turn_hash,
            sender=self.config.inbox_id, binding_sha256=sender_binding(self.config),
            subject=message.subject, body_text=message.text,
        )
        return ConversationActionReceipt(call, {
            "status": "draft_ready" if row["state"] == "draft" else "draft_not_open",
            "sent": False,
            "review_path": MAIL_REVIEW_PATH + str(row["draft_id"]),
        })


class OwnerAgentMailReview:
    """No model tool exposes this service. The browser approval route owns it."""

    def __init__(self, ledger: PostgresAgentMailDrafts, config: AgentMailConfig) -> None:
        self.ledger = ledger
        self.adapter = AgentMailSendAdapter(config)
        self.binding = sender_binding(config)

    def latest(self) -> dict[str, Any]:
        draft_id = self.ledger.latest(self.binding)
        return self.status(draft_id) if draft_id else {"state": "unavailable"}

    def status(self, draft_id: UUID) -> dict[str, Any]:
        row = self.ledger.current(draft_id)
        if not row or row["binding_sha256"] != self.binding:
            return {"state": "unavailable"}
        view = {"state": row["state"], "draft_id": str(draft_id)}
        if row["state"] == "draft":
            view.update(sender=row["sender"], recipient=row["recipient"], subject=row["subject"],
                        text=row["body_text"], review_id=str(row["review_id"]) if row["review_id"] else None)
        elif row["state"] == "accepted":
            view["message_id"] = row["provider_message_id"]
        return view

    def select_recipient(self, draft_id: UUID, recipient: str) -> dict[str, Any]:
        OutboundEmail(recipient, "Validation", "Validation")
        if self.ledger.select_recipient(draft_id, recipient, self.binding) is None:
            return {"state": "unavailable"}
        return self.status(draft_id)

    def approve(self, draft_id: UUID, review_id: UUID) -> dict[str, Any]:
        row = self.ledger.claim(draft_id, review_id, self.binding)
        if row is None:
            return self.status(draft_id)  # double-click never claims again
        message = OutboundEmail(row["recipient"], row["subject"], row["body_text"])
        try:
            receipt = self.adapter.submit(message, draft_id)
        except AgentMailSubmissionUncertain:
            self.ledger.finish(draft_id, None)
        else:
            self.ledger.finish(draft_id, receipt.message_id)
        return self.status(draft_id)

    def cancel(self, draft_id: UUID, review_id: UUID | None) -> dict[str, Any]:
        self.ledger.cancel(draft_id, review_id)
        return self.status(draft_id)
