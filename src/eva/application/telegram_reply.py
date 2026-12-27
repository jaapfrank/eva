"""Transient reply details are kept separate from the durable delivery claim."""

from dataclasses import dataclass, field
from typing import Callable

from eva.application.conversation import ConversationModelUsage


@dataclass(frozen=True, slots=True)
class TelegramCoreReply:
    conversation_id: str
    message_id: str
    text: str
    text_sha256: str
    ephemeral: bool = False
    # In-memory continuation only. Never serialize a callback into a prepared reply.
    on_delivered: Callable[[str], None] | None = field(default=None, repr=False, compare=False)
    vault_request_id: str | None = field(default=None, repr=False, compare=False)
    group_consent_operation: str | None = None
    private_binding_id: str | None = None
    # In-memory receipt only. Never infer earlier usage on recovery.
    model_usage: ConversationModelUsage | None = field(default=None, repr=False, compare=False)


Measurement = Callable[[str, str, float | None, ConversationModelUsage | None], None]
