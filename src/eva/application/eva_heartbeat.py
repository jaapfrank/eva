"""Unified SQL-driven EvaHeartbeat & Prospective Memory engine (#101)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import threading
from typing import Any, Callable

from eva.adapters.postgres.household_triggers import (
    HouseholdTrigger,
    HouseholdTriggerStore,
)
from eva.application import task_runtime
from eva.application.sensory import source_event_time
from eva.application.cron_schedule import (
    CronSpec,
    next_cron_fire_utc,
    parse_cron_expression,
    resolve_timezone,
)

MAX_AGENT_TOKENS = 400


@dataclass(frozen=True, slots=True)
class TriggerFireResult:
    trigger_id: str
    principal_id: str
    name: str
    trigger_kind: str
    execution_mode: str
    fired_at: datetime
    rendered_text: str
    used_llm: bool
    delivered: bool
    outcome: str = "uncertain"


class TriggerSuppressed(Exception):
    """Attention policy deliberately withheld the notification."""


@dataclass(frozen=True, slots=True)
class HeartbeatTickReport:
    checked_at: datetime
    fired: tuple[TriggerFireResult, ...] = ()
    llm_calls: int = 0
    deterministic_fires: int = 0
    agent_fires: int = 0
    house_hooks_ran: bool = False


def _to_utc(dt: datetime | None) -> datetime:
    if dt is None:
        return datetime.now(timezone.utc)
    return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _safe_int(raw: Any, default: int) -> int:
    if isinstance(raw, bool) or raw is None:
        return default
    try:
        return int(raw)
    except (TypeError, ValueError):
        return default


class EvaHeartbeatEngine:
    """Single SQL-driven heartbeat for time, mail, calendar, webhook & HA triggers."""

    def __init__(
        self,
        store: HouseholdTriggerStore,
        *,
        clock: Callable[[], datetime] | None = None,
        deliver_fn: Callable[[HouseholdTrigger, str, dict[str, Any]], bool] | None = None,
        agent_fn: Callable[[HouseholdTrigger, str, int, dict[str, Any]], str] | None = None,
        agentmail_reader: Callable[[int], list[dict[str, Any]]] | None = None,
        agentmail_owner_principal_id: str | None = None,
        calendar_reader: Callable[[str, datetime], list[dict[str, Any]]] | None = None,
        house_hooks: Callable[[datetime], None] | None = None,
        mail_poll_interval_seconds: float = 120.0,
        house_hook_interval_seconds: float = 60.0,
        condition_source: Any = None,
    ) -> None:
        self.store = store
        self._condition_source = condition_source
        self.private_feedback: Any = None
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._deliver_fn = deliver_fn
        self._agent_fn = agent_fn
        self._agentmail_reader = agentmail_reader
        self._agentmail_owner_principal_id = (agentmail_owner_principal_id or "").strip() or None
        self._calendar_reader = calendar_reader
        self._house_hooks = house_hooks
        self._mail_poll_interval = max(10.0, float(mail_poll_interval_seconds))
        self._house_hook_interval = max(10.0, float(house_hook_interval_seconds))
        self._last_mail_poll: datetime | None = None
        self._last_house_hook: datetime | None = None
        self._state_lock = threading.Lock()
        self.total_llm_calls = 0

    def now_utc(self) -> datetime:
        return _to_utc(self._clock())

    def _compute_next(self, trigger: HouseholdTrigger, now: datetime) -> datetime | None:
        if trigger.trigger_kind != "cron" or not trigger.cron_expr:
            return None
        return next_cron_fire_utc(trigger.cron_expr, trigger.timezone_name, now)

    def _execute_trigger(
        self, trigger: HouseholdTrigger, *, now: datetime, event_context: dict[str, Any]
    ) -> TriggerFireResult:
        return task_runtime.engine().execute_trigger(self, trigger, now, event_context)

    @staticmethod
    def _render_deterministic(template: str, ctx: dict[str, Any]) -> str:
        text = template
        for key in ("subject", "sender", "summary", "entity_id", "new_state", "topic", "person_name"):
            val = ctx.get(key)
            if val is not None:
                text = text.replace("{" + key + "}", str(val))
        return text

    def _reserve_mail_poll(self, ts: datetime) -> bool:
        with self._state_lock:
            if self._last_mail_poll is not None and (ts - self._last_mail_poll).total_seconds() < self._mail_poll_interval:
                return False
            self._last_mail_poll = ts
            return True

    def _tick_agentmail(self, ts: datetime, results: list[TriggerFireResult]) -> None:
        task_runtime.engine().mail(self, ts, results)

    def _tick_calendar(self, ts: datetime, results: list[TriggerFireResult]) -> None:
        task_runtime.engine().calendar(self, ts, results)

    def _condition(self, trig, ts, status, *, since=None, **evidence):
        return self.store.update_pending_since(trig.trigger_id, expected=trig, now=ts,
            pending_since=since,
            observation={**evidence, "status": status, "checked_at": ts.isoformat()})

    def _count_agent_call(self) -> None:
        with self._state_lock:
            self.total_llm_calls += 1

    def _reserve_house_hook(self, ts: datetime) -> bool:
        if self._house_hooks is None:
            return False
        with self._state_lock:
            if self._last_house_hook is None or (ts - self._last_house_hook).total_seconds() >= self._house_hook_interval:
                self._last_house_hook = ts
                return True
        return False

    def tick(self, now: datetime | None = None) -> HeartbeatTickReport:
        """Run one deterministic heartbeat cycle (0 LLM calls unless an agent trigger fires)."""
        ts = _to_utc(now or self._clock())
        return task_runtime.engine().heartbeat_tick(self, ts)

    def ingest_event(self, kind: str, payload: dict[str, Any], *, now: datetime | None = None,
                     binding: str | None = None, changed: datetime | None = None) -> list[TriggerFireResult]:
        """Ingest a webhook, HA state_changed, or arrival event with duration hysteresis."""
        ts = _to_utc(now or self._clock())
        return task_runtime.engine().ingest_event(self, kind, payload, ts, binding, changed)


_ACTIVE_LOCK = threading.Lock()
_ACTIVE_HEARTBEAT: EvaHeartbeatEngine | None = None


def register_active_heartbeat(engine: EvaHeartbeatEngine | None) -> None:
    global _ACTIVE_HEARTBEAT
    with _ACTIVE_LOCK:
        _ACTIVE_HEARTBEAT = engine


def get_active_heartbeat() -> EvaHeartbeatEngine | None:
    with _ACTIVE_LOCK:
        return _ACTIVE_HEARTBEAT


def dispatch_ha_state_to_heartbeat(
    *, entity_id: str, old_state: str, new_state: str, attributes: dict[str, Any] | None = None,
    binding: str | None = None, changed: object = None,
) -> int:
    """Fan out an HA `state_changed` event from `doorbell_reflex.py` to `EvaHeartbeat`."""
    hb = get_active_heartbeat()
    if hb is None:
        return 0
    attrs = attributes or {}
    return len(
        hb.ingest_event(
            "ha_state",
            {
                "entity_id": entity_id,
                "old_state": old_state,
                "new_state": new_state,
                "person_name": str(attrs.get("friendly_name") or ""),
            }, binding=binding, changed=source_event_time(changed),
        )
    )


__all__ = [
    "CronSpec", "EvaHeartbeatEngine", "HeartbeatTickReport", "MAX_AGENT_TOKENS",
    "TriggerFireResult", "dispatch_ha_state_to_heartbeat", "get_active_heartbeat",
    "next_cron_fire_utc", "parse_cron_expression", "register_active_heartbeat", "resolve_timezone",
]
