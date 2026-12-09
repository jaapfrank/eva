"""Persistent Eva Extension & Event-Trigger Layer under `/var/lib/eva2-local/extensions` (#325).

Separates Eva's protected core from a safe, persistent self-build layer that survives
every `update-eva.sh` release. Eva can create, dry-run test, activate, live-test,
pause, delete, and roll back event-driven extensions (e.g., showing a live camera
stream on `/wand` when a Home Assistant entity triggers) without editing core files.
"""

from __future__ import annotations

from datetime import UTC, datetime
from fnmatch import fnmatchcase
import json
import os
from pathlib import Path
import re
import tempfile
import threading
import time
from typing import Any, Callable, Mapping

from eva.operations.wall_overlay import (
    dismiss_wall_overlay,
    show_wall_overlay,
    validate_camera_entity_id,
)

_EXT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,58}$")
_ENTITY_PATTERN_RE = re.compile(r"^[a-z0-9_]+\.[a-z0-9_*?]+$")
_CAP_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,62}$")
_DEFAULT_IGNORE_STATES = frozenset({"off", "unavailable", "unknown", ""})
_VALID_TRIGGER_KINDS = frozenset({"ha_state_changed"})
_VALID_ACTION_TYPES = frozenset({"show_wall_overlay", "dismiss_wall_overlay", "capability"})
_MAX_EXTENSIONS = 48
_MAX_ACTIONS_PER_EXT = 4

_STORE_LOCK = threading.Lock()
_COOLDOWN_LOCK = threading.Lock()
_LAST_TRIGGER_MONO: dict[str, float] = {}
_REG_CACHE_LOCK = threading.Lock()
_REG_CACHE: dict[str, tuple[tuple[int, int, int], dict[str, Any]]] = {}


def _utc_now_iso() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _slugify_ext_id(raw: str) -> str:
    clean = re.sub(r"[^a-z0-9_-]+", "_", str(raw or "").strip().lower()).strip("_-")[:58]
    if len(clean) < 2 or not clean[0].isalnum():
        raise ValueError("Ongeldige extensie-ID; gebruik 2-58 tekens (`a-z`, `0-9`, `_`, `-`).")
    return clean


