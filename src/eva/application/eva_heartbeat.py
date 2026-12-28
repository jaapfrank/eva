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
_PRESENCE_DOMAINS = ("person.", "device_tracker.")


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


def _safe_float(raw: Any, default: float = 0.0) -> float:
    if isinstance(raw, bool) or raw is None:
        return default
    try:
        return float(raw)
    except (TypeError, ValueError):
        return default


def _safe_int(raw: Any, default: int) -> int:
    if isinstance(raw, bool) or raw is None:
        return default
    try:
        return int(raw)
    except (TypeError, ValueError):
        return default


def _match_text(needle: Any, haystack: str) -> bool:
    return True if not needle else str(needle).strip().lower() in haystack.lower()


def _ha_event_matches(cfg: dict[str, Any], entity_id: str, old_state: str, new_state: str) -> bool:
    want_e = str(cfg.get("entity_id") or "").strip().lower()
    if (not want_e or entity_id.strip().lower() != want_e
            or new_state.strip().lower() in ("", "unknown", "unavailable")):
        return False
    want_to = str(cfg.get("to_state") or "").strip().lower()
    if want_to and new_state.strip().lower() != want_to:
        return False
    want_from = str(cfg.get("from_state") or "").strip().lower()
    if want_from and old_state.strip().lower() != want_from:
        return False
    return True


