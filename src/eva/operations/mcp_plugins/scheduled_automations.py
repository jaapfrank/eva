"""Recurring daily & interval automations (`EvaScheduledAutomations/v1`) for `UniversalIntegrationHub`."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
import json
from pathlib import Path
import re
import threading
from typing import Any, Mapping
from uuid import uuid4
from zoneinfo import ZoneInfo

from eva.operations.mcp_plugins.common import slugify_id, utc_now_iso, write_private_json
from eva.operations.mcp_plugins.scheduled_automation_store import (
    ExecutionUnavailable, InvalidScheduleStore, execution_lock, load_schedules, update_plan,
)
from eva.operations.task_ledger_lock import task_ledger_mutation

_TIME_RE = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")


def _instant(value: Any) -> datetime | None:
    try:
        dt = datetime.fromisoformat(str(value))
        return dt.astimezone(UTC) if dt.tzinfo else None
    except (ValueError, OverflowError):
        return None


def _due_slot(item, now, slots):
    """Collapse recent missed times to one run. Never backfill before planning or resuming."""
    if not item.get("enabled", True):
        return None
    times = item.get("dagelijks_om") or ()
    updated = _instant(item.get("updated_at"))
    previous = str(item.get("last_run_slot") or "")
    for instant, local in slots:
        if updated and instant < updated.replace(second=0, microsecond=0):
            break
        if local[-5:] in times and local > previous:
            return local
    try:
        interval = int(item.get("interval_minuten") or 0)
    except (TypeError, ValueError, OverflowError):
        return None
    if interval >= 5:
        last = _instant(item.get("last_run_at"))
        if last is None or (now - last).total_seconds() >= interval * 60:
            return slots[0][1]
    return None


class ScheduledAutomationsMixin:
    runtime_root: Path
    automations_file: Path
    _lock: threading.Lock
    handle_capability_tool: Any
    handle_engineering_tool: Any
    start_task_entry: Any
    finish_task_entry: Any

    def _load_automations_unlocked(self) -> list[dict[str, Any]]:
        return load_schedules(self.automations_file)

    def _save_automations_unlocked(self, items: list[dict[str, Any]]) -> None:
        write_private_json(
            self.automations_file,
            {"contract": "EvaScheduledAutomations/v1", "updated_at": utc_now_iso(), "automations": items[:24]},
        )

    def list_scheduled_automations(self, *, strict=False) -> list[dict[str, Any]]:
        with self._lock, task_ledger_mutation(self.automations_file):
            try:
                return self._load_automations_unlocked()
            except InvalidScheduleStore:
                if strict:
                    raise
                # A damaged ledger must not disable the dashboard or private briefings.
                return []

    @staticmethod
    def _parse_daily_times(raw: str) -> list[str]:
        out: list[str] = []
        for piece in re.split(r"[\s,;]+", str(raw or "").strip()):
            if not piece:
                continue
            m = _TIME_RE.fullmatch(piece)
            if not m:
                return []
            t = f"{int(m.group(1)):02d}:{int(m.group(2)):02d}"
            if t not in out:
                out.append(t)
        return sorted(out) if len(out) <= 6 else []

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
        try:
            return self._handle_schedule(args)
        except InvalidScheduleStore as exc:
            return {"ok": False, "message_nl": str(exc)}

    def _handle_schedule(self, args):
        actie = str(args.get("actie") or "overzicht").strip().lower()
        if actie == "overzicht":
            items = self.list_scheduled_automations(strict=True)
            return {"ok": True, "aantal": len(items), "automations": items, "summary_nl": f"{len(items)} geplande automatisering(en)."}

        if actie in {"stuur_persoonlijke_briefing", "stel_briefing_voorkeur_in"}:
            from eva.operations.personal_briefing_daemon import handle_personal_briefing_mcp_action

            return handle_personal_briefing_mcp_action(self.runtime_root, self, args)

        aid = slugify_id(str(args.get("automation_id") or args.get("titel") or args.get("doel") or "automatisering"), fallback="auto")[:48]
        if actie in {"verwijder", "pauzeer", "hervat"}:
            with self._lock, task_ledger_mutation(self.automations_file):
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
            return self._run_automation(aid) or {"ok": False, "message_nl": f"Automatisering '{aid}' niet gevonden."}

        if actie == "plan":
            titel = re.sub(r"\s+", " ", str(args.get("titel") or aid)).strip()[:120]
            soort = str(args.get("soort") or "capability").strip().lower()
            if soort not in {"capability", "commando", "weer", "eerste_afspraak_route", "dagoverzicht", "weekoverzicht"}:
                soort = "capability"
            doel = str(args.get("doel") or "").strip()[:1000]
            if not doel and soort in {"capability", "commando"}:
                return {"ok": False, "message_nl": "Geef een `doel` (skill-id of commando) op."}
            raw_times = str(args.get("dagelijks_om") or "").strip()
            dagelijks_om = self._parse_daily_times(raw_times)
            if raw_times and not dagelijks_om:
                return {"ok": False, "message_nl": "Geef maximaal zes geldige tijden op, bijvoorbeeld 07:30, 17:00."}
            interval_raw = int(args.get("interval_minuten") or 0)
            interval_min = max(5, min(1440, interval_raw)) if interval_raw > 0 else 0
            if not dagelijks_om and interval_min <= 0:
                dagelijks_om = ["07:30", "17:00"]
            params_json = str(args.get("params_json") or "{}").strip()[:2000] or "{}"
            rec = {
                "automation_id": aid,
                "titel": titel,
                "soort": soort,
                "doel": doel,
                "params_json": params_json,
                "dagelijks_om": dagelijks_om,
                "interval_minuten": interval_min,
            }
            with self._lock, task_ledger_mutation(self.automations_file):
                items = self._load_automations_unlocked()
                unchanged = update_plan(items, rec)
                if unchanged is not None:
                    return {"ok": True, "automation": unchanged, "summary_nl": f"Automatisering '{titel}' is ongewijzigd."}
                rec["updated_at"] = utc_now_iso()
                self._save_automations_unlocked(items)
            if not rec["enabled"]:
                return {"ok": True, "automation": rec, "summary_nl": f"Automatisering '{titel}' gewijzigd en nog gepauzeerd."}
            sched_txt = ", ".join(dagelijks_om) if dagelijks_om else f"elke {interval_min} min"
            return {"ok": True, "automation": rec, "summary_nl": f"Automatisering '{titel}' ingepland ({sched_txt})."}

        return {"ok": False, "message_nl": f"Onbekende actie: {actie}"}

    def _run_automation(self, aid, *, expected=None, slot=None):
        try:
            with execution_lock(self.automations_file, aid):
                return self._run_exclusive(aid, expected, slot)
        except ExecutionUnavailable as exc:
            return None if expected is not None else {"ok": False, "message_nl": str(exc)}

    def _run_exclusive(self, aid, expected, slot):
        # The heartbeat and wizard each construct independent hubs. Persist the
        # slot before any external effect, then release only the ledger lock.
        token = uuid4().hex
        with self._lock, task_ledger_mutation(self.automations_file):
            items = self._load_automations_unlocked()
            hit = next((i for i in items if i["automation_id"] == aid), None)
            if hit is None or (expected is not None and hit != expected):
                return None
            if slot is not None:
                hit["last_run_slot"] = max(slot, str(hit.get("last_run_slot") or ""))
            hit.update(run_id=token, last_run_at=utc_now_iso(), last_ok=None,
                       last_summary="Uitvoering gestart, resultaat nog niet bevestigd.")
            self._save_automations_unlocked(items)

        result = self._execute_automation_item(hit)
        ok, summary = bool(result.get("ok")), str(result.get("summary_nl") or "")
        with self._lock, task_ledger_mutation(self.automations_file):
            items = self._load_automations_unlocked()
            for item in items:
                if item["automation_id"] == aid and item.get("run_id") == token:
                    del item["run_id"]
                    item.update(last_run_at=utc_now_iso(), last_ok=ok, last_summary=summary[:200])
                    self._save_automations_unlocked(items)
                    break
        return {"automation_id": aid, "ok": ok, "summary_nl": summary}

    def run_due_scheduled_automations(self, *, tz_name: str = "Europe/Amsterdam") -> list[dict[str, Any]]:
        """Run at most four scheduled actions per heartbeat, without model calls."""
        now = datetime.fromisoformat(utc_now_iso())
        try:
            zone = ZoneInfo(tz_name)
        except (ValueError, KeyError):
            zone = UTC
        # 24 actions / four per minute, with one tick of scheduling slack.
        # Walk real UTC minutes to skip nonexistent local times during DST.
        minutes = (now.replace(second=0) - timedelta(minutes=n) for n in range(7))
        slots = [(at, at.astimezone(zone).strftime("%Y-%m-%dT%H:%M")) for at in minutes]
        ran: list[dict[str, Any]] = []
        for item in self.list_scheduled_automations():
            slot = _due_slot(item, now, slots)
            if slot is not None:
                result = self._run_automation(item["automation_id"], expected=item, slot=slot)
                if result is not None:
                    ran.append(result)
                    if len(ran) == 4:
                        break

        try:
            from eva.operations.personal_briefing_daemon import PersonalBriefingService

            for b_item in PersonalBriefingService(self.runtime_root, hub=self).run_due_checks(tz_name=tz_name):
                ran.append({"automation_id": f"briefing:{b_item.get('member_id')}", "ok": True, "summary_nl": str(b_item.get("kind") or "briefing")})
        except Exception:
            pass
        return ran
