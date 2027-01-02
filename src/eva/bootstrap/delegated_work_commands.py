"""Owner-only phrases using the same durable work service as conversation tools."""

from __future__ import annotations

import re
from collections.abc import Callable
from datetime import datetime
from uuid import UUID

from eva.adapters.postgres.delegated_work import (
    DelegatedWorkStoreError,
    PostgresDelegatedWorkStore,
)
from eva.application.conversation import ConversationTurn, GroundedReply
from eva.adapters.local_tokenizer import native_text
from eva.application.task_runtime import engine as task_engine
from eva.bootstrap.delegated_work_owner_service import DelegatedWorkOwnerService

_SPAWN = re.compile(
    r"^(?:laat|vraag)\s+(?:een\s+)?onderzoeker(?:\s+om)?\s+(.+)$",
    re.IGNORECASE | re.DOTALL,
)


def _work_text(work) -> str:
    from eva.application.work_failure_notice import delivery_outcome
    from eva.application.work_result_presentation import readable_work_result

    outcome = delivery_outcome(work)
    if outcome:
        return readable_work_result(outcome.output)
    if work.state == "stopped":
        return "De opdracht is gestopt. Ik heb geen afgerond resultaat."
    if work.stop_requested_at is not None:
        return "Ik heb je stopverzoek ontvangen. De stop is nog niet bevestigd. Een begonnen stap kan nog afronden."
    if work.state == "admitted":
        return "De opdracht staat in de wachtrij. Ik heb nog geen resultaat."
    if work.state == "call_started":
        return "De opdracht is gestart. Ik heb nog geen bevestigde uitkomst."
    return "Ik heb voor deze opdracht geen bevestigde uitkomst."


def wall_task_reply(runtime, turn: ConversationTurn) -> str | None:
    """Read an existing result only for the current private owner on the shared wall."""
    from eva.application.direct_contact import _SPEAKER, split_device
    from eva.application.initiative_execution import require_initiative_context

    service = getattr(runtime, "_delegated_work_owner_service", None)
    if (service is None or turn.audience.kind != "private_person"
            or turn.principal_id != str(service.owner_principal_id)
            or turn.audience.principal_id != turn.principal_id
            or turn.conversation_id != f"dashboard:{service.principal_binding_id}"
            or turn.project_id is not None or turn.reply_context is not None
            or turn.media_context is not None or turn.observation_binding is not None
            or len(turn.text) > 400 or "\n" in turn.text or "\r" in turn.text):
        return None
    _, words = split_device(turn.text)
    speaker = _SPEAKER.match(words)
    if not speaker:
        return None
    subject = native_text().named_task_topic(words[speaker.end():])
    if not subject or require_initiative_context(turn) is not None:
        return None
    from eva.adapters.postgres.work_reply import named_owner_work
    from eva.adapters.postgres.work_source_retention import WorkSourceUnavailable
    from eva.application.cancellation import WorkInterrupted
    from eva.application.conversation import ConversationConflict

    try:
        reader = runtime.private_person_memory_sources(turn.principal_id)
        if reader._owner != service.owner_principal_id or reader._binding != service.principal_binding_id:
            return None
        reader.owner_identity(now=service.now())
        channels = reader._private_channels(turn)
        if turn.conversation_id not in channels:
            return None
        try:
            work = named_owner_work(service, turn, subject, channels)
        except (WorkSourceUnavailable, DelegatedWorkStoreError, OSError):
            # Missing proof is a read-only outcome. Do not fall through to a
            # model or disclose the candidate, even if its output was saved.
            from eva.application.work_result_presentation import UNCONFIRMED_WORK
            text = UNCONFIRMED_WORK
        else:
            if work is None:
                return None
            text = _work_text(work)
        if len(text) > 4096:
            return None
        result = native_text().clean_spoken_dutch(text, 4096)
        current = runtime.private_person_memory_sources(turn.principal_id)
        if current._private_channels(turn) != channels:
            return None
        service.validate_authority(turn)
        return result or None
    except WorkSourceUnavailable:
        return None
    except (ConversationConflict, WorkInterrupted):
        raise
    except (AttributeError, LookupError, OSError, RuntimeError, TypeError, ValueError):
        return None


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
            text = _work_text(work)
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
                and native_text().previous_task_status(turn.text)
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




__all__ = ["DelegatedWorkConversationCommands", "wall_task_reply"]
