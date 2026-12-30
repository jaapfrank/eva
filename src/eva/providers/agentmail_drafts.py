"""Model-facing draft and separately approved AgentMail submission."""

from __future__ import annotations

from eva.application.task_runtime import engine

from collections.abc import Callable
from datetime import datetime, timezone  # noqa: F401 - native review
from typing import Any
from uuid import UUID

from eva.adapters.connectors.agentmail import AgentMailConfig
from eva.adapters.connectors.agentmail_send import AgentMailRejected, AgentMailSendAdapter, AgentMailSubmissionUncertain  # noqa: F401 - native review
from eva.adapters.postgres.agentmail_drafts import PostgresAgentMailDrafts
from eva.application.conversation import (
    ConversationActionCall, ConversationActionReceipt, ConversationConflict,
    ConversationToolDescriptor, ConversationTurn,
)
from eva.application.private_voice_effects import require_current_private_voice_effect
from eva.contracts.canonical_json import canonical_sha256
from eva.providers.agentmail_content import (
    Draft, recheck_source, requested_options, verified_reply_source,  # noqa: F401 - native review
)


DRAFT_ACTION = "prepare_eva_email"
MAIL_REVIEW_PATH = "/internal/v1/dashboard/conversation#eva-email-review-"
DRAFT_DESCRIPTOR = ConversationToolDescriptor(
    DRAFT_ACTION,
    "Maak bij een expliciet verzoek om e-mail van Eva een concept. Deze tool verzendt niets. "
    "Geen persoonlijke SMTP. De eigenaar kiest en bevestigt één adres in de Cockpit. "
    "Alleen op uitdrukkelijk verzoek om te antwoorden op een bericht aan Eva, lees dat bericht "
    "met read_email_message en kies direct daarna reply_to_read_message=true voor alleen de afzender. "
    "Anders false. Voeg uitsluitend gevraagde tekstbestanden toe. Standaard attachments=[].",
    {"type": "object", "additionalProperties": False,
     "properties": {"subject": {"type": "string", "maxLength": 200},
                    "text": {"type": "string", "maxLength": 8000},
                    "request_quote": {"type": "string", "description":
                        "Letterlijk citaat uit de huidige opdracht inclusief verzoek om antwoord of bijlage."},
                    "reply_to_read_message": {"type": "boolean"},
                    "attachments": {"type": "array", "maxItems": 5, "items": {
                        "type": "object", "additionalProperties": False,
                        "properties": {"filename": {"type": "string", "maxLength": 120,
                                                   "description": "Naam met .txt of .md, zonder pad."},
                                       "text": {"type": "string", "maxLength": 16000}},
                        "required": ["filename", "text"]}}},
     "required": ["subject", "text", "request_quote", "reply_to_read_message", "attachments"]},
    "Meld dat er een concept klaarstaat en nog niets is verstuurd. "
    "Geef de exacte eigenaarspagina uit review_path; laat de eigenaar Van, Aan, onderwerp en tekst zien "
    "en in de Cockpit bevestigen. Zeg niet dat een mondeling ja de mail verstuurt.",
)


def sender_binding(config: AgentMailConfig) -> str:
    return canonical_sha256({"inbox": config.inbox_id, "endpoint": config.base_url,
                             "credential": canonical_sha256(config.api_key)})


class AgentMailDraftConversation:
    action_names = (DRAFT_ACTION,)
    supports_indexed_steps = True

    def __init__(self, ledger: PostgresAgentMailDrafts, config: AgentMailConfig,
                 authorize_turn: Callable[[ConversationTurn], None], *, read_receipt=None) -> None:
        self.read_receipt = read_receipt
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

    def pending(self, turn: ConversationTurn, *, step_index=0) -> None:
        return None

    @staticmethod
    def contact_reply_allowed(turn: ConversationTurn, receipt: ConversationActionReceipt) -> bool:
        return receipt.call.name == DRAFT_ACTION and receipt.output.get("status") == "draft_ready"

    def execute(self, turn: ConversationTurn, call: ConversationActionCall, *,
                step_index: int = 0) -> ConversationActionReceipt:
        return engine().draft_create(globals(), self, turn, call, step_index)


class OwnerAgentMailReview:
    """No model tool exposes this service. The browser approval route owns it."""

    def __init__(self, ledger: PostgresAgentMailDrafts, config: AgentMailConfig) -> None:
        self.ledger = ledger
        self.config = config
        self.adapter = AgentMailSendAdapter(config)
        self.binding = sender_binding(config)

    def latest(self) -> dict[str, Any]:
        draft_id = self.ledger.latest(self.binding)
        return self.status(draft_id) if draft_id else {"state": "unavailable"}

    def status(self, draft_id: UUID) -> dict[str, Any]:
        row = self.ledger.current(draft_id)
        return engine().draft_status(row, draft_id, self.binding, Draft)

    def select_recipient(self, draft_id: UUID, recipient: str) -> dict[str, Any]:
        row = self.ledger.current(draft_id)
        if not row or row["state"] != "draft" or row["binding_sha256"] != self.binding:
            return {"state": "unavailable"}
        Draft.from_row(row).outbound(recipient)
        if self.ledger.select_recipient(draft_id, recipient, self.binding) is None:
            return {"state": "unavailable"}
        return self.status(draft_id)

    def approve(self, draft_id: UUID, review_id: UUID, *,
                still_authorized: Callable[[], bool] | None = None) -> dict[str, Any]:
        return engine().draft_approve(globals(), self, draft_id, review_id, still_authorized)

    def cancel(self, draft_id: UUID, review_id: UUID | None) -> dict[str, Any]:
        self.ledger.cancel(draft_id, review_id)
        return self.status(draft_id)
