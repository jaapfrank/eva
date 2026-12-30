"""Shared validation of the durable claim preceding a read or effect."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Literal, NamedTuple, Sequence, TypeVar
from uuid import UUID, uuid5

import sqlalchemy as sa

from eva.adapters.postgres.catalog import metadata
from eva.adapters.postgres.operational_timeline import (
    TimelineScope,
    operational_events,
    operational_checkpoints,
)
from eva.adapters.postgres.scope import _ScopedIds
from eva.application.action_chain import (
    action_chain_step_operation_id,
    action_chain_thread_id,
)
from eva.application.action_chain_exchange import ProviderResult
from eva.application.task_runtime import engine
from eva.contracts.canonical_json import canonical_sha256
from eva.contracts.canonical_json import is_lowercase_sha256 as _is_sha256
from eva.contracts.connector import ConnectorEnvelope
from eva.contracts.connector_rpc import (
    ConnectorErrorResponse,
    ConnectorInvokeSuccess,
    ConnectorProtocolFailure,
)
from eva.contracts.execution import (
    CapabilityGrant,
    CapabilityManifest,
    ConnectorBinding,
    CredentialGrant,
    EffectAttempt,
    EffectIntent,
    ReadAttempt,
    ReadIntent,
)
from eva.contracts.lifecycle import AttentionWake
from eva.contracts.planning import ModelDecision, ProposedAction, ValidatedPlan
from eva.contracts.timestamps import parse_utc_timestamp


def parse_provider_result(
    value: object, *, kind: Literal["read", "effect"]
) -> ProviderResult:
    if not isinstance(value, dict):
        detail = "absent" if kind == "read" else "not an object"
        raise ValueError(f"provider result is {detail}")
    result_type = {
        "ConnectorInvokeSuccess/v1": ConnectorInvokeSuccess,
        "ConnectorErrorResponse/v1": ConnectorErrorResponse,
        "ConnectorProtocolFailure/v1": ConnectorProtocolFailure,
    }.get(value.get("contract", ""))
    if result_type is None:
        detail = "not allowed" if kind == "read" else "unsupported"
        raise ValueError(f"provider result contract is {detail}")
    return result_type.model_validate(value)


def parse_effect_timestamp(value: object) -> datetime:
    if not isinstance(value, str):
        raise TypeError("timestamp is not text")
    return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)


def provider_event(
    data: dict[str, object], *, kind: Literal["read", "effect"],
) -> tuple[ProviderResult, datetime, datetime]:
    result = parse_provider_result(data.get("provider_result"), kind=kind)
    observed = data.get("provider_result_observed_at")
    recorded = data.get("provider_result_recorded_at")
    if kind == "effect":
        # The effect journal checks the call start against the preceding event.
        return result, parse_effect_timestamp(observed), parse_effect_timestamp(recorded)
    started_at = parse_utc_timestamp(str(data.get("provider_call_started_at")))
    observed_at = parse_utc_timestamp(str(observed))
    recorded_at = parse_utc_timestamp(str(recorded))
    if not started_at <= observed_at <= recorded_at:
        raise ValueError("provider result times are outside the call window")
    return result, observed_at, recorded_at


def provider_evidence_row(
    connection: sa.Connection, scope: TimelineScope, evidence_id: str,
) -> sa.Row | None:
    table = metadata.tables["eva_evidence.evidence_envelopes"]
    return connection.execute(
        select_scoped(table, scope).where(table.c.evidence_id == UUID(evidence_id))
    ).one_or_none()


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


def chain_checkpoint(
    connection: sa.Connection, scope: TimelineScope | _ScopedIds, thread_id: str | UUID, *, lock: bool = False
) -> sa.Row:
    statement = select_scoped(operational_checkpoints, scope).where(
        operational_checkpoints.c.thread_id == thread_id
    )
    return connection.execute(statement.with_for_update() if lock else statement).one()


def chain_head(connection: sa.Connection, scope: TimelineScope | _ScopedIds, thread_id: str | UUID) -> tuple[sa.Row, sa.Row]:
    return connection.execute(latest_event(scope, thread_id)).one(), chain_checkpoint(connection, scope, thread_id)


def authority_rows(
    connection: sa.Connection, scope: TimelineScope | _ScopedIds, activation_id: UUID,
    *, binding_id: UUID | None = None, lock: bool = False,
):
    """Lock mutable authority in a fixed order. Release manifests are immutable."""
    def fetch(table: sa.Table, *criteria: Any, mutable: bool = True):
        query = select_scoped(table, scope).where(*criteria)
        if lock and mutable:
            query = query.with_for_update(read=True)
        return connection.execute(query).one_or_none()

    activation = fetch(capability_activations, capability_activations.c.activation_id == activation_id)
    if activation is None:
        return None, None, None, None
    manifest = fetch(
        capability_manifests,
        capability_manifests.c.capability_manifest_id == activation.capability_manifest_id,
        mutable=False,
    )
    target = activation.connector_binding_id if binding_id is None else binding_id
    binding = fetch(connector_bindings, connector_bindings.c.binding_id == target)
    policy = fetch(
        policy_pack_versions,
        policy_pack_versions.c.policy_id == activation.policy_id,
        policy_pack_versions.c.policy_version == activation.policy_pack_version,
    )
    return activation, manifest, binding, policy


def capability_models(
    manifest_row: sa.Row | None, binding_row: sa.Row | None,
    conflict: type[RuntimeError], message: str,
) -> tuple[CapabilityManifest, ConnectorBinding]:
    try:
        return (
            CapabilityManifest.model_validate(None if manifest_row is None else manifest_row.payload),
            ConnectorBinding.model_validate(None if binding_row is None else binding_row.payload),
        )
    except ValueError as error:
        raise conflict(message) from error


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


_Intent = TypeVar("_Intent", ReadIntent, EffectIntent)
_Attempt = TypeVar("_Attempt", ReadAttempt, EffectAttempt)


def load_chain_intent(
    connection: sa.Connection, scope: TimelineScope, stored: sa.Row,
    model: type[_Intent], corrupt: type[RuntimeError],
) -> tuple[sa.Row, _Intent]:
    kind = "read" if model is ReadIntent else "effect"
    table = metadata.tables[f"eva_effects.{kind}_intents"]
    key = f"{kind}_intent_id"
    row = connection.execute(
        select_scoped(table, scope).where(table.c[key] == getattr(stored, key))
    ).one_or_none()
    if row is None:
        raise corrupt(f"prepared {kind} intent is absent")
    try:
        return row, model.model_validate(row.payload)
    except ValueError as error:
        raise corrupt(f"prepared {kind} intent is invalid") from error


class PreparedChain(NamedTuple):
    intent_id: UUID
    prepared_at: datetime
    event: dict[str, Any]
    manifest_id: UUID
    manifest: CapabilityManifest
    binding: ConnectorBinding
    attempts: Sequence[sa.Row]


def validate_chain_preparation(
    connection: sa.Connection, scope: TimelineScope, plan_id: UUID,
    plan: ValidatedPlan, plan_row: sa.Row, step: Any, stored: sa.Row,
    action: ProposedAction, descriptor: dict[str, Any], authority_snapshot: dict[str, Any],
    intent: ReadIntent | EffectIntent, intent_row: sa.Row, corrupt: type[RuntimeError],
) -> PreparedChain:
    kind: Literal["read", "effect"] = "effect" if isinstance(intent, EffectIntent) else "read"
    intent_id = uuid5(stored.plan_step_id, f"{kind}-intent:v1")
    payload_sha = canonical_sha256(action.arguments)
    claim, prepared_at = validate_prepared_claim(
        connection, scope, kind=kind, plan=plan, plan_id=plan_id,
        plan_step_id=stored.plan_step_id, logical_step_key=step.step_id, corrupt=corrupt,
    )
    prepared = (
        EffectIntent.model_validate({**intent.model_dump(mode="json"), "state": "prepared"})
        if isinstance(intent, EffectIntent) else intent
    )
    if not engine().chain_intent_matches(
        kind == "effect", plan, plan_row, step, stored, action, intent, intent_row,
        intent_id, payload_sha, prepared_at,
    ):
        raise corrupt(f"prepared {kind} intent binding differs")
    activation, manifest_row, binding_row, policy = authority_rows(
        connection, scope, intent_row.capability_activation_id
    )
    manifest, binding = capability_models(
        manifest_row, binding_row, corrupt, f"prepared {kind} capability payload is invalid",
    )
    if activation is None or binding_row is None or not engine().chain_capability_matches(
        kind == "effect", plan, step, intent, descriptor, activation, manifest,
        manifest_row, binding, binding_row, policy,
    ):
        raise corrupt(f"prepared {kind} capability binding differs")
    event = {
        "capability_activation_id": str(intent_row.capability_activation_id),
        "capability_manifest_id": str(activation.capability_manifest_id),
        "catalog_sha256": authority_snapshot["catalog_sha256"],
        "claim_token_sha256": claim,
        "connector_binding_id": str(activation.connector_binding_id),
        "logical_step_key": step.step_id,
        "plan_id": str(plan_id),
        "plan_step_id": str(stored.plan_step_id),
        f"{kind}_intent_id": str(intent_id),
        f"{kind}_intent_payload_sha256": canonical_sha256(prepared),
    }
    if isinstance(intent, EffectIntent):
        event.update(
            capability_activation_id=str(activation.activation_id),
            connector_binding_id=str(binding_row.binding_id),
            frozen_payload_sha256=payload_sha,
            idempotency_key=intent.idempotency_key,
        )
    else:
        event["query_sha256"] = payload_sha
    attempts = metadata.tables[f"eva_effects.{kind}_attempts"]
    rows = connection.execute(
        select_scoped(attempts, scope)
        .where(attempts.c[f"{kind}_intent_id"] == intent_id)
        .order_by(attempts.c.ordinal).limit(2)
    ).all()
    return PreparedChain(intent_id, prepared_at, event, activation.capability_manifest_id, manifest, binding, rows)


class ChainDispatch(NamedTuple):
    attempt_id: UUID
    capability: CapabilityGrant
    credential: CredentialGrant
    process_sha256: str
    envelope: ConnectorEnvelope
    capability_grant_sha256: str
    credential_grant_sha256: str
    request_sha256: str


def chain_dispatch(
    model: type[_Attempt], row: sa.Row, scope: TimelineScope, plan: ValidatedPlan,
    intent: ReadIntent | EffectIntent, binding: ConnectorBinding,
    arguments: dict[str, Any], corrupt: type[RuntimeError],
) -> tuple[_Attempt, ChainDispatch]:
    kind: Literal["read", "effect"] = "effect" if isinstance(intent, EffectIntent) else "read"
    try:
        attempt = model.model_validate(row.payload)
        capability = CapabilityGrant.model_validate(row.capability_grant_payload)
        credential = CredentialGrant.model_validate(row.credential_grant_payload)
    except ValueError as error:
        raise corrupt(f"authorized {kind} payload is invalid") from error
    intent_id = intent.effect_intent_id if isinstance(intent, EffectIntent) else intent.read_intent_id
    attempt_id = uuid5(UUID(intent_id), f"{kind}-attempt:1")
    process = worker_process_sha256(credential.worker_id, kind, corrupt=corrupt)
    request_id = (
        intent.idempotency_key if isinstance(intent, EffectIntent)
        else str(uuid5(attempt_id, "connector-invoke:v1"))
    )
    try:
        envelope = connector_envelope(
            scope, plan, intent, binding, capability, credential, arguments,
            request_id=request_id, correlation_id=str(uuid5(attempt_id, "correlation:v1")),
            manifest_sha256=attempt.connector_manifest_sha256,
        )
    except ValueError as error:
        if kind == "read":
            raise
        raise corrupt("authorized effect envelope is invalid") from error
    return attempt, ChainDispatch(
        attempt_id, capability, credential, process, envelope,
        canonical_sha256(capability), canonical_sha256(credential), canonical_sha256(envelope),
    )


def chain_provider_data(
    data: dict[str, Any], manifest_id: UUID, attempt: ReadAttempt | EffectAttempt,
    dispatch: ChainDispatch,
    corrupt: type[RuntimeError],
) -> dict[str, Any]:
    if not engine().chain_provider_valid(data):
        kind = "effect" if isinstance(attempt, EffectAttempt) else "read"
        raise corrupt(f"authorized {kind} provider authority is invalid")
    return {
        "capability_grant_sha256": dispatch.capability_grant_sha256,
        "credential_grant_sha256": dispatch.credential_grant_sha256,
        "connector_manifest_sha256": attempt.connector_manifest_sha256,
        "process_spec_sha256": dispatch.process_sha256,
        "provider_profile_sha256": canonical_sha256({
            "contract": "ReadProviderProfile/v1",
            "capability_manifest_id": str(manifest_id),
            "revision": data["provider_profile_revision"],
            "connector_manifest_sha256": attempt.connector_manifest_sha256,
            "process_spec_sha256": dispatch.process_sha256,
        }),
        "provider_registry_sha256": data["provider_registry_sha256"],
        "release_manifest_sha256": data["release_manifest_sha256"],
        "release_provenance_sha256": data["release_provenance_sha256"],
        "release_verification_receipt_sha256": data["release_verification_receipt_sha256"],
    }
