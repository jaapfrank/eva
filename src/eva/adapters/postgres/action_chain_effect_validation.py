"""Corruption-sensitive reload validation for prepared action-chain effects."""

from __future__ import annotations

from typing import Any
from uuid import UUID

import sqlalchemy as sa

from eva.adapters.postgres.action_chain_effect_result_validation import (
    validate_action_chain_effect_history,
)
from eva.adapters.postgres.action_chain_effect_state_validation import (
    reconstruct_action_chain_effect_state,
)
from eva.adapters.postgres.action_chain_validation_common import (
    chain_dispatch,
    chain_provider_data,
    load_chain_intent,
    prepared_authority,
    select_scoped,
    validate_chain_preparation,
)
from eva.adapters.postgres.catalog import metadata
from eva.adapters.postgres.operational_timeline import (
    TimelineScope,
    operational_events,
)
from eva.application.action_chain import (
    action_chain_step_operation_id,
)
from eva.application.effect_verification import (
    EffectVerificationError,
    EffectVerificationProjection,
)
from eva.application.task_runtime import engine
from eva.contracts.canonical_json import canonical_sha256
from eva.contracts.execution import (
    CapabilityManifest,
    ConnectorBinding,
    EffectAttempt,
    EffectIntent,
)
from eva.contracts.planning import ModelDecision, ValidatedPlan

effect_receipts = metadata.tables["eva_effects.effect_receipts"]
effect_readbacks = metadata.tables["eva_effects.effect_readbacks"]


def validate_action_chain_effect(
    connection: sa.Connection,
    scope: TimelineScope,
    plan_id: UUID,
    plan: ValidatedPlan,
    decision: ModelDecision,
    authority_snapshot: dict[str, Any],
    plan_row: sa.Row,
    step: Any,
    stored: sa.Row,
    current_event_data: dict[str, Any],
    corrupt: type[RuntimeError],
) -> None:
    """Require one prepared effect to remain exactly bound and undispatched."""

    intent_row, intent = load_chain_intent(connection, scope, stored, EffectIntent, corrupt)
    action, descriptor = prepared_authority(decision, authority_snapshot, step, "effect", corrupt)
    try:
        verification = EffectVerificationProjection.from_authority_payload(
            descriptor.get("effect_verification")
        )
    except EffectVerificationError as error:
        raise corrupt("prepared effect verification authority is invalid") from error

    prepared = validate_chain_preparation(
        connection, scope, plan_id, plan, plan_row, step, stored, action,
        descriptor, authority_snapshot, intent, intent_row, corrupt,
    )
    # Both counts must describe the same PostgreSQL statement snapshot.
    counts = (
        sa.select(sa.func.count()).select_from(table).where(
            table.c.tenant_id == scope.tenant_id,
            table.c.installation_id == scope.installation_id,
            table.c.effect_intent_id == prepared.intent_id,
        ).scalar_subquery()
        for table in (effect_receipts, effect_readbacks)
    )
    result = connection.execute(sa.select(*counts)).one()
    external_counts = (result[0], result[1])
    if not prepared.attempts:
        if intent.state == "cancelled":
            if (
                int(intent_row.revision) != 2
                or intent_row.updated_at < prepared.prepared_at
                or current_event_data.get("effect_intent_id") != str(prepared.intent_id)
                or current_event_data.get("effect_intent_payload_sha256")
                != canonical_sha256(intent)
                or current_event_data.get("logical_step_key") != step.step_id
                or current_event_data.get("plan_id") != str(plan_id)
                or current_event_data.get("plan_step_id") != str(stored.plan_step_id)
                or any(external_counts)
            ):
                raise corrupt("cancelled effect timeline binding differs")
            return
        if (
            intent.state != "prepared"
            or int(intent_row.revision) != 1
            or intent_row.updated_at != prepared.prepared_at
            or current_event_data != prepared.event
            or any(external_counts)
        ):
            raise corrupt("prepared effect timeline binding differs")
        return
    if len(prepared.attempts) != 1:
        raise corrupt("authorized effect attempt cardinality differs")
    history_event_data = _effect_history_event_data(
        connection,
        scope,
        plan=plan,
        logical_step_key=step.step_id,
        intent=intent,
        current_event_data=current_event_data,
        corrupt=corrupt,
    )
    _validate_authorized_effect(
        connection,
        scope,
        plan=plan,
        plan_row=plan_row,
        step=step,
        intent=intent,
        intent_row=intent_row,
        action_arguments=action.arguments,
        action_resource=action.resource,
        effect_verification=verification,
        manifest=prepared.manifest,
        binding=prepared.binding,
        capability_manifest_id=prepared.manifest_id,
        attempt_row=prepared.attempts[0],
        external_counts=external_counts,
        current_event_data=history_event_data,
        corrupt=corrupt,
    )


