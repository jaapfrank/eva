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
from zoneinfo import ZoneInfo

from eva.adapters.postgres.proactive_feedback import (
    ACTION_TO_OUTCOME,
    BanditTopicState,
    ProactiveFeedbackRecord,
    ProactiveFeedbackStore,
)
from eva.application.resident_attention import ResidentAttentionPolicy, _inside_quiet_hours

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


def _start_of_local_day_utc(now: datetime, tz_name: str) -> datetime:
    local = now.astimezone(ZoneInfo(tz_name))
    return local.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)


def _select_personal_channels(avail: ChannelAvailability, *, guest_mode_active: bool = False) -> tuple[str, ...]:
    if avail.has_telegram:
        return ("telegram",)
    if avail.has_pocket_push:
        return ("pocket_push",)
    if avail.has_agentmail:
        return ("agentmail",)
    if avail.has_web_dashboard and not guest_mode_active:
        return ("web_card",)
    return ("digest",)


def _select_glanceable_channels(avail: ChannelAvailability, *, guest_mode_active: bool) -> tuple[str, ...]:
    if not guest_mode_active and avail.has_wall_screen:
        return ("wall_card",)
    if not guest_mode_active and avail.has_web_dashboard:
        return ("web_card",)
    if avail.has_pocket_push:
        return ("pocket_push",)
    if avail.has_telegram:
        return ("telegram",)
    if avail.has_agentmail:
        return ("agentmail",)
    return ("digest",)


