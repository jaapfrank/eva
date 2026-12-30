"""Atomic PostgreSQL admission and reload for bounded action chains."""

from __future__ import annotations
from eva.contracts.timestamps import parse_utc_timestamp as _parse_timestamp
from eva.contracts.timestamps import require_utc_second as _require_utc_second

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal, cast
from uuid import UUID, uuid5

import sqlalchemy as sa

from eva.adapters.postgres.action_chain_validation_common import latest_event, select_scoped
from sqlalchemy.engine import Engine

from eva.adapters.postgres.action_chain_effect_validation import (
    is_cancelled_action_chain_effect as is_cancelled_action_chain_effect,
    is_completed_action_chain_effect as is_completed_action_chain_effect,
    is_prepared_action_chain_effect as is_prepared_action_chain_effect,
    validate_action_chain_effect,
)
from eva.adapters.postgres.action_chain_read_validation import (
    validate_action_chain_read,
)
from eva.adapters.postgres.action_chain_read_advance_validation import (
    validate_action_chain_read_advances,
)
from eva.adapters.postgres.action_chain_effect_progress_validation import (
    validate_action_chain_effect_advances,
)
from eva.adapters.postgres.catalog import metadata
from eva.adapters.postgres.operational_timeline import (
    TimelineScope,
    insert_initial_timeline_thread,
    transition_timeline_thread,
    operational_checkpoints,
    operational_events,
)
from eva.adapters.postgres.scope import PostgresScopedRole
from eva.application.task_runtime import engine as _native
from eva.application.action_chain import (
    ActionChainValidationError,
    ActionToolCatalog,
    action_chain_step_operation_id,
    action_chain_thread_id,
    validate_admitted_action_chain,
    validate_action_chain_requests,
)
from eva.contracts.canonical_json import canonical_sha256
from eva.contracts.execution import EffectAttempt as EffectAttempt, EffectIntent as EffectIntent
from eva.contracts.lifecycle import AttentionWake
from eva.contracts.planning import ModelAttempt as ModelAttempt, ModelDecision, ValidatedPlan

plans = metadata.tables["eva_core.plans"]
plan_steps = metadata.tables["eva_core.plan_steps"]
attention_items = metadata.tables["eva_core.attention_items"]
model_attempts = metadata.tables["eva_core.model_attempts"]
connector_bindings = metadata.tables["eva_core.connector_bindings"]
capability_manifests = metadata.tables["eva_core.capability_manifests"]
capability_activations = metadata.tables["eva_core.capability_activations"]
policy_pack_versions = metadata.tables["eva_core.policy_pack_versions"]
read_intents = metadata.tables["eva_effects.read_intents"]
effect_intents = metadata.tables["eva_effects.effect_intents"]
effect_attempts = metadata.tables["eva_effects.effect_attempts"]
effect_receipts = metadata.tables["eva_effects.effect_receipts"]
effect_readbacks = metadata.tables["eva_effects.effect_readbacks"]


class ActionChainLedgerError(RuntimeError):
    """Base failure for durable action-chain admission or reload."""


class ActionChainConflict(ActionChainLedgerError):
    """The episode generation already owns different durable plan bytes."""


class ActionChainNotFound(ActionChainLedgerError):
    """The requested scoped plan is absent."""


class ActionChainCorrupt(ActionChainLedgerError):
    """Stored rows no longer match their immutable admission authority."""


@dataclass(frozen=True, slots=True)
class StoredActionChainStep:
    logical_step_key: str
    plan_step_id: UUID
    dependency_step_ids: tuple[UUID, ...]
    state: str
    read_intent_id: UUID | None


@dataclass(frozen=True, slots=True)
class StoredActionChain:
    plan_id: UUID
    storage_episode_id: UUID
    model_attempt_id: UUID
    decision: ModelDecision
    plan: ValidatedPlan
    authority_snapshot: dict[str, Any]
    steps: tuple[StoredActionChainStep, ...]
    attention: AttentionWake
    retention_policy_id: str
    retention_until: datetime
    created_at: datetime


@dataclass(frozen=True, slots=True)
class ActionChainAdmission:
    disposition: Literal["inserted", "already_present"]
    chain: StoredActionChain