def _atomic_write_private_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    raw = (json.dumps(payload, indent=2, ensure_ascii=False, sort_keys=True, allow_nan=False) + "\n").encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        try: os.chmod(tmp_path, 0o600)
        except OSError: pass
        with os.fdopen(fd, "wb", closefd=True) as fh:
            fh.write(raw); fh.flush()
        os.replace(tmp_path, path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def _read_json_dict(path: Path) -> dict[str, Any] | None:
    if not path.is_file() or path.is_symlink():
        return None
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
        return parsed if isinstance(parsed, dict) else None
    except (OSError, ValueError):
        return None


def validate_trigger(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Validate and normalize an extension trigger specification."""
    if not isinstance(raw, Mapping):
        raise ValueError("Trigger moet een JSON-object zijn.")
    kind = str(raw.get("kind") or "ha_state_changed").strip().lower()
    if kind not in _VALID_TRIGGER_KINDS:
        raise ValueError(f"Onbekend triggertype `{kind}`; ondersteund: `ha_state_changed`.")
    pattern = str(raw.get("entity_id") or "").strip().lower()
    if not _ENTITY_PATTERN_RE.fullmatch(pattern):
        raise ValueError("Ongeldige trigger `entity_id`; verwacht `<domein>.<naam_of_patroon>`.")
    after_dot = pattern.split(".", 1)[1]
    if not re.search(r"[a-z0-9]", after_dot):
        raise ValueError("Te brede wildcard geweigerd; specificeer minimaal één letter of cijfer in de entiteitsnaam.")
    to_state = str(raw.get("to_state") or "").strip()[:64]
    raw_ignore = raw.get("ignore_states")
    if isinstance(raw_ignore, list):
        ignore = sorted({str(x).strip().lower()[:40] for x in raw_ignore[:12]})
    else:
        ignore = sorted(_DEFAULT_IGNORE_STATES)
    try:
        cooldown = int(raw.get("cooldown_seconds", 20))
    except (TypeError, ValueError):
        cooldown = 20
    cooldown = max(5, min(3600, cooldown))
    return {
        "kind": kind,
        "entity_id": pattern,
        "to_state": to_state,
        "ignore_states": ignore,
        "cooldown_seconds": cooldown,
    }


def validate_actions(raw_actions: Any) -> list[dict[str, Any]]:
    """Validate a bounded list of safe building-block actions."""
    if not isinstance(raw_actions, list) or not raw_actions:
        raise ValueError("Geef minimaal 1 geldige actie op in `actions`.")
    if len(raw_actions) > _MAX_ACTIONS_PER_EXT:
        raise ValueError(f"Maximaal {_MAX_ACTIONS_PER_EXT} acties per extensie toegestaan.")
    out: list[dict[str, Any]] = []
    for item in raw_actions:
        if not isinstance(item, Mapping):
            raise ValueError("Elke actie moet een JSON-object zijn.")
        atype = str(item.get("type") or "").strip().lower()
        if atype not in _VALID_ACTION_TYPES:
            raise ValueError(
                f"Onbekend actietype `{atype}`; ondersteund: `show_wall_overlay`, `dismiss_wall_overlay`, `capability`."
            )
        if atype == "show_wall_overlay":
            kind = str(item.get("kind") or "live_camera").strip().lower()
            if kind not in {"live_camera", "notice"}:
                raise ValueError("`show_wall_overlay.kind` moet `live_camera` of `notice` zijn.")
            cam = validate_camera_entity_id(str(item.get("camera_entity_id") or "")) if kind == "live_camera" else ""
            try:
                dur = int(item.get("duration_seconds", 45))
            except (TypeError, ValueError):
                dur = 45
            dur = max(5, min(300, dur))
            out.append({
                "type": "show_wall_overlay",
                "kind": kind,
                "camera_entity_id": cam,
                "title": re.sub(r"\s+", " ", str(item.get("title") or "")).strip()[:96] or "Live camerabeeld",
                "subtitle": re.sub(r"\s+", " ", str(item.get("subtitle") or "")).strip()[:180],
                "duration_seconds": dur,
                "wake_screensaver": bool(item.get("wake_screensaver", True)),
            })
        elif atype == "dismiss_wall_overlay":
            out.append({"type": "dismiss_wall_overlay"})
        elif atype == "capability":
            cid = str(item.get("capability_id") or "").strip().lower()
            if not _CAP_ID_RE.fullmatch(cid):
                raise ValueError("Ongeldige `capability_id`.")
            raw_p = item.get("params")
            params = dict(raw_p) if isinstance(raw_p, Mapping) else {}
            out.append({"type": "capability", "capability_id": cid, "params": params})
    return out


def trigger_matches_event(
    trigger: Mapping[str, Any],
    *,
    entity_id: str,
    old_state: str,
    new_state: str,
) -> bool:
    """Pure deterministic matcher for Home Assistant `state_changed` events."""
    if str(trigger.get("kind") or "") != "ha_state_changed":
        return False
    eid = str(entity_id or "").strip().lower()
    pat = str(trigger.get("entity_id") or "").strip().lower()
    if not eid or not pat or not fnmatchcase(eid, pat):
        return False
    ns = str(new_state or "").strip()
    os_val = str(old_state or "").strip()
    if not ns or ns == os_val:
        return False
    target = str(trigger.get("to_state") or "").strip()
    if target:
        return ns.casefold() == target.casefold()
    raw_ig = trigger.get("ignore_states")
    ignore = {str(x).strip().lower() for x in raw_ig} if isinstance(raw_ig, list) else set(_DEFAULT_IGNORE_STATES)
    return ns.lower() not in ignore


class EvaExtensionManager:
    """Manages persistent Eva extensions under `<runtime_root>/extensions/`."""

    def __init__(
        self,
        runtime_root: Path,
        *,
        capability_runner: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None,
    ) -> None:
        self.runtime_root = Path(runtime_root)
        self.ext_dir = self.runtime_root / "extensions"
        self.registry_file = self.ext_dir / "registry.json"
        self.backups_dir = self.ext_dir / "backups"
        self._capability_runner = capability_runner

    def _load_registry_unlocked(self) -> dict[str, Any]:
        key = str(self.registry_file)
        try:
            st = self.registry_file.stat() if not self.registry_file.is_symlink() else None
        except OSError:
            st = None
        if st is None:
            with _REG_CACHE_LOCK:
                _REG_CACHE.pop(key, None)
            return {"contract": "EvaExtensionRegistry/v1", "updated_at": "", "extensions": {}}
        sig = (st.st_mtime_ns, st.st_ino, st.st_size)
        with _REG_CACHE_LOCK:
            cached = _REG_CACHE.get(key)
            if cached is not None and cached[0] == sig:
                return json.loads(json.dumps(cached[1]))
        doc = _read_json_dict(self.registry_file)
        if not doc or not isinstance(doc.get("extensions"), dict):
            return {"contract": "EvaExtensionRegistry/v1", "updated_at": "", "extensions": {}}
        with _REG_CACHE_LOCK:
            _REG_CACHE[key] = (sig, json.loads(json.dumps(doc)))
        return doc

    def _save_registry_unlocked(self, doc: dict[str, Any]) -> None:
        doc["contract"] = "EvaExtensionRegistry/v1"
        doc["updated_at"] = _utc_now_iso()
        _atomic_write_private_json(self.registry_file, doc)
        with _REG_CACHE_LOCK:
            _REG_CACHE.pop(str(self.registry_file), None)

    def _backup_existing_unlocked(self, ext_id: str, existing: Mapping[str, Any]) -> str:
        bdir = self.backups_dir / ext_id
        bdir.mkdir(mode=0o700, parents=True, exist_ok=True)
        bpath = bdir / f"{time.time_ns()}_{os.getpid()}.json"
        _atomic_write_private_json(bpath, existing)
        for old in sorted(bdir.glob("*.json"))[:-10]:
            old.unlink(missing_ok=True)
        return bpath.name

    def list_extensions(self) -> dict[str, Any]:
        with _STORE_LOCK:
            doc = self._load_registry_unlocked()
        rows = sorted((dict(v) for v in doc["extensions"].values() if isinstance(v, dict)), key=lambda r: str(r.get("extension_id") or ""))
        return {
            "ok": True, "extensions_dir": str(self.ext_dir), "count": len(rows), "extensions": rows,
            "available_building_blocks": {
                "triggers": [{"kind": "ha_state_changed", "description": "Reageert direct (0% idle CPU via HA WebSocket) wanneer een HA-entiteit verandert.", "fields": ["entity_id (exact of glob zoals binary_sensor.*doorbell*)", "to_state ('on' of '' voor event.*)", "cooldown_seconds (5..3600)"]}],
                "actions": [
                    {"type": "show_wall_overlay", "description": "Toont tijdelijk live camerabeeld (MJPEG-videostream, geen foto) of melding op `/wand`, wekt de screensaver en keert automatisch terug.", "fields": ["kind ('live_camera'|'notice')", "camera_entity_id ('camera.<id>')", "title", "subtitle", "duration_seconds (5..300)", "wake_screensaver"]},
                    {"type": "dismiss_wall_overlay", "description": "Sluit een actieve `/wand`-overlay."},
                    {"type": "capability", "description": "Roept een geverifieerde Eva-vaardigheid aan.", "fields": ["capability_id", "params"]},
                ],
            },
        }

    def test_and_activate_extension(
        self,
        *,
        extension_id: str,
        title: str,
        description: str,
        trigger: Mapping[str, Any],
        actions: Any,
        enabled: bool = True,
        sample_entity_id: str = "",
    ) -> dict[str, Any]:
        """Validate, dry-run test (positive + negative), back up, and persist an extension."""
        ext_id = _slugify_ext_id(extension_id)
        clean_title = re.sub(r"\s+", " ", str(title or ext_id)).strip()[:120]
        clean_desc = re.sub(r"\s+", " ", str(description or "")).strip()[:400]
        norm_trigger = validate_trigger(trigger)
        norm_actions = validate_actions(actions)

        # Dry-run verification: synthetic positive event MUST match, negative event MUST NOT match
        probe_entity = str(sample_entity_id or norm_trigger["entity_id"].replace("*", "sample").replace("?", "1")).strip().lower()
        pos_state = norm_trigger["to_state"] or "2026-12-09T12:00:00Z"
        neg_state = "on" if pos_state.casefold() == "off" else "off"
        pos_ok = trigger_matches_event(norm_trigger, entity_id=probe_entity, old_state=neg_state, new_state=pos_state)
        neg_off_ok = not trigger_matches_event(norm_trigger, entity_id=probe_entity, old_state=pos_state, new_state=neg_state)
        neg_other_ok = not trigger_matches_event(norm_trigger, entity_id="sensor.__eva_unrelated_probe__", old_state="0", new_state="1")
        if not (pos_ok and neg_off_ok and neg_other_ok):
            return {
                "ok": False,
                "status": "dry_run_failed",
                "message_nl": "Dry-run test faalde: trigger matcht niet exact zoals verwacht (positieve/negatieve proef).",
                "checks": {"positive_match": pos_ok, "negative_off_ignored": neg_off_ok, "unrelated_ignored": neg_other_ok},
            }

        now_iso = _utc_now_iso()
        with _STORE_LOCK:
            doc = self._load_registry_unlocked()
            exts: dict[str, Any] = doc["extensions"]
            if ext_id not in exts and len(exts) >= _MAX_EXTENSIONS:
                return {"ok": False, "message_nl": f"Maximum aantal extensies ({_MAX_EXTENSIONS}) bereikt."}
            prev = exts.get(ext_id)
            backup_name = self._backup_existing_unlocked(ext_id, prev) if isinstance(prev, dict) else ""
            rec: dict[str, Any] = {
                "contract": "EvaExtension/v1",
                "extension_id": ext_id,
                "title": clean_title,
                "description": clean_desc,
                "enabled": bool(enabled),
                "verified": True,
                "trigger": norm_trigger,
                "actions": norm_actions,
                "created_at": str(prev.get("created_at") or now_iso) if isinstance(prev, dict) else now_iso,
                "updated_at": now_iso,
                "last_triggered_at": str(prev.get("last_triggered_at") or "") if isinstance(prev, dict) else "",
                "trigger_count": int(prev.get("trigger_count") or 0) if isinstance(prev, dict) else 0,
            }
            exts[ext_id] = rec
            self._save_registry_unlocked(doc)

        return {
            "ok": True,
            "status": "activated" if enabled else "saved_paused",
            "extension": rec,
            "backup_created": backup_name,
            "dry_run": {"positive_match": True, "negative_off_ignored": True, "unrelated_ignored": True, "sample_entity_id": probe_entity},
            "message_nl": (
                f"Extensie `{ext_id}` is in dry-run geverifieerd en {'actief opgeslagen' if enabled else 'gepauzeerd opgeslagen'} "
                f"in `{self.ext_dir}` (overleeft updates)."
            ),
        }

    def execute_actions(self, actions: list[dict[str, Any]], *, source: str, event_context: Mapping[str, Any] | None = None) -> list[dict[str, Any]]:
        """Execute validated building-block actions with strict per-action fault isolation."""
        results: list[dict[str, Any]] = []
        for act in actions:
            atype = str(act.get("type") or "")
            try:
                if atype == "show_wall_overlay":
                    res = show_wall_overlay(self.runtime_root, kind=str(act.get("kind") or "live_camera"), title=str(act.get("title") or ""), subtitle=str(act.get("subtitle") or ""), camera_entity_id=str(act.get("camera_entity_id") or ""), duration_seconds=int(act.get("duration_seconds") or 45), source=source, wake_screensaver=bool(act.get("wake_screensaver", True)))
                    results.append({"type": atype, "ok": True, "overlay_id": res["overlay_id"]})
                elif atype == "dismiss_wall_overlay":
                    res = dismiss_wall_overlay(self.runtime_root)
                    results.append({"type": atype, "ok": True, "dismissed": bool(res.get("dismissed"))})
                elif atype == "capability":
                    if self._capability_runner is None:
                        results.append({"type": atype, "ok": False, "error": "capability_runner_unavailable"})
                    else:
                        params = dict(act.get("params") or {})
                        if event_context: params.setdefault("_event", dict(event_context))
                        out = self._capability_runner(str(act.get("capability_id") or ""), params)
                        results.append({"type": atype, "ok": bool(out.get("ok", True)), "result": out})
            except Exception as exc:
                results.append({"type": atype, "ok": False, "error": f"{type(exc).__name__}: {exc}"[:220]})
        return results

    def test_live_now(self, extension_id: str) -> dict[str, Any]:
        ext_id = _slugify_ext_id(extension_id)
        with _STORE_LOCK:
            rec = self._load_registry_unlocked()["extensions"].get(ext_id)
        if not isinstance(rec, dict):
            return {"ok": False, "message_nl": f"Extensie `{ext_id}` niet gevonden."}
        results = self.execute_actions(list(rec.get("actions") or []), source=f"ext_test:{ext_id}")
        all_ok = bool(results) and all(bool(r.get("ok")) for r in results)
        return {"ok": all_ok, "extension_id": ext_id, "results": results, "message_nl": f"Live test voor `{ext_id}` {'geslaagd' if all_ok else 'gedeeltelijk mislukt'}."}

    def set_enabled(self, extension_id: str, *, enabled: bool) -> dict[str, Any]:
        ext_id = _slugify_ext_id(extension_id)
        with _STORE_LOCK:
            doc = self._load_registry_unlocked()
            rec = doc["extensions"].get(ext_id)
            if not isinstance(rec, dict):
                return {"ok": False, "message_nl": f"Extensie `{ext_id}` niet gevonden."}
            self._backup_existing_unlocked(ext_id, rec)
            rec["enabled"] = bool(enabled); rec["updated_at"] = _utc_now_iso()
            self._save_registry_unlocked(doc)
        return {"ok": True, "extension": rec, "message_nl": f"Extensie `{ext_id}` is nu {'actief' if enabled else 'gepauzeerd'}."}

    def delete_extension(self, extension_id: str) -> dict[str, Any]:
        ext_id = _slugify_ext_id(extension_id)
        with _STORE_LOCK:
            doc = self._load_registry_unlocked()
            rec = doc["extensions"].pop(ext_id, None)
            if not isinstance(rec, dict):
                return {"ok": False, "message_nl": f"Extensie `{ext_id}` niet gevonden."}
            backup_name = self._backup_existing_unlocked(ext_id, rec)
            self._save_registry_unlocked(doc)
        return {"ok": True, "deleted": ext_id, "backup_created": backup_name, "message_nl": f"Extensie `{ext_id}` verwijderd (backup `{backup_name}` bewaard voor rollback)."}

    def rollback_extension(self, extension_id: str) -> dict[str, Any]:
        ext_id = _slugify_ext_id(extension_id)
        with _STORE_LOCK:
            bdir = self.backups_dir / ext_id
            backups = sorted(bdir.glob("*.json")) if bdir.is_dir() else []
            if not backups:
                return {"ok": False, "message_nl": f"Geen backup beschikbaar om `{ext_id}` terug te draaien."}
            latest = backups[-1]
            restored = _read_json_dict(latest)
            if not restored:
                return {"ok": False, "message_nl": f"Backup `{latest.name}` voor `{ext_id}` is onleesbaar."}
            try:
                restored["trigger"] = validate_trigger(restored.get("trigger") or {})
                restored["actions"] = validate_actions(restored.get("actions"))
            except ValueError as exc:
                return {"ok": False, "message_nl": f"Backup `{latest.name}` is ongeldig: {exc}"}
            doc = self._load_registry_unlocked()
            if ext_id not in doc["extensions"] and len(doc["extensions"]) >= _MAX_EXTENSIONS:
                return {"ok": False, "message_nl": f"Maximum aantal extensies ({_MAX_EXTENSIONS}) bereikt."}
            restored["extension_id"] = ext_id
            restored["updated_at"] = _utc_now_iso()
            doc["extensions"][ext_id] = restored
            self._save_registry_unlocked(doc)
        return {"ok": True, "extension": restored, "restored_from": latest.name, "message_nl": f"Extensie `{ext_id}` teruggezet vanuit backup `{latest.name}`."}

    def has_matching_extension(self, *, entity_id: str, old_state: str, new_state: str) -> bool:
        with _STORE_LOCK:
            doc = self._load_registry_unlocked()
            exts = list(doc["extensions"].values())
        for v in exts:
            if isinstance(v, dict) and v.get("enabled") and v.get("verified") and isinstance(v.get("trigger"), dict):
                if trigger_matches_event(v["trigger"], entity_id=entity_id, old_state=old_state, new_state=new_state):
                    return True
        return False

    def dispatch_ha_state_change(
        self,
        *,
        entity_id: str,
        old_state: str,
        new_state: str,
        attributes: Mapping[str, Any] | None = None,
        now_mono: float | None = None,
    ) -> list[dict[str, Any]]:
        """Evaluate all enabled & verified extensions for one HA `state_changed` event."""
        with _STORE_LOCK:
            doc = self._load_registry_unlocked()
            candidates = [
                dict(v)
                for v in doc["extensions"].values()
                if isinstance(v, dict) and v.get("enabled") and v.get("verified")
            ]
        if not candidates:
            return []

        now_m = time.monotonic() if now_mono is None else float(now_mono)
        fired: list[dict[str, Any]] = []
        for ext in candidates:
            ext_id = str(ext.get("extension_id") or "")
            trig = ext.get("trigger")
            if not isinstance(trig, dict):
                continue
            if not trigger_matches_event(trig, entity_id=entity_id, old_state=old_state, new_state=new_state):
                continue
            cooldown = max(5, min(3600, int(trig.get("cooldown_seconds") or 20)))
            key = f"{self.runtime_root}:{ext_id}"
            with _COOLDOWN_LOCK:
                last_m = _LAST_TRIGGER_MONO.get(key)
                if last_m is not None and (now_m - last_m) < cooldown:
                    continue
                _LAST_TRIGGER_MONO[key] = now_m

            ctx = {
                "entity_id": entity_id,
                "old_state": old_state,
                "new_state": new_state,
                "friendly_name": str((attributes or {}).get("friendly_name") or ""),
            }
            act_results = self.execute_actions(list(ext.get("actions") or []), source=f"ext:{ext_id}", event_context=ctx)
            fired.append({"extension_id": ext_id, "results": act_results})
            with _STORE_LOCK:
                cur_doc = self._load_registry_unlocked()
                cur_ext = cur_doc["extensions"].get(ext_id)
                if isinstance(cur_ext, dict):
                    cur_ext["last_triggered_at"] = _utc_now_iso()
                    cur_ext["trigger_count"] = int(cur_ext.get("trigger_count") or 0) + 1
                    self._save_registry_unlocked(cur_doc)
        return fired


def dispatch_ha_state_change_to_extensions(runtime_root: Path, *, entity_id: str, old_state: str, new_state: str, attributes: Mapping[str, Any] | None = None) -> list[dict[str, Any]]:
    """Fault-isolated entrypoint called by Eva's HA WebSocket listener."""
    try:
        def _run_cap(cid: str, params: dict[str, Any]) -> dict[str, Any]:
            from eva.operations.mcp_plugins import UniversalIntegrationHub

            return UniversalIntegrationHub(runtime_root).handle_capability_tool({"action": "run", "capability_id": cid, "params_json": json.dumps(params, ensure_ascii=False)})

        return EvaExtensionManager(runtime_root, capability_runner=_run_cap).dispatch_ha_state_change(entity_id=entity_id, old_state=old_state, new_state=new_state, attributes=attributes)
    except Exception:
        return []


__all__ = ["EvaExtensionManager", "dispatch_ha_state_change_to_extensions", "trigger_matches_event", "validate_actions", "validate_trigger"]
