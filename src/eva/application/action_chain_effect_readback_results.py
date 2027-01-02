"""Project one stored provider verification into an EffectReadback contract."""

from __future__ import annotations

from dataclasses import dataclass
from typing import cast
from uuid import UUID, uuid5

from eva.application.task_runtime import engine
from eva.contracts.base import JsonValue
from eva.contracts.canonical_json import canonical_sha256
from eva.contracts.connector import ReadbackResult
from eva.contracts.connector_rpc import ConnectorInvokeSuccess
from eva.contracts.evidence import EvidenceEnvelopeV2
from eva.contracts.execution import (
    EffectIntent,
    EffectReadback,
    EffectReceipt,
    ReadAttempt,
    ReadIntent,
    ReadObservation,
)


@dataclass(frozen=True, slots=True)
class ProjectedActionChainEffectReadback:
    """Canonical physical proof and the exact provider state that it hashes."""

    readback: EffectReadback
    state: JsonValue


def project_action_chain_effect_readback(
    *,
    effect: EffectIntent,
    receipt: EffectReceipt,
    read_intent: ReadIntent,
    read_attempt: ReadAttempt,
    observation: ReadObservation,
    evidence: EvidenceEnvelopeV2,
    provider_result: ConnectorInvokeSuccess,
) -> ProjectedActionChainEffectReadback:
    """Revalidate a retained readback result without I/O or state advancement."""

    state = engine().chain_readback(
        effect, receipt, read_intent, read_attempt, observation, evidence, provider_result,
    )
    outcome = cast(ReadbackResult, provider_result.result.outcome)
    readback = EffectReadback(
        schema_version=1,
        contract="EffectReadback/v1",
        readback_id=str(
            uuid5(UUID(read_attempt.read_attempt_id), "effect-readback:v1")
        ),
        effect_intent_id=effect.effect_intent_id,
        read_intent_id=read_intent.read_intent_id,
        read_attempt_id=read_attempt.read_attempt_id,
        provider_resource_id=outcome.provider_resource_id,
        idempotency_key=outcome.idempotency_key,
        request_sha256=outcome.request_sha256,
        observed_at=outcome.observed_at,
        state_sha256=canonical_sha256(state),
        match_status=outcome.match_status,
        evidence_ref=evidence.evidence_id,
    )
    return ProjectedActionChainEffectReadback(readback=readback, state=state)


__all__ = [
    "ProjectedActionChainEffectReadback",
    "project_action_chain_effect_readback",
]
