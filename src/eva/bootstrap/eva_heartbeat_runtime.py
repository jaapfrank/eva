"""Runtime bootstrap wiring for EvaHeartbeat (#101) inside Living Core."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone
import os
from pathlib import Path
from threading import Event
from typing import Any, Callable
from zoneinfo import ZoneInfo

import sqlalchemy as sa

from eva.adapters.postgres.household_triggers import (
    HouseholdTrigger,
    HouseholdTriggerStore,
    InMemoryHouseholdTriggerStore,
    PostgresHouseholdTriggerStore,
    TriggerScope,
)
from eva.application.calm_escalation import EscalationRequest
from eva.application.conversation import ConversationToolDescriptor
from eva.application.eva_heartbeat import (
    EvaHeartbeatEngine,
    register_active_heartbeat,
)
from eva.bootstrap.calm_escalation_runtime import (
    CalmEscalationDispatcher,
    build_calm_escalation_dispatcher,
)
from eva.data_paths import core_model_provider_dir
from eva.providers.cronjob_manage import (
    CRONJOB_MANAGE_DESCRIPTOR,
    CronjobManageConversation,
)


@dataclass(frozen=True, slots=True)
class EvaHeartbeatBundle:
    store: HouseholdTriggerStore
    engine: EvaHeartbeatEngine
    tool_descriptor: ConversationToolDescriptor
    tool_handler: CronjobManageConversation
    service_task: Callable[[], str]
    private_followup_tick: Event
    escalation_dispatcher: CalmEscalationDispatcher | None = None


def _resolve_runtime_root() -> Path | None:
    for env_name in ("EVA_LOCAL_RUNTIME_ROOT", "EVA_WIZARD_WORKSPACE"):
        raw = os.environ.get(env_name, "").strip()
        if raw:
            p = Path(raw)
            if p.is_dir():
                return p
    cat = os.environ.get("EVA_MCP_GATEWAY_CATALOG_FILE", "").strip()
    if cat:
        cand = Path(cat).resolve().parent.parent
        if (cand / "secrets").is_dir() or (cand / "work").is_dir():
            return cand
    return None


def _load_agentmail_reader_and_owner() -> tuple[Callable[[int], list[dict[str, Any]]] | None, str | None]:
    if "agentmail" in os.environ.get("EVA_EXTERNAL_PROVIDERS_DISABLED", "").replace(",", " ").split():
        return None, None
    try:
        from eva.adapters.connectors.agentmail import AgentMailConfig, AgentMailReadAdapter
        from eva.providers.agentmail import AgentMailProviderFactory

        settings = AgentMailProviderFactory.load_settings()
        if settings is None:
            return None, None
        adapter = AgentMailReadAdapter(
            AgentMailConfig(inbox_id=settings.inbox_id, api_key=settings.credential)
        )
        owner_pid = str(settings.principal_id)
    except Exception:
        return None, None

    def _read_recent(limit: int = 5) -> list[dict[str, Any]]:
        try:
            page = asyncio.run(adapter.list_messages(limit=limit))
        except (RuntimeError, Exception):
            return []
        return [
            {
                "message_id": str(getattr(m, "message_id", "") or ""),
                "sender": str(getattr(m, "sender", "") or ""),
                "subject": str(getattr(m, "subject", "") or ""),
                "preview": str(getattr(m, "preview", "") or ""),
            }
            for m in (getattr(page, "messages", ()) or ())
        ]

    return _read_recent, owner_pid


def _build_calendar_reader(
    runtime_root: Path | None, settings_dir: Path
) -> Callable[[str, datetime], list[dict[str, Any]]] | None:
    if runtime_root is None:
        return None
    tz_name = os.environ.get("EVA_TIMEZONE", "Europe/Amsterdam").strip() or "Europe/Amsterdam"

    def _read_events(principal_id: str, now: datetime) -> list[dict[str, Any]]:
        try:
            from eva.application.household_head_settings import HouseholdHeadSettings
            from eva.operations.appliance_mcp_gateway import UniversalIntegrationHub
            from eva.operations.personal_briefing_daemon import PersonalBriefingService

            hh = HouseholdHeadSettings(settings_dir)
            if not hh.state_file.is_file():
                return []
            members = (hh.status() or {}).get("members") or []
            member = next(
                (
                    m
                    for m in members
                    if isinstance(m, dict)
                    and str(m.get("principal_id") or "") == str(principal_id)
                    and str(m.get("status") or "") == "active"
                ),
                None,
            )
            if member is None:
                return []
            hub = UniversalIntegrationHub(runtime_root)
            svc = PersonalBriefingService(runtime_root, hub=hub)
            try:
                now_local = now.astimezone(ZoneInfo(tz_name))
            except Exception:
                now_local = now.astimezone(timezone.utc)
            raw_events = svc.collect_member_events(member, now_local=now_local, days=2) or []
            out: list[dict[str, Any]] = []
            for ev in raw_events:
                if not isinstance(ev, dict):
                    continue
                start = ev.get("start") or ev.get("start_utc") or ev.get("dtstart")
                if not start:
                    continue
                out.append(
                    {
                        "uid": str(ev.get("uid") or ev.get("id") or ev.get("summary") or ""),
                        "summary": str(ev.get("summary") or ev.get("title") or ""),
                        "start": start,
                    }
                )
            return out
        except Exception:
            return []

    return _read_events


def _build_deliver_fn(
    *,
    proactive_delivery: Any,
    telegram_bindings_file: str | None,
    settings_dir: Path,
) -> Callable[[HouseholdTrigger, str, dict[str, Any]], bool]:
    def _is_private_chat_id(raw: Any) -> str | None:
        s = str(raw or "").strip()
        if s.isascii() and s.isdigit() and int(s) > 0 and str(int(s)) == s and len(s) <= 16:
            return s
        return None

    def _resolve_chat_id(principal_id: str) -> str | None:
        active_member: dict[str, Any] | None = None
        try:
            from eva.application.household_head_settings import HouseholdHeadSettings

            hh = HouseholdHeadSettings(settings_dir)
            if hh.state_file.is_file():
                active_member = next(
                    (
                        m
                        for m in ((hh.status() or {}).get("members") or [])
                        if isinstance(m, dict)
                        and str(m.get("principal_id") or "") == str(principal_id)
                        and str(m.get("status") or "") == "active"
                        and str(m.get("role") or "") in ("gezinshoofd", "gezin", "familie_extern")
                    ),
                    None,
                )
                if active_member is None:
                    return None
        except Exception:
            return None

        if telegram_bindings_file and Path(telegram_bindings_file).is_file():
            try:
                from eva.adapters.credentials.telegram_bindings import load_principal_bindings

                loaded = load_principal_bindings(telegram_bindings_file)
                for b in getattr(loaded, "bindings", ()) or ():
                    if str(getattr(b, "principal_id", "")) == str(principal_id):
                        for raw_cid in getattr(b, "allowed_chat_ids", ()) or ():
                            cid = _is_private_chat_id(raw_cid)
                            if cid is not None:
                                return cid
            except Exception:
                pass
        if active_member is not None:
            tg_id = active_member.get("telegram_user_id")
            if isinstance(tg_id, int) and not isinstance(tg_id, bool) and tg_id > 0:
                return _is_private_chat_id(tg_id)
        return None

    def _deliver(trigger: HouseholdTrigger, text: str, context: dict[str, Any]) -> bool:
        del context
        if proactive_delivery is None or not text.strip():
            return False
        chat_id = _resolve_chat_id(trigger.principal_id)
        if not chat_id:
            return False
        try:
            deliver_text = getattr(proactive_delivery, "deliver_text", None)
            if callable(deliver_text):
                try:
                    deliver_text(text, expected_chat_id=chat_id)
                    return True
                except RuntimeError as err:
                    # Only route non-owner active members via verified private sendMessage (never double-send on receipt/network errors!)
                    if "saved Telegram destination differs from verified owner" not in str(err):
                        return False
                    api = getattr(proactive_delivery, "_api", None)
                    call_api = getattr(api, "_call", None)
                    if callable(call_api):
                        res = call_api(
                            "sendMessage",
                            {"chat_id": chat_id, "disable_notification": True, "text": text[:4096]},
                            timeout_seconds=10,
                            maximum_response_bytes=65_536,
                        )
                        chat = res.get("chat") if isinstance(res, dict) else None
                        return (
                            isinstance(chat, dict)
                            and str(chat.get("id")) == chat_id
                            and chat.get("type") == "private"
                        )
        except Exception:
            return False
        return False

    return _deliver


def _build_house_hooks(runtime_root: Path | None) -> Callable[[datetime], None] | None:
    """Unified house clock replacing `_autonomous_mind_daemon_loop` and `start_sleep_consolidation_daemon`."""
    if runtime_root is None:
        return None
    tz_name = os.environ.get("EVA_TIMEZONE", "Europe/Amsterdam").strip() or "Europe/Amsterdam"
    state = {"last_sleep_day": "", "last_aide2_ts": 0.0}

    def _run_hooks(now: datetime) -> None:
        try:
            local_now = now.astimezone(ZoneInfo(tz_name))
        except Exception:
            local_now = now.astimezone(timezone.utc)
        # 1. Scheduled automations & PersonalBriefingService (#192)
        try:
            from eva.operations.appliance_mcp_gateway import UniversalIntegrationHub

            hub = UniversalIntegrationHub(runtime_root)
            hub.run_due_scheduled_automations(tz_name=tz_name)
        except Exception:
            hub = None

        # 2. Nightly SleepTimeConsolidator once per local day in 03:00-04:59
        day_key = local_now.strftime("%Y-%m-%d")
        if 3 <= local_now.hour < 5 and state["last_sleep_day"] != day_key:
            try:
                from eva.operations.sleep_time_consolidation import SleepTimeConsolidator

                SleepTimeConsolidator(runtime_root).maybe_run_nightly(now=now)
                state["last_sleep_day"] = day_key
            except Exception:
                pass

        # 3. Deterministic 4-hour AIDE2 health check during daytime (07:00-22:00, 0 LLM tokens)
        ts_sec = now.timestamp()
        if hub is not None and 7 <= local_now.hour < 22 and (ts_sec - state["last_aide2_ts"]) >= 14_400.0:
            state["last_aide2_ts"] = ts_sec
            try:
                hub.aide2.diagnose_and_self_heal(auto_repair=True)
            except Exception:
                pass

    return _run_hooks


def build_eva_heartbeat_bundle(
    *,
    engine: sa.Engine | None,
    tenant_id: str | None,
    installation_id: str | None,
    proactive_delivery: Any = None,
    telegram_bindings_file: str | None = None,
    settings_dir: Path | None = None,
    runtime_root: Path | None = None,
    agent_fn: Callable[[HouseholdTrigger, str, int, dict[str, Any]], str] | None = None,
    clock: Callable[[], datetime] | None = None,
) -> EvaHeartbeatBundle:
    """Construct the unified `EvaHeartbeat` store, engine, service task & `cronjob_manage` tool."""
    rt_root = runtime_root or _resolve_runtime_root()
    s_dir = settings_dir or core_model_provider_dir()
    store: HouseholdTriggerStore
    if engine is not None and tenant_id and installation_id:
        store = PostgresHouseholdTriggerStore(
            engine,
            TriggerScope(tenant_id=tenant_id, installation_id=installation_id),
        )
    else:
        store = InMemoryHouseholdTriggerStore()

    mail_reader, mail_owner_pid = _load_agentmail_reader_and_owner()
    dispatcher: CalmEscalationDispatcher | None = None
    if engine is not None and tenant_id and installation_id:
        tz_raw = os.environ.get("EVA_TIMEZONE", "Europe/Amsterdam").strip() or "Europe/Amsterdam"
        try:
            ZoneInfo(tz_raw)
            tz_safe = tz_raw
        except Exception:
            tz_safe = "Europe/Amsterdam"
        dispatcher = build_calm_escalation_dispatcher(
            engine=engine,
            tenant_id=tenant_id,
            installation_id=installation_id,
            settings_dir=s_dir,
            runtime_root=rt_root or s_dir.parent.parent,
            proactive_delivery=proactive_delivery,
            telegram_bindings_file=telegram_bindings_file,
            timezone_name=tz_safe,
        )

    fallback_deliver = _build_deliver_fn(
        proactive_delivery=proactive_delivery,
        telegram_bindings_file=telegram_bindings_file,
        settings_dir=s_dir,
    )

    def _deliver_via_escalation(
        trigger: HouseholdTrigger, text: str, context: dict[str, Any]
    ) -> bool:
        if dispatcher is None:
            return fallback_deliver(trigger, text, context)
        payload = trigger.action_payload if isinstance(trigger.action_payload, dict) else {}
        req_tier = payload.get("requested_tier")
        if not isinstance(req_tier, int) or isinstance(req_tier, bool):
            req_tier = 2
        topic_key = str(payload.get("topic_key") or f"trigger:{trigger.trigger_kind}:{trigger.name}").strip()[:120]
        device_class = str(context.get("device_class") or payload.get("device_class") or "").strip() or None
        req = EscalationRequest(
            principal_id=trigger.principal_id,
            topic_key=topic_key,
            title=trigger.name,
            body=text,
            requested_tier=max(0, min(4, req_tier)),
            is_safety_override=bool(payload.get("is_safety_override") or context.get("is_safety_override")),
            device_class=device_class,
            time_sensitive=bool(payload.get("time_sensitive") or trigger.trigger_kind in ("arrival", "calendar")),
            wait_until_greeted=bool(payload.get("wait_until_greeted")),
            action_payload=dict(payload),
        )
        _decision, sent = dispatcher.dispatch(req)
        return sent

    # Coalesce wakeups only. The idle worker owns the durable source selection,
    # credentials and model work, never the serial transport/service thread.
    private_followup_tick = Event()
    house_hooks = _build_house_hooks(rt_root)

    def _on_house_tick(now: datetime) -> None:
        private_followup_tick.set()
        if house_hooks is not None:
            house_hooks(now)

    hb = EvaHeartbeatEngine(
        store,
        clock=clock,
        deliver_fn=_deliver_via_escalation,
        agent_fn=agent_fn,
        agentmail_reader=mail_reader,
        agentmail_owner_principal_id=mail_owner_pid,
        calendar_reader=_build_calendar_reader(rt_root, s_dir),
        house_hooks=_on_house_tick,
    )
    register_active_heartbeat(hb)
    tool_handler = CronjobManageConversation(
        store,
        settings_dir=s_dir,
        agentmail_owner_principal_id=mail_owner_pid,
        clock=clock,
    )

    last_expire = [0.0]

    def _service_task() -> str:
        try:
            now_dt = (clock or (lambda: datetime.now(timezone.utc)))()
            if dispatcher is not None and (now_dt.timestamp() - last_expire[0]) >= 300.0:
                last_expire[0] = now_dt.timestamp()
                try:
                    dispatcher.router.store.expire_stale(now=now_dt)
                except Exception:
                    pass
            report = hb.tick()
            return "fired" if report.fired else "idle"
        except Exception:
            return "idle"

    return EvaHeartbeatBundle(
        store=store,
        engine=hb,
        tool_descriptor=CRONJOB_MANAGE_DESCRIPTOR,
        tool_handler=tool_handler,
        service_task=_service_task,
        private_followup_tick=private_followup_tick,
        escalation_dispatcher=dispatcher,
    )


__all__ = ["EvaHeartbeatBundle", "build_eva_heartbeat_bundle"]
