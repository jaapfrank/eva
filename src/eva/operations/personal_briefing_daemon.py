"""Per-person proactive pre-departure route alerts, local weather & daily/weekly briefings (#192)."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
import hashlib
import json
import os
from pathlib import Path
import re
import threading
from typing import Any

from eva.adapters.connectors.home_assistant_family_calendar import (
    configured_family_calendar_entity,
    read_calendar_events_with_location,
)
from eva.adapters.connectors.home_assistant_rooms import ha_http_request
from eva.adapters.connectors.telegram import TelegramBotApiAdapter
from eva.application.household_head_settings import HouseholdHeadSettings
from eva.operations.appliance_fastpath import ha_list_all_states
from eva.operations.doorbell_tts_ring import append_wall_proactive_alert
from eva.operations.personal_calendar_routes import (
    DEFAULT_TZ_NAME,
    TravelRouteProvider,
    _atomic_write_json_0600,
    _is_guest_mode,
    _parse_iso_in_zone,
    _safe_zone,
    _slot_due_within_window,
    _to_zone,
)
from eva.operations.wall_dashboard_boards import resolve_runtime_ha_credentials

_DUTCH_WEEKDAYS = ("ma", "di", "wo", "do", "vr", "za", "zo")
_ALLOWED_BRIEFING_ROLES = frozenset({"gezinshoofd", "gezin", "familie_extern"})


def _read_telegram_token(runtime_root: Path) -> str:
    tok_file = runtime_root / "secrets" / "telegram-bot-token"
    if tok_file.is_file() and not tok_file.is_symlink():
        try:
            return tok_file.read_text(encoding="utf-8").strip()
        except OSError:
            return ""
    return os.environ.get("EVA_TELEGRAM_BOT_TOKEN", "").strip()


def send_telegram_to_chat(runtime_root: Path, chat_id: str | int, text: str, *, sender_override: Callable[[str, str], bool] | None = None) -> bool:
    clean_chat, clean_text = str(chat_id or "").strip(), (text or "").strip()
    if not clean_chat or not clean_text:
        return False
    if sender_override is not None:
        return bool(sender_override(clean_chat, clean_text[:3900]))
    token = _read_telegram_token(runtime_root)
    if not token:
        return False
    try:
        TelegramBotApiAdapter(bot_token=token, timeout_seconds=8).call_envelope("sendMessage", {"chat_id": clean_chat, "text": clean_text[:3900]})
        return True
    except Exception:
        return False


def deliver_scheduled_automation_outcome(
    runtime_root: Path,
    *,
    titel: str,
    summary_nl: str,
    deliver_telegram: bool = True,
    target_chat_id: str = "",
    is_interval: bool = False,
    explicit_daily: bool = False,
    now_local: datetime | None = None,
) -> dict[str, bool]:
    """Deliver scheduled automation output respecting quiet hours (`22:00-08:00`) and suppressing interval spam."""
    loc_dt = _to_zone(now_local or datetime.now(UTC), _safe_zone(DEFAULT_TZ_NAME))
    in_quiet_hours = loc_dt.hour >= 22 or loc_dt.hour < 8
    if in_quiet_hours and not explicit_daily:
        return {"telegram_sent": False, "wall_sent": False}
    if is_interval and summary_nl.strip().lower() in {"uitgevoerd", "ok", ""}:
        return {"telegram_sent": False, "wall_sent": False}
    msg = f"⏰ {titel}: {summary_nl}".strip()[:900]
    mp_dir = runtime_root / "work" / "model-providers"
    wall_sent = False
    if not _is_guest_mode(runtime_root):
        try:
            append_wall_proactive_alert(mp_dir, title=titel, text=msg, kind="scheduled_automation")
            wall_sent = True
        except Exception:
            wall_sent = False
    tg_sent = False
    if deliver_telegram and not is_interval:
        chat = target_chat_id.strip()
        if not chat:
            try:
                chat = str(HouseholdHeadSettings(mp_dir).owner_telegram_id or "")
            except Exception:
                chat = os.environ.get("EVA_TELEGRAM_PROACTIVE_CHAT_ID", "").strip()
        if chat and chat != "0":
            tg_sent = send_telegram_to_chat(runtime_root, chat, msg)
    return {"telegram_sent": tg_sent, "wall_sent": wall_sent}


class PersonalBriefingService:
    """Deterministic per-person calendar + route + weather assistant (`0` idle LLM tokens)."""

    _LOCK = threading.Lock()

    def __init__(
        self,
        runtime_root: Path,
        *,
        hub: Any | None = None,
        route_provider: TravelRouteProvider | None = None,
        telegram_sender: Callable[[str, str], bool] | None = None,
        ha_states_fetcher: Callable[[], list[dict[str, Any]]] | None = None,
        ha_calendar_requester: Callable[[str, str, float], tuple[int, bytes]] | None = None,
    ) -> None:
        self.runtime_root = Path(runtime_root)
        self.mp_dir = self.runtime_root / "work" / "model-providers"
        self.state_file = self.mp_dir / "personal-briefing-state.json"
        self._hub = hub
        self.routes = route_provider or TravelRouteProvider(self.mp_dir)
        self._telegram_sender = telegram_sender
        self._ha_states_fetcher = ha_states_fetcher
        self._ha_calendar_requester = ha_calendar_requester

    def _get_hub(self) -> Any:
        if self._hub is None:
            from eva.operations.mcp_plugins import UniversalIntegrationHub

            self._hub = UniversalIntegrationHub(self.runtime_root)
        return self._hub

    def _load_state_unlocked(self) -> dict[str, Any]:
        default = {"contract": "EvaPersonalBriefingState/v1", "preferences": {}, "sent_departures": {}, "sent_slots": {}}
        if not self.state_file.is_file() or self.state_file.is_symlink():
            return default
        try:
            d = json.loads(self.state_file.read_text(encoding="utf-8"))
            if isinstance(d, dict):
                return {"contract": "EvaPersonalBriefingState/v1", "preferences": dict(d.get("preferences") or {}), "sent_departures": dict(d.get("sent_departures") or {}), "sent_slots": dict(d.get("sent_slots") or {})}
        except Exception:
            pass
        return default

    def _save_state_unlocked(self, state: dict[str, Any]) -> None:
        for bucket, limit in (("sent_departures", 200), ("sent_slots", 160)):
            b = state.get(bucket)
            if isinstance(b, dict) and len(b) > limit:
                state[bucket] = dict(list(b.items())[-limit:])
        _atomic_write_json_0600(self.state_file, state)

    def get_member_preferences(self, member_id: str) -> dict[str, Any]:
        with self._LOCK:
            st = self._load_state_unlocked()
            raw = (st["preferences"].get(member_id) or {}) if isinstance(st["preferences"], Mapping) else {}
        return {
            "transport_mode": str(raw.get("transport_mode") or "auto").lower(),
            "buffer_minutes": max(5, min(60, int(raw.get("buffer_minutes") or 15))),
            "morning_time": str(raw.get("morning_time") or ""),
            "weekly_slot": str(raw.get("weekly_slot") or ""),
            "pre_departure_enabled": bool(raw.get("pre_departure_enabled", True)),
        }

    def update_member_preferences(self, member_id: str, *, transport_mode: str | None = None, buffer_minutes: int | None = None, morning_time: str | None = None, weekly_slot: str | None = None, pre_departure_enabled: bool | None = None) -> dict[str, Any]:
        with self._LOCK:
            st = self._load_state_unlocked()
            cur = dict(st["preferences"].get(member_id) or {})
            if transport_mode is not None and transport_mode.strip():
                m = transport_mode.strip().lower()
                if m in {"auto", "fiets", "lopen", "driving", "cycling", "foot"}:
                    cur["transport_mode"] = "fiets" if m in {"fiets", "cycling"} else ("lopen" if m in {"lopen", "foot"} else "auto")
            if buffer_minutes is not None and int(buffer_minutes) > 0:
                cur["buffer_minutes"] = max(5, min(60, int(buffer_minutes)))
            if morning_time is not None:
                mt = morning_time.strip()
                if not mt or re.fullmatch(r"([01]?\d|2[0-3]):[0-5]\d", mt):
                    cur["morning_time"] = f"{int(mt.split(':')[0]):02d}:{mt.split(':')[1]}" if mt else ""
            if weekly_slot is not None:
                cur["weekly_slot"] = re.sub(r"\s+", " ", weekly_slot.strip().upper())[:24]
            if pre_departure_enabled is not None:
                cur["pre_departure_enabled"] = bool(pre_departure_enabled)
            st["preferences"][member_id] = cur
            self._save_state_unlocked(st)
        return self.get_member_preferences(member_id)

    def _ha_states_and_weather(self) -> tuple[list[dict[str, Any]], dict[str, Any] | None, str]:
        states: list[dict[str, Any]] = []
        if self._ha_states_fetcher is not None:
            try:
                states = list(self._ha_states_fetcher() or [])
            except Exception:
                states = []
        else:
            ha_url, ha_tok = resolve_runtime_ha_credentials(self.runtime_root)
            if ha_url and ha_tok:
                try:
                    states = ha_list_all_states(ha_url, ha_tok, timeout=2.5)
                except Exception:
                    states = []
        ha_weather: dict[str, Any] | None = None
        zone_home_name = ""
        for row in states:
            if not isinstance(row, Mapping):
                continue
            eid, st_val = str(row.get("entity_id") or ""), str(row.get("state") or "")
            raw_a = row.get("attributes")
            attrs: Mapping[str, Any] = raw_a if isinstance(raw_a, Mapping) else {}
            if eid == "zone.home":
                fn = str(attrs.get("friendly_name") or "").strip()
                if fn and fn.lower() not in {"home", "thuis"}:
                    zone_home_name = fn
            elif eid.startswith("weather.") and ha_weather is None and st_val not in {"unknown", "unavailable"}:
                ha_weather = {"available": True, "label": str(attrs.get("friendly_name") or "").strip() or "Thuis", "condition": st_val, "temperature": attrs.get("temperature")}
        return states, ha_weather, zone_home_name

    def _ha_calendar_req(self) -> Callable[[str, str, float], tuple[int, bytes]] | None:
        if self._ha_calendar_requester is not None:
            return self._ha_calendar_requester
        ha_url, ha_tok = resolve_runtime_ha_credentials(self.runtime_root)
        if not ha_url or not ha_tok:
            return None

        def _req(method: str, path: str, timeout: float) -> tuple[int, bytes]:
            st_c, _, raw_b = ha_http_request(ha_url, ha_tok, method, path, timeout=timeout, max_bytes=512 * 1024)
            return st_c, raw_b

        return _req

    def resolve_member_home_location(self, member: Mapping[str, Any], all_members: list[dict[str, Any]], *, zone_home_fallback: str = "") -> str:
        own_loc = str(member.get("home_location") or "").strip()
        if own_loc:
            return own_loc
        if str(member.get("role") or "gast") in {"gezinshoofd", "gezin"}:
            owner = next((m for m in all_members if m.get("role") == "gezinshoofd"), None)
            if owner and str(owner.get("home_location") or "").strip():
                return str(owner["home_location"]).strip()
            return zone_home_fallback
        return ""

    def collect_member_events(self, member: Mapping[str, Any], *, now_local: datetime, days: int = 7, ha_states: list[dict[str, Any]] | None = None, include_shared_unassigned: bool = True, personal_only: bool = False, unique_display: bool = True) -> list[dict[str, Any]]:
        """Collect strictly authorized calendar events for `member` without cross-person leakage."""
        role = str(member.get("role") or "gast")
        if role not in _ALLOWED_BRIEFING_ROLES:
            return []
        mid, pid = str(member.get("member_id") or "").strip(), str(member.get("principal_id") or "").strip()
        disp = str(member.get("display_name") or "").strip().casefold()
        if personal_only and not unique_display:
            disp = ""
        hub = self._get_hub()
        events: list[dict[str, Any]] = []
        seen_keys: set[str] = set()

        def _add(ev: Mapping[str, Any], source: str) -> None:
            s_iso = str(ev.get("start_iso") or ev.get("start") or "")
            title = str(ev.get("summary") or ev.get("title") or "(Afspraak)").strip()
            dedupe = f"{title.casefold()}|{s_iso[:16]}"
            if not s_iso or dedupe in seen_keys:
                return
            seen_keys.add(dedupe)
            d_str = str(ev.get("date") or s_iso[:10])
            t_str = str(ev.get("start_time") or (s_iso[11:16] if "T" in s_iso and len(s_iso) >= 16 else ""))
            events.append({"uid": str(ev.get("uid") or ev.get("id") or hashlib.sha256(dedupe.encode()).hexdigest()[:12]), "summary": title, "location": str(ev.get("location") or ev.get("note") or "").strip()[:160], "start_iso": s_iso, "end_iso": str(ev.get("end_iso") or s_iso), "date": d_str, "start_time": t_str, "end_time": str(ev.get("end_time") or ""), "all_day": bool(ev.get("all_day", "T" not in s_iso)), "source": source})

        raw_svcs = hub._load_services_map() if hasattr(hub, "_load_services_map") else {}
        for sid, cfg in (raw_svcs.items() if isinstance(raw_svcs, Mapping) else ()):
            if not isinstance(cfg, Mapping) or cfg.get("service_kind") != "calendar":
                continue
            svc_owner = str(cfg.get("member_id") or cfg.get("principal_id") or cfg.get("for_person") or "").strip()
            if (svc_owner and svc_owner.casefold() not in {mid.casefold(), pid.casefold(), disp}) or (not svc_owner and (personal_only or role != "gezinshoofd")):
                continue
            try:
                res = hub.execute_service(str(sid), "upcoming", {"days": days})
                for ev in (res.get("events") or []) if isinstance(res, Mapping) else []:
                    if isinstance(ev, Mapping):
                        _add(ev, f"vault:{sid}")
            except Exception:
                pass

        if role in {"gezinshoofd", "gezin"}:
            wall_cfg = hub.wall_dashboard.load()
            min_d, max_d = now_local.strftime("%Y-%m-%d"), (now_local + timedelta(days=days)).strftime("%Y-%m-%d")
            wall_mids = ({mid.casefold()} if mid else set()) | ({disp} if disp else set()) | ({"gezin"} if (include_shared_unassigned or role == "gezinshoofd") else set())
            wall_members = [m for m in wall_cfg.get("members", []) if isinstance(m, Mapping)]
            if personal_only:
                wall_mids.discard(disp)
                if sum(str(m.get("name", "")).strip().casefold() == disp for m in wall_members) > 1:
                    disp = ""
                if mid:
                    wall_mids.add(mid.casefold())
                if include_shared_unassigned:
                    wall_mids.add("gezin")
            for w_mem in wall_members:
                if isinstance(w_mem, Mapping) and disp and str(w_mem.get("name") or "").strip().casefold() == disp:
                    mapped_id = str(w_mem.get("id") or "").casefold()
                    if mapped_id and sum(str(m.get("id", "")).casefold() == mapped_id for m in wall_members) == 1:
                        wall_mids.add(mapped_id)
            for cev in wall_cfg.get("custom_events") or []:
                if not isinstance(cev, Mapping):
                    continue
                if personal_only and not cev.get("member_id"):
                    continue
                ev_d, ev_m = str(cev.get("date") or ""), str(cev.get("member_id") or "gezin").casefold()
                if min_d <= ev_d <= max_d and ev_m in wall_mids:
                    st_t = str(cev.get("start_time") or "")
                    start_iso = ev_d
                    if st_t:
                        try:
                            wall_time = datetime.fromisoformat(f"{ev_d}T{st_t}").replace(tzinfo=now_local.tzinfo)
                            if wall_time.utcoffset() != wall_time.replace(fold=1).utcoffset():
                                continue
                            start_iso = wall_time.isoformat()
                        except ValueError:
                            continue
                    _add({"uid": cev.get("id"), "summary": cev.get("title"), "location": cev.get("note") or cev.get("location") or "", "start_iso": start_iso, "date": ev_d, "start_time": st_t, "end_time": cev.get("end_time") or "", "all_day": bool(cev.get("all_day", not st_t))}, "wall")

            ha_req = self._ha_calendar_req()
            if ha_req is not None:
                cal_entities: list[str] = []
                fam_cal = configured_family_calendar_entity()
                if fam_cal:
                    cal_entities.append(fam_cal)
                for w_mem in wall_cfg.get("members") or []:
                    if isinstance(w_mem, Mapping):
                        ce, w_name = str(w_mem.get("calendar_entity") or "").strip().lower(), str(w_mem.get("name") or "").strip().casefold()
                        if ce and (w_name in ({disp} if disp else set()) | {"gezin", "familie"} or (role == "gezinshoofd" and not personal_only)) and ce not in cal_entities:
                            cal_entities.append(ce)
                if not cal_entities and ha_states:
                    cal_keys = tuple(k for k in (disp, "gezin", "family") if k)
                    cal_entities.extend(str(r.get("entity_id")) for r in ha_states if str(r.get("entity_id") or "").startswith("calendar.") and any(k in str(r.get("entity_id")).casefold() for k in cal_keys))
                for ce_id in cal_entities[:4]:
                    for hev in read_calendar_events_with_location(ha_req, entity_id=ce_id, now=now_local, days=min(31, days), limit=30).get("events") or []:
                        if isinstance(hev, Mapping):
                            _add(hev, f"ha:{ce_id}")

        events.sort(key=lambda r: (r["date"], r["start_time"] or "00:00"))
        return events

    def build_and_deliver_briefing(self, *, kind: str = "dagoverzicht", target_person: str = "", caller_member_id: str = "", caller_role: str = "gezinshoofd", deliver_telegram: bool = True, tz_name: str = DEFAULT_TZ_NAME, now: datetime | None = None) -> dict[str, Any]:
        """Build `weer`, `eerste_afspraak_route`, `dagoverzicht`, or `weekoverzicht` with strict person isolation."""
        if caller_role not in _ALLOWED_BRIEFING_ROLES:
            raise PermissionError("Persoonlijke briefings zijn alleen beschikbaar voor gekoppelde gezins- en familieleden.")
        zone = _safe_zone(tz_name)
        now_local = _to_zone(now or datetime.now(UTC), zone)
        members = [m for m in HouseholdHeadSettings(self.mp_dir).status(now=now_local.astimezone(UTC)).get("members", []) if isinstance(m, dict) and m.get("status") == "active"]
        needle = (target_person or caller_member_id or "").strip().casefold()
        matched = next((m for m in members if needle and needle in {str(m.get("member_id") or "").casefold(), str(m.get("display_name") or "").strip().casefold(), str(m.get("principal_id") or "").casefold()}), None)
        if matched is None and not needle and caller_role == "gezinshoofd":
            matched = next((m for m in members if m.get("role") == "gezinshoofd"), None)
        if matched is None:
            return {"ok": False, "message_nl": "Geen gekoppeld profiel gevonden."}
        if caller_role != "gezinshoofd" and (not caller_member_id or str(matched.get("member_id")) != caller_member_id):
            raise PermissionError("Je kunt alleen je eigen persoonlijke overzicht en vertrekroute opvragen.")

        mid, name, role = str(matched["member_id"]), str(matched.get("display_name") or "daar"), str(matched.get("role") or "gezin")
        prefs = self.get_member_preferences(mid)
        norm_kind = (kind or "dagoverzicht").strip().lower()
        if norm_kind == "weer" and (role == "familie_extern" or str(matched.get("home_location") or "").strip()):
            ha_states, ha_weather, zone_home = [], None, ""
        else:
            ha_states, ha_weather, zone_home = self._ha_states_and_weather()
        home_loc = self.resolve_member_home_location(matched, members, zone_home_fallback=zone_home)
        prefer_ha = role in {"gezinshoofd", "gezin"} and not str(matched.get("home_location") or "").strip()
        weather = self.routes.fetch_weather_for_location(home_loc, ha_weather=ha_weather, prefer_ha=prefer_ha)

        events = [] if norm_kind == "weer" else self.collect_member_events(
            matched, now_local=now_local, days=7 if norm_kind == "weekoverzicht" else 2, ha_states=ha_states)
        today_iso = now_local.strftime("%Y-%m-%d")
        dates = {today_iso}
        if norm_kind == "eerste_afspraak_route":
            dates.add((now_local + timedelta(days=1)).strftime("%Y-%m-%d"))
        first_timed_loc = None if norm_kind == "weekoverzicht" else next((
            e for e in events if not e["all_day"] and e.get("location") and e["date"] in dates), None)
        route_info = (self.routes.estimate_route(home_loc, first_timed_loc["location"], mode=prefs["transport_mode"])
                      if first_timed_loc and home_loc else None)
        ev_start_dt = _parse_iso_in_zone(first_timed_loc["start_iso"], zone) if first_timed_loc else None

        lines: list[str] = []
        loc_tag = f" ({weather['location']})" if weather.get("location") else ""
        if norm_kind == "weer":
            lines.append(f"🌤️ Weerbericht voor {name}{loc_tag}: {weather.get('summary_nl', 'onbekend')}.")
        elif norm_kind == "eerste_afspraak_route":
            if not first_timed_loc:
                lines.append(f"📅 Hoi {name}, er staat voor vandaag/morgen geen afspraak met locatie in je agenda.")
            elif not home_loc:
                lines.append(f"📍 Eerste afspraak: '{first_timed_loc['summary']}' om {first_timed_loc['start_time']} ({first_timed_loc['location']}). Stel je woonplaats in met `/woonplaats <Plaats>`.")
            elif route_info and ev_start_dt is not None:
                dep_dt = ev_start_dt - timedelta(minutes=int(route_info["duration_min"]) + int(prefs["buffer_minutes"]))
                via = f" {route_info['via_summary']}" if route_info.get("via_summary") else ""
                lines.append(f"🚗 Vertrekroute voor {name}: '{first_timed_loc['summary']}' om {first_timed_loc['start_time']} in {first_timed_loc['location']}.\n• Reistijd {route_info['mode_nl']} vanaf {route_info['origin']}: ~{route_info['duration_min']} min ({route_info['distance_km']} km{via}).\n• Advies: vertrek rond {dep_dt.strftime('%H:%M')} (incl. {prefs['buffer_minutes']} min speling).\n• Weer onderweg: {weather.get('summary_nl', '')}.")
        elif norm_kind == "weekoverzicht":
            lines.append(f"🗓️ Weekoverzicht voor {name}{loc_tag} — nu {weather.get('summary_nl', '')}:")
            if not events:
                lines.append("• Geen geplande afspraken gevonden voor de komende 7 dagen.")
            for ev in events[:14]:
                try:
                    dt_d = datetime.strptime(ev["date"], "%Y-%m-%d")
                    d_lbl = f"{_DUTCH_WEEKDAYS[dt_d.weekday()]} {dt_d.day:02d}-{dt_d.month:02d}"
                except ValueError:
                    d_lbl = str(ev["date"])
                lines.append(f"• {d_lbl} {'hele dag' if ev['all_day'] else ev['start_time']}: {ev['summary']}{(' @ ' + ev['location']) if ev.get('location') else ''}")
        else:
            lines.append(f"☀️ Goedemorgen {name}! Weer{loc_tag}: {weather.get('summary_nl', '')}.")
            today_evs = [e for e in events if e["date"] == today_iso]
            if not today_evs:
                lines.append("• Je agenda voor vandaag is vrij.")
            for ev in today_evs[:8]:
                lines.append(f"• {'hele dag' if ev['all_day'] else ev['start_time']}: {ev['summary']}{(' (' + ev['location'] + ')') if ev.get('location') else ''}")
            if first_timed_loc and first_timed_loc["date"] == today_iso and route_info and ev_start_dt is not None:
                dep_dt = ev_start_dt - timedelta(minutes=int(route_info["duration_min"]) + int(prefs["buffer_minutes"]))
                lines.append(f"🚗 Eerste rit: vertrek rond {dep_dt.strftime('%H:%M')} naar {first_timed_loc['location']} (~{route_info['duration_min']} min {route_info['mode_nl']}).")

        if role == "familie_extern" and not home_loc:
            lines.append("Tip: stuur `/woonplaats <Plaatsnaam>` zodat ik jouw lokale weer en routes gebruik.")

        text_nl = "\n".join(lines).strip()
        tg_id = matched.get("telegram_user_id")
        tg_sent = send_telegram_to_chat(self.runtime_root, tg_id, text_nl, sender_override=self._telegram_sender) if (deliver_telegram and isinstance(tg_id, int) and tg_id > 0) else False
        return {"ok": True, "member_id": mid, "display_name": name, "kind": norm_kind, "text_nl": text_nl, "summary_nl": text_nl[:220], "telegram_delivered": tg_sent, "weather": weather, "route": route_info, "events_count": len(events)}

    def run_due_checks(self, *, tz_name: str = DEFAULT_TZ_NAME, now: datetime | None = None) -> list[dict[str, Any]]:
        """Run every 60s (0 LLM tokens): fire pre-departure route alerts (even before 07:30!) & configured briefings."""
        zone = _safe_zone(tz_name)
        now_local = _to_zone(now or datetime.now(UTC), zone)
        members = [m for m in HouseholdHeadSettings(self.mp_dir).status(now=now_local.astimezone(UTC)).get("members", []) if isinstance(m, dict) and m.get("status") == "active" and m.get("role") in _ALLOWED_BRIEFING_ROLES]
        if not members:
            return []

        departure_context: tuple[list[dict[str, Any]], dict[str, Any] | None, str] | None = None
        guest_mode = _is_guest_mode(self.runtime_root)
        delivered: list[dict[str, Any]] = []

        for m in members:
            try:
                mid, name, role, tg_id = str(m.get("member_id") or ""), str(m.get("display_name") or "Gezinslid"), str(m.get("role") or "gezin"), m.get("telegram_user_id")
                prefs = self.get_member_preferences(mid)
                home_loc = ""
                if prefs["pre_departure_enabled"]:
                    if departure_context is None:
                        departure_context = self._ha_states_and_weather()
                    home_loc = self.resolve_member_home_location(m, members, zone_home_fallback=departure_context[2])

                if home_loc and departure_context is not None:
                    ha_states, ha_weather, _ = departure_context
                    for ev in self.collect_member_events(m, now_local=now_local, days=1, ha_states=ha_states, include_shared_unassigned=(role == "gezinshoofd")):
                        if ev["all_day"] or not ev.get("location") or "T" not in ev["start_iso"]:
                            continue
                        ev_dt = _parse_iso_in_zone(ev["start_iso"], zone)
                        if ev_dt is None:
                            continue
                        mins_to_start = (ev_dt - now_local).total_seconds() / 60.0
                        if not (2.0 <= mins_to_start <= 240.0) or ev_dt.hour < 5:
                            continue
                        dedupe_key = f"{mid}:{ev['uid']}:{ev['start_iso'][:16]}"
                        with self._LOCK:
                            if dedupe_key in self._load_state_unlocked()["sent_departures"]:
                                continue
                        route = self.routes.estimate_route(home_loc, ev["location"], mode=prefs["transport_mode"])
                        if not route or int(route.get("duration_min") or 0) <= 0:
                            continue
                        depart_dt = ev_dt - timedelta(minutes=int(route["duration_min"]) + int(prefs["buffer_minutes"]))
                        if now_local < (depart_dt - timedelta(minutes=3)):
                            continue
                        prefer_ha = role in {"gezinshoofd", "gezin"} and not str(m.get("home_location") or "").strip()
                        w = self.routes.fetch_weather_for_location(home_loc, ha_weather=ha_weather, prefer_ha=prefer_ha)
                        via = f" ({route['via_summary']})" if route.get("via_summary") else ""
                        mins_left = max(0, int(round((depart_dt - now_local).total_seconds() / 60.0)))
                        when_txt = "nu vertrekken" if mins_left <= 2 else f"over {mins_left} min ({depart_dt.strftime('%H:%M')}) vertrekken"
                        alert_txt = f"🚗 Vertrekwekker voor {name}: {when_txt} naar '{ev['summary']}' ({ev['start_time']}, {ev['location']}). Reistijd {route['mode_nl']}: ~{route['duration_min']} min, {route['distance_km']} km{via}. Weer: {w.get('summary_nl', '')}."
                        tg_ok = send_telegram_to_chat(self.runtime_root, tg_id, alert_txt, sender_override=self._telegram_sender) if (isinstance(tg_id, int) and tg_id > 0) else False
                        wall_ok = False
                        if role in {"gezinshoofd", "gezin"} and not guest_mode:
                            append_wall_proactive_alert(self.mp_dir, title=f"Vertrekwekker {name}", text=alert_txt, kind="departure_route")
                            wall_ok = True
                        if tg_ok or wall_ok:
                            with self._LOCK:
                                st_doc = self._load_state_unlocked()
                                st_doc["sent_departures"][dedupe_key] = now_local.isoformat()
                                self._save_state_unlocked(st_doc)
                            delivered.append({"member_id": mid, "kind": "departure_route", "event": ev["summary"], "telegram": tg_ok, "wall": wall_ok})

                for slot_cfg, b_kind, is_wk in ((prefs["morning_time"], "dagoverzicht", False), (prefs["weekly_slot"], "weekoverzicht", True)):
                    if not _slot_due_within_window(now_local, slot_cfg, is_weekly=is_wk):
                        continue
                    slot_key = f"{mid}:{b_kind}:{now_local.strftime('%Y-%m-%d')}"
                    with self._LOCK:
                        if slot_key in self._load_state_unlocked()["sent_slots"]:
                            continue
                    res = self.build_and_deliver_briefing(kind=b_kind, target_person=mid, caller_member_id=mid, caller_role="gezinshoofd", deliver_telegram=True, tz_name=tz_name, now=now_local)
                    has_tg = isinstance(tg_id, int) and tg_id > 0
                    if res.get("ok") and (not has_tg or res.get("telegram_delivered")):
                        with self._LOCK:
                            st_doc = self._load_state_unlocked()
                            st_doc["sent_slots"][slot_key] = now_local.isoformat()
                            self._save_state_unlocked(st_doc)
                        delivered.append({"member_id": mid, "kind": b_kind, "telegram": res.get("telegram_delivered", False)})
            except Exception:
                continue

        return delivered


def handle_personal_briefing_mcp_action(runtime_root: Path, hub: Any, args: Mapping[str, Any]) -> dict[str, Any]:
    actie = str(args.get("actie") or "").strip().lower()
    try:
        p_ex = json.loads(str(args.get("params_json") or "{}") or "{}")
        p_extra = p_ex if isinstance(p_ex, dict) else {}
    except ValueError:
        p_extra = {}
    svc = PersonalBriefingService(runtime_root, hub=hub)
    target_p = str(p_extra.get("voor_persoon") or args.get("doel") or args.get("titel") or "").strip()
    caller_mid = str(p_extra.get("_caller_member_id") or "").strip()
    caller_role = str(p_extra.get("_caller_role") or "gezinshoofd").strip()
    if actie == "stel_briefing_voorkeur_in":
        if caller_role not in _ALLOWED_BRIEFING_ROLES:
            return {"ok": False, "message_nl": "Onvoldoende rechten voor persoonlijke briefingvoorkeuren."}
        mems = [m for m in HouseholdHeadSettings(runtime_root / "work" / "model-providers").status().get("members", []) if isinstance(m, dict)]
        m_hit = next((m for m in mems if target_p and target_p.casefold() in {str(m.get("member_id") or "").casefold(), str(m.get("display_name") or "").strip().casefold()}), next((m for m in mems if m.get("role") == "gezinshoofd"), None) if (not target_p and caller_role == "gezinshoofd") else None)
        if m_hit is None:
            return {"ok": False, "message_nl": "Persoon niet gevonden."}
        if caller_role != "gezinshoofd" and (not caller_mid or str(m_hit.get("member_id")) != caller_mid):
            return {"ok": False, "message_nl": "Je kunt alleen je eigen voorkeur wijzigen."}
        raw_t = str(args.get("dagelijks_om") or "").strip()
        saved = svc.update_member_preferences(str(m_hit["member_id"]), transport_mode=str(p_extra.get("vervoer") or p_extra.get("transport_mode") or ""), buffer_minutes=int(args.get("interval_minuten") or p_extra.get("buffer_minutes") or 0) or None, morning_time=raw_t.split(",")[0].strip() if raw_t else None, weekly_slot=str(p_extra.get("weekly_slot") or "") or None, pre_departure_enabled=p_extra.get("pre_departure_enabled") if isinstance(p_extra.get("pre_departure_enabled"), bool) else None)
        return {"ok": True, "member_id": m_hit["member_id"], "preferences": saved, "summary_nl": f"Voorkeur bijgewerkt voor {m_hit.get('display_name')}."}
    b_kind = str(args.get("soort") or p_extra.get("soort") or "dagoverzicht").strip().lower()
    b_kind = b_kind if b_kind in {"weer", "eerste_afspraak_route", "dagoverzicht", "weekoverzicht"} else "dagoverzicht"
    try:
        return svc.build_and_deliver_briefing(kind=b_kind, target_person=target_p, caller_member_id=caller_mid, caller_role=caller_role, deliver_telegram=bool(p_extra.get("stuur_naar_telegram", True)))
    except PermissionError as exc:
        return {"ok": False, "message_nl": str(exc)}


__all__ = ["PersonalBriefingService", "deliver_scheduled_automation_outcome", "handle_personal_briefing_mcp_action", "send_telegram_to_chat"]
