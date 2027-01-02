"""Construct stored proof fixtures for the PostgreSQL effect replay tests."""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

import sqlalchemy as sa

from eva.adapters.postgres.action_chain_validation_common import select_scoped

from eva.adapters.postgres.catalog import metadata
from eva.adapters.postgres.operational_timeline import TimelineScope
from eva.application.action_chain_effect_advances import (
    VerifiedActionChainEffectProof,
)
from eva.application.effect_verification import EffectVerificationProjection
from eva.contracts.base import JsonValue
from eva.application.task_runtime import engine as _native
from eva.contracts.execution import EffectReadback, ReadObservation


effect_readbacks = metadata.tables["eva_effects.effect_readbacks"]
read_observations = metadata.tables["eva_effects.read_observations"]


def project_stored_action_chain_effect_proof(
    connection: sa.Connection,
    scope: TimelineScope,
    *,
    effect_intent_id: UUID,
    projection: EffectVerificationProjection,
    resource: str,
    arguments: dict[str, JsonValue],
    provider_accepted_at: datetime,
    verified_at: datetime,
    deadline: datetime,
    corrupt: type[RuntimeError],
) -> tuple[VerifiedActionChainEffectProof, EffectReadback, ReadObservation]:
    """Require one immutable readback and independently recompare its state."""

    rows = connection.execute(
        select_scoped(effect_readbacks, scope).where(
            effect_readbacks.c.effect_intent_id == effect_intent_id,
        )
    ).all()
    if len(rows) != 1:
        raise corrupt("effect completion readback cardinality differs")
    row = rows[0]
    observation_row = connection.execute(
        select_scoped(read_observations, scope).where(
            read_observations.c.read_attempt_id == row.read_attempt_id,
        )
    ).one_or_none()
    try:
        readback = EffectReadback.model_validate(row.payload)
        observation = ReadObservation.model_validate(
            None if observation_row is None else observation_row.payload
        )
    except (TypeError, ValueError) as error:
        raise corrupt("effect completion proof is invalid") from error
    proof = _native().chain_stored_proof(
        effect_intent_id, projection, resource, arguments, readback,
        observation, provider_accepted_at, verified_at, deadline, corrupt,
    )
    return proof, readback, observation


def effect_completion_context(
    *,
    effect_step_id: UUID,
    projection: EffectVerificationProjection,
    proof: VerifiedActionChainEffectProof,
    readback: EffectReadback,
    observation: ReadObservation,
    released_step_ids: tuple[UUID, ...],
) -> dict[str, JsonValue]:
    """Build the sole event context accepted for effect completion."""

    return _native().journal_effect_context(
        effect_step_id, projection, proof, readback, observation, released_step_ids,
    )


__all__ = [
    "effect_completion_context",
    "project_stored_action_chain_effect_proof",
]
