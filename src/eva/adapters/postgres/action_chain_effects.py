"""Prepare one durable action-chain effect without dispatching a provider."""

from __future__ import annotations
from eva.contracts.timestamps import parse_utc_timestamp as _parse_timestamp
from eva.contracts.timestamps import require_utc_second as _require_utc_second

from dataclasses import dataclass
from datetime import datetime
from typing import Literal
from uuid import UUID, uuid5

import sqlalchemy as sa

from eva.adapters.postgres.action_chain_leases import (
    ActionChainClaim,
    _locked_attention,
    write_action_chain_attention,
)
from eva.adapters.postgres.action_chain_ledger import (
    PostgresActionChainStore,
    StoredActionChain,
    plan_steps,
)
from eva.adapters.postgres.catalog import metadata
from eva.adapters.postgres.operational_timeline import (
    transition_timeline_thread,
)
from eva.adapters.postgres.action_chain_validation_common import (
    authority_rows, capability_models, chain_checkpoint,
    select_scoped,
    latest_prepared_child_data,
)
from eva.application.task_runtime import engine
from eva.application.action_chain import (
    ActionChainValidationError,
    ActionToolCatalog,
    action_chain_step_operation_id,
    validate_action_chain_requests,
)
from eva.contracts.canonical_json import canonical_sha256
from eva.contracts.execution import (
    CapabilityManifest,
    EffectIntent,
    ResourceScope,
)


effect_intents = metadata.tables["eva_effects.effect_intents"]


class ActionChainEffectError(RuntimeError):
    """Base failure for durable action-chain effect preparation."""


class ActionChainEffectConflict(ActionChainEffectError):
    """The lease, catalog, step, or concrete effect authority no longer matches."""


@dataclass(frozen=True, slots=True)
class EffectStepAuthority:
    """Host-resolved concrete activation and resource; never model-owned."""

    capability_activation_id: UUID
    connector_binding_id: UUID
    resource_scope: ResourceScope


@dataclass(frozen=True, slots=True)
class PreparedActionChainEffect:
    disposition: Literal["prepared", "already_prepared"]
    intent: EffectIntent