class PostgresActionChainLedger(PostgresScopedRole):
    """Own one atomic admission transaction; execute no external capability."""

    def __init__(
        self,
        engine: Engine,
        scope: TimelineScope,
        *,
        role: Literal["eva_runtime", "eva_dbos"] = "eva_runtime",
    ) -> None:
        if engine.url.get_backend_name() != "postgresql":
            raise ValueError("action-chain ledger requires PostgreSQL")
        self._engine = engine
        self._scope_value = scope
        self._role = role

    def admit(
        self,
        *,
        storage_episode_id: UUID,
        model_attempt_id: UUID,
        decision: ModelDecision,
        plan: ValidatedPlan,
        catalog: ActionToolCatalog,
        retention_policy_id: str,
        retention_until: datetime,
        occurred_at: datetime,
    ) -> ActionChainAdmission:
        authority_snapshot = catalog.authority_snapshot()
        try:
            validate_action_chain_requests(decision, catalog)
            catalog_sha256 = validate_admitted_action_chain(
                decision, plan, authority_snapshot
            )
        except ActionChainValidationError as error:
            raise ActionChainConflict(str(error)) from error
        _require_retention(
            retention_policy_id=retention_policy_id,
            retention_until=retention_until,
            occurred_at=occurred_at,
            deadline=_parse_timestamp(plan.deadline),
        )
        plan_sha256 = canonical_sha256(plan)
        plan_id = _plan_id(
            self._scope_value.installation_id,
            storage_episode_id,
            plan.generation,
            plan_sha256,
        )

        with self._engine.begin() as connection:
            self._scope(connection)
            connection.execute(
                sa.text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
                {
                    "key": (
                        f"action-chain:{self._scope_value.tenant_id}:"
                        f"{self._scope_value.installation_id}:{storage_episode_id}:"
                        f"{plan.generation}"
                    )
                },
            )
            existing_id = connection.scalar(
                sa.select(plans.c.plan_id).where(
                    plans.c.tenant_id == self._scope_value.tenant_id,
                    plans.c.installation_id == self._scope_value.installation_id,
                    plans.c.episode_id == storage_episode_id,
                    plans.c.generation == plan.generation,
                )
            )
            if existing_id is not None:
                chain = self._load(connection, existing_id)
                if (
                    chain.plan_id != plan_id
                    or chain.storage_episode_id != storage_episode_id
                    or chain.model_attempt_id != model_attempt_id
                    or chain.decision != decision
                    or chain.plan != plan
                    or chain.authority_snapshot != authority_snapshot
                    or chain.retention_policy_id != retention_policy_id
                    or chain.retention_until != retention_until
                ):
                    raise ActionChainConflict(
                        "episode generation already owns different action-chain bytes"
                    )
                return ActionChainAdmission("already_present", chain)

            self._validate_model_attempt(
                connection,
                storage_episode_id=storage_episode_id,
                generation=plan.generation,
                model_attempt_id=model_attempt_id,
                decision=decision,
            )
            parent, steps, attention, events = _native().journal_insert(
                self._scope_value, storage_episode_id, model_attempt_id, decision, plan,
                authority_snapshot, catalog_sha256, plan_id, plan_sha256,
                retention_policy_id, retention_until, occurred_at,
            )
            connection.execute(sa.insert(plans).values(**parent))
            for step in steps:
                connection.execute(sa.insert(plan_steps).values(**step))
            for event in events:
                insert_initial_timeline_thread(connection, cast(TimelineScope, self._scope_value), **event)
            connection.execute(sa.insert(attention_items).values(**attention))
            chain = self._load(connection, plan_id)
        return ActionChainAdmission("inserted", chain)

    def load(self, plan_id: UUID) -> StoredActionChain:
        with self._engine.connect() as connection:
            transaction = connection.begin()
            try:
                self._scope(connection)
                return self._load(connection, plan_id)
            finally:
                transaction.rollback()

    def load_in_transaction(
        self, connection: sa.Connection, plan_id: UUID
    ) -> StoredActionChain:
        """Reload authority while a caller owns the root transaction and locks."""

        if not connection.in_transaction() or connection.in_nested_transaction():
            raise ActionChainConflict("action-chain reload requires a root transaction")
        return self._load(connection, plan_id)

    def _validate_model_attempt(
        self,
        connection: sa.Connection,
        *,
        storage_episode_id: UUID,
        generation: int,
        model_attempt_id: UUID,
        decision: ModelDecision,
    ) -> None:
        row = connection.execute(
            select_scoped(model_attempts, self._scope_value).where(
                model_attempts.c.attempt_id == model_attempt_id,
            )
        ).one_or_none()
        _native().journal_attempt(row, storage_episode_id, generation, decision)

    def _load(self, connection: sa.Connection, plan_id: UUID) -> StoredActionChain:
        row = connection.execute(
            select_scoped(plans, self._scope_value).where(
                plans.c.plan_id == plan_id,
            )
        ).one_or_none()
        if row is None:
            raise ActionChainNotFound("action chain does not exist")
        native = _native()
        plan, plan_sha256 = native.journal_plan(row, plan_id, self._scope_value.installation_id)
        root_thread_id = action_chain_thread_id(plan)
        admission, root_current = _origin_data(
            connection,
            self._scope_value,
            thread_id=root_thread_id,
            event_type="ACTION_CHAIN_ADMITTED",
            operation_id=root_thread_id,
            phase="action_chain_admitted",
            deadline=plan.deadline,
            occurred_at=row.created_at,
        )
        decision, authority_snapshot = native.journal_chain_read(
            self, connection, admission, row, plan, plan_id, plan_sha256,
        )
        step_rows = connection.execute(
            select_scoped(plan_steps, self._scope_value).where(
                plan_steps.c.plan_id == plan_id,
            )
            .order_by(plan_steps.c.created_at, plan_steps.c.logical_step_key)
        ).all()
        by_key = {stored.logical_step_key: stored for stored in step_rows}
        if len(by_key) != len(step_rows) or set(by_key) != {
            step.step_id for step in plan.steps
        }:
            raise ActionChainCorrupt("stored plan-step membership differs")
        stored_steps: list[StoredActionChainStep] = []
        expected_admission_ids: list[dict[str, str]] = []
        resolved_ids = {key: by_key[key].plan_step_id for key in by_key}
        for step in plan.steps:
            stored = by_key[step.step_id]
            mode, step_record, expected_step_admission = native.journal_step(
                row, plan, plan_id, plan_sha256, step, stored, resolved_ids,
            )
            operation_id = action_chain_step_operation_id(plan, step.step_id)
            step_admission, step_current = _origin_data(
                connection,
                self._scope_value,
                thread_id=operation_id,
                event_type="ACTION_CHAIN_STEP_ADMITTED",
                operation_id=operation_id,
                phase="action_chain_step_admitted",
                deadline=plan.deadline,
                occurred_at=row.created_at,
            )
            if step_admission != expected_step_admission:
                raise ActionChainCorrupt("step admission event differs")
            if mode == "read":
                validate_action_chain_read(
                    connection,
                    self._scope_value,
                    plan_id=plan_id,
                    plan=plan,
                    decision=decision,
                    authority_snapshot=authority_snapshot,
                    plan_row=row,
                    step=step,
                    stored=stored,
                    current_event_data=step_current,
                    corrupt=ActionChainCorrupt,
                )
            elif mode == "effect":
                validate_action_chain_effect(
                    connection,
                    self._scope_value,
                    plan_id,
                    plan,
                    decision,
                    authority_snapshot,
                    row,
                    step,
                    stored,
                    step_current,
                    ActionChainCorrupt,
                )
            expected_admission_ids.append(
                {
                    "logical_step_key": step.step_id,
                    "plan_step_id": str(stored.plan_step_id),
                }
            )
            stored_steps.append(step_record)
        effect_transition_context, effect_released_step_ids = (
            validate_action_chain_effect_advances(
                connection,
                self._scope_value,
                plan_id=plan_id,
                plan=plan,
                step_rows=step_rows,
                root_current=root_current,
                corrupt=ActionChainCorrupt,
            )
        )
        read_transition_context = validate_action_chain_read_advances(
            connection,
            self._scope_value,
            plan_id=plan_id,
            plan=plan,
            step_rows=step_rows,
            root_current=root_current,
            effect_released_step_ids=effect_released_step_ids,
            corrupt=ActionChainCorrupt,
        )
        normal_transition_context = effect_transition_context or read_transition_context
        current_states = {row.plan_step_id: row.state for row in step_rows}
        if any(
            row.state == "pending"
            and row.dependency_step_ids
            and all(
                current_states.get(dependency) == "succeeded"
                for dependency in row.dependency_step_ids
            )
            for row in step_rows
        ):
            raise ActionChainCorrupt("eligible dependent step was not released")
        if admission.get("step_ids") != expected_admission_ids:
            raise ActionChainCorrupt("admission step IDs differ")

        attention_id = uuid5(plan_id, "continuation:1")
        attention_row = connection.execute(
            select_scoped(attention_items, self._scope_value).where(
                attention_items.c.attention_id == attention_id,
            )
        ).one_or_none()
        if attention_row is None:
            raise ActionChainCorrupt("action-chain continuation attention is absent")
        attention = native.journal_attention(attention_row, attention_id, plan, row)
        cancellation_context = _validate_action_chain_effect_cancellation(
            connection,
            self._scope_value,
            plan_id=plan_id,
            plan=plan,
            step_rows=step_rows,
            attention=attention,
            attention_revision=int(attention_row.revision),
            root_current=root_current,
            corrupt=ActionChainCorrupt,
        )
        native.journal_transition(
            attention_row, attention, plan_id, root_current, normal_transition_context, cancellation_context,
        )
        return StoredActionChain(
            plan_id=plan_id,
            storage_episode_id=row.episode_id,
            model_attempt_id=row.model_attempt_id,
            decision=decision,
            plan=plan,
            authority_snapshot=authority_snapshot,
            steps=tuple(stored_steps),
            attention=attention,
            retention_policy_id=str(row.retention_policy_id),
            retention_until=row.retention_until,
            created_at=row.created_at,
        )