def _arrival_matches(cfg: dict[str, Any], payload: dict[str, Any]) -> bool:
    want_e = str(cfg.get("entity_id") or "").strip().lower()
    want_m = str(cfg.get("member_id") or "").strip().lower()
    want_n = str(cfg.get("person_name") or "").strip().lower()
    if not (want_e or want_m or want_n):
        return False
    eid = str(payload.get("entity_id") or "").strip().lower()
    member_id = str(payload.get("member_id") or "").strip().lower()
    person_name = str(payload.get("person_name") or "").strip().lower()
    new_s = str(payload.get("new_state") or "").strip().lower()
    old_s = str(payload.get("old_state") or "").strip().lower()

    # Only accept presence-state transitions (never match `light.lola_bedroom` turning `on`)
    if eid and not want_e and not eid.startswith(_PRESENCE_DOMAINS):
        return False
    valid_home = {"home", "arrived", "present"} | ({"on"} if want_e.startswith("binary_sensor.") else set())
    if new_s not in valid_home or old_s in valid_home or old_s in ("", "unknown", "unavailable"):
        return False
    if want_e and eid != want_e:
        return False
    if want_m:
        return member_id == want_m
    if want_e:
        return True
    return want_n == (person_name or eid.partition(".")[2])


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
        if task_runtime.engine is not None:
            return task_runtime.engine.execute_trigger(self, trigger, now, event_context)
        payload = trigger.action_payload or {}
        used_llm = False
        rendered = ""
        outcome = "uncertain"

        def advance(expected: str, target: str) -> bool:
            nonlocal outcome
            if self.store.advance_fire(trigger, expected, target, now=now):
                outcome = target
                return True
            outcome = "uncertain"
            return False

        try:
            if trigger.execution_mode == "agent" and self._agent_fn is None:
                advance("claimed", "unavailable")
            elif advance("claimed", "executing"):
                try:
                    if trigger.execution_mode == "agent" and self._agent_fn is not None:
                        prompt = str(payload.get("prompt") or payload.get("message") or trigger.name).strip()
                        budget = max(32, min(_safe_int(payload.get("max_tokens"), MAX_AGENT_TOKENS), MAX_AGENT_TOKENS))
                        used_llm = True
                        self._count_agent_call()
                        result = self._agent_fn(trigger, prompt, budget, event_context)
                        if isinstance(result, str) and result.strip().casefold() != prompt.casefold():
                            rendered = result.strip()
                    elif not payload.get("prompt"):
                        template = str(payload.get("message") or trigger.name).strip()
                        rendered = self._render_deterministic(template, event_context)
                except Exception:
                    rendered = ""
                if not rendered:
                    advance("executing", "failed")
                elif advance("executing", "executed"):
                    delivery = "unavailable"
                    if self._deliver_fn is not None:
                        try:
                            confirmed = self._deliver_fn(trigger, rendered, event_context)
                            delivery = "delivered" if confirmed is True else "uncertain"
                        except TriggerSuppressed:
                            delivery = "suppressed"
                        except Exception:
                            delivery = "uncertain"
                    advance("executed", delivery)
        except Exception:
            # Unknown transaction result. Never send or repeat after lost acknowledgement.
            outcome = "uncertain"
        return TriggerFireResult(
            trigger_id=trigger.trigger_id, principal_id=trigger.principal_id,
            name=trigger.name, trigger_kind=trigger.trigger_kind,
            execution_mode=trigger.execution_mode, fired_at=now,
            rendered_text=rendered, used_llm=used_llm, delivered=outcome == "delivered", outcome=outcome,
        )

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
        if task_runtime.engine is not None:
            task_runtime.engine.mail(self, ts, results)
            return
        if self._agentmail_reader is None or self._agentmail_owner_principal_id is None:
            return
        # Strictly owner-scoped: never leak owner's private AgentMail inbox to other principals
        mail_triggers = self.store.list_triggers(
            principal_id=self._agentmail_owner_principal_id,
            status="active",
            trigger_kind="agentmail",
        )
        if not mail_triggers:
            return
        if not self._reserve_mail_poll(ts):
            return
        try:
            messages = self._agentmail_reader(5) or []
        except Exception:
            return
        for msg in messages:
            mid = str(msg.get("message_id") or "").strip()
            if not mid:
                continue
            sender = str(msg.get("sender") or msg.get("from") or "")
            subject = str(msg.get("subject") or "")
            combined = f"{sender} {subject} {msg.get('snippet') or msg.get('preview') or ''}"
            for trig in mail_triggers:
                cfg = trig.match_config
                if not (_match_text(cfg.get("sender_contains"), sender)
                        and _match_text(cfg.get("subject_contains"), subject)
                        and _match_text(cfg.get("keyword"), combined)):
                    continue
                fired = self.store.record_event_fire(
                    trig.trigger_id, fingerprint=f"mail:{mid}", now=ts, complete=bool(cfg.get("one_shot_on_fire", False))
                )
                if fired is not None:
                    results.append(self._execute_trigger(fired, now=ts, event_context={"message_id": mid, "sender": sender, "subject": subject}))

    def _tick_calendar(self, ts: datetime, results: list[TriggerFireResult]) -> None:
        if task_runtime.engine is not None:
            task_runtime.engine.calendar(self, ts, results)
            return
        if self._calendar_reader is None:
            return
        cal_triggers = self.store.list_triggers(status="active", trigger_kind="calendar")
        if not cal_triggers:
            return
        by_principal: dict[str, list[dict[str, Any]]] = {}
        for trig in cal_triggers:
            events = by_principal.get(trig.principal_id)
            if events is None:
                try:
                    events = self._calendar_reader(trig.principal_id, ts) or []
                except Exception:
                    events = []
                by_principal[trig.principal_id] = events
            lead_min = max(1, min(_safe_int(trig.match_config.get("lead_minutes"), 15), 1440))
            for ev in events:
                start_raw = ev.get("start") or ev.get("start_utc")
                if not start_raw:
                    continue
                try:
                    ev_start = _to_utc(start_raw if isinstance(start_raw, datetime) else datetime.fromisoformat(str(start_raw)))
                except (TypeError, ValueError):
                    continue
                if not (0.0 <= (ev_start - ts).total_seconds() / 60.0 <= lead_min):
                    continue
                summary = str(ev.get("summary") or ev.get("title") or "")
                if not _match_text(trig.match_config.get("keyword"), summary):
                    continue
                uid = str(ev.get("uid") or ev.get("id") or summary)[:48]
                fired = self.store.record_event_fire(
                    trig.trigger_id,
                    fingerprint=f"cal:{uid}:{ev_start.isoformat()}",
                    now=ts,
                    complete=bool(trig.match_config.get("one_shot_on_fire", False)),
                )
                if fired is not None:
                    results.append(self._execute_trigger(fired, now=ts, event_context={"summary": summary, "start": ev_start.isoformat(), "uid": uid}))

    def _condition(self, trig, ts, status, *, since=None, **evidence):
        return self.store.update_pending_since(trig.trigger_id, expected=trig, now=ts,
            pending_since=since,
            observation={**evidence, "status": status, "checked_at": ts.isoformat()})

    def _arm(self, trig, ts, entity, value, binding, changed):
        try:
            if (not binding or self._condition_source.condition_binding(entity) != binding
                    or changed is None or changed > ts):
                self._condition(trig, ts, "missed")
                return
        except (AttributeError, ValueError, OSError):
            self._condition(trig, ts, "missed")
            return
        resumed = source_event_time(trig.match_config.get("_condition_after"))
        if resumed and changed <= resumed:
            return
        if changed < trig.created_at or (trig.last_fired_at and changed <= trig.last_fired_at):
            return
        self._condition(trig, ts, "waiting", since=changed, entity=entity, value=value.strip().lower(), binding=binding)

    def _confirm_duration(self, trig, ts, reads):
        # A silent websocket does not prove a continuous state. One independent
        # read must cover the original interval, even across a restart.
        prior = trig.match_config.get("_condition", {})
        if prior.get("status") == "uncertain" and (ts - trig.updated_at).total_seconds() < 60:
            return False
        entity, target, binding = (prior.get(k) for k in ("entity", "value", "binding"))
        try:
            if (not entity or not target or not binding
                    or self._condition_source.condition_binding(entity) != binding):
                self._condition(trig, ts, "missed")
                return False
        except (AttributeError, ValueError, OSError):
            self._condition(trig, ts, "missed")
            return False
        try:
            if binding not in reads:
                if len(reads) >= 2:
                    return False
                reads[binding] = None
                try:
                    reads[binding] = self._condition_source.condition_state(entity, binding)
                except PermissionError:
                    reads[binding] = "denied"
            if reads[binding] == "denied":
                raise PermissionError
            if reads[binding] is None:
                raise ValueError("No current state")
            state, changed = reads[binding]
            if changed > ts:
                raise ValueError("Future condition timestamp")
        except PermissionError:
            self._condition(trig, ts, "missed")
            return False
        except (ValueError, KeyError, TypeError, OSError, RuntimeError):
            self._condition(trig, ts, "uncertain", since=trig.pending_since, entity=entity, value=target, binding=binding)
            return False
        if state != target:
            self._condition(trig, ts, "not_met")
            return False
        if changed != trig.pending_since:
            self._condition(trig, ts, "interrupted")
            return False
        return True

    def _tick_hysteresis(self, ts: datetime, results: list[TriggerFireResult]) -> None:
        reads = {}
        pending = [trig for kind in ("ha_state", "arrival")
                   for trig in self.store.list_triggers(status="active", trigger_kind=kind)
                   if trig.pending_since is not None]
        for trig in sorted(pending, key=lambda row: row.updated_at):
            kind = trig.trigger_kind
            if trig.pending_since is None:
                continue
            for_secs = max(0.0, _safe_float(trig.match_config.get("for_seconds"), 0.0))
            if (ts - _to_utc(trig.pending_since)).total_seconds() < for_secs:
                continue
            if not self._confirm_duration(trig, ts, reads):
                continue
            evidence = trig.match_config["_condition"]
            fp = f"{kind}:{trig.trigger_id}:{_to_utc(trig.pending_since).isoformat()}"
            one_shot = bool(trig.match_config.get("one_shot_on_fire", kind == "arrival"))
            fired = self.store.record_event_fire(trig.trigger_id, fingerprint=fp, now=ts, complete=one_shot, expected=trig)
            if fired is not None:
                results.append(
                    self._execute_trigger(
                        fired,
                        now=ts,
                        event_context={
                            "entity_id": evidence["entity"],
                            "new_state": evidence["value"],
                            "person_name": trig.match_config.get("person_name", ""),
                        },
                    )
                )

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
        if task_runtime.engine is not None:
            return task_runtime.engine.heartbeat_tick(self, ts)
        results: list[TriggerFireResult] = []
        house_ran = False

        # Blocking I/O runs outside `_state_lock` so concurrent `ingest_event()` calls never stall!
        try:
            for trig in self.store.claim_due_time_triggers(ts, self._compute_next):
                results.append(self._execute_trigger(trig, now=ts, event_context={"scheduled_at": ts.isoformat()}))
        except Exception:
            pass
        try:
            self._tick_agentmail(ts, results)
        except Exception:
            pass
        try:
            self._tick_calendar(ts, results)
        except Exception:
            pass
        try:
            self._tick_hysteresis(ts, results)
        except Exception:
            pass

        if self._reserve_house_hook(ts) and self._house_hooks is not None:
            try:
                self._house_hooks(ts)
                house_ran = True
            except Exception:
                pass

        llm_calls = sum(1 for r in results if r.used_llm)
        return HeartbeatTickReport(
            checked_at=ts,
            fired=tuple(results),
            llm_calls=llm_calls,
            deterministic_fires=sum(r.execution_mode == "deterministic" for r in results),
            agent_fires=sum(r.execution_mode == "agent" for r in results),
            house_hooks_ran=house_ran,
        )

    def ingest_event(self, kind: str, payload: dict[str, Any], *, now: datetime | None = None,
                     binding: str | None = None, changed: datetime | None = None) -> list[TriggerFireResult]:
        """Ingest a webhook, HA state_changed, or arrival event with duration hysteresis."""
        ts = _to_utc(now or self._clock())
        if task_runtime.engine is not None:
            return task_runtime.engine.ingest_event(self, kind, payload, ts, binding, changed)
        fired_results: list[TriggerFireResult] = []
        if kind == "webhook":
            topic = str(payload.get("topic") or "").strip()
            event_id = str(payload.get("event_id") or f"{topic}:{ts.isoformat()}")
            for trig in self.store.list_triggers(status="active", trigger_kind="webhook"):
                want_topic = str(trig.match_config.get("topic") or "").strip()
                if want_topic and want_topic != topic:
                    continue
                fired = self.store.record_event_fire(
                    trig.trigger_id, fingerprint=f"webhook:{event_id}", now=ts, complete=bool(trig.match_config.get("one_shot_on_fire", False))
                )
                if fired is not None:
                    fired_results.append(self._execute_trigger(fired, now=ts, event_context=dict(payload)))
            return fired_results

        if kind in ("ha_state", "arrival"):
            eid = str(payload.get("entity_id") or "")
            old_s = str(payload.get("old_state") or "")
            new_s = str(payload.get("new_state") or "")
            for tk in (("ha_state", "arrival") if kind == "ha_state" else ("arrival",)):
                for trig in self.store.list_triggers(status="active", trigger_kind=tk):
                    matched = _ha_event_matches(trig.match_config, eid, old_s, new_s) if tk == "ha_state" else _arrival_matches(trig.match_config, payload)
                    if trig.pending_since is not None:
                        observation = trig.match_config.get("_condition", {})
                        if observation.get("entity") == eid and observation.get("binding") == binding:
                            if changed is not None and changed <= trig.pending_since:
                                continue
                            if matched and changed is not None:
                                self._arm(trig, ts, eid, new_s, binding, changed)
                                continue
                            value = new_s.strip().lower()
                            if value in ("", "unknown", "unavailable"):
                                self._condition(trig, ts, "uncertain", since=trig.pending_since, entity=eid,
                                    value=observation.get("value"), binding=observation.get("binding"))
                            elif value != observation.get("value"):
                                self._condition(trig, ts, "not_met")
                        continue
                    if not matched:
                        continue
                    if max(0.0, _safe_float(trig.match_config.get("for_seconds"), 0.0)) > 0.0:
                        self._arm(trig, ts, eid, new_s, binding, changed)
                        continue
                    fp = f"{tk}:{eid or trig.trigger_id}:{new_s}:{ts.replace(microsecond=0).isoformat()}"
                    one_shot = bool(trig.match_config.get("one_shot_on_fire", tk == "arrival"))
                    fired = self.store.record_event_fire(trig.trigger_id, fingerprint=fp, now=ts, complete=one_shot)
                    if fired is not None:
                        fired_results.append(self._execute_trigger(fired, now=ts, event_context=dict(payload)))
        return fired_results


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