def _validate_authorized_effect(
    connection: sa.Connection,
    scope: TimelineScope,
    *,
    plan: ValidatedPlan,
    plan_row: sa.Row,
    step: Any,
    intent: EffectIntent,
    intent_row: sa.Row,
    action_arguments: dict[str, Any],
    action_resource: str,
    effect_verification: EffectVerificationProjection,
    manifest: CapabilityManifest,
    binding: ConnectorBinding,
    capability_manifest_id: UUID,
    attempt_row: sa.Row,
    external_counts: tuple[int, int],
    current_event_data: dict[str, Any],
    corrupt: type[RuntimeError],
) -> None:
    stored_attempt, dispatch = chain_dispatch(
        EffectAttempt, attempt_row, scope, plan, intent, binding, action_arguments, corrupt,
    )
    provider = chain_provider_data(
        current_event_data, capability_manifest_id, stored_attempt, dispatch, corrupt,
    )
    permit = {
        "schema_version": 1,
        "contract": "EffectDispatchPermit/v1",
        "effect_attempt_id": str(dispatch.attempt_id),
        "effect_intent_id": intent.effect_intent_id,
        "idempotency_key": intent.idempotency_key,
        "request_sha256": dispatch.request_sha256,
        **provider,
        "issued_at": stored_attempt.created_at,
        "deadline": intent.deadline,
    }
    permit_sha = canonical_sha256(permit)
    state = reconstruct_action_chain_effect_state(
        intent=intent,
        intent_row=intent_row,
        stored_attempt=stored_attempt,
        attempt_row=attempt_row,
        dispatch_permit_sha256=permit_sha,
        external_counts=external_counts,
        corrupt=corrupt,
    )
    authorized_intent = state.intent
    attempt = state.attempt
    if not engine().chain_attempt_matches(
        True, scope, plan, intent, intent_row, manifest, binding, attempt, attempt_row,
        dispatch,
        plan_row.retention_policy_id, plan_row.retention_until, permit_sha,
    ):
        raise corrupt("authorized effect binding differs")
    expected_event_data = {
        **provider,
        "dispatch_permit_sha256": permit_sha,
        "effect_attempt_id": attempt.effect_attempt_id,
        "effect_attempt_payload_sha256": canonical_sha256(attempt),
        "effect_intent_id": attempt.effect_intent_id,
        "effect_intent_payload_sha256": canonical_sha256(authorized_intent),
        "idempotency_key": authorized_intent.idempotency_key,
        "provider_profile_revision": current_event_data["provider_profile_revision"],
        "request_sha256": attempt.request_sha256,
    }
    validate_action_chain_effect_history(
        connection,
        scope,
        operation_id=action_chain_step_operation_id(plan, step.step_id),
        plan_id=plan_row.plan_id,
        plan_step_id=intent_row.plan_step_id,
        state=state,
        plan=plan,
        action_arguments=action_arguments,
        action_resource=action_resource,
        effect_verification=effect_verification,
        capability_manifest=manifest,
        binding=binding,
        capability_grant=dispatch.capability,
        credential_grant=dispatch.credential,
        intent_row=intent_row,
        attempt_row=attempt_row,
        expected_authorization_data=expected_event_data,
        retention_policy_id=plan_row.retention_policy_id,
        retention_until=plan_row.retention_until,
        corrupt=corrupt,
    )


def _effect_history_event_data(
    connection: sa.Connection,
    scope: TimelineScope,
    *,
    plan: ValidatedPlan,
    logical_step_key: str,
    intent: EffectIntent,
    current_event_data: dict[str, Any],
    corrupt: type[RuntimeError],
) -> dict[str, Any]:
    if intent.state not in {"verified", "cancelled"}:
        return current_event_data
    operation_id = action_chain_step_operation_id(plan, logical_step_key)
    rows = connection.execute(
        select_scoped(operational_events, scope).where(
            operational_events.c.thread_id == operation_id,
        )
        .order_by(operational_events.c.sequence.desc())
        .limit(2)
    ).all()
    expected_latest = (
        "STATE_VERIFIED"
        if intent.state == "verified"
        else "ACTION_CHAIN_EFFECT_CANCELLED"
    )
    expected_previous = (
        "ACTION_CHAIN_EFFECT_PROVIDER_ACCEPTED"
        if intent.state == "verified"
        else "ACTION_CHAIN_EFFECT_DISPATCH_AUTHORIZED"
    )
    if (
        len(rows) != 2
        or rows[0].event_type != expected_latest
        or rows[1].event_type != expected_previous
        or not isinstance(rows[1].payload.get("data"), dict)
    ):
        raise corrupt("verified effect provider history differs")
    return dict(rows[1].payload["data"])


def is_prepared_action_chain_effect(
    step: Any, stored: sa.Row, running_revision: int
) -> bool:
    """Recognize the sole effect state this validator currently owns."""

    return engine().chain_effect_matches(step, stored, "running", running_revision)


def is_cancelled_action_chain_effect(
    step: Any, stored: sa.Row, cancelled_revision: int
) -> bool:
    """Recognize a pre-dispatch cancellation without inventing a receipt."""

    return engine().chain_effect_matches(step, stored, "cancelled", cancelled_revision)


def is_completed_action_chain_effect(
    step: Any, stored: sa.Row, succeeded_revision: int
) -> bool:
    """Recognize an effect that earned success from physical readback."""

    return engine().chain_effect_matches(step, stored, "succeeded", succeeded_revision)


__all__ = [
    "is_cancelled_action_chain_effect",
    "is_completed_action_chain_effect",
    "is_prepared_action_chain_effect",
    "validate_action_chain_effect",
]
