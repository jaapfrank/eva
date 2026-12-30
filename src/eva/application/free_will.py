"""Bounded, durable shadow decisions for passive sensory events."""

from __future__ import annotations

from dataclasses import dataclass, replace
from copy import deepcopy
from datetime import datetime
from typing import Any, Callable, Literal, Protocol

from eva.application import task_runtime
from eva.application.conversation import ConversationModelUsage, IdentityProfile
from eva.application.memory import PresenceMemory, RecallCurrentFacts
from eva.application.sensory import (
    SensoryEvent,
    SensoryEventRevalidatorPort,
    SensoryObservationCurrentlyUnavailable as SensoryObservationCurrentlyUnavailable,
)
from eva.application.resident_attention import ResidentAttentionDecision, NextAttention


WillDisposition = Literal["silence", "respond"]
AutonomousAdmissionBlocker = Literal["unverified_model_cost"]


class AutonomousUsageUncertain(RuntimeError):
    """A possibly dispatched decision has no durable outcome; do not repeat it."""


@dataclass(frozen=True, slots=True)
class SensoryDecisionClaim:
    event: SensoryEvent
    thread_id: str
    operation_id: str
    revision: int
    retry_count: int


@dataclass(frozen=True, slots=True)
class PersonalInitiativeProposal:
    """Eva's own bounded research idea; never an owner instruction or mandate."""

    title: str
    motivation: str
    next_exploration: str
    parent_intent_id: str | None = None
    parent_result_sha256: str | None = None

    def __post_init__(self) -> None:
        task_runtime.engine().will_proposal(self)

    def adoption(self, claim: SensoryDecisionClaim, *, principal_id: str) -> dict[str, str]:
        """Use a separate source namespace, retaining durable event provenance."""
        return task_runtime.engine().will_adoption(self, claim, principal_id)


@dataclass(frozen=True, slots=True)
class HouseholdProcedureLineage:
    """Opaque host evidence; never a field in a model or owner request schema."""
    encoded: bytes

    def __post_init__(self):
        task_runtime.engine().will_lineage(self.payload())

    def payload(self):
        from eva.contracts.canonical_json import require_canonical_bytes
        return require_canonical_bytes(self.encoded, maximum_bytes=8192)


@dataclass(frozen=True, slots=True)
class FreeWillDecision:
    disposition: WillDisposition
    reason: str
    urgency: int
    provider: str
    expression: str | None = None
    usage: ConversationModelUsage | None = None
    initiative: PersonalInitiativeProposal | None = None
    source_context_sha256: str | None = None
    next_attention: NextAttention | None = None
    memory_search_context: dict | None = None
    feedback_application: dict | None = None
    expression_expires_at_epoch: int | None = None
    expression_guard_sha256: str | None = None
    household_procedure_lineage: HouseholdProcedureLineage | None = None

    def __post_init__(self) -> None:
        task_runtime.engine().will_decision(self)


@dataclass(frozen=True, slots=True)
class ProactiveExpressionClaim:
    thread_id: str
    operation_id: str
    revision: int
    retry_count: int
    source_event_id: str
    text: str
    urgency: int


class ProactiveExpressionStorePort(Protocol):
    def claim_next_expression(
        self, *, now: datetime
    ) -> ProactiveExpressionClaim | None: ...

    def acknowledge_expression(
        self,
        claim: ProactiveExpressionClaim,
        *,
        channel: str,
        provider_message_id: str,
        now: datetime,
    ) -> None: ...

    def fail_expression(
        self, claim: ProactiveExpressionClaim, error: Exception, *, now: datetime
    ) -> None: ...


class ProactiveDeliveryPort(Protocol):
    def deliver(self, claim: ProactiveExpressionClaim) -> str: ...


class ProactiveExpressionWorker:
    """Deliver one committed expression, then persist the provider receipt."""

    def __init__(
        self,
        store: ProactiveExpressionStorePort,
        delivery: ProactiveDeliveryPort,
        *,
        channel: str,
        before_send: Callable[[ProactiveExpressionClaim], None] | None = None,
    ) -> None:
        if channel not in {"telegram", "test"}:
            raise ValueError("proactive delivery channel is invalid")
        self._store = store
        self._delivery = delivery
        self._channel = channel
        self._before_send = before_send

    def run_once(self, *, now: datetime) -> str:
        return task_runtime.engine().expression_once(self, now)


