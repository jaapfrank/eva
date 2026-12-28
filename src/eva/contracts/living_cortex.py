"""Pydantic v2 (Rust-backed) contracts for Eva's Living Entity Cortex & Subscription LLMs."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

SubscriptionProviderId = Literal[
    "gemini_argon",
    "claude_subscription",
    "openai_codex",
]


def subscription_fallback_allowed(state: object) -> bool:
    return (isinstance(state, dict) and state.get("auto_fallback") is True
            and state.get("selected_provider") in ("openai_codex", "claude_subscription", "gemini_argon"))


class SubscriptionProviderInfo(BaseModel):
    """Pydantic v2 contract for a subscription-backed LLM (no API keys required)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: SubscriptionProviderId
    name: str
    vendor: str
    model_id: str
    subscription_plan: str
    auth_mode: Literal["oauth_session", "consumer_lease", "ide_bridge"]
    api_key_required: Literal[False] = False
    session_ready: bool
    quota_state: Literal["available", "exhausted", "standby"]
    selected: bool
    fallback_priority: int = Field(ge=1, le=3)
    latency_profile: str
    strengths_nl: str
    status_detail_nl: str


class SubscriptionSelectionRequest(BaseModel):
    """Pydantic v2 validated request for 1-click subscription LLM switching."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    provider_id: SubscriptionProviderId
    auto_fallback: bool = Field(default=False, strict=True)


class CortexStimulusRequest(BaseModel):
    """Pydantic v2 validated request to test/record an interaction or Theory-of-Mind update."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal[
        "conversation_turn",
        "resident_arrived",
        "household_anomaly",
        "task_completed",
        "provider_recovered",
        "resident_feedback",
    ]
    intensity: float = Field(default=0.6, ge=0.0, le=1.0)
    resident_id: str | None = None
    resident_name: str | None = None
    actual_receptivity: float | None = Field(default=None, ge=0.0, le=1.0)
    observed_mood: str | None = None
    context_hypothesis: str | None = None


class RoutineObservationRequest(BaseModel):
    """Pydantic v2 validated request for recording a routine confirmation or counter-evidence exception (E1.7)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    routine_id: str = "routine-healthy-mon-tue"
    is_exception: bool = True
    detail_nl: str = "Vandaag loopt de middag anders; eenmalige uitzondering zonder de weekroutine te wissen."


class SourceWatchEventRequest(BaseModel):
    """Pydantic v2 validated request to simulate or record a source-watch change or missing-access check (E1.6)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    watch_id: str = "watch-calendar-transition"
    event_payload_sha256: str = "e106a1b2c3d4e5f60718293a4b5c6d7e8f90a1b2c3d4e5f60718293a4b5c6d7e"
    summary_nl: str = "Nieuwe middagwijziging gedetecteerd op gekoppelde bron."
    access_available: bool = True


class ResponsibilityActionRequest(BaseModel):
    """Pydantic v2 validated request to adopt, pause, resume, take over, or roll back a household responsibility (E1.11/E1.12)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    artifact_id: str = "household-provision:weekday-evening-calm"
    action: Literal["adopt", "pause", "resume", "take_over", "rollback", "retire"] = "adopt"
    note_nl: str = "Bewust bevestigd door gezinslid."


class JarvisStagedAction(BaseModel):
    """Proactively prepared Jarvis-style action awaiting 1-click or chat confirmation."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    action_id: str
    title_nl: str
    prepared_summary_nl: str
    why_now_nl: str
    confidence: float = Field(default=0.88, ge=0.0, le=1.0)
    status: Literal["staged", "confirmed", "dismissed"] = "staged"
    updated_at: str = ""


