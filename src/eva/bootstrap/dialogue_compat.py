"""Compatibility for installations without the Rust conversation module."""

from __future__ import annotations

from datetime import UTC

from eva.application.cancellation import WorkInterrupted, check_cancellation
from eva.application.conversation import (
    ConversationExecutionLimitReached,
    ConversationModelUsage,
    ConversationStopped,
    ConversationTurn,
    GroundedReply,
    RecentConversationMessage,
)
from eva.application.memory_audience import MemoryAudience
from eva.bootstrap import runtime as boot


def admit_turn_audience(self, turn: ConversationTurn) -> None:
    """Revalidate a connector's group grant at the core boundary."""

    self._require_runtime_scope(turn.tenant_id, turn.installation_id)
    audience: MemoryAudience = turn.audience
    if audience.kind == "private_person":
        return
    if audience.kind == "household":
        resolver = getattr(self, "_household_consent", None)
        if resolver is None:
            raise ValueError("household turn has no mandate verifier")
        if audience.household_id is None or audience.household_consent_ref is None:
            raise ValueError("household turn mandate is not active and exact")
        try:
            active = resolver.active_reference(
                principal_id=turn.principal_id, household_id=audience.household_id,
                now=boot.datetime.now(tz=UTC).replace(microsecond=0),
            )
        except Exception as error:
            raise ValueError("household turn mandate could not be verified") from error
        if active != audience.household_consent_ref:
            raise ValueError("household turn mandate is not active and exact")
        return
    if audience.kind != "telegram_group":
        raise ValueError("invalid turn audience")
    if getattr(self, "_group_consent", None) is None:
        raise ValueError("Telegram group turn has no consent verifier")
    if audience.group_chat_id is None or audience.consent_ref is None:
        raise ValueError("Telegram group turn consent is not active and exact")
    try:
        active = self._group_consent.active_reference(
            principal_id=turn.principal_id,
            group_chat_id=audience.group_chat_id,
            now=boot.datetime.now(tz=UTC).replace(microsecond=0),
        )
    except Exception as error:
        raise ValueError(
            "Telegram group turn consent could not be verified"
        ) from error
    if active != audience.consent_ref:
        raise ValueError("Telegram group turn consent is not active and exact")


def admit_voice_turn(self, turn: ConversationTurn) -> ConversationTurn:
    """Resolve the first durable receive time for an owner voice message."""
    check_cancellation()
    self.admit_turn_audience(turn)
    return self._journal(turn).admit_voice_ingress(turn)


def respond(
    self,
    turn: ConversationTurn,
    recent_messages: tuple[RecentConversationMessage, ...] = (),
) -> GroundedReply:
    from contextlib import nullcontext

    from eva.adapters.model.contracts import (
        ConversationModelRateLimited,
        ConversationModelUnavailable,
    )
    from eva.application.initiative_execution import current_initiative
    if current_initiative() is not None:
        return self._respond_admitted(turn, recent_messages)
    cold_path = getattr(self, "_cold_path", None)
    fg_ctx = cold_path.foreground() if cold_path is not None else nullcontext()
    with fg_ctx:
        try:
            return self._respond_admitted(turn, recent_messages)
        except (ConversationModelRateLimited, ConversationModelUnavailable):
            raise
        except Exception as error:
            from eva.adapters.projection.hindsight import HindsightProjectionUnavailable
            if isinstance(error, HindsightProjectionUnavailable):
                raise
            from eva.bootstrap.self_repair import repair_failed_turn
            reply = repair_failed_turn(self, turn, error)
            if reply is not None:
                return reply
            raise


def respond_admitted(
    self,
    turn: ConversationTurn,
    recent_messages: tuple[RecentConversationMessage, ...] = (),
) -> GroundedReply:
    from eva.application.initiative_execution import require_initiative_context
    require_initiative_context(turn)
    check_cancellation()
    self.admit_turn_audience(turn)
    journal = self._journal(turn)
    with journal.execution(turn):
        check_cancellation()
        journal.admit(turn)
        committed = journal.committed_reply(turn)
        if committed is not None:
            return committed
        from eva.application.voice_context import current_voice_context
        voice = current_voice_context()
        if voice is None:
            from eva.bootstrap.conversation_stop import stop_command
            stopped = stop_command(self, journal, turn)
            if stopped is not None:
                return stopped
        latest_usage = ConversationModelUsage.unmeasured()

        def checkpoint(current, usage):
            nonlocal latest_usage
            if isinstance(usage, ConversationModelUsage):
                latest_usage = usage
            check_cancellation()
            require_initiative_context(current)
            self.admit_turn_audience(current)
            journal.ensure_running(current)

        def build_candidate():
            if (voice is None and turn.conversation_id.startswith(("dashboard:", "voice:room:", "household:member:", "household:guest:"))
                    and turn.audience.kind == "private_person" and "\n" not in turn.text
                    and all(x is None for x in (turn.media_context, turn.reply_context,
                                               turn.project_id, turn.observation_binding))):
                from eva.application.direct_contact import current_utterance
                from eva.bootstrap.room_facts import room_answer
                # Recompute after admission, including local time. No client draft is trusted.
                answer = room_answer(self, turn, current_utterance(turn.text))
                if answer:
                    checkpoint(turn, latest_usage)
                    return GroundedReply(
                        turn.conversation_id, turn.message_id, answer, (), turn.occurred_at,
                        "core:public-computation",
                    )
            from eva.bootstrap.private_continuity import with_private_continuity
            if voice is not None:
                recent = voice.recent
            else:
                history = journal.recent(turn, exclude_message_id=turn.message_id)
                if recent_messages and turn.conversation_id.startswith("telegram:") and turn.audience.kind == "private_person":
                    recent = tuple(sorted((*history, *recent_messages), key=lambda m: m.occurred_at)[-12:])
                else:
                    recent = (*recent_messages, *history)[-12:]
            recent = with_private_continuity(self, turn, recent)
            from eva.bootstrap.family_life import with_family_context
            recent = with_family_context(self, turn, recent)
            from eva.bootstrap.household_continuity import with_household_continuity
            recent = with_household_continuity(self, turn, recent)
            from eva.bootstrap.codex_work import codex_scope
            with codex_scope(turn):
                candidate = self._conversation.respond(turn, recent, before_step=checkpoint, model_journal=journal)
            checkpoint(turn, candidate.model_usage)
            return candidate

        try:
            candidate = build_candidate()
        except ConversationExecutionLimitReached:
            candidate = GroundedReply(
                conversation_id=turn.conversation_id, message_id=turn.message_id,
                text="Deze opdracht is nog niet af. Ik heb de ingestelde uitvoergrens bereikt en start daarom geen nieuwe stappen.",
                evidence_memory_ids=(), generated_at=turn.occurred_at,
                provider="runtime:conversation-limit", model_usage=journal.model_usage(turn),
            )
        except (ConversationStopped, WorkInterrupted):
            durable_usage = journal.model_usage(turn)
            if durable_usage.measurement != "unmeasured":
                latest_usage = durable_usage
            candidate = GroundedReply(
                conversation_id=turn.conversation_id,
                message_id=turn.message_id,
                text="Ik start geen verdere stappen voor deze opdracht. Een stap die al in behandeling is, kan nog afronden.",
                evidence_memory_ids=(), generated_at=turn.occurred_at,
                provider="runtime:conversation-stop", model_usage=latest_usage,
            )
        return journal.commit_reply(turn, candidate)