class FreeWillStorePort(Protocol):
    def mark_model_started(
        self, claim: SensoryDecisionClaim, *, now: datetime
    ) -> SensoryDecisionClaim | None: ...

    def fail_before_dispatch(
        self, claim: SensoryDecisionClaim, error: Exception, *, now: datetime
    ) -> None: ...

    def claim_next_revalidation(self, *, now: datetime) -> SensoryDecisionClaim | None: ...

    def complete_revalidation(
        self, claim: SensoryDecisionClaim, event: SensoryEvent, *, now: datetime
    ) -> None: ...

    def claim_revalidated(
        self, claim: SensoryDecisionClaim, *, now: datetime
    ) -> SensoryDecisionClaim | None: ...

    def claim_next(
        self, *, now: datetime, include_waiting: bool = True
    ) -> SensoryDecisionClaim | None: ...

    def wait_for_admission(
        self, claim: SensoryDecisionClaim, reason: AutonomousAdmissionBlocker,
        *, now: datetime,
    ) -> None: ...

    def defer_before_dispatch(
        self, claim: SensoryDecisionClaim, *, reason: str, now: datetime
    ) -> None: ...

    def complete(
        self,
        claim: SensoryDecisionClaim,
        decision: FreeWillDecision,
        *,
        now: datetime,
    ) -> None: ...

    def fail(
        self, claim: SensoryDecisionClaim, error: Exception, *, now: datetime
    ) -> None: ...


class FreeWillModelPort(Protocol):
    def evaluate_sensory_event(
        self,
        event: SensoryEvent,
        identity: IdentityProfile,
        memory: PresenceMemory,
        attention: ResidentAttentionDecision | None = None,
        initiative_history: tuple[dict[str, str], ...] = (),
        initiative_capabilities: tuple[str, ...] = (),
        initiative_source_outcomes: tuple[dict, ...] = (),
        private_context_search: Callable[[str], dict] | None = None,
        private_day_context: dict | None = None,
    ) -> FreeWillDecision: ...


class ResidentAttentionPort(Protocol):
    def evaluate(
        self, event: SensoryEvent, *, now: datetime
    ) -> ResidentAttentionDecision | None: ...


class FreeWillMemoryPort(Protocol):
    def recall_for_presence(self, query: RecallCurrentFacts) -> PresenceMemory: ...


