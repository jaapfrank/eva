"""Corruption-sensitive validation for prepared effect verification reads."""

from __future__ import annotations

from datetime import datetime
from uuid import UUID, uuid5 as uuid5

import sqlalchemy as sa

from eva.adapters.postgres.action_chain_validation_common import binding_differs as binding_differs, select_scoped

from eva.adapters.postgres.action_chain_read_validation import (
    validate_authorized_action_chain_read,
)
from eva.adapters.postgres.catalog import metadata
from eva.adapters.postgres.operational_timeline import (
    TimelineScope,
    operational_checkpoints,
    operational_events,
)
from eva.application.task_runtime import engine as _native
from eva.contracts.connector_rpc import ConnectorInvokeSuccess
from eva.contracts.evidence import EvidenceEnvelopeV2
from eva.contracts.execution import (
    CapabilityManifest,
    ConnectorBinding,
    EffectAttempt,
    EffectIntent,
    EffectReadback,
    EffectReceipt,
    ReadAttempt,
    ReadIntent,
    ReadObservation,
    ResourceScope,
)
from eva.contracts.planning import ValidatedPlan
from eva.application.action_chain_effect_readback_results import (
    project_action_chain_effect_readback,
)


capability_activations = metadata.tables["eva_core.capability_activations"]
capability_manifests = metadata.tables["eva_core.capability_manifests"]
connector_bindings = metadata.tables["eva_core.connector_bindings"]
policy_pack_versions = metadata.tables["eva_core.policy_pack_versions"]
read_intents = metadata.tables["eva_effects.read_intents"]
read_attempts = metadata.tables["eva_effects.read_attempts"]
read_observations = metadata.tables["eva_effects.read_observations"]
effect_attempts = metadata.tables["eva_effects.effect_attempts"]
effect_receipts = metadata.tables["eva_effects.effect_receipts"]
effect_readbacks = metadata.tables["eva_effects.effect_readbacks"]
evidence_envelopes = metadata.tables["eva_evidence.evidence_envelopes"]


def validate_action_chain_effect_readback_preparation(
    connection: sa.Connection,
    scope: TimelineScope,
    *,
    effect_row: sa.Row,
    plan_id: UUID,
    plan_step_id: UUID,
    plan: ValidatedPlan,
    policy_sha256: str,
    retention_policy_id: str,
    retention_until: datetime,
    corrupt: type[RuntimeError],
) -> None:
    rows = verification_rows(connection, scope, effect_row.effect_intent_id)
    if not rows:
        return
    if len(rows) != 1:
        raise corrupt("effect verification intent cardinality differs")
    row = rows[0]
    try:
        effect, attempt, receipt = accepted_effect(connection, scope, effect_row)
        intent = ReadIntent.model_validate(row.payload)
        activation, manifest, binding = readback_authority(
            connection,
            scope,
            activation_id=row.capability_activation_id,
            binding_id=UUID(effect.connector_binding_id),
            resource_scope=effect.resource_scope,
            effect=effect,
            policy_sha256=policy_sha256,
        )
    except (TypeError, ValueError) as error:
        raise corrupt("effect verification authority is invalid") from error
    request_payload = _native().journal_read_intent(
        effect, effect_row, row, receipt, manifest, activation, intent, plan_step_id, corrupt,
    )
    _validate_thread(
        connection,
        scope,
        intent=intent,
        intent_row=row,
        request_payload=request_payload,
        effect=effect,
        attempt=attempt,
        receipt=receipt,
        activation=activation,
        manifest=manifest,
        binding=binding,
        plan_id=plan_id,
        plan_step_id=plan_step_id,
        plan=plan,
        policy_sha256=policy_sha256,
        retention_policy_id=retention_policy_id,
        retention_until=retention_until,
        created_at=row.created_at,
        corrupt=corrupt,
    )