class PostgresActionChainStore(PostgresScopedRole):
    """Share PostgreSQL, scope, role, and ledger setup across chain stores."""

    _postgres_error: str
    _scope_value: TimelineScope

    def __init__(
        self,
        engine: Engine,
        scope: TimelineScope,
        *,
        role: Literal["eva_runtime", "eva_dbos"] = "eva_runtime",
    ) -> None:
        if engine.url.get_backend_name() != "postgresql":
            raise ValueError(
                self._postgres_error.format(
                    result_kind=getattr(self, "_result_kind", "")
                )
            )
        self._engine = engine
        self._scope_value = scope
        self._role = role
        self._ledger = PostgresActionChainLedger(engine, scope, role=role)

    def _step_update(self, step_id: UUID, state: str, revision: int, now: datetime) -> sa.Update:
        """Scope and fence the step. The caller adds the operation-specific intent predicates."""
        c = plan_steps.c
        return sa.update(plan_steps).where(
            c.tenant_id == self._scope_value.tenant_id,
            c.installation_id == self._scope_value.installation_id,
            c.plan_step_id == step_id, c.state == state, c.revision == revision,
        ).values(revision=int(revision) + 1, updated_at=now)

    def _record_step(self, connection: sa.Connection, chain: StoredActionChain, checkpoint: sa.Row,
                     suffix: str, now: datetime, **change) -> None:
        """Append to the locked step under its existing revision and plan deadline."""
        operation_id = checkpoint.thread_id
        transition_timeline_thread(
            connection, self._scope_value, thread_id=operation_id, operation_id=operation_id,
            expected_revision=int(checkpoint.revision), checkpoint_id=f"checkpoint:{operation_id}:{suffix}",
            occurred_at=now, deadline=_parse_timestamp(chain.plan.deadline), **change,
        )


