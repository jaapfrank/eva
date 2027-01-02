"""Pure host verification before an action-chain effect may succeed."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from eva.application.effect_verification import EffectVerificationProjection
from eva.application.task_runtime import engine
from eva.contracts.base import JsonValue
from eva.contracts.execution import EffectReadback


class ActionChainEffectProofError(ValueError):
    """Stored readback bytes do not independently prove the desired state."""


@dataclass(frozen=True, slots=True)
class VerifiedActionChainEffectProof:
    """The exact selected values and hashes that earned success."""

    expected: dict[str, JsonValue]
    observed: dict[str, JsonValue]
    expected_sha256: str
    observed_sha256: str


def verify_action_chain_effect_proof(
    *,
    projection: EffectVerificationProjection,
    resource: str,
    arguments: dict[str, JsonValue],
    actual_state: JsonValue,
    readback: EffectReadback,
    provider_accepted_at: datetime,
    verified_at: datetime,
    deadline: datetime,
) -> VerifiedActionChainEffectProof:
    """Require fresh provider proof and Eva's own canonical field comparison."""

    return engine().chain_effect_proof(
        projection, resource, arguments, actual_state, readback,
        provider_accepted_at, verified_at, deadline,
    )


__all__ = [
    "ActionChainEffectProofError",
    "VerifiedActionChainEffectProof",
    "verify_action_chain_effect_proof",
]
