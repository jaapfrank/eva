"""Compact development selections; meaning remains in the existing source memory.

The persisted selection contains references only. Every projection resolves current
sources and project status again; an old selection cannot revive a correction,
erased experience or stopped project. Private evidence is never household state.
"""
from __future__ import annotations

from datetime import UTC, datetime

from eva.application.task_runtime import engine
from eva.contracts.canonical_json import canonical_sha256

SELECTION_CONTRACT = "EvaDevelopmentSelection/v1"


def _time(value):
    if not isinstance(value, str):
        raise ValueError("development activity time is missing")
    instant = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if instant.tzinfo is None or instant.utcoffset() is None:
        raise ValueError("development activity time lacks timezone")
    return instant.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _deltas(sources, principals, now):
    return engine().development_deltas(sources, principals, now)


def select_development(*, owner_id, principals, sources, projects, now):
    """Select only current explicit deltas and existing authorized own projects."""
    return engine().development_select(owner_id, principals, sources, projects, now)


def validate_development_selection(selection):
    """The durable shape admits references only, never an extra text/history field."""
    return engine().development_validate(selection)


def resolve_development(selection, *, owner_id, principals, sources, projects, now):
    """Resolve a processed selection without falling back to historical sources."""
    return engine().development_resolve(selection, owner_id, principals, sources, projects, now)


def with_current_development(memory, query, projection):
    """Replace optional cached state with current checked context, never a new truth."""
    from dataclasses import replace
    from eva.contracts.memory import RecalledFact
    from eva.contracts.planning import ConfirmedFact

    def current():
        try:
            return projection.read_current(query)
        except Exception as error:
            import logging
            logging.getLogger(__name__).warning("Development context unavailable: %s", type(error).__name__)
            return None

    facts, ids, selected, context = engine().development_context(memory, query, current)
    if context is not None:
        state, encoded = context
        digest = canonical_sha256(state)
        fact_id = "eva-development:" + digest
        fact = ConfirmedFact(fact_id=fact_id, subject=query.principal_id,
            predicate="eva.development_state", value={
                "text":encoded.decode("utf-8"),
                "semantic_trust":"model_inference_unconfirmed", "is_execution_permission":False,
                "meaning":"recorded_development_selection_not_verified_traits_or_experiences"},
            source_ref="eva-development:" + state["selection_sha256"],
            evidence_ref="development-context:" + digest,
            observed_at=state["inner_state"]["last_updated"], trust="host_policy")
        facts = (*facts, fact)
        ids.add(fact_id)
        selected.append(RecalledFact(rank=1, fact_id=fact_id,
            source_event_ids=[fact.source_ref], trust="model_inference_unconfirmed",
            ranking_reason="current_source_checked_development_selection"))
    selected = [item.model_copy(update={"rank":rank}) for rank,item in enumerate(selected,start=1)]
    return replace(memory, confirmed_facts=facts, recall=memory.recall.model_copy(update={
        "selected":selected, "admitted_fact_ids_sha256":canonical_sha256(sorted(ids))}))