class SensoryDecisionWorker:
    def __init__(
        self,
        store: FreeWillStorePort,
        model: FreeWillModelPort,
        memory: FreeWillMemoryPort,
        identity: IdentityProfile,
        *,
        tenant_id: str,
        installation_id: str,
        principal_id: str,
        memory_principal_resolver: Callable[[], str] | None = None,
        resident_attention: ResidentAttentionPort | None = None,
        admission_blocker: Callable[[], AutonomousAdmissionBlocker | None] | None = None,
        revalidator: SensoryEventRevalidatorPort | None = None,
        clock: Callable[[], datetime] | None = None,
        context_review_budget=None,
        context_review_authorizer=None,
        context_review_admission=None,
        household_context=None,
        dispatch_ready: Callable[[], bool] | None = None,
        source_outcome_reader: Callable[..., tuple[dict, ...]] | None = None,
        private_day_context_reader: Callable[..., dict] | None = None,
        private_day_context_revalidator: Callable[..., bool] | None = None,
    ) -> None:
        self._store = store
        self._model = model
        self._memory = memory
        self._identity = identity
        self._tenant_id = tenant_id
        self._installation_id = installation_id
        self._principal_id = principal_id
        self._memory_principal_resolver = memory_principal_resolver
        self._resident_attention = resident_attention
        self._admission_blocker = admission_blocker
        self._revalidator = revalidator
        # Runtime supplies a live UTC clock. Without one, run_once(now=...)
        # deliberately operates on the caller's fixed logical/test clock.
        self._clock = clock
        self._context_review_budget = context_review_budget
        self._context_review_authorizer = context_review_authorizer
        self._context_review_admission = context_review_admission
        self._household_context = household_context
        self._dispatch_ready = dispatch_ready
        self._source_outcome_reader = source_outcome_reader
        if (private_day_context_reader is None) != (private_day_context_revalidator is None):
            raise ValueError("private day context requires its current source revalidator")
        self._private_day_context_reader = private_day_context_reader
        self._private_day_context_revalidator = private_day_context_revalidator
        self._prefer_revalidation = False

    def _current_time(self, previous: datetime) -> datetime:
        current = previous if self._clock is None else self._clock()
        if current.tzinfo is None or current.utcoffset() is None:
            raise ValueError("sensory worker clock must be timezone-aware")
        return max(previous, current)

    def _model_access_ready(self) -> bool:
        # Inspect the existing lease locally; never probe the provider or refresh
        # credentials here. Missing optional support preserves other adapters.
        inspect_access = getattr(self._model, "credential_status", None)
        if not callable(inspect_access):
            return True
        try:
            return inspect_access().ready is True
        except Exception:
            return False

    def run_once(self, *, now: datetime) -> str:
        return task_runtime.engine().sensory_once(self, now)

    def _decide_claim(
        self, claim: SensoryDecisionClaim, *, now: datetime,
        blocker: AutonomousAdmissionBlocker | None,
    ) -> str:
        event = claim.event
        household_review = event.source == "household-initiative"
        context_review = event.source in {"initiative-review", "household-initiative"}
        exchange_review = (event.source == "initiative-review"
            and event.payload.get("review_cause") in ("recent_private_exchange", "private_family_moment"))
        # A stale source after dispatch must be rejected with measured usage.
        # It can no longer be retired as an undispatched observation.
        measured_source = exchange_review or event.payload.get("feedback_source") is not None
        model_entered = False
        model_returned = False
        model_call_error = None
        try:
            native = task_runtime.engine()
            status, attention, can_compare_context, previous_silence = native.review_prepare(
                self, claim, now, blocker)
            if status is not None:
                return status
            cancel_attention = getattr(self._store, "cancel_superseded_attention", None)
            if context_review:
                # Preserve the existing admission claim before reserving budget.
                # A crash after this marker stays ambiguous; a live preparation
                # failure can still prove that the model adapter was never entered.
                started = self._store.mark_model_started(claim, now=self._current_time(now))
                if started is None:
                    return "idle"
                claim = started
                if previous_silence is None and not self._admit_context_review(claim, now=now):
                    return "waiting_for_budget"
            recalled = native.review_recall(self, claim, now, exchange_review)
            if recalled is None:
                return "silence"
            memory, history, capabilities, has_capabilities, private_query = recalled
            source_outcomes = native.review_outcomes(self, claim, now)
            if source_outcomes is None:
                return "silence"
            # Persist the ambiguity boundary before entering the model adapter.
            # A process can die without calling fail(), including after the
            # provider response but before complete() records the decision.
            now = self._current_time(now)
            if context_review:
                self._context_review_authorizer()
                if callable(cancel_attention) and cancel_attention(claim, now=now):
                    return "cancelled"
                if not self._store.context_review_claim_is_current(claim, now=now):
                    raise RuntimeError("context review claim expired before provider dispatch")
            else:
                started = self._store.mark_model_started(claim, now=now)
                if started is None:
                    return "idle"  # Expired or competing owner: never dispatch.
                claim = started
            expire_observation = getattr(self._store, "expire_stale_household_observation", None)
            if household_review and callable(expire_observation) and expire_observation(claim, now=now):
                return "expired"
            # Recall/authority can block while an ordinary conversation starts.
            # This host-only handoff proves the provider has not been entered;
            # a later attempt reuses the same durable admission identity.
            if self._dispatch_ready is not None and not self._dispatch_ready():
                self._store.defer_before_dispatch(claim, reason="foreground_active",
                    now=self._current_time(now))
                return "deferred"
            contact_reader = getattr(self._store, "private_contact_allowed", None)
            private_contact = (context_review and not household_review
                and event.payload.get("review_cause") != "private_draft_opportunity"
                and callable(contact_reader) and contact_reader())
            search_context = None
            search_used = False
            private_context_search = None
            if (context_review and not household_review and not exchange_review
                    and event.source == "initiative-review" and event.event_type == "private_opportunity_review"
                    and getattr(self._model, "supports_private_context_search", False) is True):
                def revalidate_search():
                    at = self._current_time(now)
                    self._context_review_authorizer()
                    principal = (self._principal_id if self._memory_principal_resolver is None
                                 else self._memory_principal_resolver())
                    if principal != private_query.principal_id:
                        raise RuntimeError("private memory search owner binding changed")
                    if (not (model_entered and measured_source)
                            and callable(cancel_attention) and cancel_attention(claim, now=at, check_only=model_entered)):
                        raise RuntimeError("private memory search attention was cancelled")
                    if not self._store.context_review_claim_is_current(claim, now=at):
                        raise RuntimeError("private memory search claim is no longer current")
                    if self._dispatch_ready is not None and not self._dispatch_ready():
                        raise RuntimeError("private memory search deferred by foreground activity")

                def private_context_search(query_text):
                    nonlocal search_used, search_context
                    if search_used:
                        raise RuntimeError("private memory search is already consumed")
                    search_used = True
                    if (not isinstance(query_text, str) or not query_text.strip()
                            or len(query_text.encode("utf-8")) > 1024):
                        raise ValueError("private memory search query is invalid")
                    revalidate_search()
                    query = replace(private_query,
                        recall_id=private_query.recall_id + ":memorysearch",
                        query_text="Semantische zoekconcepten: " + query_text)
                    expanded = self._memory.recall_for_presence(query)
                    revalidate_search()
                    search_context = _bounded_private_memory_search_context(expanded, query_text)
                    return deepcopy(search_context)

            day_context: dict[str, Any] | None = None
            reader: Callable[..., dict | None] | None = None
            if (context_review and not household_review and event.source == "initiative-review"
                    and (exchange_review or self._private_day_context_reader is not None)):
                if exchange_review:
                    reader = getattr(self._store, "private_exchange_context", None)
                    day_context = None if not callable(reader) else reader(event, now=self._current_time(now), live=True)
                    if day_context is None or self._private_day_context_revalidator is None:
                        if callable(cancel_attention) and cancel_attention(claim, now=self._current_time(now)):
                            return "cancelled"
                        raise RuntimeError("private exchange unavailable before dispatch")
                elif self._private_day_context_reader is not None:
                    day_context = self._private_day_context_reader(now=self._current_time(now))
                    if event.payload.get("review_cause") == "private_draft_opportunity":
                        draft_context = getattr(self._store, "draft_day_context")
                        day_context = draft_context(claim, day_context, now=self._current_time(now))
                self._context_review_authorizer()
                if callable(cancel_attention) and cancel_attention(claim, now=self._current_time(now)):
                    return "cancelled"
                if not self._store.context_review_claim_is_current(claim, now=self._current_time(now)):
                    raise RuntimeError("private day context claim expired before dispatch")
                if self._dispatch_ready is not None and not self._dispatch_ready():
                    self._store.defer_before_dispatch(claim, reason="foreground_active",
                        now=self._current_time(now))
                    return "deferred"
            review_input = None
            if can_compare_context:
                review_input = _private_review_input_sha256(
                    event, self._identity, memory, history, capabilities, private_contact, day_context,
                    search_available=private_context_search is not None,
                )
            if previous_silence is not None:
                status, now, day_context, review_input = native.review_reuse(
                    self, claim, now, previous_silence, day_context, review_input)
                if status is not None:
                    return status
            # Recall may outlast the access lease. No model call has happened in
            # this attempt, so use the existing durable pre-dispatch deferral.
            if not self._model_access_ready():
                self._store.defer_before_dispatch(claim, reason="model_access_unavailable",
                    now=self._current_time(now))
                return "waiting_for_model_access"
            model_entered = True  # All later failures remain potentially dispatched.
            try:
                decision = self._model.evaluate_sensory_event(
                    event,
                    self._identity,
                    memory,
                    attention,
                    **({"private_contact_allowed": True} if private_contact else {}),
                    **({"initiative_history": history} if history else {}),
                    **({"initiative_capabilities": capabilities} if has_capabilities else {}),
                    **({"initiative_source_outcomes": source_outcomes} if source_outcomes else {}),
                    **({"private_context_search": private_context_search} if private_context_search is not None else {}),
                    **({"private_day_context": deepcopy(day_context)} if day_context is not None else {}),
                )
            except Exception as error:
                model_call_error = error
                raise
            finally:
                model_returned = True
            revision_current = getattr(self._store, "contact_revision_current", None)
            if event.source == "initiative-review" and callable(revision_current):
                try:
                    if not revision_current(claim):
                        raise RuntimeError("private contact revision changed before commit")
                except Exception as error:
                    if isinstance(decision.usage, ConversationModelUsage):
                        vars(error).update(model_usage=decision.usage, validation_failure_stage="sensory_decision",
                            validation_failure_code="private_contact_changed_before_commit")
                    raise
            # A changed feedback source after dispatch is a measured rejection,
            # never a pre-dispatch cancellation or permission to replay the call.
            if event.payload.get("feedback_source") is not None:
                if not self._store.context_review_claim_is_current(claim, now=self._current_time(now)):
                    error = RuntimeError("owner feedback changed before commit")
                    if isinstance(decision.usage, ConversationModelUsage):
                        error.model_usage = decision.usage
                        error.validation_failure_stage = "sensory_decision"
                        error.validation_failure_code = "owner_feedback_changed_before_commit"
                    raise error
            # Only actual host lookup output can be committed, never model-supplied metadata.
            if search_context is not None:
                try:
                    revalidate_search()
                except Exception as error:
                    if (isinstance(decision.usage, ConversationModelUsage)
                            and decision.usage.measurement == "measured"):
                        error.model_usage = decision.usage
                        error.validation_failure_stage = "sensory_decision"
                        error.validation_failure_code = "private_context_changed_before_commit"
                    raise
            if day_context is not None and day_context.get("available") is True:
                try:
                    self._context_review_authorizer()
                    if ((not measured_source and callable(cancel_attention)
                            and cancel_attention(claim, now=self._current_time(now), check_only=True))
                            or not self._store.context_review_claim_is_current(claim, now=self._current_time(now))
                            or (reader is not None and event.payload.get("review_cause") == "private_family_moment"
                                and reader(event, now=self._current_time(now), live=True) is None)
                            or not self._private_day_context_revalidator(deepcopy(day_context), now=self._current_time(now))):
                        raise RuntimeError("private day source changed before commit")
                except Exception as error:
                    if isinstance(decision.usage, ConversationModelUsage):
                        error.model_usage = decision.usage
                        error.validation_failure_stage = "sensory_decision"
                        error.validation_failure_code = "private_day_context_changed_before_commit"
                    raise
            decision = native.will_recorded_context(
                decision, day_context, search_context, review_input, source_outcomes)
            if attention is not None and (
                decision.disposition != "respond"
                or decision.urgency < attention.urgency_floor
            ):
                raise RuntimeError(
                    "sensory model violated the resident attention eligibility boundary"
                )
            self._store.complete(claim, decision, now=self._current_time(now))
            return decision.disposition
        except Exception as error:
            fail_before_dispatch = getattr(self._store, "fail_before_dispatch", None)
            fail_after_return = getattr(self._store, "fail_after_model_return", None)
            if model_returned and model_call_error is error and callable(fail_after_return):
                fail_after_return(claim, error, now=self._current_time(now))
            elif (not model_entered and not isinstance(error, AutonomousUsageUncertain)
                    and callable(fail_before_dispatch)):
                fail_before_dispatch(claim, error, now=self._current_time(now))
            else:
                self._store.fail(claim, error, now=self._current_time(now))
            return "failed"


    def _admit_context_review(self, claim, *, now):
        return task_runtime.engine().review_admit(self, claim, now)

    def _revalidate_once(self, *, now: datetime) -> str:
        return task_runtime.engine().revalidate_once(self, now)



