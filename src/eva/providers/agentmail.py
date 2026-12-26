"""Optional AgentMail provider plug-in behind Eva's generic tool boundary."""

from __future__ import annotations

from dataclasses import dataclass, field
import os
from uuid import UUID
from eva.application.guest_conversation import guest_turn
from eva.application.conversation import ConversationConflict, ConversationTurn

import sqlalchemy as sa

from eva.adapters.connectors.agentmail import AgentMailConfig, AgentMailReadAdapter
from eva.adapters.credentials.runtime_files import read_runtime_secret_file
from eva.adapters.postgres.external_conversation_tools import (
    PostgresExternalConversationTools,
)
from eva.providers.contracts import ProviderContribution
from eva.adapters.postgres.agentmail_drafts import AgentMailOwner, PostgresAgentMailDrafts
from eva.providers.agentmail_drafts import AgentMailDraftConversation, DRAFT_DESCRIPTOR, OwnerAgentMailReview


def _value(name: str) -> str:
    return os.environ.get(name, "").strip()


@dataclass(frozen=True, slots=True)
class AgentMailProviderSettings:
    inbox_id: str
    credential: str = field(repr=False)
    tenant_id: str
    installation_id: str
    principal_id: str

    def authorize_turn(self, turn: ConversationTurn) -> None:
        if (guest_turn(turn) or turn.tenant_id != self.tenant_id or turn.installation_id != self.installation_id
                or turn.principal_id != self.principal_id
                or turn.audience.kind != "private_person"
                or turn.audience.principal_id != turn.principal_id):
            raise ConversationConflict("E-mail is unavailable for this audience")


class AgentMailProviderFactory:
    provider_id = "agentmail"

    @staticmethod
    def load_settings() -> AgentMailProviderSettings | None:
        if "EVA_AGENTMAIL_API_KEY" in os.environ:
            raise RuntimeError(
                "EVA_AGENTMAIL_API_KEY is forbidden; use "
                "EVA_AGENTMAIL_API_KEY_FILE"
            )
        inbox_id = _value("EVA_AGENTMAIL_INBOX_ID")
        credential_file = _value("EVA_AGENTMAIL_API_KEY_FILE")
        if bool(inbox_id) != bool(credential_file):
            raise RuntimeError("Eva external e-mail provider configuration is incomplete")
        if not inbox_id:
            return None
        try:
            owner = {key: str(UUID(_value("EVA_RUNTIME_" + key.upper())))
                     for key in ("tenant_id", "installation_id", "principal_id")}
        except ValueError as error:
            raise RuntimeError("Eva e-mail requires the existing runtime private owner binding") from error
        credential = read_runtime_secret_file(
            credential_file,
            setting_name="EVA_AGENTMAIL_API_KEY_FILE",
        )
        return AgentMailProviderSettings(inbox_id=inbox_id, credential=credential, **owner)

    @staticmethod
    def build(
        settings: AgentMailProviderSettings, engine: sa.Engine
    ) -> ProviderContribution:
        config = AgentMailConfig(inbox_id=settings.inbox_id, api_key=settings.credential)
        adapter = AgentMailReadAdapter(config)
        drafts = _drafts(engine, settings)
        reads = PostgresExternalConversationTools(
            engine, adapter.conversation_read_planner(), adapter,
            authorize_turn=settings.authorize_turn,
        )
        return ProviderContribution(
            provider_id=AgentMailProviderFactory.provider_id,
            conversation_tools=(*adapter.conversation_tools(), DRAFT_DESCRIPTOR),
            external_tools=(reads, AgentMailDraftConversation(
                drafts, config, settings.authorize_turn, read_receipt=reads.pending)),
        )


def _drafts(engine: sa.Engine, settings: AgentMailProviderSettings) -> PostgresAgentMailDrafts:
    return PostgresAgentMailDrafts(engine, AgentMailOwner(
        settings.tenant_id, settings.installation_id, settings.principal_id,
    ))


def load_owner_agentmail_review(engine: sa.Engine, *, tenant_id: str | None,
                                installation_id: str | None, owner: UUID | None) -> OwnerAgentMailReview | None:
    if "agentmail" in _value("EVA_EXTERNAL_PROVIDERS_DISABLED").replace(",", " ").split():
        return None
    settings = AgentMailProviderFactory.load_settings()
    if (settings is None or settings.tenant_id != tenant_id
            or settings.installation_id != installation_id or settings.principal_id != str(owner)):
        return None
    return OwnerAgentMailReview(
        _drafts(engine, settings), AgentMailConfig(inbox_id=settings.inbox_id, api_key=settings.credential),
    )


__all__ = ["AgentMailProviderFactory", "AgentMailProviderSettings"]
