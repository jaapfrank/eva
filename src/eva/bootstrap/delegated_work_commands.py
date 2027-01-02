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


def _named_status(service, turn, topic, channels, *, before: datetime | None = None,
                  execution=None, remember=None) -> str | None:
    from eva.adapters.postgres.work_reply import named_owner_work
    from eva.adapters.postgres.work_source_retention import WorkSourceUnavailable
    from eva.application.work_result_presentation import UNCONFIRMED_WORK

    try:
        work = named_owner_work(service, turn, topic, channels, before=before)
    except (WorkSourceUnavailable, DelegatedWorkStoreError, OSError):
        # A failed source read is not permission to invent or retry the result.
        return UNCONFIRMED_WORK
    # A new task with the same name must not take over a prior reference.
    # If the original disappeared, do not let the model reconstruct its result.
    if before is not None and work is None:
        return UNCONFIRMED_WORK
    if execution is not None and (work is None or work.spec.execution_id != execution):
        return UNCONFIRMED_WORK
    if work is None:
        return None
    result = task_engine().delegation_status_text(work)
    if remember and result and result != UNCONFIRMED_WORK:
        remember(topic, work.spec.execution_id)
    return result


def wall_task_reply(runtime, turn: ConversationTurn, owner_channel: bool = False,
                    *, spoken_reference=None, remember=None) -> str | None:
    """The host-only speech endpoint always requires a verified speaker.

    Only Core can supply an admitted private dashboard turn. The browser
    cannot set this flag or choose the identity of the dashboard owner.
    """
    from eva.application.direct_contact import _SPEAKER, split_device
    from eva.application.initiative_execution import require_initiative_context
    from eva.application.private_voice_effects import in_private_voice_scope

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
    if speaker:
        words = words[speaker.end():]
    elif (not owner_channel or in_private_voice_scope() or not turn.message_id.startswith("dashboard:")
          or getattr(runtime, "_dashboard_owner_principal_id", None) != service.owner_principal_id
          or getattr(runtime, "_dashboard_principal_binding_id", None) != service.principal_binding_id):
        return None
    request = native_text().task_status_request(words)
    if not request or require_initiative_context(turn) is not None:
        return None
    previous, subject = request
    # Local audio never creates a durable entry. Its single-use reference
    # may narrow a new source read, never grant access to it.
    identity = (turn.principal_id, turn.conversation_id, speaker[0].rsplit(" (", 1)[0]) if speaker else None
    execution = None
    if spoken_reference is not None:
        if not previous or not identity or identity != spoken_reference[0]:
            return None
        _, subject, execution = spoken_reference
    elif previous and not owner_channel:
        return None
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
        before = None
        if previous and spoken_reference is None:
            from eva.adapters.postgres.work_reply import previous_dashboard_topic
            reference = previous_dashboard_topic(service, turn)
            if not reference:
                return None
            subject, before = reference
        def capture(topic, execution_id):
            if remember is not None:
                remember((identity, topic, execution_id))
        text = _named_status(service, turn, subject, channels, before=before,
                             execution=execution, remember=capture if remember and identity and not previous else None)
        if not text or len(text) > 4096:
            return None
        result = native_text().clean_spoken_dutch(text, 4096) if speaker else text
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

    def prepare(self, turn: ConversationTurn, *, principal_binding_id: UUID | None,
                direct: bool = False) -> Callable[[], GroundedReply | None] | None:
        """Plan without reading a result. Core resolves only after admission."""
        service = self._service
        if principal_binding_id != service.principal_binding_id:
            return None
        if (turn.conversation_id.startswith("telegram:") and turn.project_id is None
                and turn.media_context is None and turn.observation_binding is None):
            # The direct worker only handles an immediate reference. The
            # named read belongs to Core and stays on this private channel.
            request = native_text().task_status_request(turn.text)
            if request and (request[0] or not (direct or turn.reply_context)) and service.available_for(turn):
                _, topic = request
                def status():
                    # Both selectors check the current grant before reading.
                    # Revalidate it here after rendering, just before release.
                    if topic:
                        text = _named_status(service, turn, topic, (turn.conversation_id,))
                    else:
                        from eva.adapters.postgres.work_reply import preceding_work
                        rows = preceding_work(service, turn)
                        text = task_engine().delegation_status_text(rows[0]) if len(rows) == 1 else None
                        if not text and direct:
                            text = "Welke opdracht bedoel je?"
                    self.validate_authority(turn)
                    return self._reply(turn, text) if text else None
                return status
        command = task_engine().delegation_prepare(service, turn, principal_binding_id, _SPAWN)
        if command is None:
            return None
        return lambda: self._reply(turn, command())

    def handle(self, turn: ConversationTurn, *,
               principal_binding_id: UUID | None) -> GroundedReply | None:
        prepared = self.prepare(turn, principal_binding_id=principal_binding_id, direct=True)
        return prepared() if prepared else None

    def validate_authority(self, turn: ConversationTurn) -> None:
        """Recheck current owner authority before releasing a saved command reply."""
        self._service.validate_authority(turn)

    def _reply(self, turn: ConversationTurn, text: str) -> GroundedReply:
        return GroundedReply(conversation_id=turn.conversation_id, message_id=turn.message_id,
                             text=text, evidence_memory_ids=(),
                             generated_at=self._service.now().strftime("%Y-%m-%dT%H:%M:%SZ"),
                             provider="eva-delegated-work-command")




__all__ = ["DelegatedWorkConversationCommands", "wall_task_reply"]