def private_orientation_context(event: SensoryEvent, history: tuple[dict, ...]) -> dict | None:
    return task_runtime.engine().private_orientation_context(event, history)


def _ordinary_private_review(event: SensoryEvent) -> bool:
    return task_runtime.engine().initiative_review(event)


def _private_day_sources(context):
    return None if not isinstance(context, dict) else {k: v for k, v in context.items() if k != "as_of"}


def _private_review_input_sha256(event, identity, memory, history, capabilities, private_contact,
                                 day_context, *, search_available):
    """Compare the bounded private sources, retaining only their digest."""
    from dataclasses import asdict
    from hashlib import sha256
    import json
    from eva.application.human_understanding import current_person_context

    life = event.payload.get("life_context")
    if (not isinstance(life, dict) or not isinstance(memory, PresenceMemory)
            or not day_context or day_context.get("available") is not True
            or day_context.get("truncated") is not False):
        return None
    work = life.get("ordinary_work")
    if (not isinstance(work, dict) or work.get("available") is not True
            or any(item.get("status") in {"active", "waiting_for_proof"}
                   for item in life.get("own_work", ()))):
        return None

    # A new clock stamp or another silent orientation is not source evidence.
    # Preserve the local date/offset and all retained observations and work.
    sources = task_runtime.engine().initiative_review_sources(event.payload)
    if sources is None:
        return None
    identity_data = asdict(identity)
    if identity.identity_pack is not None:
        identity_data["identity_pack"] = identity.identity_pack.model_dump(mode="json")
    person_context = current_person_context(memory)
    person_context.pop("as_of", None)
    inputs = {
        "contract": "PrivateReviewInputs/v1",
        "sources": sources,
        "identity": identity_data,
        "history": history,
        "capabilities": capabilities,
        "private_contact": private_contact,
        "search_available": search_available,
        "day_context": _private_day_sources(day_context),
        "person_context": person_context,
        "facts": [fact.model_dump(mode="json") for fact in memory.confirmed_facts],
        "style_mirror": memory.style_mirror,
        "memory_projection": memory.recall.projection_version,
        "memory_scope": memory.recall.scope_sha256,
        "memory_principal": memory.recall.principal_id,
    }
    try:
        encoded = json.dumps(inputs, sort_keys=True, ensure_ascii=False, allow_nan=False,
            separators=(",", ":")).encode()
    except (TypeError, ValueError):
        return None
    return sha256(encoded).hexdigest()


