"""Durable admission for installation-scoped background resource budgets."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
import hashlib
from typing import Any
import re

import sqlalchemy as sa
from sqlalchemy.engine import Engine

from eva.adapters.postgres.operational_timeline import (
    CHECKPOINT_EVENT_JOIN,
    _state_from_row,
    locked_checkpoint,
    lock_timeline_key,
    thread_filter,
    CheckpointConflict,
    CheckpointState,
    OperationalTimelineError,
    PostgresOperationalTimeline,
    TimelineScope,
    insert_initial_timeline_thread,
    operational_checkpoints,
    operational_events,
    transition_timeline_thread as transition_timeline_thread,
)
from eva.adapters.postgres.scope import PostgresScopedRole
from eva.application.task_runtime import engine as task_engine
from eva.application.memory import ConversationMemoryDocument, MemoryRetentionReceipt
from eva.contracts.runtime_budget import RuntimeResourceBudget


@dataclass(frozen=True, slots=True)
class BackgroundReflectionAdmission:
    """One durable daily allow/deny decision without exposing a principal ID."""

    admitted: bool
    day: str
    person_used: int
    installation_used: int
    reason: str


@dataclass(frozen=True, slots=True)
class MemoryStorageAdmission:
    """Durable hierarchical record/byte decision for one semantic document."""

    admitted: bool
    replayed: bool
    content_bytes: int
    person_records_used: int
    person_bytes_used: int
    group_records_used: int | None
    group_bytes_used: int | None
    project_records_used: int | None
    project_bytes_used: int | None
    installation_records_used: int
    installation_bytes_used: int
    retention_until: str | None
    reason: str


@dataclass(frozen=True, slots=True)
class MemoryExpiryJob:
    """One leased Hindsight deletion whose retry is safe after a crash."""

    state: CheckpointState
    bank_id: str
    document_id: str
    document_sha256: str
    content_sha256: str
    retention_until: str
    principal_sha256: str
    source_message_id: str | None = None


class PostgresDailyReflectionBudget:
    """Serialize daily reflection usage on Eva's existing append-only timeline."""

    def __init__(
        self,
        engine: Engine,
        *,
        tenant_id: str,
        installation_id: str,
        resource_budget: RuntimeResourceBudget,
    ) -> None:
        if (
            resource_budget.tenant_id != tenant_id
            or resource_budget.installation_id != installation_id
        ):
            raise ValueError("reflection budget crossed its runtime scope")
        self._tenant_id = tenant_id
        self._installation_id = installation_id
        self._timeline = PostgresOperationalTimeline(engine, TimelineScope.for_installation(tenant_id, installation_id))
        self._person_limit = resource_budget.background_reflections_per_person_day
        self._installation_limit = (
            resource_budget.background_reflections_per_installation_day
        )
        self._source_budget_sha256 = resource_budget.source_budget_sha256

    @staticmethod
    def _day(now: datetime) -> str:
        if now.tzinfo is None or now.utcoffset() is None or now.microsecond:
            raise ValueError("reflection budget time must be whole-second UTC")
        return now.astimezone(UTC).date().isoformat()

    @staticmethod
    def _principal_sha256(principal_id: str) -> str:
        if not principal_id.strip() or len(principal_id) > 240:
            raise ValueError("reflection budget principal is invalid")
        return hashlib.sha256(principal_id.encode("utf-8")).hexdigest()

    def _counts(self, day, thread_id):
        events = self._timeline.events(thread_id)
        if not events:
            raise OperationalTimelineError("reflection budget timeline is empty")
        return task_engine().reflection_counts(self, events[-1].payload.get("data"), day)

    def _current_counts(self, day):
        thread_id = f"runtime-reflections:{day}"
        try:
            self._timeline.load(thread_id)
        except OperationalTimelineError as error:
            if str(error) == "thread does not exist":
                return 0, {}
            raise
        return self._counts(day, thread_id)

    def read_usage_counts(self, *, principal_id: str, now: datetime) -> tuple[int, int]:
        """Read pinned legacy counters without reserving, resetting or changing policy."""
        day = self._day(now)
        principal = self._principal_sha256(principal_id)
        used, people = self._current_counts(day)
        return people.get(principal, 0), used

    def has_installation_capacity(self, *, now: datetime) -> bool:
        """Read the existing allowance; actual execution still reserves its slot."""
        used, _people = self._current_counts(self._day(now))
        return used < self._installation_limit

    def admit_background_reflection(
        self,
        *,
        tenant_id: str,
        installation_id: str,
        principal_id: str,
        now: datetime,
        reservation_id: str | None = None,
        spread_over_day: bool = False,
    ) -> BackgroundReflectionAdmission:
        """Consume at most one slot; revision conflicts are retried, never widened."""

        if tenant_id != self._tenant_id or installation_id != self._installation_id:
            raise ValueError("reflection admission crossed its runtime scope")
        day = self._day(now)
        if type(spread_over_day) is not bool:
            raise ValueError("reflection pacing must be boolean")
        utc_now = now.astimezone(UTC)
        principal_sha256 = self._principal_sha256(principal_id)
        thread_id = f"runtime-reflections:{day}"
        for _attempt in range(32):
            try:
                state = self._timeline.load(thread_id)
            except OperationalTimelineError as error:
                if str(error) == (
                    "checkpoint projection differs from append-only timeline"
                ):
                    continue
                if str(error) != "thread does not exist":
                    raise
                installation_used = 0
                people: dict[str, int] = {}
                state = None
            else:
                installation_used, people = self._counts(day, thread_id)
            data, decision = task_engine().reflection_decision(
                self, day, utc_now, principal_sha256, people, installation_used, spread_over_day)
            event = "RUNTIME_REFLECTION_RESERVED" if decision.admitted else "RUNTIME_REFLECTION_BLOCKED"
            revision = 1 if state is None else state.revision + 1
            fields: dict[str, Any] = dict(thread_id=thread_id, checkpoint_id=f"{thread_id}:{revision}",
                          occurred_at=utc_now, operation_id=reservation_id, data=data,
                          event_type=event, phase="reflection_budget_active")
            try:
                if state is None:
                    self._timeline.create_thread(**fields)
                else:
                    self._timeline.transition(**fields, expected_revision=state.revision, status="active")
            except CheckpointConflict:
                continue
            return decision
        raise OperationalTimelineError("reflection budget admission remained busy")


    def record_reflection_completed(self, *, tenant_id: str, installation_id: str,
                                    principal_id: str, admission: BackgroundReflectionAdmission,
                                    receipt: object, now: datetime) -> None:
        """Retain the settled idle operation, not merely its budget reservation.

        Only opaque identifiers and digests enter the existing timeline. A
        duplicate receipt is idempotent; this method never starts maintenance.
        """
        if tenant_id != self._tenant_id or installation_id != self._installation_id:
            raise ValueError('reflection completion crossed its runtime scope')
        if not isinstance(admission, BackgroundReflectionAdmission) or not admission.admitted:
            raise ValueError('reflection completion has no admitted reservation')
        self._day(now)
        principal = self._principal_sha256(principal_id)
        matches = [event for event in self._timeline.events(f'runtime-reflections:{admission.day}')
            if event.event_type == 'RUNTIME_REFLECTION_RESERVED'
            and event.payload.get('data', {}).get('principal_sha256') == principal
            and event.payload['data'].get('person_limit') == self._person_limit
            and event.payload['data'].get('installation_limit') == self._installation_limit
            and event.payload['data'].get('source_budget_sha256') == self._source_budget_sha256
            and event.payload['data'].get('person_used',
                event.payload['data'].get('people', {}).get(principal)) == admission.person_used
            and event.payload['data'].get('installation_used') == admission.installation_used]
        if len(matches) != 1:
            raise ValueError('reflection completion reservation differs')
        identifiers = {}
        for key in ('bank_id', 'mental_model_id', 'operation_id'):
            value = getattr(receipt, key, None)
            if not isinstance(value, str) or not value.strip() or len(value) > 512:
                raise ValueError('reflection completion identifier invalid')
            identifiers[key.removesuffix('_id') + '_sha256'] = hashlib.sha256(value.encode()).hexdigest()
        digests = {}
        for key in ('before_content_sha256', 'after_content_sha256', 'source_evidence_sha256',
                    'observation_error_type'):
            value = getattr(receipt, key, None)
            if value is not None and (not isinstance(value, str) or not re.fullmatch(r'[0-9a-f]{64}', value)):
                raise ValueError('reflection completion digest invalid')
            digests[key] = value
        count = getattr(receipt, 'source_fact_count', 0)
        if type(count) is not int or count < 0 or count > 1_000_000:
            raise ValueError('reflection completion source count invalid')
        if (digests['after_content_sha256'] is not None
                and (digests['source_evidence_sha256'] is None or count == 0)):
            raise ValueError('reflection completion lacks source evidence')
        reservation_hash = matches[0].payload_sha256
        if isinstance(reservation_hash, bytes):
            reservation_hash = reservation_hash.hex()
        data = {'contract': 'EvaIdleReflectionCompleted/v1',
            'principal_sha256': principal, **identifiers, **digests,
            'source_fact_count': count, 'reservation_payload_sha256': reservation_hash,
            'disposition': getattr(receipt, 'disposition', None)}
        if data['disposition'] not in {'created', 'refreshed'}:
            raise ValueError('reflection completion disposition invalid')
        thread = f"memory-reflection:{principal}:{identifiers['operation_sha256']}"
        existing = self._timeline.events(thread)
        if existing:
            if (len(existing) != 1 or existing[0].event_type != 'MEMORY_REFLECTION_COMPLETED'
                    or existing[0].payload.get('data') != data):
                raise ValueError('reflection completion replay differs')
            return
        self._timeline.create_thread(thread_id=thread, checkpoint_id=thread + ':completed',
            occurred_at=now.astimezone(UTC), data=data, event_type='MEMORY_REFLECTION_COMPLETED',
            phase='reflection_completed', status='completed')


