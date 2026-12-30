"""Reconstruct one effect's authorized state from current durable rows."""

from __future__ import annotations

import sqlalchemy as sa

from eva.adapters.postgres.action_chain_effect_result_validation import (
    ReconstructedActionChainEffectState,
)
from eva.application.task_runtime import engine as _native
from eva.contracts.execution import EffectAttempt, EffectIntent


def reconstruct_action_chain_effect_state(
    *,
    intent: EffectIntent,
    intent_row: sa.Row,
    stored_attempt: EffectAttempt,
    attempt_row: sa.Row,
    dispatch_permit_sha256: str,
    external_counts: tuple[int, int],
    corrupt: type[RuntimeError],
) -> ReconstructedActionChainEffectState:
    """Recover the signed pre-call state and validate its durable projection."""

    return _native().journal_effect_state(
        intent, intent_row, stored_attempt, attempt_row, dispatch_permit_sha256, external_counts, corrupt,
    )


__all__ = ["reconstruct_action_chain_effect_state"]
