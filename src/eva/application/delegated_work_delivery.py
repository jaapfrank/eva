"""Explicit private completion destinations, separate from immutable work specs."""
from __future__ import annotations

from dataclasses import asdict, dataclass
from uuid import UUID
from datetime import datetime

from eva.application.conversation import ConversationTurn
from eva.application.telegram_ingress import TelegramPrincipalBindings
from eva.application.task_runtime import engine


@dataclass(frozen=True, slots=True)
class PrivateWorkDestination:
    owner_principal_id: UUID
    principal_binding_id: UUID
    telegram_user_id: int
    chat_id: str
    origin_tenant_id: str
    origin_installation_id: str
    origin_principal_id: str
    origin_conversation_id: str
    origin_message_id: str
    channel: str = "telegram_private"

    def __post_init__(self):
        engine().delegation_destination(self)

    @property
    def telegram_message_id(self) -> int:
        """Resolve only the recorded message within its original private chat."""
        return engine().delegation_message(self)

    def validate_current(self, bindings: TelegramPrincipalBindings) -> None:
        """A recorded destination never substitutes for a current binding."""
        engine().delegation_current(self, bindings)

    @classmethod
    def from_telegram_turn(cls, turn: ConversationTurn, *, owner_principal_id: UUID,
                           principal_binding_id: UUID, telegram_user_id: int, chat_id: str,
                           bindings: TelegramPrincipalBindings) -> PrivateWorkDestination:
        if (turn.audience.kind != "private_person"
                or turn.audience.principal_id != turn.principal_id):
            raise ValueError("private work destination requires a private person")
        value = cls(owner_principal_id, principal_binding_id, telegram_user_id, chat_id,
                    turn.tenant_id, turn.installation_id, turn.principal_id,
                    turn.conversation_id, turn.message_id)
        value.validate_current(bindings)
        return value

    def to_payload(self) -> dict:
        return {**asdict(self), "contract": "EvaPrivateWorkDestination/v1",
                "owner_principal_id": str(self.owner_principal_id),
                "principal_binding_id": str(self.principal_binding_id)}

    @classmethod
    def from_payload(cls, raw: object) -> PrivateWorkDestination:
        if not isinstance(raw, dict) or raw.get("contract") != "EvaPrivateWorkDestination/v1":
            raise ValueError("private work destination payload is invalid")
        try:
            fields = {key: value for key, value in raw.items() if key != "contract"}
            fields["owner_principal_id"] = UUID(fields["owner_principal_id"])
            fields["principal_binding_id"] = UUID(fields["principal_binding_id"])
            value = cls(**fields)
        except (ValueError, TypeError, KeyError, AttributeError) as error:
            raise ValueError("private work destination payload is invalid") from error
        if value.to_payload() != raw:
            raise ValueError("private work destination shape differs")
        return value


@dataclass(frozen=True, slots=True)
class AuthorizedWorkDelivery:
    """One current read; callers must reauthorize immediately before dispatch."""
    destination: PrivateWorkDestination
    work_id: str
    spec_sha256: str
    result_sha256: str
    output: str
    outcome: str = "completed"
    artifact_sha256: str | None = None

    @property
    def operation_id(self) -> str:
        return engine().delegation_operation(self)


@dataclass(frozen=True, slots=True)
class PrivateWorkDeliveryClaim:
    work_id: str
    owner_principal_id: UUID
    principal_binding_id: UUID
    claim_id: str
    operation_id: str
    deadline: datetime
    revision: int = 1
    artifact_sha256: str | None = None

    def to_payload(self) -> dict:
        return engine().delegation_claim(self)