class PostgresMemoryStorageBudget(PostgresScopedRole):
    """Keep conversation-memory records and UTF-8 bytes inside owner limits.

    The append-only events contain hashes, byte counts and the provider deletion
    address, never the memory content.  One installation advisory lock makes
    the person, group, project and installation checks one atomic reservation
    across runtime processes. Capacity is released only after Hindsight has
    acknowledged deletion, so an overdue provider cannot make the physical
    store silently exceed any configured cap.
    """

    _role = "eva_runtime"

    def __init__(
        self,
        engine: Engine,
        *,
        tenant_id: str,
        installation_id: str,
        resource_budget: RuntimeResourceBudget,
        removal_lease_seconds: int = 60,
    ) -> None:
        if (
            resource_budget.tenant_id != tenant_id
            or resource_budget.installation_id != installation_id
        ):
            raise ValueError("memory storage budget crossed its runtime scope")
        if not 1 <= removal_lease_seconds <= 3_600:
            raise ValueError("memory removal lease is outside 1..3600 seconds")
        if engine.url.get_backend_name() != "postgresql":
            raise ValueError("memory storage budget requires PostgreSQL")
        self._engine = engine
        self._tenant_id = tenant_id
        self._installation_id = installation_id
        self._scope_value = TimelineScope.for_installation(tenant_id, installation_id)
        self._timeline = PostgresOperationalTimeline(engine, self._scope_value)
        self._person_record_limit = resource_budget.memory_records_per_person
        self._person_byte_limit = resource_budget.memory_bytes_per_person
        self._group_record_limit = resource_budget.memory_records_per_group
        self._group_byte_limit = resource_budget.memory_bytes_per_group
        self._project_record_limit = resource_budget.memory_records_per_project
        self._project_byte_limit = resource_budget.memory_bytes_per_project
        self._installation_record_limit = (
            resource_budget.memory_records_per_installation
        )
        self._installation_byte_limit = resource_budget.memory_bytes_per_installation
        self._retention_days = resource_budget.retention_days
        self._source_budget_sha256 = resource_budget.source_budget_sha256
        self._removal_lease_seconds = removal_lease_seconds

    @staticmethod
    def _require_now(now: datetime) -> datetime:
        if now.tzinfo is None or now.utcoffset() != UTC.utcoffset(now):
            raise ValueError("memory budget time must be timezone-aware UTC")
        if now.microsecond:
            raise ValueError("memory budget time must use whole seconds")
        return now

    @staticmethod
    def _timestamp(value: datetime) -> str:
        return value.strftime("%Y-%m-%dT%H:%M:%SZ")

    @staticmethod
    def _parse_timestamp(value: object, *, label: str) -> datetime:
        if not isinstance(value, str):
            raise OperationalTimelineError(f"memory storage {label} is malformed")
        try:
            parsed = datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
        except ValueError as error:
            raise OperationalTimelineError(
                f"memory storage {label} is malformed"
            ) from error
        return parsed

    @staticmethod
    def _principal_sha256(principal_id: str) -> str:
        if not principal_id.strip() or len(principal_id) > 240:
            raise ValueError("memory storage principal is invalid")
        return hashlib.sha256(principal_id.encode("utf-8")).hexdigest()

    @staticmethod
    def _scope_sha256(value: str, *, label: str) -> str:
        if not value.strip() or len(value) > 240:
            raise ValueError(f"memory storage {label} is invalid")
        return hashlib.sha256(value.encode("utf-8")).hexdigest()

    @staticmethod
    def _document_sha256(document_id: str) -> str:
        if not document_id.strip() or len(document_id) > 1_024:
            raise ValueError("memory storage document ID is invalid")
        return hashlib.sha256(document_id.encode("utf-8")).hexdigest()

    @staticmethod
    def _first_data(payload: object) -> dict[str, object]:
        if not isinstance(payload, dict):
            raise OperationalTimelineError("memory storage event is malformed")
        data = payload.get("data")
        if not isinstance(data, dict):
            raise OperationalTimelineError("memory storage event is malformed")
        return data

    def _active_reservations(self, *columns):
        return (
            sa.select(*columns)
            .select_from(operational_events.join(operational_checkpoints, CHECKPOINT_EVENT_JOIN))
            .where(
                operational_events.c.tenant_id == self._scope_value.tenant_id,
                operational_events.c.installation_id == self._scope_value.installation_id,
                operational_events.c.sequence == 1,
                operational_events.c.event_type == "MEMORY_STORAGE_RESERVED",
                operational_checkpoints.c.phase.notin_(("memory_storage_blocked", "memory_storage_removed")),
            )
        )

    def _usage(self, connection, descriptor):
        """One snapshot covers every applicable scope and any legacy reservations."""
        data = operational_events.c.payload["data"]
        size = sa.cast(data["content_bytes"].astext, sa.BigInteger)
        columns = []
        for field in ("principal_sha256", "group_sha256", "project_sha256"):
            value = descriptor[field]
            if value is None:
                columns.extend((sa.null(), sa.null()))
                continue
            match = data[field].astext == value
            columns.extend((sa.func.count().filter(match),
                            sa.func.coalesce(sa.func.sum(size).filter(match), 0)))
        legacy = (sa.func.count().filter(data["contract"].astext == "EvaMemoryStorageAdmission/v1")
                  if descriptor["group_sha256"] is not None or descriptor["project_sha256"] is not None
                  else sa.literal(0))
        statement = self._active_reservations(
            *columns, sa.func.count(), sa.func.coalesce(sa.func.sum(size), 0), legacy)
        return tuple(None if n is None else int(n) for n in connection.execute(statement).one())

    def admit_memory(
        self, document: ConversationMemoryDocument, *, now: datetime
    ) -> MemoryStorageAdmission:
        """Atomically reserve one record and its exact UTF-8 byte length."""

        now = self._require_now(now)
        native = task_engine()
        data = native.resource_descriptor(self, document)
        retention_until = now + timedelta(days=self._retention_days)
        thread_id = f"memory-storage:{data['document_sha256']}"

        with self._engine.begin() as connection:
            self._scope(connection)
            lock_timeline_key(connection, self._scope_value, "memory-storage:installation")
            existing = connection.execute(
                sa.select(
                    operational_checkpoints.c.phase,
                    operational_events.c.payload,
                )
                .select_from(operational_checkpoints.join(operational_events, CHECKPOINT_EVENT_JOIN))
                .where(
                    thread_filter(operational_checkpoints, self._scope_value, thread_id),
                    operational_events.c.sequence == 1,
                )
            ).one_or_none()
            decision = native.resource_admission(
                self, data, self._usage(connection, data), existing, self._timestamp(retention_until))
            if decision.replayed:
                return decision
            admitted = decision.admitted
            insert_initial_timeline_thread(
                connection,
                self._scope_value,
                thread_id=thread_id,
                checkpoint_id=f"{thread_id}:admission",
                occurred_at=now,
                data=data,
                event_type=(
                    "MEMORY_STORAGE_RESERVED" if admitted else "MEMORY_STORAGE_BLOCKED"
                ),
                phase=(
                    "memory_storage_reserved" if admitted else "memory_storage_blocked"
                ),
                status="active" if admitted else "completed",
                deadline=retention_until if admitted else None,
            )
        return decision

    def can_accept_late_receipt(self, document: ConversationMemoryDocument, *, now: datetime) -> bool:
        state = self._timeline.load("memory-storage:" + self._document_sha256(document.document_id))
        return (state.phase in {"memory_storage_reserved", "memory_storage_retained"}
                and state.deadline is not None and state.deadline > now)

    def mark_retained(
        self,
        document: ConversationMemoryDocument,
        receipt: MemoryRetentionReceipt,
        *,
        now: datetime,
    ) -> CheckpointState:
        """Bind provider success before the durable outbox is completed."""

        return task_engine().memory_keep(self, document, receipt, self._require_now(now))

    def _queued_source_matches(self, connection, document_sha256, document):
        from eva.adapters.postgres.memory_outbox import conversation_memory_document_from_outbox_data
        source = connection.execute(sa.select(operational_events.c.payload).where(
            thread_filter(operational_events, self._scope_value, f"memory-retain:{document_sha256}"),
            operational_events.c.sequence == 1,
            operational_events.c.event_type == "MEMORY_RETAIN_QUEUED",
        )).one_or_none()
        return (source is not None
                and conversation_memory_document_from_outbox_data(self._first_data(source.payload)) == document)

    def _locked_erasure(self, connection, document_sha256, missing):
        self._scope(connection)
        lock_timeline_key(connection, self._scope_value, "memory-storage:installation")
        thread_id = f"memory-storage:{document_sha256}"
        row = locked_checkpoint(connection, self._scope_value, thread_id)
        if row is None:
            raise OperationalTimelineError(missing)
        state = _state_from_row(row)
        events = self._timeline._event_groups(connection, (thread_id,))[thread_id]
        if not events or events[0].sequence != 1:
            raise OperationalTimelineError("memory storage event is malformed")
        return state, events

    def request_pending_erasure(
        self, document: ConversationMemoryDocument, *, bank_id: str,
        now: datetime, source_message_id: str,
    ) -> MemoryExpiryJob | None:
        """Lease an admitted unfinished source; never manufacture retained proof."""
        now = self._require_now(now)
        if document.tenant_id != self._tenant_id or document.installation_id != self._installation_id:
            raise ValueError("memory pending erasure crossed its runtime scope")
        if (not isinstance(bank_id, str)
                or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", bank_id)
                or not isinstance(source_message_id, str) or not source_message_id.strip()
                or len(source_message_id) > 240 or source_message_id != document.source_ref):
            raise ValueError("memory pending erasure source or bank is invalid")
        native = task_engine()
        expected = native.resource_descriptor(self, document)
        with self._engine.begin() as connection:
            state, events = self._locked_erasure(connection, expected["document_sha256"],
                                                "memory pending erasure differs from its admission")
            retained, job = native.memory_pending(
                self, connection, state, events, document, bank_id, source_message_id, now, expected)
        if retained:
            return self.request_erasure(principal_id=document.principal_id, document_id=document.document_id,
                                        now=now, source_message_id=source_message_id)
        return job

    def request_erasure(
        self,
        *,
        principal_id: str,
        document_id: str,
        now: datetime,
        source_message_id: str | None = None,
    ) -> MemoryExpiryJob | None:
        """Lease one exact principal-scoped delete before calling Hindsight."""

        now = self._require_now(now)
        principal_sha256 = self._principal_sha256(principal_id)
        if source_message_id is not None and (
            not source_message_id.strip() or len(source_message_id) > 240
        ):
            raise ValueError("memory erasure source message is invalid")
        document_sha256 = self._document_sha256(document_id)
        with self._engine.begin() as connection:
            state, events = self._locked_erasure(connection, document_sha256, "memory erasure target does not exist")
            return task_engine().memory_erase(
                self, connection, state, events, principal_sha256, document_id, document_sha256, source_message_id, now)

    def claim_expired(
        self, *, now: datetime, limit: int = 64
    ) -> tuple[MemoryExpiryJob, ...]:
        """Lease expired deletes; a crash becomes an idempotent DELETE retry."""

        now = self._require_now(now)
        if not 1 <= limit <= 256:
            raise ValueError("memory expiry limit is outside 1..256")
        with self._engine.begin() as connection:
            self._scope(connection)
            rows = connection.execute(
                sa.select(operational_checkpoints)
                .where(
                    operational_checkpoints.c.tenant_id == self._scope_value.tenant_id,
                    operational_checkpoints.c.installation_id
                    == self._scope_value.installation_id,
                    operational_checkpoints.c.thread_id.startswith("memory-storage:"),
                    operational_checkpoints.c.phase.in_(
                        ("memory_storage_retained", "memory_storage_removing")
                    ),
                    operational_checkpoints.c.status.in_(
                        ("active", "waiting_for_proof")
                    ),
                    operational_checkpoints.c.deadline <= now,
                )
                .order_by(
                    operational_checkpoints.c.deadline,
                    operational_checkpoints.c.thread_id,
                )
                .limit(limit)
                .with_for_update(skip_locked=True)
            ).all()
            if not rows:
                return ()
            # Use one ordered, hash-checked history batch in the transaction
            # that already owns the leases. Every timeline stays tenant-scoped.
            states = tuple(_state_from_row(row) for row in rows)
            histories = self._timeline._event_groups(connection, (state.thread_id for state in states))
            return task_engine().memory_expire(self, connection, states, histories, now)

    def mark_removed(self, job: MemoryExpiryJob, *, now: datetime) -> CheckpointState:
        return task_engine().memory_tombstone(self, job, self._require_now(now))


__all__ = [
    "BackgroundReflectionAdmission",
    "MemoryExpiryJob",
    "MemoryStorageAdmission",
    "PostgresDailyReflectionBudget",
    "PostgresMemoryStorageBudget",
]
