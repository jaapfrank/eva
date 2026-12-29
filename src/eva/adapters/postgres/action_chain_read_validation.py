"""Corruption-sensitive reload validation for durable action-chain reads."""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID, uuid5

import sqlalchemy as sa

from eva.adapters.postgres.action_chain_read_result_validation import (
    validate_action_chain_read_terminal,
)
from eva.adapters.postgres.action_chain_validation_common import (
    chain_dispatch,
    chain_provider_data,
    latest_event,
    load_chain_intent,
    prepared_authority,
    select_scoped,
    validate_chain_preparation,
)
from eva.adapters.postgres.catalog import metadata
from eva.adapters.postgres.operational_timeline import (
    TimelineScope,
    operational_checkpoints,
)
from eva.application.action_chain import (
    action_chain_step_operation_id,
)
from eva.application.task_runtime import engine
from eva.contracts.canonical_json import canonical_sha256
from eva.contracts.connector_rpc import (
    ConnectorInitializeRequest,
    ConnectorInvokeRequest,
)
from eva.contracts.execution import (
    CapabilityManifest,
    ConnectorBinding,
    ReadAttempt,
    ReadIntent,
)
from eva.contracts.planning import ModelDecision, ValidatedPlan
from eva.contracts.timestamps import format_utc_timestamp as _format_timestamp
from eva.contracts.timestamps import parse_utc_timestamp as _parse_timestamp

read_observations = metadata.tables["eva_effects.read_observations"]


def validate_action_chain_read(
    connection: sa.Connection,
    scope: TimelineScope,
    *,
    plan_id: UUID,
    plan: ValidatedPlan,
    decision: ModelDecision,
    authority_snapshot: dict[str, Any],
    plan_row: sa.Row,
    step: Any,
    stored: sa.Row,
    current_event_data: dict[str, Any],
    corrupt: type[RuntimeError],
) -> ReadAttempt | None:
    """Validate the prepared intent and its optional authorization fence."""

    intent_row, intent = load_chain_intent(connection, scope, stored, ReadIntent, corrupt)
    action, descriptor = prepared_authority(decision, authority_snapshot, step, "read", corrupt)
    prepared = validate_chain_preparation(
        connection, scope, plan_id, plan, plan_row, step, stored, action,
        descriptor, authority_snapshot, intent, intent_row, corrupt,
    )
    if not prepared.attempts:
        if current_event_data != prepared.event:
            raise corrupt("prepared read timeline binding differs")
        return None
    if len(prepared.attempts) != 1:
        raise corrupt("authorized read attempt cardinality differs")
    return validate_authorized_action_chain_read(
        connection,
        scope,
        plan=plan,
        intent=intent,
        intent_row=intent_row,
        action_arguments=action.arguments,
        manifest=prepared.manifest,
        binding=prepared.binding,
        capability_manifest_id=prepared.manifest_id,
        attempt_row=prepared.attempts[0],
        current_event_data=current_event_data,
        operation_id=action_chain_step_operation_id(plan, step.step_id),
        retention_policy_id=plan_row.retention_policy_id,
        retention_until=plan_row.retention_until,
        allow_terminal=True,
        corrupt=corrupt,
    )


