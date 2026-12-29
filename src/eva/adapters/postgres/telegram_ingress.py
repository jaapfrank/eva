"""Durable admission and ambiguity-safe delivery for Telegram ingress."""

from __future__ import annotations

from eva.application.task_runtime import engine

from datetime import UTC, datetime, timedelta
import hashlib
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.engine import Engine

from eva.adapters.postgres.operational_timeline import (
    CheckpointConflict,
    PostgresOperationalTimeline,
    TimelineEvent,
    TimelineNotFound,
    operational_checkpoints,
    TimelineScope,
)
from eva.adapters.postgres.scope import try_execution_lock
from eva.application.telegram_ingress import (
    TelegramCoreReply,
    TelegramInboundMessage,
    TelegramIngressJob,
    TelegramProviderRateLimited,
    private_response_kind,
)
from eva.contracts.base import JsonValue


class PostgresTelegramIngressStore:
    def __init__(
        self,
        engine: Engine,
        *,
        tenant_id: str,
        installation_id: str,
        delivery_lease_seconds: int = 30,
    ) -> None:
        if not tenant_id.strip() or not installation_id.strip():
            raise ValueError("Telegram ingress store scope is required")
        if not 10 <= delivery_lease_seconds <= 120:
            raise ValueError("Telegram delivery lease is outside 10..120 seconds")
        self._engine = engine
        self._scope = TimelineScope.for_installation(tenant_id, installation_id)
        self._timeline = PostgresOperationalTimeline(engine, self._scope)
        self._delivery_lease_seconds = delivery_lease_seconds

    def processing_batch(self):
        """One ordered consumer of the installation's shared Telegram offset."""
        return try_execution_lock(self._engine,
            f"eva:telegram-ingress:{self._scope.tenant_id}:{self._scope.installation_id}")

    @staticmethod
    def _thread_id(update_id: int) -> str:
        return f"telegram-inbound:{update_id}"

    @staticmethod
    def _message_data(
        message: TelegramInboundMessage, *, principal_id: str | None
    ) -> dict[str, JsonValue]:
        return engine().dispatch_message(message, principal_id, private_response_kind)

    def hold_offset(self, update_id: int, *, now: datetime) -> None:
        """Remember a skipped position only, never its content or authority."""
        thread = f"telegram-offset:{update_id}"
        if self._timeline.existing_threads((thread,)):
            return
        try:
            self._timeline.create_thread(
                thread_id=thread, checkpoint_id=thread + ":seen", occurred_at=now,
                data={"update_id": update_id}, event_type="TELEGRAM_OFFSET_OBSERVED",
                phase="offset_observed", status="completed",
            )
        except CheckpointConflict:
            if not self._timeline.existing_threads((thread,)):
                raise

    def next_offset(self) -> int:
        # Never acknowledge a gap across a crash. Each observed position is
        # superseded by its own durable ingress, even if later chats finish first.
        c = operational_checkpoints.c
        position = sa.cast(sa.func.split_part(c.thread_id, ":", 2), sa.BigInteger)
        observed = sa.select(
            position.label("position"),
            sa.func.bool_or(sa.and_(c.thread_id.startswith("telegram-inbound:"),
                                    c.status.in_(("completed", "needs_help")))).label("finished"),
        ).where(
            c.tenant_id == self._scope.tenant_id, c.installation_id == self._scope.installation_id,
            sa.or_(c.thread_id.startswith("telegram-inbound:"), c.thread_id.startswith("telegram-offset:")),
        ).group_by(position).subquery()
        with self._engine.connect() as connection:
            self._timeline.apply_scope(connection)
            return int(connection.execute(sa.select(sa.func.coalesce(
                sa.func.min(observed.c.position).filter(~observed.c.finished),
                sa.func.max(observed.c.position) + 1, 0,
            ))).scalar_one())

    def update_finished(self, message: TelegramInboundMessage) -> bool:
        try:
            state = self._timeline.load(self._thread_id(message.update_id))
        except TimelineNotFound:
            return False
        return state.status in {"completed", "needs_help"}

    def callback_handled(self, message: TelegramInboundMessage) -> bool:
        # Never dispatch a button for an already recorded provider update.
        return bool(self._timeline.events(self._thread_id(message.update_id)))

    @staticmethod
    def _valid_private_grant(grant: object) -> bool:
        if grant in ("static:v1", "dynamic"):
            return True
        if not isinstance(grant, str) or not grant.startswith("static:"):
            return False
        try:
            return grant == f"static:{UUID(grant.removeprefix('static:'))}"
        except ValueError:
            return False

    def _retire_if_rebound(
        self, events: tuple[TimelineEvent, ...], message: TelegramInboundMessage,
        principal_id: str | None, private_grant: str | None = None,
    ) -> bool:
        if not events or events[0].event_type != "TELEGRAM_INGRESS_ADMITTED":
            return False
        original = events[0].payload.get("data")
        if not isinstance(original, dict) or not isinstance(owner := original.get("principal_id"), str):
            raise RuntimeError("Telegram update identity collision")
        expected = self._message_data(message, principal_id=owner)
        # Older records pinned the quote but did not yet classify feedback.
        if "private_response" not in original:
            expected.pop("private_response", None)
        stored = original.get("private_grant")
        if "private_grant" in original:
            if not self._valid_private_grant(stored):
                raise RuntimeError("Invalid stored Telegram private grant")
            expected["private_grant"] = stored
        if original != expected:
            raise RuntimeError("Telegram update identity collision")
        if owner == principal_id:
            # Store inspections do not replace the authority recorded at admission.
            if private_grant is None or stored == private_grant:
                return False
            if stored is None:
                # Before admission pinned the grant, only a prepared v2 reply
                # could prove it. Never re-run an older unbound request.
                reply = self._prepared_reply(events[0].thread_id)
                if (reply is not None and reply.private_binding_id is not None
                        and private_grant == f"static:{reply.private_binding_id}"):
                    return False
        last = events[-1]
        stage = engine().dispatch_rebound(events)
        if stage == "terminal":
            return True
        if stage == "uncertain":
            # There may already have been an effect. Never send the outcome
            # to a different person, or turn the missing proof into a rejection.
            self._timeline.transition(
                thread_id=last.thread_id, expected_revision=last.sequence,
                checkpoint_id=f"{last.thread_id}:uncertain:{last.sequence}",
                operation_id=last.operation_id, occurred_at=datetime.now(UTC).replace(microsecond=0),
                data={"reason": "recipient_changed"},
                event_type="TELEGRAM_EFFECT_UNCERTAIN", phase="effect_uncertain", status="needs_help",
                retry_count=3, last_error_fingerprint=hashlib.sha256(b"recipient_changed").hexdigest(),
            )
            return True
        self._timeline.transition(
            thread_id=last.thread_id, expected_revision=last.sequence,
            checkpoint_id=f"{last.thread_id}:recipient-changed:{last.sequence}",
            operation_id=last.operation_id, occurred_at=datetime.now(UTC).replace(microsecond=0),
            data={"reason": "recipient_changed"},
            event_type="TELEGRAM_INGRESS_REJECTED_AFTER_ADMISSION",
            phase="ingress_rejected", status="completed",
        )
        return True

    def reject(self, message: TelegramInboundMessage, *, reason: str) -> str:
        if reason not in {
            "callback_not_authorized",
            "callback_query_handled",
            "group_consent_required",
            "sender_or_chat_not_authorized",
            "unsupported_non_text_message",
        }:
            raise ValueError("Telegram rejection reason is invalid")
        thread_id = self._thread_id(message.update_id)
        data = self._message_data(message, principal_id=None)
        data["reason"] = reason
        try:
            self._timeline.create_thread(
                thread_id=thread_id,
                checkpoint_id=f"{thread_id}:rejected",
                operation_id=f"telegram-update:{message.update_id}",
                occurred_at=message.occurred_at,
                data=data,
                event_type="TELEGRAM_INGRESS_REJECTED",
                phase="ingress_rejected",
                status="completed",
            )
            return "rejected"
        except CheckpointConflict:
            events = self._timeline.events(thread_id)
            if reason == "sender_or_chat_not_authorized" and self._retire_if_rebound(events, message, None):
                return "already_rejected"
            durable = events[0].payload.get("data") if events else None
            if (
                not events
                or events[0].event_type != "TELEGRAM_INGRESS_REJECTED"
                or durable != data
            ):
                raise RuntimeError(
                    "Telegram rejected update identity collision"
                ) from None
            return "already_rejected"

    def admit(
        self, message: TelegramInboundMessage, *, principal_id: str, private_grant: str | None = None
    ) -> TelegramIngressJob | None:
        thread_id = self._thread_id(message.update_id)
        data = self._message_data(message, principal_id=principal_id)
        if private_grant is not None:
            if message.chat_id != str(message.sender_id) or not self._valid_private_grant(private_grant):
                raise ValueError("Invalid Telegram private grant")
            data["private_grant"] = private_grant
        try:
            state = self._timeline.create_thread(
                thread_id=thread_id,
                checkpoint_id=f"{thread_id}:admitted",
                operation_id=f"telegram-update:{message.update_id}",
                occurred_at=message.occurred_at,
                data=data,
                event_type="TELEGRAM_INGRESS_ADMITTED",
                phase="ingress_admitted",
                status="active",
            )
        except CheckpointConflict:
            events = self._timeline.events(thread_id)
            if not events or events[0].event_type != "TELEGRAM_INGRESS_ADMITTED":
                raise RuntimeError("Telegram update identity collision") from None
            if self._retire_if_rebound(events, message, principal_id, private_grant):
                return None
            state = self._timeline.load(thread_id)
        if state.status in {"completed", "needs_help"}:
            return None
        return TelegramIngressJob(
            message,
            principal_id,
            state.phase,
            state.revision,
            # A newly admitted turn has no prepared data. Avoid an entire
            # second timeline read for the normal, uninterrupted path.
            None if state.phase == "ingress_admitted" else self._prepared_reply(thread_id),
            command_deadline=state.deadline if state.phase == "command_claimed" else None,
        )

    def claim_command(self, job: TelegramIngressJob, *, now: datetime) -> TelegramIngressJob:
        """Fence a local directory mutation before it can change external state."""
        if job.reply is not None or job.message.chat_id != str(job.message.sender_id):
            raise ValueError("Telegram command requires an unanswered private update")
        thread = self._thread_id(job.message.update_id)
        state = self._timeline.transition(
            thread_id=thread, expected_revision=job.revision,
            checkpoint_id=thread + ":command-claimed",
            operation_id=f"telegram-update:{job.message.update_id}",
            occurred_at=now, deadline=now + timedelta(seconds=120),
            data={"update_id": job.message.update_id},
            event_type="TELEGRAM_COMMAND_CLAIMED", phase="command_claimed",
            status="waiting_for_proof",
        )
        return TelegramIngressJob(job.message, job.principal_id, state.phase, state.revision,
                                  command_deadline=state.deadline)

    def reject_admitted(
        self,
        job: TelegramIngressJob,
        *,
        reason: str,
        now: datetime,
    ) -> str:
        """Retire a group update before any possible provider effect."""

        if reason != "group_consent_required":
            raise ValueError("Telegram admitted rejection reason is invalid")
        thread_id = self._thread_id(job.message.update_id)
        data: dict[str, JsonValue] = {
            "principal_id": job.principal_id,
            "reason": reason,
            "update_id": job.message.update_id,
        }
        current = self._timeline.load(thread_id)
        if current.status == "completed":
            events = self._timeline.events(thread_id)
            durable = events[-1].payload.get("data") if events else None
            if (
                events
                and events[-1].event_type
                == "TELEGRAM_INGRESS_REJECTED_AFTER_ADMISSION"
                and durable == data
            ):
                return "already_rejected"
            raise RuntimeError("Telegram admitted update is already completed")
        if current.status == "needs_help" or current.revision != job.revision:
            raise RuntimeError("Telegram admitted rejection revision differs")
        if (not job.message.chat_id.startswith("-") or current.phase == "delivery_claimed"
                or (current.phase != "reply_prepared" and self._prepared_reply(thread_id) is not None)):
            raise RuntimeError("Telegram update cannot be rejected before delivery")
        try:
            self._timeline.transition(
                thread_id=thread_id,
                expected_revision=job.revision,
                checkpoint_id=f"{thread_id}:rejected:{job.revision + 1}",
                operation_id=f"telegram-update:{job.message.update_id}",
                occurred_at=now,
                data=data,
                event_type="TELEGRAM_INGRESS_REJECTED_AFTER_ADMISSION",
                phase="ingress_rejected",
                status="completed",
                retry_count=0,
                last_error_fingerprint=None,
            )
        except CheckpointConflict:
            current = self._timeline.load(thread_id)
            events = self._timeline.events(thread_id)
            durable = events[-1].payload.get("data") if events else None
            if (
                current.status == "completed"
                and events
                and events[-1].event_type
                == "TELEGRAM_INGRESS_REJECTED_AFTER_ADMISSION"
                and durable == data
            ):
                return "already_rejected"
            raise RuntimeError("Telegram admitted rejection changed concurrently") from None
        return "rejected"

    def prepare_reply(
        self,
        job: TelegramIngressJob,
        reply: TelegramCoreReply,
        *,
        now: datetime,
    ) -> TelegramIngressJob:
        data = engine().dispatch_prepare(job, reply)
        state = self._timeline.transition(
            thread_id=self._thread_id(job.message.update_id),
            expected_revision=job.revision,
            checkpoint_id=f"telegram-inbound:{job.message.update_id}:reply-prepared",
            operation_id=f"telegram-update:{job.message.update_id}",
            occurred_at=now,
            data=data,
            event_type="TELEGRAM_REPLY_PREPARED",
            phase="reply_prepared",
            status="active",
            retry_count=0,
            last_error_fingerprint=None,
        )
        return TelegramIngressJob(
            job.message, job.principal_id, state.phase, state.revision, reply
        )

    def fail_processing(
        self,
        job: TelegramIngressJob,
        error: Exception,
        *,
        now: datetime,
    ) -> None:
        current = self._timeline.load(self._thread_id(job.message.update_id))
        if current.status in {"completed", "needs_help"}:
            return
        self._timeline.record_recovery_failure(
            thread_id=current.thread_id,
            expected_revision=current.revision,
            checkpoint_id=(
                f"{current.thread_id}:processing-failed:{current.retry_count + 1}"
            ),
            operation_id=current.operation_id,
            error_text=f"{type(error).__name__}:{error}",
            occurred_at=now,
        )

    def claim_delivery(
        self, job: TelegramIngressJob, *, now: datetime
    ) -> TelegramIngressJob | None:
        thread_id = self._thread_id(job.message.update_id)
        current = self._timeline.load(thread_id)
        decision = engine().dispatch_claim(current, job, now, TelegramProviderRateLimited)
        if decision == "ambiguous":
            fingerprint = hashlib.sha256(
                b"Telegram delivery acceptance is ambiguous after restart"
            ).hexdigest()
            self._timeline.transition(
                thread_id=thread_id,
                expected_revision=current.revision,
                checkpoint_id=f"{thread_id}:delivery-ambiguous",
                operation_id=current.operation_id,
                occurred_at=now,
                data={"reason": "provider acceptance cannot be proven"},
                event_type="TELEGRAM_DELIVERY_AMBIGUOUS",
                phase="delivery_ambiguous",
                status="needs_help",
                retry_count=3,
                last_error_fingerprint=fingerprint,
            )
        if decision != "claim" or job.reply is None:
            return None
        claimed = self._timeline.transition(
            thread_id=thread_id,
            expected_revision=current.revision,
            checkpoint_id=f"{thread_id}:delivery-claimed:{current.revision}",
            operation_id=current.operation_id,
            occurred_at=now,
            deadline=now + timedelta(seconds=self._delivery_lease_seconds),
            data={
                "reply_text_sha256": job.reply.text_sha256,
                "update_id": job.message.update_id,
            },
            event_type="TELEGRAM_DELIVERY_CLAIMED",
            phase="delivery_claimed",
            status="waiting_for_proof",
        )
        return TelegramIngressJob(
            job.message,
            job.principal_id,
            claimed.phase,
            claimed.revision,
            job.reply,
        )

    def finish_unsent(self, job: TelegramIngressJob, *, retry: bool, now: datetime) -> None:
        """Release only a fresh claim stopped before the first provider call."""
        if job.phase != "delivery_claimed" or job.reply is None:
            raise ValueError("Telegram reply has no delivery claim")
        if job.message.chat_id != str(job.message.sender_id):
            from eva.application.memory_audience import TelegramGroupConsentReference
            operation = job.reply.group_consent_operation
            if not operation:
                raise ValueError("Telegram reply has no group consent operation")
            TelegramGroupConsentReference(job.principal_id, job.message.chat_id, operation)
        thread = self._thread_id(job.message.update_id)
        self._timeline.transition(
            thread_id=thread, expected_revision=job.revision,
            checkpoint_id=f"{thread}:unsent:{job.revision}",
            operation_id=f"telegram-update:{job.message.update_id}", occurred_at=now,
            data={"reason": "recipient_unavailable" if retry else "recipient_changed"},
            event_type=("TELEGRAM_RECIPIENT_CHECK_DEFERRED" if retry
                        else "TELEGRAM_INGRESS_REJECTED_AFTER_ADMISSION"),
            phase="reply_prepared" if retry else "ingress_rejected",
            status="active" if retry else "completed",
        )

    def defer_delivery(
        self, job: TelegramIngressJob, error: TelegramProviderRateLimited, *, now: datetime
    ) -> None:
        if job.phase != "delivery_claimed" or job.reply is None:
            raise ValueError("Telegram reply has no delivery claim")
        thread_id = self._thread_id(job.message.update_id)
        self._timeline.transition(
            thread_id=thread_id, expected_revision=job.revision,
            checkpoint_id=f"{thread_id}:refused:{job.revision}",
            operation_id=f"telegram-update:{job.message.update_id}", occurred_at=now,
            deadline=now + timedelta(seconds=error.retry_after_seconds),
            data={"retry_after_seconds": error.retry_after_seconds},
            event_type="TELEGRAM_DELIVERY_RATE_LIMITED", phase="reply_prepared", status="active",
        )

    def acknowledge_delivery(
        self,
        job: TelegramIngressJob,
        provider_message_id: str,
        *,
        now: datetime,
    ) -> None:
        if (job.phase != "delivery_claimed" or job.reply is None
                or not engine().dispatch_proof(job.message.chat_id, provider_message_id)):
            raise ValueError("Telegram provider receipt is invalid")
        self._timeline.transition(
            thread_id=self._thread_id(job.message.update_id),
            expected_revision=job.revision,
            checkpoint_id=f"telegram-inbound:{job.message.update_id}:delivered",
            operation_id=f"telegram-update:{job.message.update_id}",
            occurred_at=now,
            data={
                "provider_message_id": provider_message_id,
                "update_id": job.message.update_id,
            },
            event_type="TELEGRAM_REPLY_DELIVERED",
            phase="reply_delivered",
            status="completed",
            retry_count=0,
        )

    def mark_delivery_ambiguous(
        self, job: TelegramIngressJob, error: Exception, *, now: datetime
    ) -> None:
        fingerprint = hashlib.sha256(
            f"{type(error).__name__}:{error}".encode()
        ).hexdigest()
        self._timeline.transition(
            thread_id=self._thread_id(job.message.update_id),
            expected_revision=job.revision,
            checkpoint_id=f"telegram-inbound:{job.message.update_id}:delivery-ambiguous",
            operation_id=f"telegram-update:{job.message.update_id}",
            occurred_at=now,
            data={
                "error_fingerprint": fingerprint,
                "reason": "provider acceptance cannot be proven",
                "update_id": job.message.update_id,
            },
            event_type="TELEGRAM_DELIVERY_AMBIGUOUS",
            phase="delivery_ambiguous",
            status="needs_help",
            retry_count=3,
            last_error_fingerprint=fingerprint,
        )

    def _prepared_reply(self, thread_id: str) -> TelegramCoreReply | None:
        return engine().dispatch_restore(self._timeline.events(thread_id), TelegramCoreReply)
