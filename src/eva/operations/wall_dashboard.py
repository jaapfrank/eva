"""Customizable Family Wall Dashboard (Skylight / The Burrow style) store & live snapshot builder.

Stores layout, theme, color-coded family members, widget visibility/ordering, local wall
calendar events, and pinned Home Assistant controls in `wall-dashboard-config.json`.
Both the wall touchscreen UI (`/wand`) and Eva herself (via the `beheer_wandscherm` MCP tool)
mutate the exact same configuration so changes appear live on every connected display without
reinstalling the UniFi Connect Display APK.
"""

from __future__ import annotations

import copy
import json
import os
import re
import secrets
import threading
import urllib.parse
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from eva.adapters.connectors.home_assistant_family_calendar import configured_family_calendar_entity
from eva.operations.installer_identity_storage import atomic_write_private
from eva.operations.widget_presentation import guide, parse_style, receipts, valid_style

WALL_DASHBOARD_CONTRACT = "EvaWallDashboardConfig/v1"

ALLOWED_THEMES: tuple[str, ...] = (
    "skylight-light",
    "midnight-glass",
    "warm-linen",
    "forest-burrow",
)
ALLOWED_LAYOUTS: tuple[str, ...] = (
    "agenda-focus",
    "burrow-grid",
    "compact-portrait",
)
ALLOWED_CALENDAR_VIEWS: tuple[str, ...] = (
    "day",
    "3day",
    "week",
    "agenda",
)
ALLOWED_WIDGET_TYPES: tuple[str, ...] = (
    "calendar",
    "music",
    "groceries",
    "tasks",
    "notes",
    "timers",
    "home_status",
    "weather_clock",
)
ALLOWED_COLUMNS: tuple[str, ...] = ("left", "right")
ALLOWED_SIZES: tuple[str, ...] = ("normal", "large")

_HEX_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_TIME_RE = re.compile(r"^\d{2}:\d{2}$")
_ENTITY_ID_RE = re.compile(r"^[a-z0-9_]+\.[a-z0-9_]+$")


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _slugify(value: str, fallback: str = "item") -> str:
    cleaned = re.sub(r"[^a-z0-9]+", "_", value.strip().lower()).strip("_")
    return cleaned[:32] or fallback


def default_wall_dashboard_config() -> dict[str, Any]:
    """Return a clean household-agnostic default configuration for the wall dashboard."""
    return {
        "contract": WALL_DASHBOARD_CONTRACT,
        "title": "Gezinsbord",
        "theme": "midnight-glass",
        "layout": "agenda-focus",
        "calendar_view": "week",
        "wall_as_default_kiosk": True,
        "wake_word_enabled": True,
        "screensaver_after_minutes": 15,
        "members": [
            {
                "id": "gezin",
                "name": "Gezin",
                "color": "#38BDF8",
                "calendar_entity": "",
            },
        ],
        "widgets": [
            {
                "id": "calendar",
                "type": "calendar",
                "title": "Gezinsagenda",
                "enabled": True,
                "column": "left",
                "size": "large",
            },
            {
                "id": "weather_clock",
                "type": "weather_clock",
                "title": "Vandaag & Weer",
                "enabled": True,
                "column": "right",
                "size": "normal",
            },
            {
                "id": "music",
                "type": "music",
                "title": "Nu speelt",
                "enabled": True,
                "column": "right",
                "size": "normal",
            },
            {
                "id": "notes",
                "type": "notes",
                "title": "Gezinsnotitie",
                "enabled": True,
                "column": "right",
                "size": "normal",
            },
            {
                "id": "groceries",
                "type": "groceries",
                "title": "Boodschappen",
                "enabled": True,
                "column": "right",
                "size": "normal",
            },
            {
                "id": "tasks",
                "type": "tasks",
                "title": "Taken & Focus",
                "enabled": True,
                "column": "right",
                "size": "normal",
            },
            {
                "id": "timers",
                "type": "timers",
                "title": "Timers",
                "enabled": True,
                "column": "right",
                "size": "normal",
            },
            {
                "id": "home_status",
                "type": "home_status",
                "title": "Huis & Lampen",
                "enabled": True,
                "column": "right",
                "size": "normal",
            },
        ],
        "custom_events": [],
        "ha_pinned_entities": [],
        "updated_at": "",
        "updated_by": "system",
    }


def _sanitize_member(raw: Mapping[str, Any]) -> dict[str, Any] | None:
    name = re.sub(r"\s+", " ", str(raw.get("name") or "")).strip()[:40]
    if not name:
        return None
    mid = _slugify(str(raw.get("id") or name), fallback="lid")
    color = str(raw.get("color") or "#38BDF8").strip()
    if not _HEX_COLOR_RE.match(color):
        color = "#38BDF8"
    cal_entity = str(raw.get("calendar_entity") or "").strip().lower()
    if cal_entity and not _ENTITY_ID_RE.match(cal_entity):
        cal_entity = ""
    return {
        "id": mid,
        "name": name,
        "color": color.upper(),
        "calendar_entity": cal_entity,
    }