def _origin_data(
    connection: sa.Connection,
    scope: TimelineScope,
    *,
    thread_id: str,
    event_type: str,
    operation_id: str,
    phase: str,
    deadline: str,
    occurred_at: datetime,
) -> tuple[dict[str, Any], dict[str, Any]]:
    event = connection.execute(
        select_scoped(operational_events, scope).where(
            operational_events.c.thread_id == thread_id,
            operational_events.c.sequence == 1,
        )
    ).one_or_none()
    data = _native().journal_origin(event, event_type, thread_id, operation_id, phase, deadline, occurred_at)
    current = _current_timeline_data(
        connection,
        scope,
        thread_id=thread_id,
        operation_id=operation_id,
        deadline=deadline,
        root=event_type == "ACTION_CHAIN_ADMITTED",
    )
    return data, current


def _current_timeline_data(
    connection: sa.Connection,
    scope: TimelineScope,
    *,
    thread_id: str,
    operation_id: str,
    deadline: str,
    root: bool,
) -> dict[str, Any]:
    checkpoint = connection.execute(
        select_scoped(operational_checkpoints, scope).where(
            operational_checkpoints.c.thread_id == thread_id,
        )
    ).one_or_none()
    latest = connection.execute(
        latest_event(scope, thread_id)
    ).one_or_none()
    return _native().journal_current(checkpoint, latest, operation_id, deadline, root)