def accepted_effect(
    connection: sa.Connection,
    scope: TimelineScope,
    effect_row: sa.Row,
    *,
    lock: bool = False,
) -> tuple[EffectIntent, EffectAttempt, EffectReceipt]:
    attempt_statement = select_scoped(effect_attempts, scope).where(
        effect_attempts.c.effect_intent_id == effect_row.effect_intent_id,
    )
    receipt_statement = select_scoped(effect_receipts, scope).where(
        effect_receipts.c.effect_intent_id == effect_row.effect_intent_id,
    )
    if lock:
        attempt_statement = attempt_statement.with_for_update(read=True)
    attempts = connection.execute(attempt_statement).all()
    receipts = connection.execute(receipt_statement).all()
    return _native().journal_accepted(effect_row, attempts, receipts)


def readback_authority(
    connection: sa.Connection,
    scope: TimelineScope,
    *,
    activation_id: UUID,
    binding_id: UUID,
    resource_scope: ResourceScope,
    effect: EffectIntent,
    policy_sha256: str,
    lock: bool = False,
) -> tuple[sa.Row, CapabilityManifest, ConnectorBinding]:
    activation = _row(
        connection,
        capability_activations,
        scope,
        "activation_id",
        activation_id,
        lock=lock,
    )
    manifest_row = _row(
        connection,
        capability_manifests,
        scope,
        "capability_manifest_id",
        None if activation is None else activation.capability_manifest_id,
        # Release manifests are immutable and intentionally not runtime-lockable.
        lock=False,
    )
    binding_row = _row(
        connection, connector_bindings, scope, "binding_id", binding_id, lock=lock
    )
    policy_statement = (
        None
        if activation is None
        else select_scoped(policy_pack_versions, scope).where(
            policy_pack_versions.c.policy_id == activation.policy_id,
            policy_pack_versions.c.policy_version == activation.policy_pack_version,
        )
    )
    if policy_statement is not None and lock:
        policy_statement = policy_statement.with_for_update(read=True)
    policy = (
        None
        if policy_statement is None
        else connection.execute(policy_statement).one_or_none()
    )
    return _native().journal_read_authority(
        activation, manifest_row, binding_row, policy, binding_id, resource_scope, effect, policy_sha256,
    )


def _validate_thread(
    connection: sa.Connection,
    scope: TimelineScope,
    *,
    intent: ReadIntent,
    intent_row: sa.Row,
    request_payload: dict[str, object],
    effect: EffectIntent,
    attempt: EffectAttempt,
    receipt: EffectReceipt,
    activation: sa.Row,
    manifest: CapabilityManifest,
    binding: ConnectorBinding,
    plan_id: UUID,
    plan_step_id: UUID,
    plan: ValidatedPlan,
    policy_sha256: str,
    retention_policy_id: str,
    retention_until: datetime,
    created_at: datetime,
    corrupt: type[RuntimeError],
) -> None:
    thread_id = effect_readback_thread_id(UUID(intent.read_intent_id))
    checkpoint = connection.execute(
        select_scoped(operational_checkpoints, scope).where(
            operational_checkpoints.c.thread_id == thread_id,
        )
    ).one_or_none()
    events = connection.execute(
        select_scoped(operational_events, scope).where(
            operational_events.c.thread_id == thread_id,
        )
        .order_by(operational_events.c.sequence)
    ).all()
    native = _native()
    native.journal_read_prepared(
        events, checkpoint, thread_id, intent, request_payload, activation, binding, attempt,
        receipt, plan_id, plan_step_id, policy_sha256, created_at, corrupt,
    )
    attempts = connection.execute(
        select_scoped(read_attempts, scope).where(
            read_attempts.c.read_intent_id == UUID(intent.read_intent_id),
        )
    ).all()
    current_data = native.journal_read_dispatch(
        events, checkpoint, attempts, thread_id, intent, created_at, corrupt,
    )
    if current_data is None:
        return
    validate_authorized_action_chain_read(
        connection,
        scope,
        plan=plan,
        intent=intent,
        intent_row=intent_row,
        action_arguments=request_payload,
        manifest=manifest,
        binding=binding,
        capability_manifest_id=activation.capability_manifest_id,
        attempt_row=attempts[0],
        current_event_data=current_data,
        operation_id=thread_id,
        retention_policy_id=retention_policy_id,
        retention_until=retention_until,
        allow_terminal=len(events) == 4,
        corrupt=corrupt,
    )
    _validate_physical_readback(
        connection,
        scope,
        effect=effect,
        receipt=receipt,
        intent=intent,
        attempt_rows=attempts,
        current_event_data=current_data,
        retention_policy_id=retention_policy_id,
        retention_until=retention_until,
        corrupt=corrupt,
    )


