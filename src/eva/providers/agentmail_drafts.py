"""Model-facing draft and separately approved AgentMail submission."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any
from uuid import UUID

from eva.adapters.connectors.agentmail import AgentMailConfig
from eva.adapters.connectors.agentmail_send import AgentMailRejected, AgentMailSendAdapter, AgentMailSubmissionUncertain
from eva.adapters.postgres.agentmail_drafts import PostgresAgentMailDrafts
from eva.application.conversation import (
    ConversationActionCall, ConversationActionReceipt, ConversationConflict,
    ConversationToolDescriptor, ConversationTurn,
)
from eva.application.private_voice_effects import require_current_private_voice_effect
from eva.contracts.canonical_json import canonical_sha256
from eva.providers.agentmail_content import (
    Draft, recheck_source, requested_options, verified_reply_source,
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
        self._authorize(turn)
        args = call.arguments
        quote, subject, text = (args.get(k) for k in ("request_quote", "subject", "text"))
        if (call.name != DRAFT_ACTION or type(step_index) is not int or step_index < 0
                or set(args) - {"request_quote", "subject", "text", "reply_to_read_message", "attachments"}
                or not isinstance(quote, str) or not quote.strip() or quote not in turn.text
                or not isinstance(subject, str) or not isinstance(text, str)):
            raise ConversationConflict("Invalid e-mail draft or missing current request")
        turn_hash = canonical_sha256([turn.tenant_id, turn.installation_id,
                                      turn.principal_id, turn.conversation_id, turn.message_id])
        binding = sender_binding(self.config)
        try:
            reply = args.get("reply_to_read_message", False)
            files = requested_options(quote, turn.text, reply, args.get("attachments", []))
            source = None
            if reply:
                if not step_index or self.read_receipt is None:
                    raise ValueError("Verified read required")
                prior = self.read_receipt(turn, step_index=step_index - 1)
                source = verified_reply_source(prior, self.config.inbox_id)
                subject = source["subject"] or "(zonder onderwerp)"
            draft = Draft(subject, text, files, source)
            draft_id, body = draft.encode(turn_hash, binding)
        except (ValueError, TypeError):
            raise ConversationConflict("Invalid draft, attachment request or reply source") from None
        row = self.ledger.stage(
            draft_id=draft_id, turn_sha256=turn_hash, sender=self.config.inbox_id,
            binding_sha256=binding, subject=subject, body_text=body,
        )
        if (row["draft_id"] != draft_id or row["binding_sha256"] != binding
                or (row["state"] == "draft" and Draft.from_row(row) != draft)):
            raise ConversationConflict("A different draft already exists for this turn")
        return ConversationActionReceipt(call, {
            "status": "draft_ready" if row["state"] == "draft" else "draft_not_open",
            "sent": False,
            "review_path": MAIL_REVIEW_PATH + str(row["draft_id"]),
        })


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
        if not row or row["binding_sha256"] != self.binding:
            return {"state": "unavailable"}
        view = {"state": row["state"], "draft_id": str(draft_id)}
        if row["state"] == "draft":
            view.update(sender=row["sender"], recipient=row["recipient"],
                        review_id=str(row["review_id"]) if row["review_id"] else None,
                        **Draft.from_row(row).preview())
        elif row["state"] == "accepted":
            view["message_id"] = row["provider_message_id"]
        return view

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
        current = self.ledger.current(draft_id)
        if (not current or current["state"] != "draft" or current["review_id"] != review_id
                or not review_id or current["binding_sha256"] != self.binding):
            return self.status(draft_id)
        draft = Draft.from_row(current)
        message = draft.outbound(current["recipient"])
        if draft.reply and not recheck_source(self.config, draft.reply):
            return {"state": "source_unverified", "draft_id": str(draft_id)}
        if still_authorized is not None and still_authorized() is not True:
            return {"state": "unavailable"}
        row = self.ledger.claim(draft_id, review_id, self.binding)
        if row is None:
            return self.status(draft_id)  # double-click never claims again
        if row["recipient"] != message.recipient or Draft.from_row(row) != draft:
            self.ledger.finish(draft_id, None)
            return self.status(draft_id)
        # Waiting for the row lock can outlast the private view or owner binding.
        allowed = False
        try:
            allowed = ((still_authorized is None or still_authorized() is True)
                       and row["expires_at"] > datetime.now(timezone.utc))
        finally:
            if not allowed:
                self.ledger.release_unsent(draft_id, review_id, self.binding)
        if not allowed:
            return {"state": "unavailable"}
        try:
            receipt = self.adapter.submit(message, draft_id)
        except AgentMailRejected as denial:
            self.ledger.finish(draft_id, None, rejected=True)
            return {"state": denial.reason, "draft_id": str(draft_id)}
        except AgentMailSubmissionUncertain:
            self.ledger.finish(draft_id, None)
        else:
            matched = not draft.reply or receipt.thread_id == draft.reply["thread_id"]
            self.ledger.finish(draft_id, receipt.message_id if matched else None)
        return self.status(draft_id)

    def cancel(self, draft_id: UUID, review_id: UUID | None) -> dict[str, Any]:
        self.ledger.cancel(draft_id, review_id)
        return self.status(draft_id)