def _validate_action_chain_effect_cancellation(
    connection: sa.Connection,
    scope: TimelineScope,
    *,
    plan_id: UUID,
    plan: ValidatedPlan,
    step_rows: list[sa.Row],
    attention: AttentionWake,
    attention_revision: int,
    root_current: dict[str, Any],
    corrupt: type[RuntimeError],
) -> dict[str, Any] | None:
    """Accept exactly one owner-bound cancellation before provider I/O."""

    native = _native()
    cancelled = native.journal_cancelled(step_rows, attention, plan, corrupt)
    if cancelled is None:
        return None
    step_row, step = cancelled
    intent_row = connection.execute(
        select_scoped(effect_intents, scope).where(
            effect_intents.c.effect_intent_id == step_row.effect_intent_id,
        )
    ).one_or_none()
    if intent_row is None:
        raise corrupt("cancelled action-chain effect intent is absent")
    operation_id = action_chain_step_operation_id(plan, step.step_id)
    child = _latest_timeline_event(connection, scope, operation_id, corrupt)
    root_operation_id = action_chain_thread_id(plan)
    root = _latest_timeline_event(connection, scope, root_operation_id, corrupt)
    child_context = native.journal_cancel_context(intent_row, step_row, plan_id, child, root, corrupt)
    provider_call_count = connection.execute(
        sa.select(sa.func.count())
        .select_from(operational_events)
        .where(
            operational_events.c.tenant_id == scope.tenant_id,
            operational_events.c.installation_id == scope.installation_id,
            operational_events.c.thread_id == operation_id,
            operational_events.c.event_type
            == "ACTION_CHAIN_EFFECT_PROVIDER_CALL_STARTED",
        )
    ).scalar_one()
    attempts = connection.execute(
        select_scoped(effect_attempts, scope).where(
            effect_attempts.c.effect_intent_id == step_row.effect_intent_id,
        )
        .order_by(effect_attempts.c.ordinal)
    ).all()
    receipt_and_readback_count = sum(
        int(
            connection.scalar(
                sa.select(sa.func.count())
                .select_from(table)
                .where(
                    table.c.tenant_id == scope.tenant_id,
                    table.c.installation_id == scope.installation_id,
                    table.c.effect_intent_id == step_row.effect_intent_id,
                )
            )
        )
        for table in (effect_receipts, effect_readbacks)
    )
    native.journal_cancel_history(
        child_context, attempts, intent_row, int(provider_call_count), receipt_and_readback_count,
        attention, attention_revision, plan_id, root_current, corrupt,
    )
    return child_context


def _latest_timeline_event(
    connection: sa.Connection,
    scope: TimelineScope,
    thread_id: str,
    corrupt: type[RuntimeError],
) -> sa.Row:
    event = connection.execute(
        latest_event(scope, thread_id)
    ).one_or_none()
    if (
        event is None
        or canonical_sha256(event.payload) != bytes(event.payload_sha256).hex()
        or set(event.payload) != {"checkpoint", "data"}
    ):
        raise corrupt("cancelled action-chain timeline event differs")
    return event


def _plan_id(
    installation_id: UUID,
    storage_episode_id: UUID,
    generation: int,
    plan_sha256: str,
) -> UUID:
    return uuid5(
        installation_id,
        f"action-plan:{storage_episode_id}:{generation}:{plan_sha256}",
    )


def _require_retention(
    *,
    retention_policy_id: str,
    retention_until: datetime,
    occurred_at: datetime,
    deadline: datetime,
) -> None:
    if not retention_policy_id or len(retention_policy_id) > 192:
        raise ValueError("retention policy ID is invalid")
    _require_utc_second(occurred_at, "occurred_at")
    _require_utc_second(retention_until, "retention_until")
    if deadline < occurred_at:
        raise ValueError("action-chain deadline precedes admission")
    if retention_until < deadline:
        raise ValueError("retention ends before the action-chain deadline")


__all__ = [
    "ActionChainAdmission",
    "ActionChainConflict",
    "ActionChainCorrupt",
    "ActionChainLedgerError",
    "ActionChainNotFound",
    "PostgresActionChainLedger",
    "StoredActionChain",
    "StoredActionChainStep",
    "capability_activations",
    "capability_manifests",
    "connector_bindings",
    "read_intents",
]
