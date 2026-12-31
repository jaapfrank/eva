"""PostgreSQL-backed active conversation history for the Living Core."""

from __future__ import annotations

from contextlib import contextmanager
from collections.abc import Iterator
from dataclasses import dataclass, replace
from datetime import UTC, datetime
import hashlib
import re
from typing import Any, TypeGuard
from uuid import uuid4

import sqlalchemy as sa

from eva.adapters.postgres.operational_timeline import (
    redact_event,
    thread_filter,
    CheckpointConflict,
    CheckpointState,
    PostgresOperationalTimeline,
    TimelineScope,
    TimelineNotFound,
    operational_events,
    operational_checkpoints,
    insert_initial_timeline_thread,
)
from eva.adapters.postgres.scope import PostgresScopedRole, try_execution_lock
from eva.application import action_timing
from eva.application.conversation import (
    ConversationConflict,
    ConversationExecutionLimitReached as ConversationExecutionLimitReached,
    ConversationStopped,
    ConversationModelUsage,
    ConversationTurn,
    GroundedReply,
    RecentConversationMessage,
)
from eva.application.task_runtime import engine as _actions
from eva.contracts.canonical_json import canonical_sha256


_SHA256 = re.compile(r"^[0-9a-f]{64}$")


def _string_list(value: object, *, nonempty_items: bool = False) -> TypeGuard[list[str]]:
    return isinstance(value, list) and all(isinstance(item, str) and (not nonempty_items or bool(item))
                                           for item in value)


@dataclass(frozen=True, slots=True)
class ConversationContentErasureReceipt:
    """Non-content proof that one raw message exchange was redacted."""

    operation_sha256: str
    principal_sha256: str
    message_sha256: str
    erased_at: str
    redacted_event_count: int
    replayed: bool


def _replayed_reply(reply: GroundedReply) -> GroundedReply:
    # Preserve the committed reply verbatim, but do not meter its delivery again.
    from eva.application.voice_context import current_voice_context

    voice = current_voice_context()
    if voice is not None and voice.on_replay is not None:
        voice.on_replay(reply)
    return reply