def _private_review_recall_context(event: SensoryEvent) -> str:
    """Search for personal opportunity, not recurring telemetry or closed test work.

    The full stamped household snapshot still reaches the decision. Only a
    pending attention reason or live commitment belongs in this search hint.
    """
    return task_runtime.engine().initiative_review_hint(event)


def _bounded_private_memory_search_context(memory: PresenceMemory, query_text: str) -> dict:
    """Retain exact recall provenance within the existing private context budget."""
    import hashlib
    from eva.contracts.canonical_json import canonical_json_size, canonical_sha256
    facts = [fact.model_dump(mode="json") for fact in memory.confirmed_facts]
    recall = memory.recall.model_dump(mode="json")
    result = {"result_count": len(facts), "recalled_context": list(facts), "recall": recall,
        "recall_sha256": canonical_sha256(recall),
        "query_sha256": hashlib.sha256(query_text.encode("utf-8")).hexdigest(),
        "is_execution_permission": False, "truncated": False, "omitted_count": 0}
    return task_runtime.engine().fit_private_recall(result, facts, canonical_json_size)


def passive_sensory_state_key(event: SensoryEvent) -> tuple[str, str] | None:
    """Return deterministic `(entity_id, state_digest)` for passive Home Assistant events."""
    return task_runtime.engine().state_key(event)


def _bounded_routine_decision(event: SensoryEvent) -> FreeWillDecision | None:
    """Silence ordinary actuator & routine motion telemetry without spending recall/model budget."""
    return task_runtime.engine().routine_decision(event)


__all__ = [
    "FreeWillDecision",
    "ProactiveDeliveryPort",
    "ProactiveExpressionClaim",
    "ProactiveExpressionStorePort",
    "ProactiveExpressionWorker",
    "SensoryDecisionClaim",
    "SensoryDecisionWorker",
    "ResidentAttentionPort",
    "passive_sensory_state_key",
]