def _sanitize_widget(raw: Mapping[str, Any], default_map: Mapping[str, dict[str, Any]]) -> dict[str, Any] | None:
    wtype = str(raw.get("type") or raw.get("id") or "").strip().lower()
    if wtype not in ALLOWED_WIDGET_TYPES:
        return None
    base = default_map.get(wtype, {})
    wid = _slugify(str(raw.get("id") or wtype), fallback=wtype)
    title = re.sub(r"\s+", " ", str(raw.get("title") or base.get("title") or wtype)).strip()[:48]
    column = str(raw.get("column") or base.get("column") or "right").strip().lower()
    if column not in ALLOWED_COLUMNS:
        column = str(base.get("column") or "right")
    size = str(raw.get("size") or base.get("size") or "normal").strip().lower()
    if size not in ALLOWED_SIZES:
        size = str(base.get("size") or "normal")
    enabled = bool(raw.get("enabled", base.get("enabled", True)))
    return {
        "id": wid,
        **({"presentation_id": raw["presentation_id"]} if re.fullmatch(r"[a-f0-9]{24}", str(raw.get("presentation_id"))) else {}),
        **({"presentation": raw["presentation"]} if raw.get("presentation") and valid_style(raw["presentation"]) else {}),
        "type": wtype,
        "title": title,
        "enabled": enabled,
        "column": column,
        "size": size,
    }


def _sanitize_event(raw: Mapping[str, Any]) -> dict[str, Any] | None:
    title = re.sub(r"\s+", " ", str(raw.get("title") or "")).strip()[:120]
    date_str = str(raw.get("date") or "").strip()
    if not title or not _DATE_RE.match(date_str):
        return None
    start_time = str(raw.get("start_time") or "").strip()
    end_time = str(raw.get("end_time") or "").strip()
    if start_time and not _TIME_RE.match(start_time):
        start_time = ""
    if end_time and not _TIME_RE.match(end_time):
        end_time = ""
    all_day = bool(raw.get("all_day", not bool(start_time)))
    if all_day:
        start_time = ""
        end_time = ""
    member_id = _slugify(str(raw.get("member_id") or "gezin"), fallback="gezin")
    note = re.sub(r"\s+", " ", str(raw.get("note") or "")).strip()[:160]
    eid = re.sub(r"[^a-zA-Z0-9_-]+", "", str(raw.get("id") or ""))[:28]
    if not eid:
        eid = "evt_" + secrets.token_hex(4)
    return {
        "id": eid,
        "title": title,
        "date": date_str,
        "start_time": start_time,
        "end_time": end_time,
        "all_day": all_day,
        "member_id": member_id,
        "note": note,
        "source": "wall",
    }


def normalize_wall_dashboard_config(raw: Mapping[str, Any] | None) -> dict[str, Any]:
    """Validate and normalize arbitrary persisted or incoming wall dashboard configuration."""
    defaults = default_wall_dashboard_config()
    if not isinstance(raw, Mapping):
        return defaults

    out = copy.deepcopy(defaults)
    title = re.sub(r"\s+", " ", str(raw.get("title") or defaults["title"])).strip()[:48]
    out["title"] = title or defaults["title"]

    theme = str(raw.get("theme") or defaults["theme"]).strip().lower()
    out["theme"] = theme if theme in ALLOWED_THEMES else defaults["theme"]

    layout = str(raw.get("layout") or defaults["layout"]).strip().lower()
    out["layout"] = layout if layout in ALLOWED_LAYOUTS else defaults["layout"]

    cal_view = str(raw.get("calendar_view") or defaults["calendar_view"]).strip().lower()
    out["calendar_view"] = cal_view if cal_view in ALLOWED_CALENDAR_VIEWS else defaults["calendar_view"]

    out["wall_as_default_kiosk"] = bool(raw.get("wall_as_default_kiosk", defaults["wall_as_default_kiosk"]))
    out["wake_word_enabled"] = bool(raw.get("wake_word_enabled", defaults["wake_word_enabled"]))

    try:
        ss_min = int(raw.get("screensaver_after_minutes", defaults["screensaver_after_minutes"]))
    except (TypeError, ValueError):
        ss_min = int(defaults["screensaver_after_minutes"])
    out["screensaver_after_minutes"] = max(0, min(240, ss_min))

    # Members
    raw_members = raw.get("members")
    if isinstance(raw_members, list):
        members: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        for item in raw_members[:12]:
            if not isinstance(item, Mapping):
                continue
            clean_m = _sanitize_member(item)
            if clean_m and clean_m["id"] not in seen_ids:
                seen_ids.add(clean_m["id"])
                members.append(clean_m)
        if members:
            out["members"] = members

    # Widgets (preserve user/Eva ordering while guaranteeing every built-in widget exists)
    default_widget_map = {str(w["type"]): w for w in defaults["widgets"]}
    raw_widgets = raw.get("widgets")
    if isinstance(raw_widgets, list):
        widgets: list[dict[str, Any]] = []
        seen_types: set[str] = set()
        for item in raw_widgets[:20]:
            if not isinstance(item, Mapping):
                continue
            clean_w = _sanitize_widget(item, default_widget_map)
            if clean_w and clean_w["type"] not in seen_types:
                seen_types.add(clean_w["type"])
                widgets.append(clean_w)
        for wtype in ALLOWED_WIDGET_TYPES:
            if wtype not in seen_types:
                widgets.append(copy.deepcopy(default_widget_map[wtype]))
        out["widgets"] = widgets

    # Custom events
    raw_events = raw.get("custom_events")
    if isinstance(raw_events, list):
        events: list[dict[str, Any]] = []
        seen_eids: set[str] = set()
        for item in raw_events[:120]:
            if not isinstance(item, Mapping):
                continue
            clean_e = _sanitize_event(item)
            if clean_e and clean_e["id"] not in seen_eids:
                seen_eids.add(clean_e["id"])
                events.append(clean_e)
        events.sort(key=lambda e: (e["date"], e["start_time"] or "00:00", e["title"].lower()))
        out["custom_events"] = events

    # Pinned HA entities
    raw_pinned = raw.get("ha_pinned_entities")
    if isinstance(raw_pinned, list):
        pinned: list[str] = []
        seen_ent: set[str] = set()
        for ent in raw_pinned[:24]:
            s = str(ent or "").strip().lower()
            if _ENTITY_ID_RE.match(s) and s not in seen_ent:
                seen_ent.add(s)
                pinned.append(s)
        out["ha_pinned_entities"] = pinned

    out["updated_at"] = str(raw.get("updated_at") or "")
    out["updated_by"] = str(raw.get("updated_by") or "system")
    return out


