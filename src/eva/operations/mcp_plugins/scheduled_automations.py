"""Recurring daily & interval automations (`EvaScheduledAutomations/v1`) for `UniversalIntegrationHub`."""

from __future__ import annotations

from datetime import UTC, datetime
import json
from pathlib import Path
import re
import threading
from typing import Any, Mapping
from zoneinfo import ZoneInfo

from eva.operations.mcp_plugins.common import read_private_json, slugify_id, utc_now_iso, write_private_json

_TIME_RE = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")


class ScheduledAutomationsMixin:
    runtime_root: Path
    automations_file: Path
    _lock: threading.Lock
    handle_capability_tool: Any
    handle_engineering_tool: Any
    start_task_entry: Any
    finish_task_entry: Any

    def _load_automations_unlocked(self) -> list[dict[str, Any]]:
        raw = read_private_json(self.automations_file, {"contract": "EvaScheduledAutomations/v1", "automations": []})
        rows = raw.get("automations") if isinstance(raw, dict) else []
        return [dict(r) for r in (rows if isinstance(rows, list) else []) if isinstance(r, dict) and r.get("automation_id")][:24]

    def _save_automations_unlocked(self, items: list[dict[str, Any]]) -> None:
        write_private_json(
            self.automations_file,
            {"contract": "EvaScheduledAutomations/v1", "updated_at": utc_now_iso(), "automations": items[:24]},
        )

    def list_scheduled_automations(self) -> list[dict[str, Any]]:
        with self._lock:
            return self._load_automations_unlocked()

    @staticmethod
    def _parse_daily_times(raw: str) -> list[str]:
        out: list[str] = []
        for piece in re.split(r"[\s,;]+", str(raw or "").strip()):
            m = _TIME_RE.match(piece.strip())
            if m:
                t = f"{int(m.group(1)):02d}:{int(m.group(2)):02d}"
                if t not in out:
                    out.append(t)
        return sorted(out)[:6]

    def _execute_automation_item(self, item: Mapping[str, Any]) -> dict[str, Any]:
        aid = str(item.get("automation_id") or "auto")
        titel = str(item.get("titel") or aid)
        soort = str(item.get("soort") or "capability").strip().lower()
        doel = str(item.get("doel") or "").strip()
        params_json = str(item.get("params_json") or "{}").strip() or "{}"
        tid = self.start_task_entry(prompt=f"⏰ {titel}", channel="⏰ Dagelijkse automatisering")
        try:
            from eva.operations.personal_briefing_daemon import (
                PersonalBriefingService,
                deliver_scheduled_automation_outcome,
            )

            if soort in {"weer", "eerste_afspraak_route", "dagoverzicht", "weekoverzicht"}:
                res = PersonalBriefingService(self.runtime_root, hub=self).build_and_deliver_briefing(
                    kind=soort,
                    target_person=doel,
                    deliver_telegram=True,
                )
            elif soort == "commando":
                res = self.handle_engineering_tool(
                    {"actie": "draai_systeem_commando", "code_of_commando": doel, "titel": titel}
                )
            else:
                try:
                    p_obj = json.loads(params_json)
                except ValueError:
                    p_obj = {}
                    params_json = "{}"
                res = self.handle_capability_tool(
                    {"action": "run", "capability_id": doel, "params_json": params_json}
                )
                _ = p_obj
            ok = bool(isinstance(res, dict) and res.get("ok", False))
            stdout_tail = ""
            if isinstance(res, dict) and isinstance(res.get("stdout"), str) and res["stdout"].strip():
                stdout_tail = res["stdout"].strip().splitlines()[-1].strip()
            summary = str(
                stdout_tail
                or (
                    (res.get("summary_nl") or res.get("message_nl") or ("Uitgevoerd" if ok else "Mislukt"))
                    if isinstance(res, dict)
                    else "Uitgevoerd"
                )
            ).strip()[:220]
            if ok and soort not in {"weer", "eerste_afspraak_route", "dagoverzicht", "weekoverzicht"}:
                deliver_scheduled_automation_outcome(
                    self.runtime_root,
                    titel=titel,
                    summary_nl=summary,
                    deliver_telegram=bool(item.get("deliver_telegram", True)),
                    is_interval=int(item.get("interval_minuten") or 0) > 0,
                    explicit_daily=bool(item.get("dagelijks_om")),
                )
            self.finish_task_entry(tid, status="completed" if ok else "failed", outcome=summary)
            return {"ok": ok, "summary_nl": summary, "result": res}
        except Exception as exc:
            err = f"Fout bij automatisering '{titel}': {exc}"[:220]
            self.finish_task_entry(tid, status="failed", outcome=err)
            return {"ok": False, "summary_nl": err}

    def handle_scheduled_automations_tool(self, args: Mapping[str, Any]) -> dict[str, Any]:
        actie = str(args.get("actie") or "overzicht").strip().lower()
        if actie == "overzicht":
            items = self.list_scheduled_automations()
            return {"ok": True, "aantal": len(items), "automations": items, "summary_nl": f"{len(items)} geplande automatisering(en)."}

        if actie in {"stuur_persoonlijke_briefing", "stel_briefing_voorkeur_in"}:
            from eva.operations.personal_briefing_daemon import handle_personal_briefing_mcp_action

            return handle_personal_briefing_mcp_action(self.runtime_root, self, args)

        aid = slugify_id(str(args.get("automation_id") or args.get("titel") or args.get("doel") or "automatisering"), fallback="auto")[:48]
        if actie in {"verwijder", "pauzeer", "hervat"}:
            with self._lock:
                items = self._load_automations_unlocked()
                if actie == "verwijder":
                    kept = [i for i in items if i.get("automation_id") != aid]
                    if len(kept) == len(items):
                        return {"ok": False, "message_nl": f"Automatisering '{aid}' niet gevonden."}
                    self._save_automations_unlocked(kept)
                    return {"ok": True, "automation_id": aid, "automations": kept, "summary_nl": f"Automatisering '{aid}' verwijderd."}
                hit = next((i for i in items if i.get("automation_id") == aid), None)
                if hit is None:
                    return {"ok": False, "message_nl": f"Automatisering '{aid}' niet gevonden."}
                hit["enabled"] = actie == "hervat"
                hit["updated_at"] = utc_now_iso()
                self._save_automations_unlocked(items)
                return {"ok": True, "automation": hit, "summary_nl": f"Automatisering '{aid}' {'hervat' if hit['enabled'] else 'gepauzeerd'}."}

        if actie == "nu_uitvoeren":
            with self._lock:
                items = self._load_automations_unlocked()
                hit = next((i for i in items if i.get("automation_id") == aid), None)
            if hit is None:
                return {"ok": False, "message_nl": f"Automatisering '{aid}' niet gevonden."}
            run_res = self._execute_automation_item(hit)
            now_iso = utc_now_iso()
            with self._lock:
                items = self._load_automations_unlocked()
                for it in items:
                    if it.get("automation_id") == aid:
                        it["last_run_at"] = now_iso
                        it["last_ok"] = bool(run_res.get("ok"))
                        it["last_summary"] = str(run_res.get("summary_nl") or "")[:200]
                        break
                self._save_automations_unlocked(items)
            return {"ok": bool(run_res.get("ok")), "automation_id": aid, "summary_nl": run_res.get("summary_nl", "")}

        if actie == "plan":
            titel = re.sub(r"\s+", " ", str(args.get("titel") or aid)).strip()[:120]
            soort = str(args.get("soort") or "capability").strip().lower()
            if soort not in {"capability", "commando", "weer", "eerste_afspraak_route", "dagoverzicht", "weekoverzicht"}:
                soort = "capability"
            doel = str(args.get("doel") or "").strip()[:1000]
            if not doel and soort in {"capability", "commando"}:
                return {"ok": False, "message_nl": "Geef een `doel` (skill-id of commando) op."}
            dagelijks_om = self._parse_daily_times(str(args.get("dagelijks_om") or ""))
            interval_raw = int(args.get("interval_minuten") or 0)
            interval_min = max(5, min(1440, interval_raw)) if interval_raw > 0 else 0
            if not dagelijks_om and interval_min <= 0:
                dagelijks_om = ["07:30", "17:00"]
            params_json = str(args.get("params_json") or "{}").strip()[:2000] or "{}"
            now_iso = utc_now_iso()
            rec = {
                "automation_id": aid,
                "titel": titel,
                "soort": soort,
                "doel": doel,
                "params_json": params_json,
                "dagelijks_om": dagelijks_om,
                "interval_minuten": interval_min,
                "enabled": True,
                "last_run_at": "",
                "last_run_slot": "",
                "last_ok": None,
                "last_summary": "",
                "updated_at": now_iso,
            }
            with self._lock:
                items = [i for i in self._load_automations_unlocked() if i.get("automation_id") != aid]
                items.insert(0, rec)
                self._save_automations_unlocked(items)
            sched_txt = ", ".join(dagelijks_om) if dagelijks_om else f"elke {interval_min} min"
            return {"ok": True, "automation": rec, "summary_nl": f"Automatisering '{titel}' ingepland ({sched_txt})."}

        return {"ok": False, "message_nl": f"Onbekende actie: {actie}"}

    def run_due_scheduled_automations(self, *, tz_name: str = "Europe/Amsterdam") -> list[dict[str, Any]]:
        """Execute any due scheduled daily/interval automations deterministically (0 LLM tokens)."""
        now_utc = datetime.now(UTC)
        try:
            now_local = now_utc.astimezone(ZoneInfo(tz_name))
        except Exception:
            now_local = now_utc
        cur_hhmm = now_local.strftime("%H:%M")
        cur_day_slot = f"{now_local.strftime('%Y-%m-%d')}T{cur_hhmm}"

        due: list[tuple[dict[str, Any], str]] = []
        with self._lock:
            items = self._load_automations_unlocked()
            for item in items:
                if not item.get("enabled", True):
                    continue
                times = item.get("dagelijks_om") or []
                if cur_hhmm in times and item.get("last_run_slot") != cur_day_slot:
                    due.append((dict(item), cur_day_slot))
                    continue
                interval_min = int(item.get("interval_minuten") or 0)
                if interval_min >= 5:
                    last_raw = str(item.get("last_run_at") or "").strip()
                    if not last_raw:
                        due.append((dict(item), cur_day_slot))
                    else:
                        try:
                            prev = datetime.fromisoformat(last_raw.replace("Z", "+00:00"))
                            if (now_utc - prev).total_seconds() >= interval_min * 60:
                                due.append((dict(item), cur_day_slot))
                        except ValueError:
                            due.append((dict(item), cur_day_slot))

        ran: list[dict[str, Any]] = []
        for item, slot in due[:4]:
            aid = str(item["automation_id"])
            res = self._execute_automation_item(item)
            now_iso = utc_now_iso()
            with self._lock:
                items = self._load_automations_unlocked()
                for it in items:
                    if it.get("automation_id") == aid:
                        it["last_run_at"] = now_iso
                        it["last_run_slot"] = slot
                        it["last_ok"] = bool(res.get("ok"))
                        it["last_summary"] = str(res.get("summary_nl") or "")[:200]
                        break
                self._save_automations_unlocked(items)
            ran.append({"automation_id": aid, "ok": bool(res.get("ok")), "summary_nl": res.get("summary_nl", "")})

        try:
            from eva.operations.personal_briefing_daemon import PersonalBriefingService

            for b_item in PersonalBriefingService(self.runtime_root, hub=self).run_due_checks(tz_name=tz_name):
                ran.append({"automation_id": f"briefing:{b_item.get('member_id')}", "ok": True, "summary_nl": str(b_item.get("kind") or "briefing")})
        except Exception:
            pass
        return ran