def _validate_physical_readback(
    connection: sa.Connection,
    scope: TimelineScope,
    *,
    effect: EffectIntent,
    receipt: EffectReceipt,
    intent: ReadIntent,
    attempt_rows: list[sa.Row],
    current_event_data: dict[str, object],
    retention_policy_id: str,
    retention_until: datetime,
    corrupt: type[RuntimeError],
) -> None:
    rows = connection.execute(
        select_scoped(effect_readbacks, scope).where(
            effect_readbacks.c.effect_intent_id == UUID(effect.effect_intent_id),
        )
    ).all()
    if not rows:
        return
    if len(rows) != 1 or len(attempt_rows) != 1:
        raise corrupt("physical effect readback cardinality differs")
    try:
        attempt = ReadAttempt.model_validate(attempt_rows[0].payload)
        observation_row = connection.execute(
            select_scoped(read_observations, scope).where(
                read_observations.c.read_attempt_id == UUID(attempt.read_attempt_id),
            )
        ).one()
        observation = ReadObservation.model_validate(observation_row.payload)
        evidence_row = connection.execute(
            select_scoped(evidence_envelopes, scope).where(
                evidence_envelopes.c.evidence_id == UUID(observation.evidence_ref),
            )
        ).one()
        evidence = EvidenceEnvelopeV2.model_validate(evidence_row.payload)
        provider_result = ConnectorInvokeSuccess.model_validate(
            current_event_data.get("provider_result")
        )
        projected = project_action_chain_effect_readback(
            effect=effect,
            receipt=receipt,
            read_intent=intent,
            read_attempt=attempt,
            observation=observation,
            evidence=evidence,
            provider_result=provider_result,
        )
        stored = EffectReadback.model_validate(rows[0].payload)
    except (
        TypeError,
        ValueError,
        sa.exc.MultipleResultsFound,
        sa.exc.NoResultFound,
    ) as error:
        raise corrupt("physical effect readback proof is invalid") from error
    _native().journal_physical(
        rows[0], stored, projected.readback, retention_policy_id, retention_until, corrupt,
    )


def verification_rows(
    connection: sa.Connection, scope: TimelineScope, effect_intent_id: UUID
) -> list[sa.Row]:
    return list(
        connection.execute(
            select_scoped(read_intents, scope).where(
                read_intents.c.effect_intent_id == effect_intent_id,
                read_intents.c.purpose == "effect_verify",
            )
        ).all()
    )


def _row(
    connection: sa.Connection,
    table: sa.Table,
    scope: TimelineScope,
    key: str,
    value: UUID | None,
    *,
    lock: bool = False,
) -> sa.Row | None:
    if value is None:
        return None
    statement = select_scoped(table, scope).where(
        table.c[key] == value,
    )
    if lock:
        statement = statement.with_for_update(read=True)
    return connection.execute(statement).one_or_none()


def effect_readback_thread_id(read_intent_id: UUID) -> str:
    return f"action-chain-effect-readback:{read_intent_id}"


__all__ = [
    "accepted_effect",
    "effect_readback_thread_id",
    "readback_authority",
    "validate_action_chain_effect_readback_preparation",
    "verification_rows",
]