def validate_authorized_action_chain_read(
    connection: sa.Connection,
    scope: TimelineScope,
    *,
    plan: ValidatedPlan,
    intent: ReadIntent,
    intent_row: sa.Row,
    action_arguments: dict[str, Any],
    manifest: CapabilityManifest,
    binding: ConnectorBinding,
    capability_manifest_id: UUID,
    attempt_row: sa.Row,
    current_event_data: dict[str, Any],
    operation_id: str,
    retention_policy_id: str,
    retention_until: datetime,
    allow_terminal: bool,
    corrupt: type[RuntimeError],
) -> ReadAttempt:
    attempt, dispatch = chain_dispatch(
        ReadAttempt, attempt_row, scope, plan, intent, binding, action_arguments, corrupt,
    )
    authorized_attempt = attempt.model_copy(
        update={"state": "dispatch_authorized", "response_sha256": None}
    )
    envelope = dispatch.envelope
    initialize = ConnectorInitializeRequest.model_validate(
        {
            "schema_version": 1,
            "contract": "ConnectorInitializeRequest/v1",
            "jsonrpc": "2.0",
            "id": str(uuid5(dispatch.attempt_id, "connector-initialize:v1")),
            "method": "connector.initialize",
            "params": {
                "protocol_version": "EvaConnectorProtocol/v1",
                "request_id": str(
                    uuid5(dispatch.attempt_id, "connector-initialize:v1")
                ),
                "correlation_id": envelope.correlation_id,
                "connector_id": binding.provider_id,
                "connector_manifest_sha256": attempt.connector_manifest_sha256,
                "worker_id": dispatch.credential.worker_id,
                "worker_executable_sha256": manifest.executable_sha256,
                "connector_binding": binding.model_dump(mode="json"),
                "capability_manifest": manifest.model_dump(mode="json"),
                "capability_grant": dispatch.capability.model_dump(mode="json"),
                "credential_grant": dispatch.credential.model_dump(mode="json"),
                "deadline": intent.deadline,
            },
        }
    )
    invoke = ConnectorInvokeRequest.model_validate(
        {
            "schema_version": 1,
            "contract": "ConnectorInvokeRequest/v1",
            "jsonrpc": "2.0",
            "id": envelope.request_id,
            "method": _read_invoke_method(intent),
            "params": envelope.model_dump(mode="json"),
        }
    )
    if not engine().chain_attempt_matches(
        False, scope, plan, intent, intent_row, manifest, binding, attempt, attempt_row,
        dispatch,
        retention_policy_id, retention_until, None,
    ):
        raise corrupt("authorized read binding differs")
    if attempt.state == "dispatch_authorized" and connection.scalar(
        sa.select(sa.exists().where(
            read_observations.c.tenant_id == scope.tenant_id,
            read_observations.c.installation_id == scope.installation_id,
            read_observations.c.read_attempt_id == dispatch.attempt_id,
        ))
    ):
        raise corrupt("authorized undispatched read has an observation")
    provider = chain_provider_data(
        current_event_data, capability_manifest_id, attempt, dispatch, corrupt,
    )
    expected_event_data = {
        **provider,
        "provider_profile_revision": current_event_data["provider_profile_revision"],
        "read_attempt_id": attempt.read_attempt_id,
        "read_attempt_payload_sha256": canonical_sha256(authorized_attempt),
        "read_intent_id": attempt.read_intent_id,
        "request_sha256": attempt.request_sha256,
    }
    latest = connection.execute(
        latest_event(scope, operation_id)
    ).one()
    checkpoint = connection.execute(
        select_scoped(operational_checkpoints, scope).where(
            operational_checkpoints.c.thread_id == operation_id,
        )
    ).one()
    if latest.event_type == "ACTION_CHAIN_READ_DISPATCH_AUTHORIZED":
        if attempt.state != "dispatch_authorized":
            raise corrupt("terminal read still has an authorization event")
        expected_phase = "action_chain_read_dispatch_authorized"
        expected_updated_at = attempt_row.created_at
    elif latest.event_type == "ACTION_CHAIN_READ_PROVIDER_CALL_STARTED":
        if attempt.state != "dispatch_authorized":
            raise corrupt("terminal read still has a call-start event")
        expected_phase = "action_chain_read_provider_call_started"
        expected_updated_at = checkpoint.updated_at
        started_at = current_event_data.get("provider_call_started_at")
        if (
            started_at != _format_timestamp(checkpoint.updated_at)
            or checkpoint.updated_at < attempt_row.created_at
            or checkpoint.updated_at >= attempt_row.deadline
        ):
            raise corrupt("authorized read provider-call time differs")
        expected_event_data["provider_call_started_at"] = started_at
    elif latest.event_type in {
        "ACTION_CHAIN_READ_OBSERVED",
        "ACTION_CHAIN_READ_AMBIGUOUS",
        "ACTION_CHAIN_READ_REJECTED",
        "ACTION_CHAIN_READ_RATE_LIMITED",
    }:
        if not allow_terminal:
            raise corrupt("effect verification read cannot be terminal here")
        if attempt.state == "dispatch_authorized":
            raise corrupt("authorized read has a terminal result event")
        started_at = current_event_data.get("provider_call_started_at")
        try:
            started = _parse_timestamp(str(started_at))
        except ValueError as error:
            raise corrupt("terminal read call-start time is invalid") from error
        if (
            started < attempt_row.created_at
            or started >= attempt_row.deadline
            or started > checkpoint.updated_at
        ):
            raise corrupt("terminal read call-start time differs")
        expected_event_data["provider_call_started_at"] = started_at
        validate_action_chain_read_terminal(
            connection,
            scope,
            authorized_attempt=authorized_attempt,
            initialize=initialize,
            invoke=invoke,
            attempt_row=attempt_row,
            current_event_data=current_event_data,
            expected_event_data=expected_event_data,
            latest=latest,
            checkpoint=checkpoint,
            retention_policy_id=retention_policy_id,
            retention_until=retention_until,
            corrupt=corrupt,
        )
        return attempt
    else:
        raise corrupt("authorized read timeline event differs")
    if (
        current_event_data != expected_event_data
        or checkpoint.phase != expected_phase
        or checkpoint.status != "waiting_for_proof"
        or checkpoint.updated_at != expected_updated_at
    ):
        raise corrupt("authorized read timeline binding differs")
    return attempt




def _read_invoke_method(intent: ReadIntent) -> str:
    return {
        "effect.reconcile": "effect.reconcile",
        "effect.readback": "effect.readback",
        "connector.probe": "connector.probe",
    }.get(intent.operation, "resource.read")


__all__ = [
    "validate_action_chain_read",
    "validate_authorized_action_chain_read",
]