class PostgresActionChainEffectPreparer(PostgresActionChainStore):
    _postgres_error = "action-chain effect preparation requires PostgreSQL"
    """Consume one exact chain lease into one immutable, undispatched effect."""

    def prepare_effect(
        self,
        claim: ActionChainClaim,
        *,
        live_catalog: ActionToolCatalog,
        authority: EffectStepAuthority,
        now: datetime,
    ) -> PreparedActionChainEffect:
        _require_utc_second(now, "now")
        with self._engine.begin() as connection:
            self._scope(connection)
            attention_row = _locked_attention(
                connection, self._scope_value, claim.attention_id
            )
            step_row = connection.execute(
                select_scoped(plan_steps, self._scope_value).where(
                    plan_steps.c.plan_step_id == claim.plan_step_id,
                    plan_steps.c.plan_id == claim.plan_id,
                )
                .with_for_update()
            ).one_or_none()
            if attention_row is None or step_row is None:
                raise ActionChainEffectConflict("claimed effect is absent in scope")

            chain = self._ledger.load_in_transaction(connection, claim.plan_id)
            runtime = engine()
            stored_step = runtime.storage_step(chain, claim, False)
            if stored_step is None:
                raise ActionChainEffectConflict("claimed effect step differs")
            try:
                validate_action_chain_requests(chain.decision, live_catalog)
            except ActionChainValidationError as error:
                raise ActionChainEffectConflict(str(error)) from error
            if live_catalog.authority_snapshot() != chain.authority_snapshot:
                raise ActionChainEffectConflict(
                    "live action catalog differs from admission"
                )

            action = next(
                (
                    item
                    for item in chain.decision.actions
                    if item.action_id == stored_step.logical_step_key
                ),
                None,
            )
            plan_step = next(
                (
                    item
                    for item in chain.plan.steps
                    if item.step_id == stored_step.logical_step_key
                ),
                None,
            )
            if (
                action is None
                or plan_step is None
                or action.kind != "propose_effect"
                or plan_step.kind != "effect"
            ):
                raise ActionChainEffectConflict("claimed step is not an effect")
            descriptor = live_catalog.require(action.operation)
            activation, manifest = self._validate_authority(
                connection,
                chain,
                action=action,
                plan_step=plan_step,
                descriptor=descriptor,
                authority=authority,
            )

            expected_intent_id = uuid5(claim.plan_step_id, "effect-intent:v1")
            if stored_step.state == "running":
                if step_row.effect_intent_id != expected_intent_id:
                    raise ActionChainEffectConflict("prepared effect identity differs")
                event_data = latest_prepared_child_data(
                    connection,
                    self._scope_value,
                    chain.plan,
                    stored_step.logical_step_key,
                    kind="effect",
                    corrupt=ActionChainEffectConflict,
                )
                if event_data.get("claim_token_sha256") != claim.token_sha256:
                    raise ActionChainEffectConflict(
                        "prepared effect belongs to another lease"
                    )
                intent_row = connection.execute(
                    select_scoped(effect_intents, self._scope_value).where(
                        effect_intents.c.effect_intent_id == expected_intent_id,
                    )
                ).one()
                try:
                    intent = EffectIntent.model_validate(intent_row.payload)
                except ValueError as error:
                    raise ActionChainEffectConflict(
                        "prepared effect payload is invalid"
                    ) from error
                return PreparedActionChainEffect("already_prepared", intent)

            if runtime.storage_step(chain, claim, True) is None:
                raise ActionChainEffectConflict("claimed effect is no longer runnable")
            if not runtime.storage_claim_current(attention_row, claim, now):
                raise ActionChainEffectConflict("effect lease is stale or expired")

            ready_revision = 1 if not stored_step.dependency_step_ids else 2
            running_revision = ready_revision + 1
            frozen_payload_sha256 = canonical_sha256(action.arguments)
            idempotency_key = f"action-chain:{expected_intent_id}:effect:v1"
            intent = EffectIntent(
                schema_version=1,
                contract="EffectIntent/v1",
                effect_intent_id=str(expected_intent_id),
                episode_id=chain.plan.episode_id,
                generation=chain.plan.generation,
                plan_step_id=str(claim.plan_step_id),
                connector_binding_id=str(authority.connector_binding_id),
                capability_id=activation.capability_id,
                operation=action.operation,
                resource_scope=authority.resource_scope.model_dump(mode="json"),
                frozen_payload_sha256=frozen_payload_sha256,
                idempotency_key=idempotency_key,
                proof_floor=manifest.proof_floor,
                state="prepared",
                supersedes_effect_intent_id=None,
                deadline=chain.plan.deadline,
            )
            payload = intent.model_dump(mode="json")
            connection.execute(
                sa.insert(effect_intents).values(
                    tenant_id=self._scope_value.tenant_id,
                    installation_id=self._scope_value.installation_id,
                    effect_intent_id=expected_intent_id,
                    episode_id=chain.storage_episode_id,
                    generation=chain.plan.generation,
                    logical_effect_key=f"action-chain:{claim.plan_step_id}:effect",
                    plan_step_id=claim.plan_step_id,
                    connector_binding_id=authority.connector_binding_id,
                    capability_id=intent.capability_id,
                    capability_activation_id=authority.capability_activation_id,
                    operation=intent.operation,
                    resource_scope=intent.resource_scope.model_dump(mode="json"),
                    resource_scope_sha256=bytes.fromhex(
                        intent.resource_scope.scope_sha256
                    ),
                    frozen_payload_sha256=bytes.fromhex(frozen_payload_sha256),
                    idempotency_key=idempotency_key,
                    proof_floor=intent.proof_floor,
                    state=intent.state,
                    supersedes_effect_intent_id=None,
                    consent_grant_id=None,
                    policy_pack_sha256=bytes.fromhex(chain.plan.policy_sha256),
                    deadline=_parse_timestamp(intent.deadline),
                    payload=payload,
                    payload_sha256=bytes.fromhex(canonical_sha256(intent)),
                    revision=1,
                    retention_policy_id=chain.retention_policy_id,
                    retention_until=chain.retention_until,
                    created_at=now,
                    updated_at=now,
                )
            )
            step_update = connection.execute(
                sa.update(plan_steps)
                .where(
                    plan_steps.c.tenant_id == self._scope_value.tenant_id,
                    plan_steps.c.installation_id == self._scope_value.installation_id,
                    plan_steps.c.plan_step_id == claim.plan_step_id,
                    plan_steps.c.plan_id == claim.plan_id,
                    plan_steps.c.state == "ready",
                    plan_steps.c.read_intent_id.is_(None),
                    plan_steps.c.effect_intent_id.is_(None),
                    plan_steps.c.outcome_ref.is_(None),
                    plan_steps.c.revision == ready_revision,
                )
                .values(
                    state="running",
                    effect_intent_id=expected_intent_id,
                    revision=running_revision,
                    updated_at=now,
                )
            )
            if step_update.rowcount != 1:
                raise ActionChainEffectConflict(
                    "effect step changed during preparation"
                )

            event_data = {
                "capability_activation_id": str(authority.capability_activation_id),
                "capability_manifest_id": str(activation.capability_manifest_id),
                "catalog_sha256": chain.authority_snapshot["catalog_sha256"],
                "claim_token_sha256": claim.token_sha256,
                "connector_binding_id": str(authority.connector_binding_id),
                "effect_intent_id": str(expected_intent_id),
                "effect_intent_payload_sha256": canonical_sha256(intent),
                "frozen_payload_sha256": frozen_payload_sha256,
                "idempotency_key": idempotency_key,
                "logical_step_key": claim.logical_step_key,
                "plan_id": str(claim.plan_id),
                "plan_step_id": str(claim.plan_step_id),
            }
            child_operation_id = action_chain_step_operation_id(
                chain.plan, claim.logical_step_key
            )
            child_checkpoint = chain_checkpoint(connection, self._scope_value, child_operation_id, lock=True)
            transition_timeline_thread(
                connection,
                self._scope_value,
                thread_id=child_operation_id,
                expected_revision=int(child_checkpoint.revision),
                checkpoint_id=f"checkpoint:{child_operation_id}:effect-prepared",
                phase="action_chain_effect_prepared",
                status="waiting_for_proof",
                event_type="ACTION_CHAIN_EFFECT_INTENT_PREPARED",
                occurred_at=now,
                data=event_data,
                operation_id=child_operation_id,
                deadline=_parse_timestamp(chain.plan.deadline),
                retry_count=int(child_checkpoint.retry_count),
                last_error_fingerprint=(
                    None
                    if child_checkpoint.last_error_fingerprint is None
                    else bytes(child_checkpoint.last_error_fingerprint).hex()
                ),
            )
            write_action_chain_attention(
                connection,
                self._scope_value,
                chain,
                attention_row,
                state="waiting",
                now=now,
                root_event_type="ACTION_CHAIN_EFFECT_INTENT_PREPARED",
                root_status="active",
            )
            self._ledger.load_in_transaction(connection, claim.plan_id)
            return PreparedActionChainEffect("prepared", intent)

    def _validate_authority(
        self,
        connection: sa.Connection,
        chain: StoredActionChain,
        *,
        action: object,
        plan_step: object,
        descriptor: object,
        authority: EffectStepAuthority,
    ) -> tuple[sa.Row, CapabilityManifest]:
        scope_base = {
            "resource_type": authority.resource_scope.resource_type,
            "resource_id": authority.resource_scope.resource_id,
        }
        if (
            authority.resource_scope.scope_sha256 != canonical_sha256(scope_base)
            or authority.resource_scope.resource_id != action.resource
        ):
            raise ActionChainEffectConflict("host resource scope differs from the plan")
        activation, manifest_row, binding_row, policy = authority_rows(
            connection, self._scope_value, authority.capability_activation_id,
            binding_id=authority.connector_binding_id, lock=True,
        )
        if activation is None:
            raise ActionChainEffectConflict("effect capability activation is absent")
        manifest, binding = capability_models(
            manifest_row, binding_row, ActionChainEffectConflict, "effect capability payload is invalid",
        )
        if not engine().storage_effect_authority(
            chain.plan, plan_step, action, authority, descriptor, activation,
            manifest, manifest_row, binding, binding_row, policy,
        ):
            raise ActionChainEffectConflict("concrete effect authority differs")
        return activation, manifest

__all__ = [
    "ActionChainEffectConflict",
    "ActionChainEffectError",
    "EffectStepAuthority",
    "PostgresActionChainEffectPreparer",
    "PreparedActionChainEffect",
]
