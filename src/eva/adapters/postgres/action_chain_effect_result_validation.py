"""Reload validation for one durable action-chain effect-provider result."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import UUID, uuid5

import sqlalchemy as sa

from eva.adapters.postgres.catalog import metadata
from eva.adapters.postgres.action_chain_validation_common import (
    connector_envelope,
    latest_event,
    select_scoped,
    parse_provider_result,
)
from eva.adapters.postgres.action_chain_effect_readback_validation import (
    validate_action_chain_effect_readback_preparation,
)
from eva.adapters.postgres.action_chain_effect_advance_validation import (
    effect_completion_context,
    project_stored_action_chain_effect_proof,
)
from eva.adapters.postgres.operational_timeline import (
    TimelineScope,
    operational_checkpoints,
    operational_events,
)
from eva.application.task_runtime import engine as _native
from eva.contracts.connector import ConnectorManifest
from eva.contracts.connector_rpc import (
    ConnectorInitializeRequest,
    ConnectorInvokeRequest,
)
from eva.contracts.evidence import EvidenceEnvelopeV2 as EvidenceEnvelopeV2
from eva.contracts.execution import (
    CapabilityGrant,
    CapabilityManifest,
    ConnectorBinding,
    CredentialGrant,
    EffectAttempt,
    EffectIntent,
    EffectReceipt as EffectReceipt,
)
from eva.contracts.planning import ValidatedPlan
from eva.application.effect_verification import EffectVerificationProjection
from eva.application.action_chain_effect_results import (
    ProjectedActionChainEffectResult,
    project_action_chain_effect_result,
)


effect_receipts = metadata.tables["eva_effects.effect_receipts"]
effect_readbacks = metadata.tables["eva_effects.effect_readbacks"]
evidence_envelopes = metadata.tables["eva_evidence.evidence_envelopes"]

_RESULT_KEYS = {
    "connector_manifest",
    "effect_attempt_terminal_payload_sha256",
    "effect_intent_terminal_payload_sha256",
    "effect_receipt_id",
    "effect_receipt_payload_sha256",
    "effect_terminal_state",
    "provider_evidence_id",
    "provider_evidence_payload_sha256",
    "provider_result",
    "provider_result_observed_at",
    "provider_result_recorded_at",
    "provider_result_sha256",
}


@dataclass(frozen=True, slots=True)
class ReconstructedActionChainEffectState:
    """Authorized pre-call state recovered from an authorized or terminal row."""

    intent: EffectIntent
    attempt: EffectAttempt
    terminal: bool
    verified: bool = False
    cancelled_before_call: bool = False


def validate_action_chain_effect_history(
    connection: sa.Connection,
    scope: TimelineScope,
    *,
    operation_id: str | UUID,
    plan_id: UUID,
    plan_step_id: UUID,
    state: ReconstructedActionChainEffectState,
    plan: ValidatedPlan,
    action_arguments: dict[str, object],
    action_resource: str,
    effect_verification: EffectVerificationProjection,
    capability_manifest: CapabilityManifest,
    binding: ConnectorBinding,
    capability_grant: CapabilityGrant,
    credential_grant: CredentialGrant,
    intent_row: sa.Row,
    attempt_row: sa.Row,
    expected_authorization_data: dict[str, object],
    retention_policy_id: str,
    retention_until: datetime,
    corrupt: type[RuntimeError],
) -> None:
    """Validate authorization, call claim and any terminal provider result."""

    latest = connection.execute(
        latest_event(scope, operation_id)
    ).one()
    checkpoint = connection.execute(
        select_scoped(operational_checkpoints, scope).where(
            operational_checkpoints.c.thread_id == operation_id,
        )
    ).one()
    verification_latest = None
    terminal_latest = latest
    terminal_checkpoint = checkpoint
    if state.verified:
        verification_latest = latest
        terminal_latest = connection.execute(
            select_scoped(operational_events, scope).where(
                operational_events.c.thread_id == operation_id,
                operational_events.c.sequence == int(latest.sequence) - 1,
            )
        ).one_or_none()
        terminal_payload = (
            None if terminal_latest is None else terminal_latest.payload.get("checkpoint")
        )
        if not isinstance(terminal_payload, dict):
            raise corrupt("verified effect provider checkpoint is absent")
        try:
            terminal_checkpoint = SimpleNamespace(
                phase=terminal_payload["phase"],
                status=terminal_payload["status"],
                updated_at=_parse_timestamp(terminal_payload["updated_at"]),
            )
        except (KeyError, TypeError, ValueError) as error:
            raise corrupt("verified effect provider checkpoint is invalid") from error
    if state.terminal:
        validate_action_chain_effect_terminal(
            connection,
            scope,
            plan=plan,
            action_arguments=action_arguments,
            authorized_intent=state.intent,
            authorized_attempt=state.attempt,
            capability_manifest=capability_manifest,
            binding=binding,
            capability_grant=capability_grant,
            credential_grant=credential_grant,
            intent_row=intent_row,
            attempt_row=attempt_row,
            current_event_data=terminal_latest.payload["data"],
            expected_authorization_data=expected_authorization_data,
            latest=terminal_latest,
            checkpoint=terminal_checkpoint,
            verified=state.verified,
            verified_at=(
                None if verification_latest is None else verification_latest.occurred_at
            ),
            retention_policy_id=retention_policy_id,
            retention_until=retention_until,
            corrupt=corrupt,
        )
        validate_action_chain_effect_readback_preparation(
            connection,
            scope,
            effect_row=intent_row,
            plan_id=plan_id,
            plan_step_id=plan_step_id,
            plan=plan,
            policy_sha256=plan.policy_sha256,
            retention_policy_id=retention_policy_id,
            retention_until=retention_until,
            corrupt=corrupt,
        )
        if state.verified:
            proof, readback, observation = project_stored_action_chain_effect_proof(
                connection,
                scope,
                effect_intent_id=intent_row.effect_intent_id,
                projection=effect_verification,
                resource=action_resource,
                arguments=action_arguments,
                provider_accepted_at=attempt_row.updated_at,
                verified_at=intent_row.updated_at,
                deadline=_parse_timestamp(plan.deadline),
                corrupt=corrupt,
            )
            data = verification_latest.payload.get("data")
            raw_released = data.get("released_step_ids") if isinstance(data, dict) else None
            try:
                released = tuple(UUID(str(item)) for item in raw_released)
            except (TypeError, ValueError) as error:
                raise corrupt("verified effect released steps are invalid") from error
            expected = effect_completion_context(
                effect_step_id=plan_step_id,
                projection=effect_verification,
                proof=proof,
                readback=readback,
                observation=observation,
                released_step_ids=released,
            )
            _native().journal_effect_verified(verification_latest, checkpoint, intent_row, expected, corrupt)
        return
    previous = None
    if state.cancelled_before_call or latest.event_type == "ACTION_CHAIN_EFFECT_PROVIDER_CALL_STARTED":
        previous = connection.execute(
            select_scoped(operational_events, scope).where(
                operational_events.c.thread_id == operation_id,
                operational_events.c.sequence == int(latest.sequence) - 1,
            )
        ).one_or_none()
    _native().journal_effect_history(
        state, intent_row, attempt_row, expected_authorization_data, latest, checkpoint, previous, corrupt,
    )


def validate_action_chain_effect_terminal(
    connection: sa.Connection,
    scope: TimelineScope,
    *,
    plan: ValidatedPlan,
    action_arguments: dict[str, object],
    authorized_intent: EffectIntent,
    authorized_attempt: EffectAttempt,
    capability_manifest: CapabilityManifest,
    binding: ConnectorBinding,
    capability_grant: CapabilityGrant,
    credential_grant: CredentialGrant,
    intent_row: sa.Row,
    attempt_row: sa.Row,
    current_event_data: dict[str, object],
    expected_authorization_data: dict[str, object],
    latest: sa.Row,
    checkpoint: sa.Row,
    verified: bool,
    verified_at: datetime | None,
    retention_policy_id: str,
    retention_until: datetime,
    corrupt: type[RuntimeError],
) -> None:
    """Reproject stored provider bytes and require exact rows and history."""

    try:
        manifest = ConnectorManifest.model_validate(
            current_event_data.get("connector_manifest")
        )
        initialize, invoke = _build_exchange(
            scope=scope,
            plan=plan,
            action_arguments=action_arguments,
            intent=authorized_intent,
            attempt=authorized_attempt,
            connector_manifest=manifest,
            capability_manifest=capability_manifest,
            binding=binding,
            capability_grant=capability_grant,
            credential_grant=credential_grant,
        )
        result = parse_provider_result(
            current_event_data.get("provider_result"), kind="effect"
        )
        observed_at = _parse_timestamp(
            current_event_data.get("provider_result_observed_at")
        )
        recorded_at = _parse_timestamp(
            current_event_data.get("provider_result_recorded_at")
        )
        projected = project_action_chain_effect_result(
            tenant_id=scope.tenant_id,
            intent=authorized_intent,
            attempt=authorized_attempt,
            initialize=initialize,
            invoke=invoke,
            manifest=manifest,
            result=result,
            observed_at=observed_at,
            recorded_at=recorded_at,
            retention_until=retention_until,
        )
        stored_intent = EffectIntent.model_validate(intent_row.payload)
        stored_attempt = EffectAttempt.model_validate(attempt_row.payload)
    except (TypeError, ValueError) as error:
        raise corrupt("terminal effect provider projection is invalid") from error

    previous = connection.execute(
        select_scoped(operational_events, scope).where(
            operational_events.c.thread_id == latest.thread_id,
            operational_events.c.sequence == int(latest.sequence) - 1,
        )
    ).one_or_none()
    _native().journal_effect_terminal(
        projected, result, current_event_data, expected_authorization_data, latest, checkpoint,
        previous, observed_at, recorded_at, verified, verified_at, intent_row, attempt_row,
        stored_intent, stored_attempt, corrupt,
    )
    _validate_evidence_and_receipt(
        connection,
        scope,
        projected=projected,
        current_event_data=current_event_data,
        retention_policy_id=retention_policy_id,
        retention_until=retention_until,
        recorded_at=recorded_at,
        corrupt=corrupt,
    )


def _validate_evidence_and_receipt(
    connection: sa.Connection,
    scope: TimelineScope,
    *,
    projected: ProjectedActionChainEffectResult,
    current_event_data: dict[str, object],
    retention_policy_id: str,
    retention_until: datetime,
    recorded_at: datetime,
    corrupt: type[RuntimeError],
) -> None:
    evidence = projected.evidence
    evidence_row = connection.execute(
        select_scoped(evidence_envelopes, scope).where(
            evidence_envelopes.c.evidence_id == UUID(evidence.evidence_id),
        )
    ).one_or_none()
    receipt_rows = connection.execute(
        select_scoped(effect_receipts, scope).where(
            effect_receipts.c.effect_attempt_id
            == UUID(projected.attempt.effect_attempt_id),
        )
    ).all()
    readback_count = connection.scalar(
        sa.select(sa.func.count())
        .select_from(effect_readbacks)
        .where(
            effect_readbacks.c.tenant_id == scope.tenant_id,
            effect_readbacks.c.installation_id == scope.installation_id,
            effect_readbacks.c.effect_intent_id
            == UUID(projected.intent.effect_intent_id),
        )
    )
    _native().journal_effect_evidence(
        projected, current_event_data, evidence_row, receipt_rows, readback_count,
        retention_policy_id, retention_until, recorded_at, corrupt,
    )


def _build_exchange(
    *,
    scope: TimelineScope,
    plan: ValidatedPlan,
    action_arguments: dict[str, object],
    intent: EffectIntent,
    attempt: EffectAttempt,
    connector_manifest: ConnectorManifest,
    capability_manifest: CapabilityManifest,
    binding: ConnectorBinding,
    capability_grant: CapabilityGrant,
    credential_grant: CredentialGrant,
) -> tuple[ConnectorInitializeRequest, ConnectorInvokeRequest]:
    attempt_id = UUID(attempt.effect_attempt_id)
    correlation_id = str(uuid5(attempt_id, "correlation:v1"))
    envelope = connector_envelope(
        scope, plan, intent, binding, capability_grant, credential_grant, action_arguments,
        request_id=intent.idempotency_key,
        correlation_id=correlation_id,
        manifest_sha256=attempt.connector_manifest_sha256,
    )
    return _native().journal_exchange(
        attempt_id, intent, attempt, capability_manifest, binding, capability_grant,
        credential_grant, envelope, connector_manifest,
    )


def _try_timestamp(value: object) -> datetime | None:
    try:
        return _parse_timestamp(value)
    except (TypeError, ValueError):
        return None


def _parse_timestamp(value: object) -> datetime:
    if not isinstance(value, str):
        raise TypeError("timestamp is not text")
    return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)


__all__ = [
    "ReconstructedActionChainEffectState",
    "validate_action_chain_effect_history",
    "validate_action_chain_effect_terminal",
]