class WallDashboardStore:
    """Thread-safe JSON store & tool handler for the customizable family wall dashboard."""

    def __init__(self, config_path: Path) -> None:
        self.config_path = config_path
        self._lock = threading.Lock()

    def load(self) -> dict[str, Any]:
        with self._lock:
            return self._load_unlocked()

    def _load_unlocked(self) -> dict[str, Any]:
        if self.config_path.is_file():
            try:
                parsed = json.loads(self.config_path.read_text(encoding="utf-8"))
                if isinstance(parsed, dict):
                    return normalize_wall_dashboard_config(parsed)
            except (OSError, ValueError):
                pass
        return default_wall_dashboard_config()

    def _save_unlocked(self, config: dict[str, Any], *, updated_by: str) -> dict[str, Any]:
        clean = normalize_wall_dashboard_config(config)
        clean["updated_at"] = _utc_now_iso()
        clean["updated_by"] = updated_by
        self.config_path.parent.mkdir(parents=True, exist_ok=True)
        payload = (json.dumps(clean, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        atomic_write_private(self.config_path, payload)
        try:
            os.chmod(self.config_path, 0o600)
        except OSError:
            pass
        return clean

    def update_config(self, patch: Mapping[str, Any], *, updated_by: str = "owner") -> dict[str, Any]:
        """Merge a partial or full config update from the UI or Eva."""
        with self._lock:
            current = self._load_unlocked()
            merged = dict(current)
            for key in (
                "title",
                "theme",
                "layout",
                "calendar_view",
                "wall_as_default_kiosk",
                "wake_word_enabled",
                "screensaver_after_minutes",
                "members",
                "widgets",
                "custom_events",
                "ha_pinned_entities",
            ):
                if key in patch:
                    merged[key] = patch[key]
            return self._save_unlocked(merged, updated_by=updated_by)

    def add_event(self, event_data: Mapping[str, Any], *, updated_by: str = "owner") -> dict[str, Any]:
        clean_e = _sanitize_event(event_data)
        if clean_e is None:
            raise ValueError("Geef minimaal een geldige titel en datum (YYYY-MM-DD) op.")
        with self._lock:
            cfg = self._load_unlocked()
            events = list(cfg.get("custom_events") or [])
            events.append(clean_e)
            cfg["custom_events"] = events
            saved = self._save_unlocked(cfg, updated_by=updated_by)
        return {"ok": True, "event": clean_e, "config": saved}

    def remove_event(self, event_id_or_title: str, *, updated_by: str = "owner") -> dict[str, Any]:
        needle = event_id_or_title.strip().casefold()
        if not needle:
            raise ValueError("Geef een event-ID of titel op om te verwijderen.")
        with self._lock:
            cfg = self._load_unlocked()
            before = list(cfg.get("custom_events") or [])
            kept: list[dict[str, Any]] = []
            removed: list[dict[str, Any]] = []
            for item in before:
                iid = str(item.get("id") or "").casefold()
                ititle = str(item.get("title") or "").casefold()
                if not removed and (iid == needle or needle in ititle):
                    removed.append(item)
                else:
                    kept.append(item)
            if not removed:
                return {"ok": False, "detail": "Geen passende afspraak gevonden op het wandscherm.", "config": cfg}
            cfg["custom_events"] = kept
            saved = self._save_unlocked(cfg, updated_by=updated_by)
        return {"ok": True, "removed": removed[0], "config": saved}

    def handle_mcp_tool(self, args: Mapping[str, Any]) -> dict[str, Any]:
        """Handle Eva's `beheer_wandscherm` MCP tool calls so Eva can customize the wall display."""
        from eva.operations.wall_dashboard_boards import WallBoardsRegistry

        mp_base = self.config_path.parent.parent if self.config_path.parent.name == "wall-boards" else self.config_path.parent
        registry = WallBoardsRegistry(mp_base)
        action = str(args.get("actie") or "overzicht").strip().lower()
        if self.config_path.name == "wall-dashboard-config.json" and action in {"overzicht", "stel_stijl_in", "beheer_widget", "huis_knop_vastpinnen"}:
            act_slug, _ = registry.list_boards()
            if act_slug != "gezin":
                _, act_store = registry.store_for_slug(act_slug)
                if act_store.config_path != self.config_path:
                    return act_store.handle_mcp_tool(args)

        def _opt_bool(val: Any) -> bool | None:
            if isinstance(val, bool):
                return val
            if isinstance(val, str):
                s = val.strip().lower()
                if s in {"ja", "true", "1", "aan", "yes"}:
                    return True
                if s in {"nee", "false", "0", "uit", "no"}:
                    return False
            return None

        if action == "overzicht":
            cfg = self.load()
            active_slug, boards = registry.list_boards()
            return {
                "ok": True,
                "actief_bord": active_slug,
                "beschikbare_borden": boards,
                "wandscherm": cfg,
                "beschikbare_themas": list(ALLOWED_THEMES),
                "beschikbare_indelingen": list(ALLOWED_LAYOUTS),
                "beschikbare_widgets": list(ALLOWED_WIDGET_TYPES),
                "kaartopmaak": guide(),
                "schermcontrole": receipts(self.config_path, cfg["widgets"]),
            }

        _THEME_ALIASES = {
            "warm_hout": "warm-linen", "warm_linnen": "warm-linen",
            "nacht_glas": "midnight-glass", "donker": "midnight-glass",
            "ochtend_licht": "skylight-light", "licht": "skylight-light",
            "bos_groen": "forest-burrow", "groen": "forest-burrow",
        }
        _WIDGET_ALIASES = {
            "agenda": "calendar", "klok_en_weer": "weather_clock", "weer": "weather_clock",
            "muziek": "music", "nu_speelt": "music", "sonos": "music", "media": "music",
            "boodschappen": "groceries", "taken": "tasks", "notitie": "notes", "notities": "notes",
            "huis_knoppen": "home_status", "huis": "home_status", "wekkers": "timers",
        }
        _LAYOUT_ALIASES = {
            "twee_kolommen": "burrow-grid", "two-column": "burrow-grid", "grid": "burrow-grid",
            "agenda_focus": "agenda-focus", "calendar-focus": "agenda-focus",
            "portret": "compact-portrait", "compact": "compact-portrait",
        }
        _VIEW_ALIASES = {"dag": "day", "lijst": "agenda"}

        if action in {"maak_nieuw_bord", "wissel_bord", "verwijder_bord"}:
            bord_ref = str(args.get("naam") or args.get("titel") or "").strip()
            if action == "wissel_bord":
                return registry.select_board(bord_ref or "gezin")
            if action == "verwijder_bord":
                return registry.delete_board(bord_ref)
            raw_th = str(args.get("thema") or "").strip().lower()
            raw_ly = str(args.get("indeling") or "").strip().lower()
            th = _THEME_ALIASES.get(raw_th, raw_th)
            ly = _LAYOUT_ALIASES.get(raw_ly, raw_ly)
            raw_ws = [
                _WIDGET_ALIASES.get(x.strip().lower(), x.strip().lower())
                for x in re.split(r"[,;\s]+", str(args.get("widget") or ""))
                if x.strip()
            ]
            valid_ws = [w for w in raw_ws if w in ALLOWED_WIDGET_TYPES] or None
            pins = [e.strip().lower() for e in re.split(r"[,;\s]+", str(args.get("entity_id") or "")) if _ENTITY_ID_RE.match(e.strip().lower())] or None
            return registry.create_or_update_board(
                slug_or_title=bord_ref or str(args.get("titel") or "nieuw-dashboard"),
                title=str(args.get("titel") or bord_ref or "Nieuw Dashboard"),
                theme=th if th in ALLOWED_THEMES else "",
                layout=ly if ly in ALLOWED_LAYOUTS else "",
                enabled_widgets=valid_ws,
                pinned_entities=pins,
            )

        if action == "stel_stijl_in":
            patch: dict[str, Any] = {}
            titel = str(args.get("titel") or "").strip()
            if titel:
                patch["title"] = titel
            thema = _THEME_ALIASES.get(str(args.get("thema") or "").strip().lower(), str(args.get("thema") or "").strip().lower())
            if thema:
                if thema not in ALLOWED_THEMES:
                    return {
                        "ok": False,
                        "fout": f"Onbekend thema '{thema}'. Kies uit: {', '.join(ALLOWED_THEMES)}.",
                    }
                patch["theme"] = thema
            indeling = _LAYOUT_ALIASES.get(str(args.get("indeling") or "").strip().lower(), str(args.get("indeling") or "").strip().lower())
            if indeling:
                if indeling not in ALLOWED_LAYOUTS:
                    return {
                        "ok": False,
                        "fout": f"Onbekende indeling '{indeling}'. Kies uit: {', '.join(ALLOWED_LAYOUTS)}.",
                    }
                patch["layout"] = indeling
            weergave = _VIEW_ALIASES.get(str(args.get("agenda_weergave") or "").strip().lower(), str(args.get("agenda_weergave") or "").strip().lower())
            if weergave:
                if weergave not in ALLOWED_CALENDAR_VIEWS:
                    return {
                        "ok": False,
                        "fout": f"Onbekende agenda_weergave '{weergave}'. Kies uit: {', '.join(ALLOWED_CALENDAR_VIEWS)}.",
                    }
                patch["calendar_view"] = weergave
            if isinstance(args.get("screensaver_minuten"), int):
                patch["screensaver_after_minutes"] = int(args["screensaver_minuten"])
            if isinstance(args.get("wandscherm_als_standaard"), bool):
                patch["wall_as_default_kiosk"] = bool(args["wandscherm_als_standaard"])
            saved = self.update_config(patch, updated_by="eva")
            return {"ok": True, "actie": action, "wandscherm": saved}

        if action == "beheer_widget":
            raw_w = str(args.get("widget") or "").strip().lower()
            wtype = _WIDGET_ALIASES.get(raw_w, raw_w)
            if wtype not in ALLOWED_WIDGET_TYPES:
                return {
                    "ok": False,
                    "fout": f"Onbekende widget '{wtype}'. Kies uit: {', '.join(ALLOWED_WIDGET_TYPES)}.",
                }
            with self._lock:
                cfg = self._load_unlocked()
                widgets = list(cfg["widgets"])
                target_idx = next((i for i, w in enumerate(widgets) if w["type"] == wtype), -1)
                if target_idx < 0:
                    return {"ok": False, "fout": f"Widget '{wtype}' niet gevonden."}
                w = dict(widgets[target_idx])
                raw_style = str(args.get("stijl_json") or "").strip()
                previous = w.get("presentation", {})
                if raw_style:
                    try:
                        style = parse_style(raw_style)
                    except ValueError as exc:
                        return {"ok": False, "fout": str(exc), "kaartopmaak": guide()}
                    w["presentation_id"] = secrets.token_hex(12)
                    if style:
                        w["presentation"] = style
                    else:
                        w.pop("presentation", None)
                zb = _opt_bool(args.get("zichtbaar"))
                if zb is not None:
                    w["enabled"] = zb
                kolom = str(args.get("kolom") or "").strip().lower()
                if kolom in ALLOWED_COLUMNS:
                    w["column"] = kolom
                grootte = str(args.get("grootte") or "").strip().lower()
                if grootte in ALLOWED_SIZES:
                    w["size"] = grootte
                titel = str(args.get("titel") or "").strip()
                if titel:
                    w["title"] = titel[:48]
                widgets[target_idx] = w
                positie = args.get("positie")
                if isinstance(positie, int) and 0 <= positie < len(widgets):
                    moved = widgets.pop(target_idx)
                    widgets.insert(positie, moved)
                cfg["widgets"] = widgets
                saved = self._save_unlocked(cfg, updated_by="eva")
                if raw_style:
                    actual = self._load_unlocked()
                    stored = next((item for item in actual["widgets"] if item["id"] == w["id"]), {})
                    if not stored or stored.get("presentation", {}) != w.get("presentation", {}):
                        return {"ok": False, "fout": "Opmaak na opslaan niet teruggevonden."}
                    return {"ok": True, "actie": action, "widget": stored, "wandscherm": actual,
                            "vorige_opmaak": previous, "opgeslagen": True, "weergave_bevestigd": False}
            return {"ok": True, "actie": action, "widget": w, "wandscherm": saved}

        if action == "beheer_gezinslid":
            naam = str(args.get("naam") or "").strip()
            if not naam:
                return {"ok": False, "fout": "Geef een naam op voor het gezinslid."}
            kleur = str(args.get("kleur") or "#38BDF8").strip()
            cal_ent = str(args.get("agenda_entity") or "").strip().lower()
            verwijder = bool(_opt_bool(args.get("verwijder")) or False)
            mid = _slugify(naam, fallback="lid")
            with self._lock:
                cfg = self._load_unlocked()
                members = list(cfg["members"])
                if verwijder:
                    members = [m for m in members if m["id"] != mid and m["name"].casefold() != naam.casefold()]
                    if not members:
                        members = default_wall_dashboard_config()["members"]
                else:
                    clean_m = _sanitize_member(
                        {"id": mid, "name": naam, "color": kleur, "calendar_entity": cal_ent}
                    )
                    if clean_m is None:
                        return {"ok": False, "fout": "Ongeldige gegevens voor gezinslid."}
                    replaced = False
                    for idx, existing in enumerate(members):
                        if existing["id"] == mid or existing["name"].casefold() == naam.casefold():
                            members[idx] = clean_m
                            replaced = True
                            break
                    if not replaced:
                        members.append(clean_m)
                cfg["members"] = members
                saved = self._save_unlocked(cfg, updated_by="eva")
            return {"ok": True, "actie": action, "wandscherm": saved}

        if action == "agenda_toevoegen":
            try:
                res = self.add_event(
                    {
                        "title": str(args.get("titel") or ""),
                        "date": str(args.get("datum") or ""),
                        "start_time": str(args.get("starttijd") or ""),
                        "end_time": str(args.get("eindtijd") or ""),
                        "member_id": str(args.get("naam") or "gezin"),
                        "note": str(args.get("notitie") or ""),
                    },
                    updated_by="eva",
                )
            except ValueError as exc:
                return {"ok": False, "fout": str(exc)}
            return {"ok": True, "actie": action, "afspraak": res["event"], "wandscherm": res["config"]}

        if action == "agenda_verwijderen":
            needle = str(args.get("titel") or args.get("event_id") or "").strip()
            try:
                res = self.remove_event(needle, updated_by="eva")
            except ValueError as exc:
                return {"ok": False, "fout": str(exc)}
            return {"ok": bool(res.get("ok")), "actie": action, **{k: v for k, v in res.items() if k != "ok"}}

        if action == "huis_knop_vastpinnen":
            entity_id = str(args.get("entity_id") or "").strip().lower()
            if not _ENTITY_ID_RE.match(entity_id):
                return {"ok": False, "fout": "Geef een geldige Home Assistant entity_id op (bijv. light.woonkamer)."}
            verwijder = bool(_opt_bool(args.get("verwijder")) or False)
            with self._lock:
                cfg = self._load_unlocked()
                pinned = list(cfg.get("ha_pinned_entities") or [])
                if verwijder:
                    pinned = [e for e in pinned if e != entity_id]
                elif entity_id not in pinned:
                    pinned.append(entity_id)
                cfg["ha_pinned_entities"] = pinned
                saved = self._save_unlocked(cfg, updated_by="eva")
            return {"ok": True, "actie": action, "wandscherm": saved}

        return {"ok": False, "fout": f"Onbekende actie '{action}' voor beheer_wandscherm."}


def _parse_ha_calendar_time(value: Any) -> tuple[str, str, bool]:
    """Return `(YYYY-MM-DD, HH:MM, all_day)` from an HA calendar start/end object."""
    if isinstance(value, Mapping):
        if value.get("date"):
            return str(value["date"])[:10], "", True
        if value.get("dateTime"):
            raw_dt = str(value["dateTime"])
            date_part = raw_dt[:10]
            time_part = raw_dt[11:16] if len(raw_dt) >= 16 and "T" in raw_dt else ""
            return date_part, time_part, False
    elif isinstance(value, str) and len(value) >= 10:
        if "T" in value and len(value) >= 16:
            return value[:10], value[11:16], False
        return value[:10], "", True
    return "", "", True


def _state_attributes(row: Mapping[str, Any]) -> Mapping[str, Any]:
    value = row.get("attributes")
    return value if isinstance(value, Mapping) else {}


def _wall_control(
    eid: str, domain: str, state: str, row: Mapping[str, Any], *, pinned: bool
) -> dict[str, Any]:
    return {
        "entity_id": eid,
        "label": str(_state_attributes(row).get("friendly_name") or eid),
        "domain": domain,
        "state": state,
        "pinned": pinned,
    }


def _wall_states(raw: bytes) -> Any:
    """Parse UTF-8 bytes directly so one emoji cannot widen the entire inventory."""
    from pydantic_core import from_json

    try:
        return from_json(raw, cache_strings=False)
    except ValueError:
        # Preserve the existing replacement policy for broken device labels.
        return json.loads(raw.decode("utf-8", errors="replace"))


def build_wall_dashboard_snapshot(
    *,
    store: WallDashboardStore,
    family_board: Mapping[str, Any],
    ha_requester: Callable[[str, str, float], tuple[int, bytes]] | None = None,
    installation_name: str = "Eva thuis",
    now_local: datetime | None = None,
    calendar_from: str | None = None,
    family_calendar_entity: str | None = None,
    loaded_config: dict[str, Any] | None = None,
    lighting_registry: Callable[[], dict[str, Any] | None] | None = None,
    allow_effects: bool = False,
) -> dict[str, Any]:
    """Aggregate config, family board, and live Home Assistant calendar/weather/home widgets."""
    cfg = store.load() if loaded_config is None else loaded_config
    now_dt = now_local or datetime.now()
    today_str = now_dt.strftime("%Y-%m-%d")
    anchor = datetime.strptime(calendar_from, "%Y-%m-%d") if calendar_from else now_dt
    window_start = (anchor - timedelta(days=1)).strftime("%Y-%m-%dT00:00:00")
    window_end = (anchor + timedelta(days=14)).strftime("%Y-%m-%dT23:59:59")

    members = list(cfg.get("members") or [])
    member_by_id = {str(m["id"]): m for m in members}
    member_by_cal = {
        str(m["calendar_entity"]).lower(): m
        for m in members
        if str(m.get("calendar_entity") or "").strip()
    }
    default_member = members[0] if members else {"id": "gezin", "name": "Gezin", "color": "#38BDF8"}

    # Start with local custom events inside the 15-day window
    min_date = (anchor - timedelta(days=1)).strftime("%Y-%m-%d")
    max_date = (anchor + timedelta(days=14)).strftime("%Y-%m-%d")
    events: list[dict[str, Any]] = []
    for ev in cfg.get("custom_events") or []:
        if not isinstance(ev, Mapping):
            continue
        ev_date = str(ev.get("date") or "")
        if not (min_date <= ev_date <= max_date):
            continue
        mem = member_by_id.get(str(ev.get("member_id") or ""), default_member)
        events.append(
            {
                "id": str(ev.get("id") or ""),
                "title": str(ev.get("title") or ""),
                "date": ev_date,
                "start_time": str(ev.get("start_time") or ""),
                "end_time": str(ev.get("end_time") or ""),
                "all_day": bool(ev.get("all_day", False)),
                "member_id": str(mem["id"]),
                "member_name": str(mem["name"]),
                "color": str(mem["color"]),
                "note": str(ev.get("note") or ""),
                "source": "wall",
            }
        )

    weather: dict[str, Any] = {"available": False}
    ha_calendars: list[dict[str, str]] = []
    ha_controls: list[dict[str, Any]] = []
    ha_timers: list[dict[str, Any]] = []
    ha_media_players: list[dict[str, Any]] = []
    ha_presence: list[dict[str, str]] = []
    ha_connected = False
    lighting: dict[str, Any] = {}

    if ha_requester is not None:
        try:
            st, raw = ha_requester("GET", "/api/states", 2.5)
            if st == 200 and raw:
                from eva.operations.native_rust_bridge import native_inventory

                states = _wall_states(native_inventory(raw, wall=True) or raw)
                if isinstance(states, list):
                    ha_connected = True
                    if lighting_registry is not None:
                        from eva.operations.wall_light_rooms import project_rooms
                        registry = lighting_registry()
                        lighting = {"rooms": project_rooms(states, registry), "registry_available": registry is not None,
                                    "allow_effects": allow_effects}
                    pinned_set = set(cfg.get("ha_pinned_entities") or [])
                    fallback_lights: list[tuple[str, str, Mapping[str, Any]]] = []
                    for row in states:
                        if not isinstance(row, Mapping):
                            continue
                        eid = str(row.get("entity_id") or "")
                        domain, dot, _ = eid.partition(".")
                        if not dot or domain not in {
                            "weather", "calendar", "person", "timer", "media_player", "light", "switch", "scene",
                        }:
                            continue
                        state_val = str(row.get("state") or "")
                        if domain in {"light", "switch", "scene"}:
                            if state_val != "unavailable":
                                if eid in pinned_set:
                                    ha_controls.append(_wall_control(eid, domain, state_val, row, pinned=True))
                                elif domain == "light" and len(fallback_lights) < 8:
                                    fallback_lights.append((eid, state_val, row))
                            continue
                        attrs = _state_attributes(row)
                        fname = str(attrs.get("friendly_name") or eid)

                        if domain == "weather" and not weather.get("available") and state_val not in {"unknown", "unavailable"}:
                            weather = {
                                "available": True,
                                "entity_id": eid,
                                "label": fname,
                                "condition": state_val,
                                "temperature": attrs.get("temperature"),
                                "temperature_unit": str(attrs.get("temperature_unit") or "°C"),
                                "humidity": attrs.get("humidity"),
                            }
                        elif domain == "calendar":
                            ha_calendars.append({"entity_id": eid, "label": fname})
                        elif domain == "person":
                            ha_presence.append({"entity_id": eid, "name": fname, "state": state_val})
                        elif domain == "timer" and state_val in {"active", "paused"}:
                            ha_timers.append(
                                {
                                    "entity_id": eid,
                                    "label": fname,
                                    "state": state_val,
                                    "remaining": str(attrs.get("remaining") or ""),
                                    "finishes_at": str(attrs.get("finishes_at") or ""),
                                }
                            )
                        elif domain == "media_player" and state_val in {"playing", "paused"} and attrs.get("media_title"):
                            from eva.operations.wall_dashboard_boards import validated_ha_media_picture_path

                            raw_pic = str(attrs.get("entity_picture") or "")
                            has_art = validated_ha_media_picture_path(raw_pic, "http://127.0.0.1:8123") is not None
                            ha_media_players.append(
                                {
                                    "entity_id": eid,
                                    "label": fname,
                                    "state": state_val,
                                    "title": str(attrs.get("media_title") or "")[:96],
                                    "artist": str(attrs.get("media_artist") or "")[:80],
                                    "album": str(attrs.get("media_album_name") or "")[:80],
                                    "art_url": f"/internal/v1/appliance/wall-dashboard/media-art?entity_id={eid}" if has_art else "",
                                }
                            )
                    if not ha_controls:
                        ha_controls = [_wall_control(eid, "light", state, row, pinned=False)
                                       for eid, state, row in fallback_lights]

                    shared = configured_family_calendar_entity(family_calendar_entity or "")
                    # Explicit member sources remain; a configured family source replaces auto-discovery.
                    cal_entities_to_fetch = list(dict.fromkeys(([shared] if shared else []) + list(member_by_cal)))
                    if not shared:
                        for cal in ha_calendars:
                            if len(cal_entities_to_fetch) >= 4:
                                break
                            entity = configured_family_calendar_entity(cal["entity_id"])
                            if entity and entity not in cal_entities_to_fetch:
                                cal_entities_to_fetch.append(entity)

                    qs = urllib.parse.urlencode({"start": window_start, "end": window_end})
                    palette = ("#38BDF8", "#F472B6", "#34D399", "#FBBF24", "#A78BFA")
                    for idx, cal_eid in enumerate(cal_entities_to_fetch):
                        try:
                            c_st, c_raw = ha_requester("GET", f"/api/calendars/{cal_eid}?{qs}", 2.0)
                            if c_st != 200 or not c_raw:
                                continue
                            c_items = json.loads(c_raw.decode("utf-8", errors="replace"))
                            if not isinstance(c_items, list):
                                continue
                            cal_label = next(
                                (c["label"] for c in ha_calendars if c["entity_id"] == cal_eid),
                                cal_eid,
                            )
                            linked_member = member_by_cal.get(cal_eid.lower())
                            m_id = str(linked_member["id"]) if linked_member else _slugify(cal_label, "agenda")
                            m_name = str(linked_member["name"]) if linked_member else cal_label
                            m_color = (
                                str(linked_member["color"])
                                if linked_member
                                else palette[idx % len(palette)]
                            )
                            for c_ev in c_items[:40]:
                                if not isinstance(c_ev, Mapping):
                                    continue
                                ev_date, start_t, all_day = _parse_ha_calendar_time(c_ev.get("start"))
                                end_date, end_t, _ = _parse_ha_calendar_time(c_ev.get("end"))
                                summary = str(c_ev.get("summary") or "").strip()
                                if not ev_date or not summary:
                                    continue
                                events.append(
                                    {
                                        "id": f"ha_{_slugify(cal_eid)}_{ev_date}_{_slugify(summary)[:12]}",
                                        "title": summary[:120],
                                        "date": ev_date,
                                        "start_time": start_t,
                                        "end_exclusive": end_date if all_day and end_date > ev_date else "",
                                        "end_time": end_t,
                                        "all_day": all_day,
                                        "member_id": m_id,
                                        "member_name": m_name,
                                        "color": m_color,
                                        "note": str(c_ev.get("location") or "")[:120],
                                        "source": "home_assistant",
                                    }
                                )
                        except Exception:
                            continue
        except Exception:
            pass

    events.sort(key=lambda e: (e["date"], "" if e["all_day"] else (e["start_time"] or "99:99"), e["title"].lower()))

    return {
        "contract": "EvaWallDashboardSnapshot/v1",
        "installation_name": installation_name,
        "today": today_str,
        "calendar_from": calendar_from or today_str,
        "server_time": now_dt.strftime("%H:%M"),
        "config": cfg,
        "events": events,
        "family_board": dict(family_board),
        "weather": weather,
        "home_assistant": {
            "connected": ha_connected,
            **lighting,
            "calendars": ha_calendars,
            "controls": ha_controls,
            "timers": ha_timers,
            "media_players": ha_media_players,
            "presence": ha_presence,
        },
    }


def wall_guest(service, state) -> bool:
    from eva.bootstrap.calm_escalation_runtime import is_guest_mode_active

    return bool(state.get("guest_mode_active")) or is_guest_mode_active(
        service._model_providers_dir(), service.runtime_root)


def change_wall_control(service, payload, request, error):
    """Reconstruct membership locally. Neither labels nor client-provided entity lists are authority."""
    from eva.operations.wall_light_rooms import project_rooms, room_registry

    board = str(payload.get("board") or "").strip() or None
    room_key = payload.get("room_key")
    entity = payload.get("entity_id")
    desired = payload.get("desired")
    if set(payload) - {"board", "room_key", "entity_id", "desired"} or ("entity_id" in payload) == ("room_key" in payload):
        raise error("Kies één kamer of apparaat.")
    if "room_key" in payload:
        if not isinstance(room_key, str) or not re.fullmatch("[a-f0-9]{64}", room_key) or desired not in ("on", "off"):
            raise error("Kies een kamer en de gewenste stand.")
    elif not isinstance(entity, str) or not re.fullmatch(r"(light|switch|scene)\.[a-z0-9_]+", entity):
        raise error("Kies een lamp of een vastgezet apparaat.")

    def connection():
        state = service._load_state()
        cfg = state["modules"]["smart_home"]
        if (service.dry_run_apply or wall_guest(service, state)
                or cfg.get("enabled") is not True or cfg.get("allow_effects") is not True):
            raise error("Bediening via het gezinsbord staat uit.", status_code=403)
        url = str(cfg.get("url") or "").strip().rstrip("/")
        path = service._secrets_dir() / "home-assistant-token"
        token = path.read_text(encoding="utf-8").strip() if path.is_file() else ""
        if not url or not token:
            raise error("Home Assistant is niet gekoppeld.")
        return url, token

    url, token = connection()
    domain = "light" if room_key else entity.partition(".")[0]
    if domain != "light" and entity not in service._wall_dashboard_store(board).load()["ha_pinned_entities"]:
        raise error("Dit apparaat staat niet op het bord.", status_code=403)
    registry = room_registry(url, token, fresh=True) if domain == "light" else None
    if domain == "light" and not registry:
        raise error("Ik kon de kamerindeling niet controleren. Er is niets geschakeld.", status_code=503)
    status, _, raw = request(url, token, "GET", "/api/states", timeout=2.5)
    try:
        states = json.loads(raw) if status == 200 else None
    except ValueError:
        states = None
    if not isinstance(states, list):
        raise error("De actuele stand ontbreekt. Er is niets geschakeld.", status_code=503)
    if domain == "light":
        rooms = project_rooms(states, registry)
        lamps = [lamp for room in rooms for lamp in room["lights"]
                 if (room["room_key"] == room_key if room_key else lamp["entity_id"] == entity)]
        current = {lamp["entity_id"]: lamp["state"] for lamp in lamps}
    else:
        current = {entity: row.get("state") for row in states if isinstance(row, dict) and row.get("entity_id") == entity}
    if not current:
        raise error("De indeling is veranderd. Vernieuw het bord.", status_code=409)
    if domain == "scene":
        desired = "on"
    if not room_key and desired is None and current[entity] in ("on", "off"):
        desired = "off" if current[entity] == "on" else "on"
    if desired not in ("on", "off"):
        raise error("De gevraagde stand is niet beschikbaar.")
    reachable = [eid for eid, value in current.items() if value in ("on", "off") or domain == "scene"]
    if not reachable:
        raise error("Geen bereikbaar apparaat. Er is niets geschakeld.", status_code=409)
    targets = [eid for eid in reachable if domain == "scene" or current[eid] != desired]
    if targets:
        if connection() != (url, token):
            raise error("De koppeling is veranderd. Er is niets geschakeld.", status_code=409)
        try:
            code, _, _ = request(url, token, "POST", f"/api/services/{domain}/turn_{desired}",
                                 body={"entity_id": targets if room_key else entity}, timeout=3.5)
        except OSError:
            code = 0
        if not 200 <= code < 300:
            raise error("Het resultaat is onzeker. Controleer de stand voordat je opnieuw schakelt.", status_code=502)
    try:
        snap = service.wall_dashboard_snapshot(board_slug=board)
        ha = snap["home_assistant"]
    except Exception as exc:
        raise error("Ik kon de stand niet controleren. De opdracht is niet herhaald.", status_code=502) from exc
    readings = ([lamp for room in ha.get("rooms", []) for lamp in room["lights"]
                 if not room_key or room["room_key"] == room_key] if domain == "light" else ha.get("controls", []))
    confirmed = {r["entity_id"] for r in readings if r["entity_id"] in reachable and r["state"] == desired}
    verified = len(confirmed) == len(current) and domain != "scene"
    if domain == "scene":
        note = "Home Assistant heeft de scène geaccepteerd. De stand is niet gecontroleerd."
    elif verified:
        note = f"{len(current)} van {len(current)} bevestigd {'aan' if desired == 'on' else 'uit'}."
    else:
        note = f"{len(confirmed)} van {len(current)} bevestigd. {len(current) - len(confirmed)} niet bevestigd."
    return {"ok": verified, "verified": verified, "notice": note, "snapshot": snap}