def _select_safety_channels(avail: ChannelAvailability) -> tuple[str, ...]:
    chosen: list[str] = []
    if avail.has_voice_satellite:
        chosen.append("voice")
    if avail.has_wall_screen:
        chosen.append("wall_card")
    elif avail.has_web_dashboard:
        chosen.append("web_card")
    if avail.has_telegram:
        chosen.append("telegram")
    if avail.has_pocket_push:
        chosen.append("pocket_push")
    if avail.has_agentmail:
        chosen.append("agentmail")
    return tuple(chosen) if chosen else ("safety_override",)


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

    def _is_safety(self, request: EscalationRequest) -> bool:
        if request.is_safety_override or request.requested_tier == 4:
            return True
        dc = (request.device_class or "").strip().lower()
        return bool(dc and (dc in self.policy.urgent_device_classes or dc in DEFAULT_SAFETY_DEVICE_CLASSES))

    def _decision(
        self,
        nid: str,
        req: EscalationRequest,
        *,
        tier: int,
        channels: tuple[str, ...],
        suppressed: bool,
        reason: str,
        bandit: BanditTopicState | None = None,
        wait_until_greeted: bool = False,
        actions: tuple[dict[str, str], ...] = (),
    ) -> EscalationDecision:
        return EscalationDecision(
            notification_id=nid,
            principal_id=req.principal_id,
            topic_key=req.topic_key,
            requested_tier=req.requested_tier,
            effective_tier=tier,
            channels=channels,
            suppressed=suppressed,
            reason=reason,
            wait_until_greeted=wait_until_greeted,
            consecutive_ignores=0 if bandit is None else bandit.consecutive_ignores,
            tier_penalty=0 if bandit is None else bandit.tier_penalty,
            backoff_until=None if bandit is None else bandit.backoff_until,
            actions=actions,
        )

    def route(self, request: EscalationRequest, env: EnvironmentAttentionContext) -> EscalationDecision:
        now = env.now.astimezone(timezone.utc) if env.now.tzinfo else env.now.replace(tzinfo=timezone.utc)
        nid = f"pf_{int(now.timestamp())}_{secrets.token_hex(4)}"
        actions = tuple(
            {"action": a["action"], "label": a["label"], "callback_data": format_callback_data(a["action"], nid)}
            for a in DEFAULT_INLINE_ACTIONS
        )

        # Tier 4: Safety override bypasses quiet hours, budget, guest mode, media, mute & bandit.
        if self._is_safety(request):
            return self._decision(
                nid, request, tier=4, channels=_select_safety_channels(env.channels),
                suppressed=False, reason="safety_override", actions=actions,
            )

        bandit = self.store.evaluate_bandit(principal_id=request.principal_id, topic_key=request.topic_key, now=now)
        if bandit.muted:
            return self._decision(nid, request, tier=0, channels=("digest",), suppressed=True, reason="topic_muted", bandit=bandit)
        private_timer = (request.action_payload.get("personal_timer") is True
                         and request.action_payload.get("private_reminder") is True
                         and env.channels.has_telegram and request.requested_tier == 2)
        requested = private_timer and (request.requested_by_recipient or request.requested_timer_return)
        if not requested and bandit.backoff_until is not None and now < bandit.backoff_until:
            return self._decision(
                nid, request, tier=0, channels=("digest",), suppressed=True, reason="implicit_ignore_backoff", bandit=bandit
            )

        tier = 2 if requested else max(0, min(3, int(request.requested_tier) - bandit.tier_penalty))
        reasons = [f"bandit_demoted_by_{bandit.tier_penalty}"] if not requested and bandit.tier_penalty > 0 else []
        if tier == 0:
            return self._decision(
                nid, request, tier=0, channels=("digest",), suppressed=False,
                reason=",".join(reasons) or "silent_digest", bandit=bandit, wait_until_greeted=request.wait_until_greeted,
            )

        local_time = now.astimezone(ZoneInfo(self.policy.timezone_name)).time()
        in_quiet = _inside_quiet_hours(local_time, self.policy.quiet_start, self.policy.quiet_end)
        silent_card_allowed = (
            tier == 1
            and request.wait_until_greeted
            and not env.guest_mode_active
            and (env.channels.has_wall_screen or env.channels.has_web_dashboard)
        )
        if in_quiet and not silent_card_allowed:
            return self._decision(nid, request, tier=0, channels=("digest",), suppressed=True, reason="quiet_hours", bandit=bandit)

        delivered_today = (
            env.notifications_delivered_today
            if env.notifications_delivered_today is not None
            else self.store.count_delivered_today(
                principal_id=request.principal_id,
                since_utc=_start_of_local_day_utc(now, self.policy.timezone_name),
            )
        )
        # Only private, recipient-requested timers are independent of the prompt budget.
        if delivered_today >= self.policy.notification_budget_per_day and not requested:
            return self._decision(
                nid, request, tier=0, channels=("digest",), suppressed=True, reason="daily_notification_budget", bandit=bandit
            )

        if tier == 3:
            blockers: list[str] = []
            if not request.time_sensitive:
                blockers.append("not_time_sensitive")
            if env.resident_present is not True:
                blockers.append("resident_not_present")
            if env.guest_mode_active:
                blockers.append("guest_mode_active")
            if env.media_playing:
                blockers.append("media_playing")
            if env.active_voice_session:
                blockers.append("active_voice_session")
            if env.conversation_silence_seconds < VOICE_MIN_SILENCE_SECONDS:
                blockers.append("conversation_active")
            if not env.channels.has_voice_satellite:
                blockers.append("no_voice_satellite")
            if not blockers:
                return self._decision(
                    nid, request, tier=3, channels=("voice",), suppressed=False,
                    reason=",".join(reasons) or "calm_voice_prompt", bandit=bandit, actions=actions,
                )
            tier = 2
            reasons.append(f"voice_demoted:{'+'.join(blockers)}")

        if tier == 1 and env.guest_mode_active:
            personal = _select_personal_channels(env.channels, guest_mode_active=True)
            if personal[0] in ("telegram", "pocket_push", "agentmail"):
                tier = 2
                reasons.append("guest_shield_rerouted_private")
            else:
                return self._decision(
                    nid, request, tier=0, channels=("digest",), suppressed=True, reason="guest_mode_shielded", bandit=bandit
                )

        if tier == 1:
            channels = _select_glanceable_channels(env.channels, guest_mode_active=env.guest_mode_active)
            eff = 0 if channels == ("digest",) else 1
            return self._decision(
                nid, request, tier=eff, channels=channels, suppressed=False,
                reason=",".join(reasons) or "glanceable_card", bandit=bandit,
                wait_until_greeted=request.wait_until_greeted, actions=actions if eff >= 1 else (),
            )

        channels = _select_personal_channels(env.channels, guest_mode_active=env.guest_mode_active)
        eff = 0 if channels == ("digest",) else (1 if channels == ("web_card",) else 2)
        sup = eff == 0 and env.guest_mode_active
        return self._decision(
            nid, request, tier=eff, channels=channels, suppressed=sup,
            reason=",".join(reasons) or ("guest_mode_shielded" if sup else "personal_notification"),
            bandit=bandit, actions=actions if eff >= 1 else (),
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
