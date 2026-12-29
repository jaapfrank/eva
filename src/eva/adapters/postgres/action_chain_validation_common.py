"""Shared validation of the durable claim preceding a read or effect."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal, Sequence
from uuid import UUID, uuid5

import sqlalchemy as sa
from eva.adapters.postgres.scope import _ScopedIds

from eva.adapters.postgres.operational_timeline import (
    TimelineScope,
    operational_events,
)
from eva.application.action_chain import (
    action_chain_step_operation_id,
    action_chain_thread_id,
)
from eva.contracts.canonical_json import canonical_sha256, is_lowercase_sha256 as _is_sha256
from eva.contracts.connector import ConnectorEnvelope
from eva.contracts.execution import CapabilityGrant, ConnectorBinding, CredentialGrant, EffectIntent, ReadIntent
from eva.contracts.connector_rpc import (
    ConnectorErrorResponse,
    ConnectorInvokeSuccess,
    ConnectorProtocolFailure,
)
from eva.contracts.lifecycle import AttentionWake
from eva.contracts.planning import ModelDecision, ProposedAction, ValidatedPlan
from eva.contracts.timestamps import format_utc_timestamp as _format_timestamp
from eva.adapters.postgres.catalog import metadata


def parse_provider_result(
    value: object, *, kind: Literal["read", "effect"]
) -> ConnectorInvokeSuccess | ConnectorErrorResponse | ConnectorProtocolFailure:
    if not isinstance(value, dict):
        detail = "absent" if kind == "read" else "not an object"
        raise ValueError(f"provider result is {detail}")
    result_type = {
        "ConnectorInvokeSuccess/v1": ConnectorInvokeSuccess,
        "ConnectorErrorResponse/v1": ConnectorErrorResponse,
        "ConnectorProtocolFailure/v1": ConnectorProtocolFailure,
    }.get(value.get("contract"))
    if result_type is None:
        detail = "not allowed" if kind == "read" else "unsupported"
        raise ValueError(f"provider result contract is {detail}")
    return result_type.model_validate(value)


def validate_prepared_claim(
    connection: sa.Connection,
    scope: TimelineScope,
    *,
    kind: Literal["read", "effect"],
    plan: ValidatedPlan,
    plan_id: UUID,
    plan_step_id: UUID,
    logical_step_key: str,
    corrupt: type[RuntimeError],
) -> tuple[str, datetime]:
    root_thread_id = action_chain_thread_id(plan)
    child_thread_id = action_chain_step_operation_id(plan, logical_step_key)
    event_type = f"ACTION_CHAIN_{kind.upper()}_INTENT_PREPARED"
    child = connection.execute(
        select_scoped(operational_events, scope).where(
            operational_events.c.thread_id == child_thread_id,
            operational_events.c.event_type == event_type,
        )
    ).one_or_none()
    if child is None:
        raise corrupt(f"prepared {kind} child event is absent")
    prepared = connection.execute(
        select_scoped(operational_events, scope).where(
            operational_events.c.thread_id == root_thread_id,
            operational_events.c.event_type == event_type,
            operational_events.c.occurred_at == child.occurred_at,
        )
    ).one_or_none()
    if prepared is None and kind == "read":
        raise corrupt("prepared read root event is absent")
    claimed = (
        None
        if prepared is None
        else connection.execute(
            select_scoped(operational_events, scope).where(
                operational_events.c.thread_id == root_thread_id,
                operational_events.c.sequence == int(prepared.sequence) - 1,
            )
        ).one_or_none()
    )
    if (
        prepared is None
        or claimed is None
        or prepared.event_type != event_type
        or claimed.event_type != "ACTION_CHAIN_CONTINUATION_CLAIMED"
        or int(prepared.sequence) != int(claimed.sequence) + 1
        or prepared.occurred_at != child.occurred_at
    ):
        raise corrupt(f"prepared {kind} lease timeline differs")
    for event in (prepared, claimed):
        if (
            event.operation_id != root_thread_id
            or canonical_sha256(event.payload) != bytes(event.payload_sha256).hex()
            or set(event.payload) != {"checkpoint", "data"}
        ):
            raise corrupt(f"prepared {kind} lease event differs")
    data = claimed.payload.get("data")
    if not isinstance(data, dict):
        if kind == "read":
            raise corrupt("prepared read claim data is absent")
        data = {}
    attention_payload = data.get("attention")
    if not isinstance(attention_payload, dict) and kind == "read":
        raise corrupt("prepared read claim attention is absent")
    try:
        attention = AttentionWake.model_validate(attention_payload)
    except ValueError as error:
        raise corrupt(f"prepared {kind} claim attention is invalid") from error
    attention_id = uuid5(plan_id, "continuation:1")
    if (
        set(data)
        != {"attention", "attention_payload_sha256", "attention_revision", "plan_id"}
        or attention.attention_id != str(attention_id)
        or attention.state != "claimed"
        or attention.lease_owner is None
        or attention.lease_expires_at is None
        or data.get("attention_payload_sha256") != canonical_sha256(attention)
        or data.get("attention_revision") != claimed.sequence
        or data.get("plan_id") != str(plan_id)
    ):
        raise corrupt(f"prepared {kind} claim binding differs")
    return (
        canonical_sha256(
            {
                "attention_id": str(attention_id),
                "attention_revision": data["attention_revision"],
                "lease_expires_at": attention.lease_expires_at,
                "logical_step_key": logical_step_key,
                "plan_id": str(plan_id),
                "plan_step_id": str(plan_step_id),
                "worker_id": attention.lease_owner,
            }
        ),
        prepared.occurred_at,
    )


def validated_released_step_ids(
    *,
    source_step_id: UUID,
    by_id: dict[UUID, sa.Row],
    context: dict[str, object],
    event_time: datetime,
    kind: Literal["read", "effect"],
    corrupt: type[RuntimeError],
) -> tuple[UUID, ...]:
    raw = context.get("released_step_ids")
    if not isinstance(raw, list):
        raise corrupt(f"{kind} advance released-step set is invalid")
    try:
        released = tuple(UUID(str(item)) for item in raw)
    except (TypeError, ValueError) as error:
        raise corrupt(f"{kind} advance released-step identity is invalid") from error
    if raw != [str(item) for item in sorted(released, key=str)] or len(
        set(released)
    ) != len(released):
        raise corrupt(f"{kind} advance released-step order differs")
    succeeded = {step_id for step_id, row in by_id.items() if row.state == "succeeded"}
    if any(
        step_id not in by_id
        or source_step_id not in by_id[step_id].dependency_step_ids
        or not set(by_id[step_id].dependency_step_ids).issubset(succeeded)
        or any(
            by_id[dependency].updated_at > event_time
            for dependency in by_id[step_id].dependency_step_ids
        )
        for step_id in released
    ):
        raise corrupt(f"{kind} advance released an ineligible dependency")
    return released


def latest_prepared_child_data(
    connection: sa.Connection,
    scope: TimelineScope,
    plan: ValidatedPlan,
    logical_step_key: str,
    *,
    kind: Literal["read", "effect"],
    corrupt: type[RuntimeError],
) -> dict[str, object]:
    operation_id = action_chain_step_operation_id(plan, logical_step_key)
    row = connection.execute(latest_event(scope, operation_id)).one()
    data = row.payload.get("data")
    if row.event_type != f"ACTION_CHAIN_{kind.upper()}_INTENT_PREPARED" or not isinstance(
        data, dict
    ):
        raise corrupt(f"prepared {kind} timeline differs")
    return data


capability_activations = metadata.tables["eva_core.capability_activations"]
capability_manifests = metadata.tables["eva_core.capability_manifests"]
connector_bindings = metadata.tables["eva_core.connector_bindings"]
policy_pack_versions = metadata.tables["eva_core.policy_pack_versions"]

def select_scoped(table: sa.Table, scope: TimelineScope | _ScopedIds) -> sa.Select:
    return sa.select(table).where(
        table.c.tenant_id == scope.tenant_id,
        table.c.installation_id == scope.installation_id,
    )


def latest_event(scope: TimelineScope | _ScopedIds, thread_id: str | UUID) -> sa.Select:
    return (select_scoped(operational_events, scope)
            .where(operational_events.c.thread_id == thread_id)
            .order_by(operational_events.c.sequence.desc())
            .limit(1))


def authority_rows(connection: sa.Connection, scope: TimelineScope, intent_row: sa.Row):
    activation = connection.execute(
        select_scoped(capability_activations, scope).where(
            capability_activations.c.activation_id
            == intent_row.capability_activation_id,
        )
    ).one_or_none()
    manifest_row = _authority_row(
        connection,
        capability_manifests,
        scope,
        "capability_manifest_id",
        None if activation is None else activation.capability_manifest_id,
    )
    binding_row = _authority_row(
        connection,
        connector_bindings,
        scope,
        "binding_id",
        None if activation is None else activation.connector_binding_id,
    )
    policy_row = (
        None
        if activation is None
        else connection.execute(
            select_scoped(policy_pack_versions, scope).where(
                policy_pack_versions.c.policy_id == activation.policy_id,
                policy_pack_versions.c.policy_version == activation.policy_pack_version,
            )
        ).one_or_none()
    )
    return activation, manifest_row, binding_row, policy_row


def _authority_row(
    connection: sa.Connection,
    table: sa.Table,
    scope: TimelineScope,
    key_name: str,
    key_value: UUID | None,
) -> sa.Row | None:
    if key_value is None:
        return None
    return connection.execute(
        select_scoped(table, scope).where(
            table.c[key_name] == key_value,
        )
    ).one_or_none()


def prepared_authority(decision: ModelDecision, authority_snapshot: dict[str, Any],
                       step: Any, kind: Literal["effect", "read"],
                       corrupt: type[RuntimeError]) -> tuple[ProposedAction, dict[str, Any]]:
    action = next(
        (item for item in decision.actions if item.action_id == step.step_id), None
    )
    descriptor = next(
        (
            item
            for item in authority_snapshot.get("descriptors", [])
            if isinstance(item, dict) and item.get("operation") == step.operation
        ),
        None,
    )
    if action is None or descriptor is None:
        raise corrupt(f"prepared {kind} authority is absent")
    return action, descriptor


def worker_process_sha256(worker_id: str, kind: Literal["read", "effect"], *, corrupt: type[RuntimeError]) -> str:
    prefix = "connector-worker:"
    value = worker_id[len(prefix) :] if worker_id.startswith(prefix) else ""
    if not _is_sha256(value):
        raise corrupt(f"authorized {kind} worker pin is invalid")
    return value


def release_events(connection: sa.Connection, scope: TimelineScope, root_thread_id: str,
                   kind: Literal["read", "effect"]) -> Sequence[sa.Row]:
    return connection.execute(
        select_scoped(operational_events, scope).where(
            operational_events.c.thread_id == root_thread_id,
            operational_events.c.event_type
            == f"ACTION_CHAIN_{kind.upper()}_DEPENDENCIES_RELEASED",
        )
        .order_by(operational_events.c.sequence)
    ).all()


def advance_context(
    kind: Literal["read", "effect"],
    event: sa.Row,
    *,
    plan_id: UUID,
    plan: ValidatedPlan,
    root_thread_id: str,
    corrupt: type[RuntimeError],
) -> dict[str, object]:
    payload = event.payload
    if (
        event.operation_id != root_thread_id
        or set(payload) != {"checkpoint", "data"}
        or canonical_sha256(payload) != bytes(event.payload_sha256).hex()
    ):
        raise corrupt(f"{kind} advance event envelope differs")
    checkpoint = payload.get("checkpoint")
    data = payload.get("data")
    if not isinstance(checkpoint, dict) or not isinstance(data, dict):
        if kind == "effect":
            raise corrupt("effect advance event envelope differs")
        raise corrupt("read advance event payload is invalid")
    expected_checkpoint = {
        "checkpoint_id": str(event.checkpoint_id),
        "deadline": plan.deadline,
        "last_error_fingerprint": None,
        "operation_id": root_thread_id,
        "phase": "action_chain_continuation",
        "retry_count": 0,
        "revision": int(event.sequence),
        "status": "active",
        "updated_at": _format_timestamp(event.occurred_at),
    }
    attention_payload = data.get("attention")
    context = data.get("transition_context")
    try:
        attention = AttentionWake.model_validate(attention_payload)
    except ValueError as error:
        raise corrupt(f"{kind} advance attention is invalid") from error
    if (
        checkpoint != expected_checkpoint
        or not isinstance(context, dict)
        or set(data)
        != {
            "attention",
            "attention_payload_sha256",
            "attention_revision",
            "plan_id",
            "transition_context",
        }
        or attention.state not in {"pending", "waiting"}
        or data.get("attention_payload_sha256") != canonical_sha256(attention)
        or data.get("attention_revision") != event.sequence
        or data.get("plan_id") != str(plan_id)
    ):
        raise corrupt(f"{kind} advance attention binding differs")
    return dict(context)


def binding_differs(binding: ConnectorBinding, binding_row: sa.Row) -> bool:
    return (
        binding.binding_id != str(binding_row.binding_id)
        or binding.installation_id != str(binding_row.installation_id)
        or binding.tenant_id != str(binding_row.tenant_id)
        or binding.owner_principal_id != str(binding_row.owner_principal_id)
        or binding.provider_id != binding_row.provider_id
        or binding.provider_account_id != binding_row.provider_account_id
        or binding.provider_resource_id != binding_row.provider_resource_id
        or binding.confirmed_operations != list(binding_row.confirmed_operations)
        or binding.confirmed_scopes != list(binding_row.confirmed_scopes)
        or binding.credential_reference != binding_row.credential_reference
    )


def connector_envelope(
    scope: TimelineScope, plan: ValidatedPlan, intent: ReadIntent | EffectIntent,
    binding: ConnectorBinding, capability_grant: CapabilityGrant,
    credential_grant: CredentialGrant, action_arguments: dict[str, Any],
    *, request_id: str, correlation_id: str, manifest_sha256: str,
) -> ConnectorEnvelope:
    payload_sha256 = intent.query_sha256 if isinstance(intent, ReadIntent) else intent.frozen_payload_sha256
    return ConnectorEnvelope.model_validate(
        {
            "schema_version": 1,
            "contract": "ConnectorEnvelope/v1",
            "installation_id": str(scope.installation_id),
            "tenant_id": str(scope.tenant_id),
            "request_id": request_id,
            "correlation_id": correlation_id,
            "episode_id": plan.episode_id,
            "generation": plan.generation,
            "connector_id": binding.provider_id,
            "connector_binding_id": binding.binding_id,
            "capability_id": intent.capability_id,
            "operation": intent.operation,
            "resource_scope": intent.resource_scope.model_dump(mode="json"),
            "deadline": intent.deadline,
            "request_payload_sha256": payload_sha256,
            "connector_manifest_sha256": manifest_sha256,
            "capability_grant_id": capability_grant.grant_id,
            "credential_grant_id": credential_grant.credential_grant_id,
            "request_payload": action_arguments,
        }
    )
