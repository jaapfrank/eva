"""Calm 5-Tier Attention Escalation Router & Implicit-Ignore Bandit (#102).

Sits directly on top of `ResidentAttentionPolicy` and `ProactiveFeedbackStore`:
  - Tier 0: Silent digest / preparation (0 interruption)
  - Tier 1: Silent glanceable card on `/wand` (or Web dashboard without a wall screen)
  - Tier 2: Personal message per `principal_id` (Telegram inline buttons, Pocket Push, AgentMail)
  - Tier 3: Gentle chime + wake-wordless short voice prompt (strictly gated on
            time-sensitivity, presence, no guest mode, no media playing, >=20s silence)
  - Tier 4: Direct safety override (smoke/CO/leakage — ignores quiet hours, budgets,
            guest mode, media playing, mute, and bandit backoff)
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, time, timedelta, timezone
import secrets
from typing import Any, Callable

from eva.adapters.postgres.proactive_feedback import (
    ACTION_TO_OUTCOME,
    ProactiveFeedbackRecord,
    ProactiveFeedbackStore,
)
from eva.application.resident_attention import ResidentAttentionPolicy
from eva.application.task_runtime import engine

VOICE_MIN_SILENCE_SECONDS = 20.0
CALLBACK_PREFIX = "pf:"
DEFAULT_SAFETY_DEVICE_CLASSES = frozenset({"smoke", "carbon_monoxide", "gas", "moisture", "water_leak", "safety"})
DEFAULT_INLINE_ACTIONS: tuple[dict[str, str], ...] = (
    {"action": "execute", "label": "Uitvoeren"},
    {"action": "snooze", "label": "Niet nu"},
    {"action": "mute", "label": "Niet meer melden"},
)


def default_attention_policy(timezone_name: str = "Europe/Amsterdam") -> ResidentAttentionPolicy:
    return ResidentAttentionPolicy(
        timezone_name=timezone_name,
        quiet_start=time(22, 30),
        quiet_end=time(7, 30),
        notification_budget_per_day=12,
        urgent_device_classes=("smoke", "carbon_monoxide", "gas", "moisture", "safety"),
    )


def format_callback_data(action: str, notification_id: str) -> str:
    """Build Telegram `callback_data` strictly <= 64 bytes (`pf:<action>:<id>`)."""
    clean_action = action.strip().lower()
    if clean_action not in ACTION_TO_OUTCOME:
        raise ValueError(f"unsupported escalation action: {action}")
    clean_id = notification_id.strip()
    if not clean_id or len(clean_id) > 48:
        raise ValueError("notification_id is invalid for callback_data")
    return f"{CALLBACK_PREFIX}{clean_action}:{clean_id}"


def parse_callback_data(raw: str | None) -> tuple[str, str] | None:
    """Parse `pf:<action>:<notification_id>` -> `(action, notification_id)` or `None`."""
    if not isinstance(raw, str) or not raw.startswith(CALLBACK_PREFIX):
        return None
    parts = raw[len(CALLBACK_PREFIX):].split(":", 1)
    if len(parts) != 2:
        return None
    action, nid = parts[0].strip().lower(), parts[1].strip()
    if action not in ACTION_TO_OUTCOME or not nid or len(nid) > 96:
        return None
    return action, nid


@dataclass(frozen=True, slots=True)
class ChannelAvailability:
    has_wall_screen: bool = False
    has_web_dashboard: bool = True
    has_telegram: bool = False
    has_pocket_push: bool = False
    has_agentmail: bool = False
    has_voice_satellite: bool = False


@dataclass(frozen=True, slots=True)
class EnvironmentAttentionContext:
    now: datetime
    resident_present: bool | None = None
    guest_mode_active: bool = False
    media_playing: bool = False
    conversation_silence_seconds: float = 0.0
    active_voice_session: bool = False
    notifications_delivered_today: int | None = None
    channels: ChannelAvailability = field(default_factory=ChannelAvailability)


@dataclass(frozen=True, slots=True)
class EscalationRequest:
    principal_id: str
    topic_key: str
    title: str
    body: str
    requested_tier: int = 2
    is_safety_override: bool = False
    device_class: str | None = None
    time_sensitive: bool = False
    wait_until_greeted: bool = False
    expires_after_seconds: int = 3600
    action_payload: dict[str, Any] = field(default_factory=dict)
    requested_timer_return: bool = False
    requested_by_recipient: bool = False

    def __post_init__(self) -> None:
        if not 0 <= int(self.requested_tier) <= 4:
            raise ValueError("requested_tier must be 0..4")
        if not self.topic_key.strip():
            raise ValueError("topic_key is required")


@dataclass(frozen=True, slots=True)
class EscalationDecision:
    notification_id: str
    principal_id: str
    topic_key: str
    requested_tier: int
    effective_tier: int
    channels: tuple[str, ...]
    suppressed: bool
    reason: str
    wait_until_greeted: bool
    consecutive_ignores: int
    tier_penalty: int
    backoff_until: datetime | None
    actions: tuple[dict[str, str], ...]


class CalmEscalationRouter:
    """Deterministic 5-tier attention router backed by `ResidentAttentionPolicy` & bandit store."""

    def __init__(
        self,
        store: ProactiveFeedbackStore,
        *,
        policy: ResidentAttentionPolicy | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.store = store
        self.policy = policy or default_attention_policy()
        self._clock = clock or (lambda: datetime.now(timezone.utc))

    def route(self, request: EscalationRequest, env: EnvironmentAttentionContext) -> EscalationDecision:
        now = env.now.astimezone(timezone.utc) if env.now.tzinfo else env.now.replace(tzinfo=timezone.utc)
        nid = f"pf_{int(now.timestamp())}_{secrets.token_hex(4)}"
        actions = tuple(
            {"action": a["action"], "label": a["label"], "callback_data": format_callback_data(a["action"], nid)}
            for a in DEFAULT_INLINE_ACTIONS
        )

        tier, channels, suppressed, reason, bandit, wait = engine().attention_route(
            request, env, self.policy, self.store, now
        )
        return EscalationDecision(
            notification_id=nid,
            principal_id=request.principal_id,
            topic_key=request.topic_key,
            requested_tier=request.requested_tier,
            effective_tier=tier,
            channels=channels,
            suppressed=suppressed,
            reason=reason,
            wait_until_greeted=wait,
            consecutive_ignores=0 if bandit is None else bandit.consecutive_ignores,
            tier_penalty=0 if bandit is None else bandit.tier_penalty,
            backoff_until=None if bandit is None else bandit.backoff_until,
            actions=actions if tier else (),
        )

    def record_delivery(
        self, request: EscalationRequest, decision: EscalationDecision, *, now: datetime | None = None
    ) -> ProactiveFeedbackRecord | None:
        if decision.suppressed or decision.effective_tier == 0:
            return None
        ts = now or self._clock()
        expires_at = (
            ts + timedelta(seconds=max(60, int(request.expires_after_seconds)))
            if decision.effective_tier in (1, 2, 3)
            else None
        )
        return self.store.record_delivery(
            principal_id=request.principal_id,
            notification_id=decision.notification_id,
            topic_key=request.topic_key,
            channel=decision.channels[0] if decision.channels else "digest",
            tier=decision.effective_tier,
            title=request.title,
            body=request.body,
            outcome="executed" if decision.effective_tier == 4 else "pending",
            expires_at=expires_at,
            now=ts,
        )

    def record_action(
        self, notification_id: str, *, principal_id: str, action: str, now: datetime | None = None
    ) -> ProactiveFeedbackRecord | None:
        return self.store.record_action(
            notification_id, principal_id=principal_id, action=action, now=now or self._clock()
        )


__all__ = [
    "CALLBACK_PREFIX", "CalmEscalationRouter", "ChannelAvailability", "DEFAULT_INLINE_ACTIONS",
    "EnvironmentAttentionContext", "EscalationDecision", "EscalationRequest",
    "VOICE_MIN_SILENCE_SECONDS", "default_attention_policy", "format_callback_data", "parse_callback_data",
]
