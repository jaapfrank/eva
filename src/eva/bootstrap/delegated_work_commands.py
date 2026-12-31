"""Owner-only phrases using the same durable work service as conversation tools."""

from __future__ import annotations

import re
from eva.application.task_runtime import engine as task_engine
from collections.abc import Callable
from datetime import datetime
from uuid import UUID

from eva.adapters.postgres.delegated_work import (
    PostgresDelegatedWorkStore,
)
from eva.application.conversation import ConversationTurn, GroundedReply
from eva.bootstrap.delegated_work_owner_service import DelegatedWorkOwnerService

_SPAWN = re.compile(
    r"^(?:laat|vraag)\s+(?:een\s+)?onderzoeker(?:\s+om)?\s+(.+)$",
    re.IGNORECASE | re.DOTALL,
)


# A bare status question has no subject of its own. Never bind a new
# instruction, a quoted document or an unrelated topic to the last task.
_STATUS = re.compile(
    r"(?:is (?:het|dat|dit) (?:al )?(?:gelukt|klaar|af|gereed|uitgevoerd)|"
    r"ben je (?:al )?(?:klaar|eruit)|hoe ver ben je|hoe staat het ermee)",
    re.IGNORECASE,
)


class DelegatedWorkConversationCommands:
    """Keep existing Telegram phrases on the shared owner lifecycle."""

    def __init__(
        self, store: PostgresDelegatedWorkStore | None = None, *,
        owner_principal_id: UUID | None = None,
        principal_binding_id: UUID | None = None,
        clock: Callable[[], datetime] | None = None,
        service: DelegatedWorkOwnerService | None = None,
    ) -> None:
        if service is None:
            if store is None or owner_principal_id is None or principal_binding_id is None:
                raise ValueError("delegated commands require an owner service")
            service = DelegatedWorkOwnerService(
                store, owner_principal_id=owner_principal_id,
                principal_binding_id=principal_binding_id, clock=clock,
            )
        elif (store is not None or owner_principal_id is not None
              or principal_binding_id is not None or clock is not None):
            raise ValueError("delegated commands accept either a service or its settings")
        self._service = service

    def handle(self, turn: ConversationTurn, *,
               principal_binding_id: UUID | None) -> GroundedReply | None:
        if self._status_question(turn, principal_binding_id):
            work = self._followup(turn)
            if work is None:
                self.validate_authority(turn)
                return self._reply(turn, "Welke opdracht bedoel je?")
            from eva.application.work_failure_notice import delivery_outcome
            from eva.application.work_result_presentation import readable_work_result

            outcome = delivery_outcome(work)
            if outcome:
                text = readable_work_result(outcome.output)
            elif work.stop_requested_at or work.state == "stopped":
                text = "De opdracht is gestopt. Ik heb geen afgerond resultaat."
            elif work.state == "admitted":
                text = "De opdracht staat in de wachtrij. Ik heb nog geen resultaat."
            elif work.state == "call_started":
                text = "De opdracht is gestart. Ik heb nog geen bevestigde uitkomst."
            else:
                text = "Ik heb voor deze opdracht geen bevestigde uitkomst."
            self.validate_authority(turn)
            return self._reply(turn, text)
        text = task_engine().delegation_command(self._service, turn, principal_binding_id, _SPAWN)
        return None if text is None else self._reply(turn, text)

    def matches(self, turn: ConversationTurn, *, principal_binding_id: UUID | None) -> bool:
        return ((self._status_question(turn, principal_binding_id) and self._followup(turn) is not None)
                or task_engine().delegation_matches(self._service, turn, principal_binding_id, _SPAWN))

    def _status_question(self, turn, binding):
        return (binding == self._service.principal_binding_id and turn.conversation_id.startswith("telegram:")
                and turn.project_id is None and turn.media_context is None and turn.observation_binding is None
                and _STATUS.fullmatch(" ".join(turn.text.split()).rstrip("?.!")) is not None
                and self._service.available_for(turn))

    def _followup(self, turn):
        from eva.adapters.postgres.work_reply import preceding_work

        rows = preceding_work(self._service, turn)
        return rows[0] if len(rows) == 1 else None

    def validate_authority(self, turn: ConversationTurn) -> None:
        """Recheck current owner authority before releasing a saved command reply."""
        self._service.validate_authority(turn)

    def _reply(self, turn: ConversationTurn, text: str) -> GroundedReply:
        return GroundedReply(conversation_id=turn.conversation_id, message_id=turn.message_id,
                             text=text, evidence_memory_ids=(),
                             generated_at=self._service.now().strftime("%Y-%m-%dT%H:%M:%SZ"),
                             provider="eva-delegated-work-command")




__all__ = ["DelegatedWorkConversationCommands"]
