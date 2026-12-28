"""Bounded, durable shadow decisions for passive sensory events."""

from __future__ import annotations

from dataclasses import dataclass, replace
from copy import deepcopy
from datetime import datetime
from typing import Any, Callable, Literal, Mapping, Protocol

from eva.application import task_runtime
from eva.application.conversation import ConversationModelUsage, IdentityProfile
from eva.application.memory import PresenceMemory, RecallCurrentFacts
from eva.application.memory_audience import MemoryAudience
from eva.application.sensory import (
    SensoryEvent,
    SensoryEventRevalidatorPort, protected_sensor, routine_motion_event,
    SensoryObservationCurrentlyUnavailable,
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
        import re
        if ((self.parent_intent_id is None) != (self.parent_result_sha256 is None)
                or (self.parent_intent_id is not None and (
                    not isinstance(self.parent_intent_id, str)
                    or re.fullmatch(r"personal-interest:[0-9a-f]{64}", self.parent_intent_id) is None
                    or not isinstance(self.parent_result_sha256, str)
                    or re.fullmatch(r"[0-9a-f]{64}", self.parent_result_sha256) is None))):
            raise ValueError("personal follow-up needs its exact completed parent and result")
        for name, limit in (("title", 160), ("motivation", 800), ("next_exploration", 800)):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip() or len(value) > limit:
                raise ValueError("personal initiative proposal is invalid")

    def adoption(self, claim: SensoryDecisionClaim, *, principal_id: str) -> dict[str, str]:
        """Use a separate source namespace, retaining durable event provenance."""
        import hashlib
        if not isinstance(principal_id, str) or not principal_id.strip():
            raise ValueError("personal initiative needs the configured owner scope")
        source_id = claim.event.source_event_id
        digest = hashlib.sha256((principal_id + "\0" + source_id).encode()).hexdigest()
        return {
            "action_name": "adopt_personal_interest",
            "action_call_id": "initiative:" + digest,
            "intent_id": "personal-interest:" + digest,
            "kind": "personal_interest",
            "origin": "eva_initiative",
            "principal_id": principal_id,
            "conversation_id": "initiative:" + claim.event.source,
            "source_message_id": "sensory:" + source_id,
            "source_event_id": source_id,
            "source_thread_id": claim.thread_id,
            "source_operation_id": claim.operation_id,
            "title": self.title.strip(),
            "motivation": self.motivation.strip(),
            "next_exploration": self.next_exploration.strip(),
            "authority": "current_host_costless_mandate_required",
            "execution_mode": "autonomous_task",
            **({"followup_source": {"intent_id": self.parent_intent_id,
                "content_sha256": self.parent_result_sha256}} if self.parent_intent_id is not None else {}),
        }


@dataclass(frozen=True, slots=True)
class HouseholdProcedureLineage:
    """Opaque host evidence; never a field in a model or owner request schema."""
    encoded: bytes

    def __post_init__(self):
        from eva.contracts.canonical_json import require_canonical_bytes, canonical_sha256
        value = require_canonical_bytes(self.encoded, maximum_bytes=8192)
        if (set(value) != {'contract', 'context', 'source_binding', 'configuration'}
                or value['contract'] != 'EvaHouseholdProcedureLineage/v1'):
            raise ValueError('household procedure lineage fields differ')
        context, binding, configuration = (value[key] for key in
                                          ('context', 'source_binding', 'configuration'))
        if (not all(isinstance(item, dict) for item in (context, binding, configuration))
                or context.get('is_execution_permission') is not False
                or context.get('source_binding_sha256') != canonical_sha256(binding)
                or context.get('source_sha256') != configuration.get('config', {}).get('source_sha256')):
            raise ValueError('household procedure lineage source differs')
        selection = {key: context[key] for key in
            ('parent_observation_sha256', 'selected_observation_sha256') if key in context}
        expected = canonical_sha256({'configuration': canonical_sha256(configuration),
                                    'source': canonical_sha256(binding), **selection})
        if context.get('binding_sha256') != expected:
            raise ValueError('household procedure lineage guard differs')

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
        if self.household_procedure_lineage is not None and not isinstance(
                self.household_procedure_lineage, HouseholdProcedureLineage):
            raise ValueError("household lineage must be opaque host evidence")
        if self.expression_guard_sha256 is not None:
            import re
            if not isinstance(self.expression_guard_sha256, str) or re.fullmatch("[0-9a-f]{64}", self.expression_guard_sha256) is None:
                raise ValueError("expression guard must be a source/configuration digest")
        if self.expression_expires_at_epoch is not None and (
                type(self.expression_expires_at_epoch) is not int or self.expression_expires_at_epoch < 0):
            raise ValueError("expression expiry must be whole Unix seconds")
        if self.feedback_application is not None:
            from eva.application.human_understanding import validate_feedback_application
            validate_feedback_application(self.feedback_application)
        if self.memory_search_context is not None:
            from eva.contracts.canonical_json import canonical_json_bytes
            if (not isinstance(self.memory_search_context, dict)
                    or len(canonical_json_bytes(self.memory_search_context)) > 8192):
                raise ValueError("private memory search context is invalid")
        if self.next_attention is not None and not isinstance(self.next_attention, NextAttention):
            raise ValueError("next attention must be a validated choice")
        if self.source_context_sha256 is not None:
            import re
            if re.fullmatch(r"[0-9a-f]{64}", self.source_context_sha256) is None:
                raise ValueError("source outcome context hash is invalid")
        if self.initiative is not None and not isinstance(self.initiative, PersonalInitiativeProposal):
            raise ValueError("personal initiative must be a validated proposal")
        if self.disposition not in {"silence", "respond"}:
            raise ValueError("free-will disposition is invalid")
        if not self.reason.strip() or len(self.reason) > 600:
            raise ValueError("free-will reason is invalid")
        if not 0 <= self.urgency <= 3:
            raise ValueError("free-will urgency is outside 0..3")
        if not self.provider.strip():
            raise ValueError("free-will provider is required")
        if self.disposition == "silence" and self.expression is not None:
            raise ValueError("silent free-will decision cannot have an expression")
        if self.disposition == "respond":
            if self.urgency < 1:
                raise ValueError("expressed free-will decision requires urgency")
            if (
                not isinstance(self.expression, str)
                or not self.expression.strip()
                or len(self.expression) > 600
            ):
                raise ValueError("free-will expression is invalid")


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
        if task_runtime.engine is not None:
            return task_runtime.engine.expression_once(self, now)
        claim = self._store.claim_next_expression(now=now)
        if claim is None:
            return "idle"
        if self._before_send is not None:
            try:
                self._before_send(claim)
            except Exception as error:
                reject = getattr(self._store, "fail_before_expression_send", None)
                if callable(reject):
                    reject(claim, error, now=now)
                else:
                    self._store.fail_expression(claim, error, now=now)
                return "failed"
        try:
            provider_message_id = self._delivery.deliver(claim)
            self._store.acknowledge_expression(
                claim,
                channel=self._channel,
                provider_message_id=provider_message_id,
                now=now,
            )
            return "delivered"
        except Exception as error:
            self._store.fail_expression(claim, error, now=now)
            return "failed"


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
        if task_runtime.engine is not None:
            return task_runtime.engine.sensory_once(self, now)
        now = self._current_time(now)
        if self._context_review_authorizer is not None and not self._model_access_ready():
            return "waiting_for_model_access"
        blocker = None if self._admission_blocker is None else self._admission_blocker()
        if self._prefer_revalidation and blocker is None and self._revalidator is not None:
            self._prefer_revalidation = False
            recovered = self._revalidate_once(now=now)
            if recovered != "idle":
                return recovered
        claim = self._store.claim_next(now=now, include_waiting=blocker is None)
        if claim is None:
            if blocker is None and self._revalidator is not None:
                return self._revalidate_once(now=now)
            return "idle"
        self._prefer_revalidation = True
        return self._decide_claim(claim, now=now, blocker=blocker)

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
            if household_review != (self._household_context is not None):
                raise RuntimeError("initiative context audience differs from configured worker")
            if context_review:
                if self._context_review_authorizer is None:
                    raise RuntimeError("private review authority is unavailable")
                self._context_review_authorizer()
            cancel_attention = getattr(self._store, "cancel_superseded_attention", None)
            if context_review and callable(cancel_attention) and cancel_attention(claim, now=now):
                return "cancelled"
            bounded_decision = _bounded_routine_decision(event)
            if bounded_decision is not None:
                self._store.complete(claim, bounded_decision, now=now)
                return bounded_decision.disposition
            if not context_review:
                stale_check = getattr(self._store, "stale_historical_observation", None)
                if callable(stale_check) and stale_check(claim, now=now):
                    decision = FreeWillDecision(
                        "silence",
                        "Verouderde of herhaald teruggeplaatste sensorhistorie vraagt geen nieuwe modelbeoordeling.",
                        0,
                        "eva:stale-sensory-history",
                    )
                    self._store.complete(claim, decision, now=now)
                    return "silence"
                dedup_check = getattr(self._store, "previous_sensory_silence", None)
                if callable(dedup_check) and dedup_check(claim, now=now) is not None:
                    decision = FreeWillDecision(
                        "silence",
                        "Dezelfde recente sensortoestand is al beoordeeld en vraagt geen tweede modelaanroep.",
                        0,
                        "eva:sensory-state-deduplicated",
                    )
                    self._store.complete(claim, decision, now=now)
                    return "silence"
            attention = (
                None
                if self._resident_attention is None
                else self._resident_attention.evaluate(event, now=now)
            )
            if attention is not None and attention.disposition == "silence":
                decision = FreeWillDecision(
                    "silence",
                    attention.reason,
                    0,
                    f"eva:resident-attention:{attention.policy_rule}",
                )
                self._store.complete(claim, decision, now=now)
                return "silence"
            if blocker is not None:
                self._store.wait_for_admission(claim, blocker, now=now)
                return "waiting_for_admission"
            previous_silence = None
            can_compare_context = (
                context_review and not household_review and attention is None
                and self._private_day_context_reader is not None and _ordinary_private_review(event)
            )
            if can_compare_context:
                read_silence = getattr(self._store, "previous_private_silence", None)
                if callable(read_silence):
                    previous_silence = read_silence(claim, now=now)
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
            current_state = event.payload.get("current_state")
            state_description = (
                f"actuele toestand: {current_state}"
                if event.event_type == "observation_revalidated"
                and isinstance(current_state, str) and current_state
                else f"{event.payload.get('old_state', '')} naar "
                f"{event.payload.get('new_state', '')}"
            )
            if household_review:
                memory, binding = self._household_context(event, now, self._memory)
                if binding != event.payload.get("household_binding"):
                    raise RuntimeError("household initiative provenance changed")
                # Capability names are host authority metadata, not owner memory.
                # A household proposal still needs the existing owner grant before
                # any native work executes; its result remains on the private route.
                history = ()
                capability_reader = getattr(self._store, "native_capabilities", None)
                capabilities = () if not callable(capability_reader) else capability_reader()
                if not memory.confirmed_facts and event.event_type not in {
                        "household_observation_review", "household_attention_review"}:
                    self._store.complete(claim, FreeWillDecision("silence",
                        "Er is geen expliciet gedeelde context voor een nuttige huisbijdrage.",
                        0, "eva:household-context-empty"), now=self._current_time(now))
                    return "silence"
            elif exchange_review:
                # Only this source is in scope. No semantic lookup, initiative
                # history, additional private context search or capabilities.
                from eva.contracts.canonical_json import canonical_sha256
                from eva.contracts.memory import MemoryRecall
                stamp = now.strftime("%Y-%m-%dT%H:%M:%SZ")
                memory = PresenceMemory(MemoryRecall(
                    schema_version=1, contract="MemoryRecall/v1",
                    recall_id=f"free-will:{event.source_event_id}", query_purpose="private_opportunity_review",
                    tenant_id=self._tenant_id, principal_id=self._principal_id,
                    conversation_id="sensory:initiative-review", project_id=None, requested_valid_at=stamp,
                    admitted_fact_ids_sha256=canonical_sha256([]), selected=[], excluded_reasons={},
                    projection_version="private-exchange-only-v1", created_at=stamp,
                    scope_sha256=canonical_sha256(event.payload.get("private_family_source")
                                                  or event.payload["private_exchange_source"])), ())
                history, capability_reader, capabilities = (), None, ()
            else:
                # Resolve the trusted owner alias afresh so revocation takes effect
                # without rewriting existing private memories or widening their audience.
                memory_principal = (self._principal_id if self._memory_principal_resolver is None
                                    else self._memory_principal_resolver())
                private_query = RecallCurrentFacts(
                    recall_id=f"free-will:{event.source_event_id}",
                    installation_id=self._installation_id,
                    tenant_id=self._tenant_id,
                    principal_id=memory_principal,
                    audience=MemoryAudience.private_person(
                        principal_id=memory_principal
                    ),
                    conversation_id="sensory:" + event.source,
                    project_id=None,
                    query_purpose="private_opportunity_review" if event.source == "initiative-review" else "passive_event_decision",
                    requested_valid_at=now.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    scope={
                        "event_type": event.event_type,
                        "kind": "private_opportunity" if event.source == "initiative-review" else "household_event",
                        "source": event.source,
                    },
                    subject_ids=(memory_principal,),
                    query_text=(
                        ("Wie zijn de mensen in dit gezin, wat houdt hen bezig en welke persoonlijke "
                         "interesses, gewoonten en langlopende doelen zijn bekend? "
                         + _private_review_recall_context(event)) if event.source == "initiative-review" else
                        ("Persoonlijke plannen, dagelijkse behoeften, interesses en voorkeuren "
                         "voor een nuttige eigen bijdrage. Context bij deze waarneming: "
                         f"{event.source} {event.event_type} "
                         f"{event.payload.get('entity_id', '')} {state_description}")
                    ),
                    maximum_facts=8,
                )
                memory = self._memory.recall_for_presence(private_query)
                history_reader = getattr(self._store, "recent_initiatives", None)
                history = () if not callable(history_reader) else history_reader()
                contact_history = getattr(self._store, "recent_private_contacts", None)
                if context_review and callable(contact_history):
                    history += contact_history(now=self._current_time(now))
                capability_reader = getattr(self._store, "native_capabilities", None)
                capabilities = () if not callable(capability_reader) else capability_reader()
            # Native outcomes stay private, with original observation times and
            # verified source receipts. This read never invokes an external tool.
            source_outcomes = ()
            if event.source == "initiative-review" and self._source_outcome_reader is not None:
                trigger = event.payload.get("native_completion_source")
                if isinstance(trigger, dict):
                    source_outcomes = self._source_outcome_reader(
                        now=self._current_time(now), work_id=trigger.get("work_id"))
                    # A concurrent outcome must not replace the source that
                    # caused this private review or displace its verified pages.
                    source_outcomes = tuple(value for value in source_outcomes
                        if all(value.get(key) == expected for key, expected in trigger.items()))
                    if getattr(self._store, "private_followups_only", False) is True and not any(
                            item.get("work_outcome", {}).get("state") in {"succeeded", "verified"}
                            and item.get("result_sha256") for item in source_outcomes):
                        self._store.complete(claim, FreeWillDecision(
                            "silence", "De aanleiding voor deze terugkoppeling is niet meer beschikbaar.",
                            0, "eva:private-result-unavailable"), now=self._current_time(now))
                        return "silence"
                    if not source_outcomes:
                        source_outcomes = ({"work_id": trigger.get("work_id"), "status": "unavailable",
                            "reason": "original_native_outcome_no_longer_available", "verified_reads": []},)
                elif isinstance(event.payload.get("attention_origin"), dict):
                    # A later attention may return to the same exact completed
                    # source. Ordinary clock reviews must not re-litigate every
                    # old failure instead of considering today's opportunity.
                    source_reader = getattr(self._store, "attention_source_binding", None)
                    binding = None if not callable(source_reader) else source_reader(claim)
                    if binding is not None:
                        source_outcomes = tuple(value for value in self._source_outcome_reader(
                            now=self._current_time(now), work_id=binding["work_id"])
                            if all(value.get(key) == expected for key, expected in binding.items()))
                        if not source_outcomes:
                            source_outcomes = ({"work_id": binding["work_id"], "status": "unavailable",
                                "reason": "original_native_outcome_no_longer_available", "verified_reads": []},)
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
                now = self._current_time(now)
                if review_input == previous_silence["input_sha256"]:
                    current_day = self._private_day_context_reader(now=now)
                    _, mandate_sha = self._context_review_authorizer()
                    now = self._current_time(now)
                    if (self._dispatch_ready is not None and not self._dispatch_ready()):
                        self._store.defer_before_dispatch(claim, reason="foreground_active", now=now)
                        return "deferred"
                    if (_private_day_sources(current_day) == _private_day_sources(day_context)
                            and mandate_sha == event.payload["private_capability_context"]["source_mandate_sha256"]
                            and self._store.context_review_claim_is_current(
                                claim, now=now, check_carried_maintenance=True)):
                        self._store.complete(claim, FreeWillDecision(
                            "silence", "Dezelfde actuele bronnen vragen geen tweede beoordeling.",
                            0, "eva:private-context-unchanged",
                            usage=ConversationModelUsage.measured(
                                model_attempts=0, tool_calls=0, input_tokens=0, output_tokens=0),
                            memory_search_context={"is_execution_permission": False,
                                "private_review_input_sha256": review_input,
                                "reused_decision_sha256": previous_silence["decision_sha256"]},
                        ), now=now)
                        return "unchanged"
                    # Continue with the freshly observed source if it changed
                    # during the comparison. A doubtful comparison cannot seed reuse.
                    day_context = current_day
                    review_input = None
                now = self._current_time(now)
                if not self._store.context_review_claim_is_current(claim, now=now):
                    raise RuntimeError("private review claim expired during source comparison")
                if not self._admit_context_review(claim, now=now):
                    return "waiting_for_budget"
                if self._dispatch_ready is not None and not self._dispatch_ready():
                    self._store.defer_before_dispatch(claim, reason="foreground_active",
                        now=self._current_time(now))
                    return "deferred"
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
                    **({"initiative_capabilities": capabilities} if callable(capability_reader) else {}),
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
            recorded_context = deepcopy(search_context)
            if day_context is not None and day_context.get("available") is True:
                from eva.contracts.canonical_json import canonical_sha256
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
                recorded_context = recorded_context or {"is_execution_permission": False}
                recorded_context["private_day_context"] = {
                    "context_sha256": canonical_sha256(day_context),
                    "as_of": day_context["as_of"], "source_count": len(day_context["sources"]),
                    "sources_sha256": canonical_sha256([{key: item[key] for key in (
                        "document_id", "principal_id", "source_ref", "evidence_ref", "occurred_at",
                        "content_sha256") if key in item} for item in day_context["sources"]]),
                    "is_execution_permission": False}
            if (review_input is not None and search_context is None
                    and decision.disposition == "silence" and decision.urgency == 0
                    and decision.initiative is None and decision.next_attention is None
                    and decision.feedback_application is None):
                recorded_context = recorded_context or {"is_execution_permission": False}
                recorded_context["private_review_input_sha256"] = review_input
            decision = replace(decision, memory_search_context=recorded_context)
            if source_outcomes:
                from eva.contracts.canonical_json import canonical_sha256
                decision = replace(decision, source_context_sha256=canonical_sha256(list(source_outcomes)))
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
        at = self._current_time(now)
        if self._context_review_admission is not None:
            admission = self._context_review_admission(claim, now=at)
        else:
            admission = None if self._context_review_budget is None else self._context_review_budget.admit_background_reflection(
                tenant_id=self._tenant_id, installation_id=self._installation_id,
                principal_id=self._principal_id, now=at,
                reservation_id=claim.thread_id, spread_over_day=True)
        if admission is not None and admission.admitted:
            return True
        self._store.complete(claim, FreeWillDecision("silence",
            "Het bestaande achtergrondbudget laat nu geen nieuwe beoordeling toe.",
            0, "eva:background-budget"), now=self._current_time(now))
        return False

    def _revalidate_once(self, *, now: datetime) -> str:
        if task_runtime.engine is not None:
            return task_runtime.engine.revalidate_once(self, now)
        claim = self._store.claim_next_revalidation(now=now)
        if claim is None:
            return "idle"
        try:
            bounded_decision = _bounded_routine_decision(claim.event)
            if bounded_decision is not None:
                self._store.complete(claim, bounded_decision, now=now)
                return bounded_decision.disposition
            stale_check = getattr(self._store, "stale_historical_observation", None)
            if callable(stale_check) and stale_check(claim, now=now):
                self._store.complete(
                    claim,
                    FreeWillDecision(
                        "silence",
                        "Verouderde of herhaald teruggeplaatste sensorhistorie vraagt geen nieuwe modelbeoordeling.",
                        0,
                        "eva:stale-sensory-history",
                    ),
                    now=now,
                )
                return "silence"
            assert self._revalidator is not None
            event = self._revalidator.revalidate(claim.event, now=now)
            now = self._current_time(now)
            self._store.complete_revalidation(claim, event, now=now)
        except SensoryObservationCurrentlyUnavailable:
            self._store.complete(
                claim,
                FreeWillDecision(
                    "silence",
                    "De historische waarneming is verouderd en het apparaat rapporteert nu geen actuele toestand.",
                    0,
                    "eva:revalidation-state-unavailable",
                ),
                now=self._current_time(now),
            )
            return "silence"
        except Exception as error:
            self._store.fail(claim, error, now=self._current_time(now))
            return "failed"
        # Continue only this exact durable read, without another idle interval
        # or an unbounded worker loop. A competing/restarted worker must win
        # the same revision claim before any recall/model work can happen.
        now = self._current_time(now)
        decision_claim = self._store.claim_revalidated(claim, now=now)
        if decision_claim is None:
            return "revalidated"
        blocker = None if self._admission_blocker is None else self._admission_blocker()
        return self._decide_claim(decision_claim, now=now, blocker=blocker)



def private_orientation_context(event: SensoryEvent, history: tuple[dict, ...]) -> dict | None:
    """Distinguish an actual chosen follow-up from an open orientation.

    This is a view of the supplied bounded history, not a new goal store or a
    relevance decision. Keep original history, uncertainty and authority intact.
    """
    if event.source != "initiative-review" or event.event_type != "private_opportunity_review":
        return None
    mode = ("chosen_attention" if isinstance(event.payload.get("attention_origin"), dict)
            else "source_followup" if isinstance(event.payload.get("native_completion_source"), dict)
            else "pending_attention" if isinstance(event.payload.get("pending_attention"), dict)
            else "open_orientation")
    non_pending = {"completed", "initiative_completed", "personal_stopped", "release_ready", "initiative_blocked"}
    counts, pending = {}, []
    for item in history:
        if not isinstance(item, dict) or not isinstance(item.get("intent_id"), str):
            continue  # Earlier contact is not a selected project.
        phase = item.get("phase")
        if not isinstance(phase, str):
            continue
        counts[phase] = counts.get(phase, 0) + 1
        if phase not in non_pending:
            pending.append({key: item.get(key) for key in ("intent_id", "title", "phase")})
    draft = event.payload.get("review_cause") == "private_draft_opportunity"
    return {"mode": mode, "visible_project_phase_counts": counts,
            **({"private_draft_scope": (
                "Kies zelf een bruikbare voorbereiding die je nu in één privéconcept kunt afmaken. "
                "Geef bij initiative de concrete context mee in next_exploration. Laat een ander "
                "geen werk opnieuw uitleggen. Herhaal geen eerder werk en hervat geen geblokkeerde "
                "opdracht. Bewaar alleen een eigen voorstel zonder externe acties. "
                "Kies stilte zonder nieuw initiatief als er niets zinvols ligt.")} if draft else {}),
            "visible_pending_projects": pending, "phase_counts_do_not_prove_goal_completion": True,
            "coverage": "supplied_bounded_history_not_all_goals_or_family_knowledge",
            "history_selects_no_current_goal": True, "is_execution_permission": False}


def _ordinary_private_review(event: SensoryEvent) -> bool:
    return (
        event.source == "initiative-review" and event.event_type == "private_opportunity_review"
        and type(event.payload.get("review_window")) is int
        and event.source_event_id.rsplit(":", 1)[-1] == str(event.payload["review_window"])
        and isinstance(event.payload.get("review_profile"), str)
        and isinstance(event.payload.get("private_capability_context"), dict)
        and set(event.payload) <= {
            "review_window", "review_profile", "review_profile_base",
            "private_capability_context", "life_context", "maintenance_source",
        }
    )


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
    sources = deepcopy(event.payload)
    sources.pop("review_window", None)
    sources["private_capability_context"].pop("observed_at", None)
    current = sources["life_context"]
    current.pop("observed_at_utc", None)
    local_time = current.pop("local_time", None)
    if not isinstance(local_time, str):
        return None
    try:
        local = datetime.fromisoformat(local_time)
    except ValueError:
        return None
    if local.utcoffset() is None:
        return None
    current["local_date"] = local.date().isoformat()
    current["utc_offset_seconds"] = int(local.utcoffset().total_seconds())
    current["ordinary_work"].pop("as_of", None)
    current["own_orientation_history"] = [
        item for item in current.get("own_orientation_history", ())
        if item["disposition"] != "silence" or item["initiative_status"] is not None
        or item["next_attention"] is not None
    ]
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
    if event.source != "initiative-review":
        return ""
    import json
    attention = event.payload.get("attention_origin")
    if isinstance(attention, dict) and isinstance(attention.get("reason"), str):
        return "Eerder zelfgekozen aandacht (historische bedoeling, geen nieuwe opdracht): " + attention["reason"][:400]
    context = event.payload.get("life_context")
    if not isinstance(context, dict):
        return ""
    commitments = [{key: item.get(key) for key in ("title", "phase", "deadline")}
                   for item in context.get("own_work", ()) if isinstance(item, dict)
                   and item.get("status") in {"active", "waiting_for_proof"}]
    if not commitments:
        return ""
    return " Lopende eigen bedoelingen (bronhistorie, geen actuele bevestiging): " + json.dumps(
        commitments, ensure_ascii=False, separators=(",", ":"))[:1600]


def _bounded_private_memory_search_context(memory: PresenceMemory, query_text: str) -> dict:
    """Retain exact recall provenance within the existing private context budget."""
    import hashlib
    from eva.contracts.canonical_json import canonical_json_bytes, canonical_sha256
    facts = [fact.model_dump(mode="json") for fact in memory.confirmed_facts]
    recall = memory.recall.model_dump(mode="json")
    result = {"result_count": len(facts), "recalled_context": list(facts), "recall": recall,
        "recall_sha256": canonical_sha256(recall),
        "query_sha256": hashlib.sha256(query_text.encode("utf-8")).hexdigest(),
        "is_execution_permission": False, "truncated": False, "omitted_count": 0}
    if task_runtime.engine is not None:
        if getattr(task_runtime.engine, "RECALL_SIZE_VERSION", None) == 1:
            from eva.contracts.canonical_json import canonical_json_size
            return task_runtime.engine.fit_private_recall(result, facts, canonical_json_size)
        return task_runtime.engine.fit_private_recall(result, facts, canonical_json_bytes)
    while len(canonical_json_bytes(result)) > 8192 and result["recalled_context"]:
        result["recalled_context"].pop()
        result["omitted_count"] += 1
        result["truncated"] = True
    if len(canonical_json_bytes(result)) > 8192:
        result["recall"] = {"sha256": result["recall_sha256"], "metadata_omitted": True}
        result["recalled_context"] = list(facts)
        result["omitted_count"] = 0
        result["truncated"] = True
        while len(canonical_json_bytes(result)) > 8192 and result["recalled_context"]:
            result["recalled_context"].pop()
            result["omitted_count"] += 1
    return result


def passive_sensory_state_key(event: SensoryEvent) -> tuple[str, str] | None:
    """Return deterministic `(entity_id, state_digest)` for passive Home Assistant events."""
    if task_runtime.engine is not None and getattr(task_runtime.engine, "INITIATIVE_VERSION", None) == 1:
        return task_runtime.engine.state_key(event)
    import hashlib
    import json

    if event.source not in {"home-assistant", "home_assistant"}:
        return None
    entity_id = event.payload.get("entity_id")
    if not isinstance(entity_id, str) or not entity_id.strip():
        return None
    effective_state: str | None = None
    if event.event_type == "observation_revalidated":
        cur = event.payload.get("current_state")
        if isinstance(cur, str) and cur:
            effective_state = cur
    elif event.event_type == "state_changed":
        new_st = event.payload.get("new_state")
        if isinstance(new_st, str) and new_st:
            effective_state = new_st
    elif event.event_type == "historical_observation_batch":
        members = event.payload.get("historical_observations")
        if isinstance(members, list) and members:
            last_member = members[-1]
            member_payload = last_member.get("payload") if isinstance(last_member, dict) else None
            if isinstance(member_payload, dict):
                new_st = member_payload.get("new_state")
                if isinstance(new_st, str) and new_st:
                    effective_state = new_st
    if effective_state is None:
        return None
    encoded = json.dumps(
        {"entity_id": entity_id, "state": effective_state},
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return entity_id, hashlib.sha256(encoded).hexdigest()


_ROUTINE_BINARY_SENSOR_CLASSES = frozenset({
    "motion", "occupancy", "presence", "connectivity", "update", "battery", "moving",
})
_LEGACY_NL_ROUTINE_BINARY_SENSOR_TOKENS = frozenset({
    "beweging", "bewegingsmelder", "bezetting", "aanwezigheid",
})


def _is_routine_binary_sensor(entity_id: str, payload: Mapping[str, Any]) -> bool:
    if not entity_id.startswith("binary_sensor."):
        return False
    if payload.get("camera_observation") is not None:
        return False
    low = entity_id.lower()
    if protected_sensor(low):
        return False
    # Prefer Home Assistant's canonical classification (independent of locale).
    # If metadata names a different class, never silence it based on its alias.
    device_class = payload.get("device_class")
    if isinstance(device_class, str) and device_class.strip():
        return device_class.strip().lower() in _ROUTINE_BINARY_SENSOR_CLASSES
    return any(token in low for token in _ROUTINE_BINARY_SENSOR_CLASSES) or bool(
        _LEGACY_NL_ROUTINE_BINARY_SENSOR_TOKENS.intersection(low.split(".", 1)[1].split("_"))
    )


def _bounded_routine_decision(event: SensoryEvent) -> FreeWillDecision | None:
    """Silence ordinary actuator & routine motion telemetry without spending recall/model budget."""
    if task_runtime.engine is not None:
        return task_runtime.engine.routine_decision(event)

    if event.event_type == "historical_observation_batch":
        members = event.payload.get("historical_observations")
        if not isinstance(members, list) or not members:
            return None
        for member in members:
            if (not isinstance(member, dict) or member.get("event_type") != "state_changed"
                    or not isinstance(member.get("payload"), dict)):
                return None
            decision = _bounded_routine_decision(SensoryEvent(
                event.source, event.source_event_id, "state_changed", event.occurred_at,
                member["payload"],
            ))
            if decision is None:
                return None
        return decision  # Every original already qualified for the same no-model silence.

    entity_id = event.payload.get("entity_id")
    if event.event_type == "observation_revalidated":
        current_state = event.payload.get("current_state")
        if (
            isinstance(entity_id, str)
            and (
                entity_id.split(".", 1)[0] in {"light", "switch"}
                or _is_routine_binary_sensor(entity_id, event.payload)
            )
            and current_state in {"on", "off"}
        ):
            return FreeWillDecision(
                "silence",
                "Gewone lamp-, schakelaar- of routinematige bewegingssensor vraagt niet om aandacht.",
                0,
                "eva:bounded-prefilter",
            )
        return None

    old_state = event.payload.get("old_state")
    new_state = event.payload.get("new_state")
    if (
        event.event_type == "state_changed"
        and isinstance(old_state, str)
        and old_state
        and old_state == new_state
    ):
        return FreeWillDecision(
            "silence",
            "Ongewijzigde sensortoestand vraagt niet om aandacht.",
            0,
            "eva:bounded-prefilter",
        )
    if routine_motion_event(event) or (
        isinstance(entity_id, str)
        and (
            entity_id.split(".", 1)[0] in {"light", "switch"}
            or _is_routine_binary_sensor(entity_id, event.payload)
        )
        and old_state in {"on", "off", None}
        and new_state in {"on", "off"}
    ):
        return FreeWillDecision(
            "silence",
            "Gewone lamp-, schakelaar- of routinematige bewegingssensor vraagt niet om aandacht.",
            0,
            "eva:bounded-prefilter",
        )
    return None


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