class PostgresConversationJournal(PostgresScopedRole):
    """Commit raw chat events before semantic projection or model generation."""

    _role = "eva_runtime"
    _scope_value: TimelineScope

    def __init__(self, engine: sa.Engine, scope: TimelineScope, *, maximum_model_requests: int = 32) -> None:
        if type(maximum_model_requests) is not int or maximum_model_requests < 1:
            raise ValueError("conversation request limit must be a positive integer")
        self._maximum_model_requests = maximum_model_requests
        self._engine = engine
        self._scope_value = scope
        self._timeline = PostgresOperationalTimeline(engine, scope)

    @staticmethod
    def _require_compacted_content(data: dict[str, Any]):
        """Validate metadata-only journal content without reconstructing raw text."""
        return _actions().conversation_compaction(data)

    @staticmethod
    def _timestamp(value: str) -> datetime:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))

    @contextmanager
    def execution(self, turn: ConversationTurn) -> Iterator[None]:
        # Match the journal's message identity. Even a conflicting principal or
        # changed ingress must not create a parallel run for this message slot.
        key = canonical_sha256({
            "tenant_id": str(self._scope_value.tenant_id),
            "installation_id": str(self._scope_value.installation_id),
            "thread_id": self._thread_id(turn),
        })
        with try_execution_lock(self._engine, f"eva:conversation:{key}") as acquired:
            if not acquired:
                raise ConversationConflict("conversation message is already running")
            with action_timing.capture(turn):
                yield

    def admit(self, turn: ConversationTurn) -> CheckpointState:
        return self._admission(turn, replay=False)[0]

    def admit_or_replay(self, turn: ConversationTurn) -> GroundedReply | None:
        """Inside execution(turn), a newly inserted ingress cannot have a prior answer."""
        reply = self._admission(turn, replay=True)[1]
        return _replayed_reply(reply) if reply is not None else None

    def _admission(self, turn: ConversationTurn, *, replay: bool) -> tuple[CheckpointState, GroundedReply | None]:
        thread_id = self._thread_id(turn)
        data = self._ingress_data(turn)
        at = self._timestamp(turn.occurred_at)
        try:
            state = self._timeline.create_thread(
                thread_id=thread_id,
                checkpoint_id=f"conversation:{turn.message_id}:ingress",
                occurred_at=at,
                data=data,
            )
            return state, None
        except CheckpointConflict:
            # Keep ingress validation and the checkpoint on the same snapshot.
            if replay:
                state, events = self._timeline.load_with_events(thread_id)
            else:
                state, events = self._timeline.load_with_events(thread_id, journal_order=True)
            _actions().journal_ingress(self, events, data, at)
            return state, _actions().conversation_committed(turn, events) if replay else None

    def admit_household_ingress(self, turn: ConversationTurn, *, validate_current) -> ConversationTurn:
        """Canonical first receipt only for an already server-bound household turn."""
        validate_current(turn)
        _actions().journal_server(turn, True)
        return self._server_ingress(turn, validate_current)

    def admit_voice_ingress(self, turn: ConversationTurn) -> ConversationTurn:
        """Owner voice requests use the first server timestamp, never a client timestamp."""
        _actions().journal_server(turn, False)
        return self._server_ingress(turn, None)

    def _server_ingress(self, turn: ConversationTurn, validate_current) -> ConversationTurn:
        try:
            self.admit(turn)
            return turn
        except ConversationConflict:
            events = self._timeline.events(self._thread_id(turn))
            if not events or events[0].event_type != "INGRESS_COMMITTED":
                raise
            payload = events[0].payload
            if not isinstance(payload, dict) or payload.get("data") != self._ingress_data(turn):
                raise
            at = events[0].occurred_at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
            admitted = replace(turn, occurred_at=at)
            if validate_current is not None:
                validate_current(admitted)
            self.admit(admitted)
            return admitted

    @staticmethod
    def _stop_identity(principal_id: str, conversation_id: str, message_id: str) -> dict[str, str]:
        return {
            "principal_id": principal_id,
            "conversation_id": conversation_id,
            "message_id": message_id,
        }

    @staticmethod
    def _stop_thread_id(identity: dict[str, str]) -> str:
        return "conversation-stop:" + canonical_sha256({**identity})

    def _stop_fence(self, connection: sa.Connection, identity: dict[str, str]) -> None:
        key = canonical_sha256({
            "scope": [str(self._scope_value.tenant_id), str(self._scope_value.installation_id)],
            "turn": {**identity},
        })
        connection.execute(sa.text(
            "SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"
        ), {"key": f"eva:conversation-stop:{key}"})

    def _marker_exists(
        self, connection: sa.Connection, thread_id: str,
        event_type: str, data: dict[str, str],
    ) -> bool:
        rows = connection.execute(sa.select(
            operational_events.c.event_type, operational_events.c.payload,
        ).where(
            thread_filter(operational_events, self._scope_value, thread_id),
        )).all()
        if not rows:
            return False
        if len(rows) != 1 or rows[0].event_type != event_type or rows[0].payload.get("data") != data:
            raise ConversationConflict("conversation control marker differs")
        return True

    def admit_dispatch(self, turn: ConversationTurn, operation_id: str) -> None:
        """Order step-start admission and stop under the same short transaction lock.

        A step admitted before stop may finish; after stop no new admission is
        possible. The marker is not evidence that an external effect succeeded.
        """
        identity = self._stop_identity(turn.principal_id, turn.conversation_id, turn.message_id)
        with self._engine.begin() as connection:
            self._scope(connection)
            self._stop_fence(connection, identity)
            if self._marker_exists(connection, self._stop_thread_id(identity),
                                   "CONVERSATION_STOP_REQUESTED", identity):
                raise ConversationStopped("conversation has a durable stop request")
            data = {**identity, "operation_id": operation_id}
            thread_id = "conversation-dispatch:" + canonical_sha256({**data})
            if not self._marker_exists(connection, thread_id, "CONVERSATION_DISPATCH_ADMITTED", data):
                insert_initial_timeline_thread(
                    connection, self._scope_value, thread_id=thread_id,
                    checkpoint_id=f"{thread_id}:admitted", data={**data},
                    occurred_at=datetime.now(tz=UTC).replace(microsecond=0),
                    event_type="CONVERSATION_DISPATCH_ADMITTED",
                    phase="dispatch_admitted", status="completed",
                )

    def begin_model_request(self, turn: ConversationTurn) -> str:
        """Persist possible provider work before I/O, ordered against owner stop.

        An admission can crash before reaching the provider. Until a result is
        recorded, both actual dispatch and any provider usage remain uncertain.
        """
        # A normal model phase already has a durable ingress. Avoid a failing
        # INSERT and three separate reads. A standalone caller may still need
        # to create the ingress and recheck it after a competing admission.
        thread_id = self._thread_id(turn)
        try:
            _, events = self._timeline.load_with_events(thread_id, journal_order=True)
        except TimelineNotFound:
            self.admit(turn)
            events = self._timeline.events(thread_id)
        _actions().journal_ingress(self, events, self._ingress_data(turn), self._timestamp(turn.occurred_at))
        if _actions().conversation_committed(turn, events) is not None:
            raise ConversationConflict("conversation already has a reply")
        return self._begin_model_request(turn)

    def _begin_model_request(self, turn: ConversationTurn) -> str:
        """Record usage admission; callers establish their own execution origin."""
        identity = self._stop_identity(turn.principal_id, turn.conversation_id, turn.message_id)
        request_id = str(uuid4())
        thread_id = f"conversation-model:{request_id}"
        with self._engine.begin() as connection:
            self._scope(connection)
            self._stop_fence(connection, identity)
            if self._marker_exists(connection, self._stop_thread_id(identity),
                                   "CONVERSATION_STOP_REQUESTED", identity):
                raise ConversationStopped("conversation has a durable stop request")
            payload = operational_events.c.payload["data"]
            admitted = connection.execute(sa.select(payload).where(
                operational_events.c.tenant_id == self._scope_value.tenant_id,
                operational_events.c.installation_id == self._scope_value.installation_id,
                operational_events.c.model_message_key == identity["message_id"][:120],
                operational_events.c.event_type == "CONVERSATION_MODEL_ADMITTED",
                *(payload[key].astext == value for key, value in identity.items()),
            )).scalars().all()
            maximum = _actions().journal_limit(admitted, self._maximum_model_requests)
            insert_initial_timeline_thread(
                connection, self._scope_value, thread_id=thread_id,
                checkpoint_id=f"{thread_id}:admitted",
                data={**identity, "request_id": request_id, "maximum_requests": maximum},
                occurred_at=action_timing.model_time(turn, request_id, 1),
                event_type="CONVERSATION_MODEL_ADMITTED", phase="model_admitted",
                status="active",
            )
        return request_id

    def complete_model_request(
        self, turn: ConversationTurn, request_id: str, usage: ConversationModelUsage,
        *, outcome: str = "succeeded", local_stream_closed: bool | None = None,
    ) -> None:
        if local_stream_closed is not None and local_stream_closed is not True:
            raise ValueError("local stream observation is invalid")
        if outcome not in ("succeeded", "failed"):
            raise ValueError("model request outcome is invalid")
        # Recording already admitted work must remain possible after stop.
        identity = self._stop_identity(turn.principal_id, turn.conversation_id, turn.message_id)
        thread_id = f"conversation-model:{request_id}"
        try:
            state, events = self._timeline.load_with_events(thread_id)
        except TimelineNotFound:
            raise ConversationConflict("model request admission differs") from None
        data = _actions().journal_result(events, identity, request_id, usage, outcome, local_stream_closed)
        if data is None:
            return
        self._timeline.transition(
            thread_id=thread_id, expected_revision=state.revision,
            checkpoint_id=f"{thread_id}:recorded", phase="model_recorded",
            status="completed", event_type="CONVERSATION_MODEL_RECORDED",
            occurred_at=action_timing.model_time(turn, request_id, 2), data=data,
        )

    def record_model_memory_context(self, turn: ConversationTurn, request_id: str,
                                    *, style_mirror_sha256: str) -> None:
        """Bind a recalled mirror digest to a particular admitted model request.

        This proves context supply, not that the model understood or followed it.
        No memory content is copied into accounting or public diagnostics.
        """
        if not isinstance(style_mirror_sha256, str) or not _SHA256.fullmatch(style_mirror_sha256):
            raise ValueError('model style mirror digest is invalid')
        identity = self._stop_identity(turn.principal_id, turn.conversation_id, turn.message_id)
        model = f'conversation-model:{request_id}'
        thread = f'conversation-model-memory:{request_id}'
        grouped = self._timeline.events_for_threads((model, thread))
        admission = grouped[model]
        admitted = admission[0].payload.get("data") if admission else None
        if (not admission or admission[0].event_type != 'CONVERSATION_MODEL_ADMITTED'
                or not isinstance(admitted, dict) or admitted.get("request_id") != request_id
                or any(admitted.get(k) != v for k, v in identity.items())):
            raise ConversationConflict('model memory context has no matching admission')
        data = {**identity, 'request_id': request_id, 'style_mirror_sha256': style_mirror_sha256}
        existing = grouped[thread]
        if existing:
            if (len(existing) != 1 or existing[0].event_type != 'CONVERSATION_MODEL_MEMORY_CONTEXT'
                    or existing[0].payload.get('data') != data):
                raise ConversationConflict('model memory context differs')
            return
        self._timeline.create_thread(thread_id=thread, checkpoint_id=thread + ':context',
            occurred_at=datetime.now(tz=UTC).replace(microsecond=0), data={**data},
            event_type='CONVERSATION_MODEL_MEMORY_CONTEXT', phase='model_memory_bound', status='completed')

    def model_usage(self, turn: ConversationTurn) -> ConversationModelUsage:
        """Known totals across restarts; missing results retain explicit uncertainty.

        For unknown requests the attempt count includes one admitted request,
        not a claim about actual provider dispatch or internal retry counts.
        """
        identity = self._stop_identity(turn.principal_id, turn.conversation_id, turn.message_id)
        with self._engine.begin() as connection:
            self._scope(connection)
            data = operational_events.c.payload["data"]
            rows = connection.execute(sa.select(
                operational_events.c.event_type, data.label("data"),
            ).where(
                operational_events.c.tenant_id == self._scope_value.tenant_id,
                operational_events.c.installation_id == self._scope_value.installation_id,
                operational_events.c.model_message_key == identity["message_id"][:120],
                operational_events.c.event_type.in_((
                    "CONVERSATION_MODEL_ADMITTED", "CONVERSATION_MODEL_RECORDED",
                )),
                *(data[key].astext == value for key, value in identity.items()),
            )).all()
        return _actions().conversation_usage(rows)

    def request_conversation_stop(
        self, *, principal_id: str, conversation_id: str, request_message_id: str | None = None,
        target_message_id: str | None = None,
    ) -> int:
        """Snapshot unfinished turns owned by this principal in this conversation.

        New turns admitted after this snapshot remain usable. No browser-supplied
        principal or cross-conversation task identity is used by the runtime.
        """
        snapshot_id = None if request_message_id is None else (
            "conversation-stop-targets:" + canonical_sha256({**self._stop_identity(
                principal_id, conversation_id, request_message_id,
            )})
        )
        snapshot = [] if snapshot_id is None else self._timeline.events(snapshot_id)
        if snapshot:
            targets = _actions().journal_targets(snapshot, principal_id, conversation_id,
                                                 request_message_id, target_message_id, False)
        else:
            with self._engine.begin() as connection:
                self._scope(connection)
                data = operational_events.c.payload["data"]
                rows = connection.execute(sa.select(data.label("data")).select_from(
                    operational_events.join(operational_checkpoints, sa.and_(
                        operational_events.c.tenant_id == operational_checkpoints.c.tenant_id,
                        operational_events.c.installation_id == operational_checkpoints.c.installation_id,
                        operational_events.c.thread_id == operational_checkpoints.c.thread_id,
                    ))
                ).where(
                    operational_events.c.tenant_id == self._scope_value.tenant_id,
                    operational_events.c.installation_id == self._scope_value.installation_id,
                    operational_events.c.event_type == "INGRESS_COMMITTED",
                    data["kind"].astext == "conversation_ingress",
                    data["principal_id"].astext == principal_id,
                    data["conversation_id"].astext == conversation_id,
                    operational_checkpoints.c.status == "active",
                    *(() if target_message_id is None else (data["message_id"].astext == target_message_id,)),
                    *( () if request_message_id is None else
                       (data["message_id"].astext != request_message_id,) ),
                )).all()
            targets = [row.data.get("message_id") for row in rows]
            if not _string_list(targets, nonempty_items=True):
                raise ConversationConflict("conversation stop target is malformed")
            if snapshot_id is not None:
                with self._engine.begin() as connection:
                    self._scope(connection)
                    insert_initial_timeline_thread(
                        connection, self._scope_value, thread_id=snapshot_id,
                        checkpoint_id=f"{snapshot_id}:targets",
                        occurred_at=datetime.now(tz=UTC).replace(microsecond=0),
                        data={"principal_id": principal_id, "conversation_id": conversation_id,
                              "request_message_id": request_message_id, "targets": [*sorted(targets)]},
                        event_type="CONVERSATION_STOP_TARGETS", phase="targets_snapshotted",
                        status="completed",
                    )
        for message_id in targets:
            self._record_stop(principal_id, conversation_id, message_id)
        return len(targets)

    def request_turn_stop(self, turn: ConversationTurn, *, request_message_id: str | None = None) -> str:
        """Stop an exact trusted ingress even if model admission has not arrived."""
        target_message_id = turn.message_id
        if request_message_id is not None:
            command_identity = self._stop_identity(turn.principal_id, turn.conversation_id, request_message_id)
            snapshot_id = "conversation-stop-targets:" + canonical_sha256({**command_identity})
            with self._engine.begin() as connection:
                self._scope(connection)
                self._stop_fence(connection, command_identity)
                rows = connection.execute(sa.select(operational_events.c.event_type, operational_events.c.payload).where(
                    operational_events.c.tenant_id == self._scope_value.tenant_id,
                    operational_events.c.installation_id == self._scope_value.installation_id,
                    operational_events.c.thread_id == snapshot_id,
                )).all()
                if rows:
                    target_message_id = _actions().journal_targets(
                        rows, turn.principal_id, turn.conversation_id, request_message_id, None, True,
                    )[0]
                else:
                    insert_initial_timeline_thread(
                        connection, self._scope_value, thread_id=snapshot_id,
                        checkpoint_id=f"{snapshot_id}:targets", occurred_at=datetime.now(tz=UTC).replace(microsecond=0),
                        data={"principal_id": turn.principal_id, "conversation_id": turn.conversation_id,
                              "request_message_id": request_message_id, "targets": [target_message_id]},
                        event_type="CONVERSATION_STOP_TARGETS", phase="targets_snapshotted", status="completed",
                    )
        self._record_stop(turn.principal_id, turn.conversation_id, target_message_id)
        return target_message_id

    def _record_stop(self, principal_id: str, conversation_id: str, message_id: str) -> None:
        identity = self._stop_identity(principal_id, conversation_id, message_id)
        thread_id = self._stop_thread_id(identity)
        with self._engine.begin() as connection:
            self._scope(connection)
            self._stop_fence(connection, identity)
            if not self._marker_exists(connection, thread_id, "CONVERSATION_STOP_REQUESTED", identity):
                insert_initial_timeline_thread(
                    connection, self._scope_value, thread_id=thread_id,
                    checkpoint_id=f"{thread_id}:requested",
                    occurred_at=datetime.now(tz=UTC).replace(microsecond=0), data={**identity},
                    event_type="CONVERSATION_STOP_REQUESTED", phase="stop_requested", status="completed",
                )

    def ensure_running(self, turn: ConversationTurn) -> None:
        identity = self._stop_identity(turn.principal_id, turn.conversation_id, turn.message_id)
        events = self._timeline.events(self._stop_thread_id(identity))
        if not events:
            return
        if (len(events) != 1 or events[0].event_type != "CONVERSATION_STOP_REQUESTED"
                or events[0].payload.get("data") != identity):
            raise ConversationConflict("conversation stop record is malformed")
        raise ConversationStopped("conversation has a durable stop request")

    def commit_reply(
        self, turn: ConversationTurn, reply: GroundedReply
    ) -> GroundedReply:
        state, events = self._timeline.load_with_events(self._thread_id(turn))
        existing = _actions().conversation_committed(turn, events)
        if existing is not None:
            self._require_same_reply(existing, reply)
            return _replayed_reply(existing)
        try:
            self._timeline.transition(
                thread_id=state.thread_id,
                expected_revision=state.revision,
                checkpoint_id=f"conversation:{turn.message_id}:reply",
                phase="reply_committed",
                status="completed",
                event_type="REPLY_COMMITTED",
                occurred_at=self._timestamp(reply.generated_at),
                data={**self._reply_data(turn, reply), **action_timing.reply_metadata(turn)},
            )
            return reply
        except CheckpointConflict:
            existing = self.committed_reply(turn)
            if existing is None:
                raise ConversationConflict(
                    "conversation reply commit raced without a durable reply"
                ) from None
            self._require_same_reply(existing, reply)
            return existing

    def committed_reply(self, turn: ConversationTurn) -> GroundedReply | None:
        reply = _actions().conversation_committed(turn, self._timeline.events(self._thread_id(turn)))
        return _replayed_reply(reply) if reply is not None else None

    def load(self, turn: ConversationTurn) -> CheckpointState:
        return self._timeline.load(f"conversation:{turn.message_id}")

    def memory_queued(
        self,
        turn: ConversationTurn,
        completed: CheckpointState,
        *,
        operation_document_id: str,
    ) -> CheckpointState:
        return self._retain(turn, completed, operation_document_id, None)

    def memory_skipped(
        self, turn: ConversationTurn, completed: CheckpointState, *,
        operation_document_id: str, reason: str,
    ) -> CheckpointState:
        if reason is None:
            raise ConversationConflict("memory retention refusal reason is invalid")
        return self._retain(turn, completed, operation_document_id, reason)

    def _retain(self, turn: ConversationTurn, completed: CheckpointState, document_id: str,
                reason: str | None) -> CheckpointState:
        """One conditional transition for retention and content-free quota refusals."""
        data = _actions().journal_retention(turn, document_id, reason)
        suffix = "queued" if reason is None else "skipped"
        event_type = data["kind"].upper()
        thread_id = completed.thread_id

        def recorded(events, *, raced: bool = False) -> bool:
            for event in reversed(events):
                if event.event_type == event_type:
                    if isinstance(event.payload, dict) and event.payload.get("data") == data:
                        return True
                    if not raced:
                        raise ConversationConflict("memory retention replay differs" if reason is None
                                                   else "memory retention refusal replay differs")
            return False

        current, events = self._timeline.load_with_events(thread_id, journal_order=True)
        if recorded(events):
            return current
        try:
            return self._timeline.transition(
                thread_id=current.thread_id, expected_revision=current.revision,
                checkpoint_id=f"conversation:{turn.message_id}:memory-{suffix}",
                phase=f"memory_{suffix}", status="completed", event_type=event_type,
                occurred_at=self._timestamp(turn.occurred_at), data=data,
            )
        except CheckpointConflict:
            current, events = self._timeline.load_with_events(thread_id, journal_order=True)
            if recorded(events, raced=True):
                return current
            operation = "commit" if reason is None else "refusal"
            raise ConversationConflict(f"memory retention {operation} raced without a matching event") from None

    @staticmethod
    def _thread_id(turn: ConversationTurn) -> str:
        return f"conversation:{turn.message_id}"

    @staticmethod
    def _ingress_data(turn: ConversationTurn) -> dict[str, Any]:
        return _actions().conversation_journal_data(turn, None)

    @staticmethod
    def _reply_data(turn: ConversationTurn, reply: GroundedReply) -> dict[str, Any]:
        return _actions().conversation_journal_data(turn, reply)

    @staticmethod
    def _require_same_reply(durable: GroundedReply, candidate: GroundedReply) -> None:
        if durable != candidate:
            raise ConversationConflict(
                "conversation replay produced a different reply than the durable result"
            )

    def recent(
        self,
        turn: ConversationTurn,
        *,
        limit: int = 12,
        exclude_message_id: str | None = None,
    ) -> tuple[RecentConversationMessage, ...]:
        if not 1 <= limit <= 40:
            raise ValueError("recent conversation limit must be 1..40")
        statement = self._recent_statement(turn, limit + 2)
        with self._engine.connect() as connection:
            transaction = connection.begin()
            try:
                self._scope(connection)
                rows = connection.execute(statement).all()
            finally:
                transaction.rollback()
        return _actions().conversation_recent(self._engine, turn, rows, limit, exclude_message_id)

    def _recent_statement(self, turn: ConversationTurn, count: int):
        events = operational_events.c
        kinds = ("INGRESS_COMMITTED", "REPLY_COMMITTED")
        base = sa.select(
            events.event_type, events.occurred_at, events.thread_id, events.sequence, events.payload,
        ).where(
            events.tenant_id == self._scope_value.tenant_id,
            events.installation_id == self._scope_value.installation_id,
        )
        # Read each type in index order. Keep one global prefix including all
        # timestamp ties, even when one event type is far newer than the other.
        window = 128
        newest = sa.union_all(*(
            base.where(events.event_type == kind).order_by(events.occurred_at.desc())
            .fetch(window, with_ties=True) for kind in kinds
        )).order_by(sa.desc("occurred_at")).fetch(window, with_ties=True).subquery()

        def scoped(statement, columns):
            data = columns.payload["data"]
            return statement.where(
                data["conversation_id"].astext == turn.conversation_id,
                data["principal_id"].astext == turn.principal_id,
                data["project_id"].astext == turn.project_id,
                sa.not_(data.has_key("content_compaction")),
                sa.not_(data.has_key("content_erasure")),
            ).order_by(columns.occurred_at.desc(), columns.thread_id.desc(), columns.sequence.desc())

        # Only a full prefix proves the answer. Otherwise discard it and use
        # the complete scoped selection in the same PostgreSQL snapshot.
        hits = scoped(sa.select(newest), newest.c).limit(count).cte("recent_hits")
        complete = sa.select(sa.func.count()).select_from(hits).scalar_subquery() == count
        full = scoped(base.where(events.event_type.in_(kinds)), events)
        return sa.union_all(
            sa.select(hits).where(complete),
            full.limit(sa.case((complete, 0), else_=count)),
        ).order_by(sa.desc("occurred_at"), sa.desc("thread_id"), sa.desc("sequence"))

    def erase_message_content(
        self,
        *,
        principal_id: str | None = None,
        principal_sha256: str | None = None,
        message_id: str,
        operation_sha256: str,
        erased_at: datetime,
    ) -> ConversationContentErasureReceipt:
        """Physically redact only the raw ingress/reply text for one principal."""

        if (principal_id is None) == (principal_sha256 is None):
            raise ValueError("conversation erasure needs one principal binding")
        if principal_id is not None:
            if not principal_id.strip() or len(principal_id) > 240:
                raise ValueError("conversation erasure principal is invalid")
            principal_sha256 = hashlib.sha256(
                principal_id.encode("utf-8")
            ).hexdigest()
        elif not isinstance(principal_sha256, str) or not _SHA256.fullmatch(
            principal_sha256
        ):
            raise ValueError("conversation erasure principal hash is invalid")
        assert principal_sha256 is not None
        if not message_id.strip() or len(message_id) > 240:
            raise ValueError("conversation erasure message is invalid")
        if not _SHA256.fullmatch(operation_sha256):
            raise ValueError("conversation erasure operation hash is invalid")
        if (
            erased_at.tzinfo is None
            or erased_at.utcoffset() is None
            or erased_at.microsecond
        ):
            raise ValueError("conversation erasure time must be whole-second UTC")
        erased_at = erased_at.astimezone(UTC)
        erased_text = erased_at.strftime("%Y-%m-%dT%H:%M:%SZ")
        message_sha256 = hashlib.sha256(message_id.encode("utf-8")).hexdigest()
        erasure = {
            "contract": "EvaConversationContentErasure/v1",
            "erased_at": erased_text,
            "message_sha256": message_sha256,
            "operation_sha256": operation_sha256,
            "principal_sha256": principal_sha256,
            "status": "erased",
        }
        data = operational_events.c.payload["data"]
        with self._engine.begin() as connection:
            self._scope(connection)
            candidates = connection.execute(
                sa.select(operational_events)
                .where(
                    operational_events.c.tenant_id == self._scope_value.tenant_id,
                    operational_events.c.installation_id
                    == self._scope_value.installation_id,
                    operational_events.c.event_type.in_(
                        ["INGRESS_COMMITTED", "REPLY_COMMITTED"]
                    ),
                    data["message_id"].astext == message_id,
                )
                .order_by(operational_events.c.sequence)
            ).all()
            changes, existing = _actions().journal_redact(self, candidates, erasure)
            for row, payload, redacted_data in changes:
                if not redact_event(connection, row, payload, redacted_data):
                    raise ConversationConflict("conversation erasure target vanished")
            redacted = len(changes)
            if redacted == 0:
                return ConversationContentErasureReceipt(
                    operation_sha256=str(existing["operation_sha256"]),
                    principal_sha256=str(existing["principal_sha256"]),
                    message_sha256=str(existing["message_sha256"]),
                    erased_at=str(existing["erased_at"]),
                    redacted_event_count=0,
                    replayed=True,
                )
        return ConversationContentErasureReceipt(
            operation_sha256=operation_sha256,
            principal_sha256=principal_sha256,
            message_sha256=message_sha256,
            erased_at=erased_text,
            redacted_event_count=redacted,
            replayed=False,
        )

__all__ = ["ConversationContentErasureReceipt", "PostgresConversationJournal"]