class CausalStructuralEdge(BaseModel):
    """Directed structural causal edge X -> Y estimated via Pearl backdoor-adjustment over circadian confounder Z."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    cause_id: str
    effect_id: str
    backdoor_ace: float = Field(default=0.0, ge=-1.0, le=1.0)
    raw_association_lift: float = Field(default=0.0, ge=-1.0, le=1.0)
    probability_of_necessity: float = Field(default=0.0, ge=0.0, le=1.0)
    probability_of_sufficiency: float = Field(default=0.0, ge=0.0, le=1.0)
    median_lag_seconds: float = Field(default=0.0, ge=0.0)
    support_count: int = Field(default=0, ge=0)
    confidence: float = Field(default=0.0, ge=0.0, le=1.0)
    spurious_confounded: bool = False


class CounterfactualDreamInsight(BaseModel):
    """Counterfactual replay verdict Y_{do(X=0)}(u) produced during sleep consolidation."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    insight_id: str
    root_cause_id: str
    target_effect_id: str
    backdoor_ace: float = Field(default=0.0, ge=-1.0, le=1.0)
    probability_of_necessity: float = Field(default=0.0, ge=0.0, le=1.0)
    median_lag_seconds: float = Field(default=0.0, ge=0.0)
    counterfactual_question_nl: str
    preventative_action_nl: str
    confidence: float = Field(default=0.0, ge=0.0, le=1.0)


class CausalWorldGraphSnapshot(BaseModel):
    """Snapshot of Eva's 0-token Structural Causal Model (oorzaak -> gevolg)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    total_events_recorded: int = Field(default=0, ge=0)
    verified_causal_edges: tuple[CausalStructuralEdge, ...] = ()
    rejected_spurious_edges: int = Field(default=0, ge=0)
    counterfactual_insights: tuple[CounterfactualDreamInsight, ...] = ()
    status_nl: str = (
        "Structureel Causaal Wereldmodel actief (Pearl do-calculus + tijd-van-dag confounder-correctie op 0 LLM-tokens)"
    )


class SleepConsolidationSummary(BaseModel):
    """Nightly episodic-to-semantic sleep/dream consolidation telemetry."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    cycles_completed: int = Field(default=1, ge=0)
    last_consolidated_at: str = ""
    pruned_noise_synapses: int = Field(default=0, ge=0)
    reinforced_routines_count: int = Field(default=2, ge=0)
    causal_edges_discovered: int = Field(default=0, ge=0)
    counterfactual_dreams_replayed: int = Field(default=0, ge=0)
    dream_insight_nl: str = (
        "Episodische patronen geordend; ruis uit synaptische gewichten gefilterd en weekritme aangescherpt."
    )


class CloudProviderConfigureRequest(BaseModel):
    """Pydantic v2 validated request to configure, check, or select a real Cloud/Optional-Local LLM in Cortex."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    action: Literal["configure_and_activate", "select", "check", "disable", "use_default_codex"] = (
        "configure_and_activate"
    )
    kind: Literal["gemini", "anthropic", "openai_compatible"] = "gemini"
    label: str = "Google Gemini Cloud"
    model: str = "gemini-2.5-pro"
    endpoint: str = ""
    api_key: str = ""
    connection_id: str = ""


class JarvisActionDecisionRequest(BaseModel):
    """Pydantic v2 validated request to confirm or dismiss a Jarvis staged action."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    action_id: str = "jarvis-stage-mon-tue-menu"
    decision: Literal["confirm", "dismiss"] = "confirm"


__all__ = [
    "BaseModel",
    "CausalStructuralEdge",
    "CausalWorldGraphSnapshot",
    "CloudProviderConfigureRequest",
    "ConfigDict",
    "CortexStimulusRequest",
    "CounterfactualDreamInsight",
    "Field",
    "JarvisActionDecisionRequest",
    "JarvisStagedAction",
    "ResponsibilityActionRequest",
    "RoutineObservationRequest",
    "SleepConsolidationSummary",
    "SourceWatchEventRequest",
    "SubscriptionProviderId",
    "SubscriptionProviderInfo",
    "SubscriptionSelectionRequest",
]
