"""Family Board (`EvaFamilyBoard/v1`), Wall Dashboard (`/wand`) & Hermes Working Memory plugins."""

from __future__ import annotations

from pathlib import Path
import re
import secrets
import threading
from typing import Any, Mapping

from eva.operations.hermes_working_memory import HermesWorkingMemoryStore
from eva.operations.mcp_plugins.common import read_private_json, slugify_id, utc_now_iso, write_private_json


class FamilyAndMemoryMixin:
    runtime_root: Path
    mp_dir: Path
    family_board_file: Path
    missions_file: Path
    wall_dashboard: Any
    _lock: threading.Lock
    _sync_unified_skills_index: Any

    def _home_groceries(self) -> tuple[Any, dict[str, Any] | None]:
        from eva.operations.ha_family_groceries import configured_ha_groceries
        from eva.operations.ha_headless_pairing import is_headless_ha_blocked

        source = configured_ha_groceries(self.runtime_root)
        if source is None:
            return None, None
        if is_headless_ha_blocked(self.runtime_root):
            return source, {"groceries": [], "grocery_source": "home_assistant", "grocery_writable": False,
                            "grocery_error": "Boodschappen zijn privé."}
        return source, source.read()

    def get_family_board(self) -> dict[str, Any]:
        _, shared = self._home_groceries()
        local = self._get_local_family_board(include_groceries=shared is None)
        return {**local, **(shared or {})}

    def _remove_legacy_grocery(self, ids: set[str]) -> None:
        from eva.application.holostage import HoloStageManager

        for item in (read_private_json(self.mp_dir / "holostage-state.json", {}).get("shopping_list") or []):
            if isinstance(item, dict) and item.get("item_id") and self._legacy_grocery_id(item) in ids:
                HoloStageManager(self.mp_dir).toggle_or_remove_shopping_item(target=item["item_id"], action="remove")

    @staticmethod
    def _legacy_grocery_id(item: Mapping[str, Any]) -> str:
        return "grc_" + re.sub(r"[^a-z0-9]+", "", str(item.get("item_id") or item.get("label") or "").lower())[:10]

    @staticmethod
    def _mutate_home_groceries(source: Any, board: dict[str, Any], op: str, target: str,
                               *, done: Any = None, label: str = "") -> dict[str, Any]:
        if not board.get("grocery_writable"):
            return {"ok": False, "message_nl": board.get("grocery_error") or "De lijst in Home Assistant is alleen-lezen."}
        items = board["groceries"]
        target_id = ""
        if op == "add":
            if not label:
                return {"ok": False, "message_nl": "Vul een boodschap in."}
            ok = source.write("add_item", item=label)
        elif op == "clear":
            ok = source.write("remove_completed_items")
        else:
            matches = [item for item in items if item["id"] == target or (
                op == "check_by_name" and item["label"].casefold() == target.casefold()
            )]
            if len(matches) != 1:
                return {"ok": False, "message_nl": "Boodschap niet gevonden of niet uniek op de lijst."}
            item = matches[0]
            target_id = item["id"]
            uid = target_id.removeprefix("ha:")
            if op == "remove":
                ok = source.write("remove_item", item=uid)
            else:
                value = True if op == "check_by_name" else (done if isinstance(done, bool) else not item["done"])
                ok = item["done"] == value or source.write("update_item", item=uid,
                                                           status="completed" if value else "needs_action")
        if not ok:
            return {"ok": False, "message_nl": "Home Assistant kon de wijziging niet opslaan."}
        verified = source.read()
        if verified is None or verified.get("grocery_error"):
            return {"ok": False, "message_nl": "Wijziging in Home Assistant niet bevestigd. Controleer de lijst."}
        after = verified["groceries"]
        if op == "add":
            previous_ids = {row["id"] for row in items}
            confirmed = any(row["label"] == label and row["id"] not in previous_ids for row in after)
        elif op == "clear":
            confirmed = not any(row["done"] for row in after)
        elif op == "remove":
            confirmed = not any(row["id"] == target_id for row in after)
        else:
            confirmed = any(row["id"] == target_id and row["done"] == value for row in after)
        if not confirmed:
            return {"ok": False, "message_nl": "Wijziging in Home Assistant niet bevestigd. Controleer de lijst."}
        return {"ok": True, "shared": verified}

    def _get_local_family_board(self, *, include_groceries: bool = True) -> dict[str, Any]:
        raw = read_private_json(self.family_board_file, {"contract": "EvaFamilyBoard/v1", "groceries": [], "focus_items": [], "pinned_note": {"text": "Eva bewaakt jullie weekritme.", "for_whom": "Gezin", "updated_at": ""}})
        groceries: list[dict[str, Any]] = []
        if include_groceries:
            groceries = [dict(x) for x in (raw.get("groceries") or []) if isinstance(x, dict) and x.get("label")][:36]
            seen = {str(g.get("label") or "").strip().casefold() for g in groceries}
            for hs_item in (read_private_json(self.mp_dir / "holostage-state.json", {}).get("shopping_list") or []):
                if isinstance(hs_item, dict) and str(hs_item.get("label") or "").strip() and str(hs_item["label"]).strip().casefold() not in seen:
                    lbl = str(hs_item["label"]).strip()
                    seen.add(lbl.casefold())
                    groceries.append({"id": self._legacy_grocery_id(hs_item), "label": lbl, "detail": str(hs_item.get("quantity") or ""), "for_whom": str(hs_item.get("added_by") or "Gezin")[:40], "done": bool(hs_item.get("checked", False)), "updated_at": str(hs_item.get("updated_at") or "")})
        raw_pin = raw.get("pinned_note")
        pinned: dict[str, Any] = dict(raw_pin) if isinstance(raw_pin, dict) else {}
        return {"contract": "EvaFamilyBoard/v1", "groceries": groceries[:36], "focus_items": [dict(x) for x in (raw.get("focus_items") or []) if isinstance(x, dict) and x.get("label")][:24], "pinned_note": {"text": str(pinned.get("text") or ""), "for_whom": str(pinned.get("for_whom") or "Gezin"), "updated_at": str(pinned.get("updated_at") or "")}}

    def handle_family_board_tool(self, args: Mapping[str, Any]) -> dict[str, Any]:
        actie = str(args.get("actie") or "overzicht").strip().lower()
        tekst = re.sub(r"\s+", " ", str(args.get("tekst") or "")).strip()[:220]
        voor_wie = str(args.get("voor_wie") or "Gezin").strip()[:40] or "Gezin"
        detail, now_iso = re.sub(r"\s+", " ", str(args.get("detail") or "")).strip()[:140], utc_now_iso()
        if actie == "overzicht":
            return {"ok": True, "gezinsbord": self.get_family_board()}
        if actie in {"boodschap_toevoegen", "boodschap_afvinken"}:
            source, shared = self._home_groceries()
            if shared is not None:
                op = "add" if actie == "boodschap_toevoegen" else "check_by_name"
                result = self._mutate_home_groceries(source, shared, op, tekst, label=tekst)
                if not result["ok"]:
                    return result
                return {"ok": True, "actie": actie, "verified_by": "home_assistant_readback",
                        "gezinsbord": {**self._get_local_family_board(include_groceries=False), **result["shared"]}}
        with self._lock:
            board = self._get_local_family_board()
            groceries, focus, pinned = list(board["groceries"]), list(board["focus_items"]), dict(board["pinned_note"])
            norm = tekst.casefold()
            if actie == "boodschap_toevoegen" and tekst:
                ex = next((g for g in groceries if str(g.get("label") or "").casefold() == norm), None)
                if ex:
                    ex.update({"done": False, "for_whom": voor_wie, "updated_at": now_iso, **({"detail": detail} if detail else {})})
                else:
                    groceries.insert(0, {"id": "grc_" + secrets.token_hex(4), "label": tekst, "detail": detail, "for_whom": voor_wie, "done": False, "updated_at": now_iso})
            elif actie == "boodschap_afvinken" and tekst:
                for g in groceries:
                    if g.get("id") == tekst or norm in str(g.get("label") or "").casefold():
                        g["done"], g["updated_at"] = True, now_iso
                        break
            elif actie == "focus_toevoegen" and tekst:
                focus.insert(0, {"id": "foc_" + secrets.token_hex(4), "label": tekst, "detail": detail, "for_whom": voor_wie, "done": False, "updated_at": now_iso})
            elif actie == "focus_afvinken" and tekst:
                for f in focus:
                    if f.get("id") == tekst or norm in str(f.get("label") or "").casefold():
                        f["done"], f["updated_at"] = True, now_iso
                        break
            elif actie == "gezinsnotitie":
                pinned = {"text": tekst, "for_whom": voor_wie, "updated_at": now_iso}
            saved = {"contract": "EvaFamilyBoard/v1", "groceries": groceries[:36], "focus_items": focus[:24], "pinned_note": pinned}
            write_private_json(self.family_board_file, saved)
        return {"ok": True, "actie": actie, "gezinsbord": saved}

    def mutate_family_board_ui(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        op, item_id = str(payload.get("op") or "").strip().lower(), str(payload.get("id") or "").strip()
        shared = None
        if op in {"toggle_grocery", "remove_grocery", "clear_done"}:
            source, shared = self._home_groceries()
            actions = {"toggle_grocery": "toggle", "remove_grocery": "remove", "clear_done": "clear"}
            if shared is not None:
                result = self._mutate_home_groceries(source, shared, actions[op], item_id, done=payload.get("done"))
                if op != "clear_done" or not result["ok"]:
                    return {"ok": True, "gezinsbord": {**self._get_local_family_board(), **result["shared"]}} if result["ok"] else result
                shared = result["shared"]
            elif item_id.startswith("ha:"):
                return {"ok": False, "message_nl": "De lijst is gewijzigd. Open de boodschappenlijst opnieuw."}
        if op in {"toggle_grocery", "remove_grocery", "toggle_focus", "remove_focus", "clear_done"}:
            with self._lock:
                b = self._get_local_family_board()
                gr, fc = list(b["groceries"]), list(b["focus_items"])
                if op in {"toggle_grocery", "remove_grocery"} and not any(g.get("id") == item_id for g in gr):
                    return {"ok": False, "message_nl": "Boodschap niet gevonden op de lijst."}
                if op == "toggle_grocery":
                    for g in gr:
                        if g.get("id") == item_id:
                            done = payload.get("done")
                            g["done"] = done if isinstance(done, bool) else not bool(g.get("done", False))
                elif op == "remove_grocery":
                    self._remove_legacy_grocery({item_id})
                    gr = [g for g in gr if g.get("id") != item_id]
                elif op == "toggle_focus":
                    for f in fc:
                        if f.get("id") == item_id:
                            f["done"] = not bool(f.get("done", False))
                elif op == "remove_focus":
                    fc = [f for f in fc if f.get("id") != item_id]
                elif op == "clear_done":
                    if shared is None:
                        self._remove_legacy_grocery({g["id"] for g in gr if g.get("done") and g.get("id")})
                        gr = [g for g in gr if not g.get("done")]
                    fc = [f for f in fc if not f.get("done")]
                saved = {"contract": "EvaFamilyBoard/v1", "groceries": gr[:36], "focus_items": fc[:24], "pinned_note": b["pinned_note"]}
                write_private_json(self.family_board_file, saved)
            return {"ok": True, "gezinsbord": {**saved, **(shared or {})}}
        kind = str(payload.get("kind") or "grocery").strip().lower()
        return self.handle_family_board_tool({"actie": "gezinsnotitie" if kind == "note" else ("focus_toevoegen" if kind == "focus" else "boodschap_toevoegen"), "tekst": str(payload.get("text") or ""), "voor_wie": str(payload.get("for_whom") or "Gezin"), "detail": str(payload.get("detail") or "")})

    def handle_wall_dashboard_tool(self, args: Mapping[str, Any]) -> dict[str, Any]:
        mapped = dict(args)
        actie = str(mapped.get("actie") or "").strip().lower()
        if actie in ("play", "play_muted", "playback"):
            from eva.operations.wall_playback import playback
            return playback(self, actie, str(mapped.get("entity_id") or ""), title=str(mapped.get("titel") or "").strip(), public_review=mapped.get("public_review"))
        if actie == "toon_live_camera":
            from eva.operations.wall_overlay import camera_result, show_wall_overlay
            try:
                ov = show_wall_overlay(
                    self.runtime_root,
                    kind="live_camera",
                    title=str(mapped.get("titel") or "Live camerabeeld"),
                    subtitle=str(mapped.get("naam") or ""),
                    camera_entity_id=str(mapped.get("entity_id") or ""),
                    duration_seconds=int(mapped.get("duur_seconden") or 45),
                    source="beheer_wandscherm",
                )
                return camera_result(self.runtime_root, ov)
            except (ValueError, TypeError) as exc:
                return {"ok": False, "message_nl": str(exc)}
        if actie == "sluit_overlay":
            from eva.operations.wall_overlay import dismiss_wall_overlay

            res = dismiss_wall_overlay(self.runtime_root)
            return {**res, "message_nl": "De tijdelijke overlay op `/wand` is gesloten."}
        if mapped.get("entity_id") and not mapped.get("agenda_entity") and actie == "beheer_gezinslid":
            mapped["agenda_entity"] = mapped["entity_id"]
        return self.wall_dashboard.handle_mcp_tool(mapped)

    def handle_hermes_memory_and_skills_tool(self, arguments: Mapping[str, Any]) -> dict[str, Any]:
        store = HermesWorkingMemoryStore(self.mp_dir)
        actie = str(arguments.get("actie") or "lees_werkgeheugen").strip()
        operatie = str(arguments.get("operatie") or "voeg_toe_of_werk_bij").strip()
        p_key = str(arguments.get("persoon_sleutel") or "owner").strip() or "owner"
        doel_id, titel = str(arguments.get("doel_of_skill_id") or "").strip(), str(arguments.get("titel") or "").strip()
        zoek_v, inhoud = str(arguments.get("zoek_of_vervang_tekst") or "").strip(), str(arguments.get("inhoud_of_stappenplan") or "").strip()
        if actie == "lees_werkgeheugen":
            return store.status_snapshot(person_key=p_key if p_key != "*" else None)
        if actie == "werk_omgeving_en_klussen_bij":
            return store.update_environment_card(operation=operatie, entry_text=inhoud or titel, match_or_replace=zoek_v or doel_id)
        if actie == "werk_persoonsvoorkeur_bij":
            return store.update_person_card(person_key=p_key, operation=operatie, entry_text=inhoud or titel, match_or_replace=zoek_v or doel_id)
        if actie == "bewaar_skill":
            res = store.save_skill(skill_id=doel_id, title=titel or doel_id, triggers=str(arguments.get("triggers_komma") or "").strip(), summary=zoek_v or titel or doel_id, content_md=inhoud)
            if res.get("ok"):
                self._sync_unified_skills_index()
            return res
        if actie == "laad_skill":
            return store.load_skill(doel_id or titel or zoek_v or inhoud)
        if actie == "verwijder_skill":
            res = store.delete_skill(doel_id or titel)
            if res.get("ok"):
                self._sync_unified_skills_index()
            return res
        if actie == "slaap_consolidatie_en_fase5b":
            from eva.operations.sleep_time_consolidation import SleepTimeConsolidator
            c = SleepTimeConsolidator(self.runtime_root)
            return c.status() if doel_id.lower() in {"status", "alleen_status", "read"} else c.run_consolidation(manual=True)
        return {"ok": False, "message_nl": f"Onbekende actie '{actie}'."}


    def get_autonomous_state(self) -> dict[str, Any]:
        raw = read_private_json(self.missions_file, {"contract": "EvaAutonomousMissions/v1", "missions": [], "thoughts": [], "last_auto_cycle_at": ""})
        return {"contract": "EvaAutonomousMissions/v1", "missions": [dict(m) for m in (raw.get("missions") or []) if isinstance(m, dict) and m.get("missie_id")][:12], "thoughts": [dict(t) for t in (raw.get("thoughts") or []) if isinstance(t, dict) and t.get("tekst")][:12], "last_auto_cycle_at": str(raw.get("last_auto_cycle_at") or "")}

    def handle_missions_tool(self, args: Mapping[str, Any]) -> dict[str, Any]:
        actie = str(args.get("actie") or "overzicht").strip().lower()
        if actie == "overzicht":
            return {"ok": True, **self.get_autonomous_state()}
        mid = slugify_id(str(args.get("missie_id") or args.get("titel") or "missie"), fallback="missie")[:60]
        titel = re.sub(r"\s+", " ", str(args.get("titel") or mid)).strip()[:120]
        inzicht = re.sub(r"\s+", " ", str(args.get("volgende_stap_of_inzicht") or "")).strip()[:600]
        c_slug, now_iso = re.sub(r"[^a-z0-9-]+", "-", str(args.get("creatie_slug") or "").strip().lower()).strip("-")[:60], utc_now_iso()
        with self._lock:
            cur = self.get_autonomous_state()
            missions, thoughts = list(cur["missions"]), list(cur["thoughts"])
            if actie in {"start_missie", "update_voortgang", "rond_af"}:
                st_v = "afgerond" if actie == "rond_af" else "actief"
                ex = next((m for m in missions if m.get("missie_id") == mid), None)
                if ex:
                    ex.update({"status": st_v, "updated_at": now_iso, **({"titel": titel} if titel else {}), **({"volgende_stap_of_inzicht": inzicht} if inzicht else {}), **({"creatie_slug": c_slug} if c_slug else {})})
                else:
                    missions.insert(0, {"missie_id": mid, "titel": titel, "status": st_v, "volgende_stap_of_inzicht": inzicht, "creatie_slug": c_slug, "updated_at": now_iso})
            if inzicht or (actie == "log_eigen_gedachte" and titel):
                thoughts.insert(0, {"id": "th_" + secrets.token_hex(4), "titel": titel, "tekst": inzicht or titel, "creatie_slug": c_slug, "created_at": now_iso})
            saved = {"contract": "EvaAutonomousMissions/v1", "missions": missions[:12], "thoughts": thoughts[:12], "last_auto_cycle_at": cur["last_auto_cycle_at"]}
            write_private_json(self.missions_file, saved)
        return {"ok": True, "actie": actie, **saved}

    def record_autonomous_cycle_completion(self, *, fallback_thought: str = "", latest_creation_slug: str = "") -> dict[str, Any]:
        now_iso = utc_now_iso()
        with self._lock:
            cur = self.get_autonomous_state()
            thoughts = list(cur["thoughts"])
            clean_fb = re.sub(r"\s+", " ", (fallback_thought or "").strip())[:520]
            if clean_fb and (not thoughts or thoughts[0].get("tekst") != clean_fb):
                thoughts.insert(0, {"id": "th_" + secrets.token_hex(4), "titel": "Autonome reflectie & actie", "tekst": clean_fb, "creatie_slug": latest_creation_slug, "created_at": now_iso})
            saved = {"contract": "EvaAutonomousMissions/v1", "missions": cur["missions"][:12], "thoughts": thoughts[:12], "last_auto_cycle_at": now_iso}
            write_private_json(self.missions_file, saved)
        return saved
