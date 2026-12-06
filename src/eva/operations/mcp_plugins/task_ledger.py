"""Live Task, Step & Outcome Ledger (`EvaTaskLedger/v1`) plugin for `UniversalIntegrationHub`."""

from __future__ import annotations

from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
import re
import secrets
import threading
import time
from typing import Any, Mapping
from urllib.parse import urlsplit

from eva.operations.mcp_plugins.common import read_private_json, utc_now_iso, write_private_json
from eva.operations.task_ledger_lock import task_ledger_mutation

_STEP_LABELS = {
    "discover_tools": "🔎 Vaardigheden & tools opzoeken",
    "discover_network_and_vault": "🔍 Netwerk, kluis & apparaten scannen",
}


def _visible_on_stage(item: Mapping[str, Any]) -> bool:
    # Delegated runner work_* and unbound worker/tool fragments are retained
    # for diagnostics, but do not carry a trusted Stage audience.
    return (
        not str(item.get("task_id") or "").startswith(("work_", "tsk_bg_"))
        and item.get("status") in ("running", "completed", "failed")
    )



def _stage_status(item: Mapping[str, Any], elapsed_s: float, now_ms: int) -> dict[str, Any]:
    """Build the public status view without copying any stored text."""
    task_id = str(item["task_id"])
    if not re.fullmatch(r"tsk_[0-9]{10,14}_[0-9a-f]{6}", task_id):
        task_id = "stage_" + sha256(task_id.encode("utf-8")).hexdigest()[:20]
    started = max(0, min(now_ms, int(item.get("started_epoch_ms") or now_ms)))
    updated = max(0, min(now_ms, int(item.get("updated_epoch_ms") or started)))
    status = item.get("status")
    if status not in ("running", "completed", "failed"):
        status = "unknown"
    steps = []
    raw_steps = item.get("steps")
    if isinstance(raw_steps, list):
        for row in raw_steps[:16]:
            if isinstance(row, dict):
                state = row.get("state")
                if state not in ("running", "done", "failed"):
                    state = "unknown"
                steps.append({"label": f"Stap {len(steps) + 1}", "state": state,
                              "ok": state == "done"})
    return {
        "task_id": task_id, "status": status, "prompt": "Opdracht", "channel": "Eva",
        "started_at": datetime.fromtimestamp(started / 1000, UTC).isoformat(),
        "started_epoch_ms": started, "updated_epoch_ms": updated, "elapsed_s": elapsed_s,
        "duration_s": elapsed_s if status != "running" else None, "steps": steps,
        "current_activity": "Eva voert stappen uit…" if status == "running" else "",
        "outcome": "",
    }


class TaskLedgerMixin:
    task_ledger_file: Path
    _lock: threading.Lock

    @staticmethod
    def _format_tool_step_nl(
        tool_name: str, arguments: Mapping[str, Any], result: Mapping[str, Any]
    ) -> tuple[str, str]:
        ok = bool(result.get("ok", True))
        if tool_name in _STEP_LABELS:
            lbl = _STEP_LABELS[tool_name]
        elif tool_name == "request_owner_connection":
            lbl = f"🔑 Koppeling vragen: {str(arguments.get('title') or arguments.get('service_id') or 'dienst')[:40]}"
        elif tool_name == "use_vault_service":
            lbl = f"🔌 {str(arguments.get('service_id') or 'dienst')} · {str(arguments.get('operation') or 'actie')[:36]}"
        elif tool_name == "build_and_run_capability":
            lbl = f"🐍 Python-skill ({arguments.get('action') or 'run'}): {str(arguments.get('capability_id') or 'vaardigheid')[:34]}"
        elif tool_name in {"lees_webpagina_diep", "bestuur_echte_browser"}:
            raw_u = str(arguments.get("url") or arguments.get("invoer_tekst") or "")
            host = urlsplit(raw_u).hostname if raw_u.startswith("http") else raw_u[:32]
            prefix = "🌐 Webpagina lezen" if tool_name == "lees_webpagina_diep" else f"🖥️ Browser ({arguments.get('actie') or 'open'})"
            lbl = f"{prefix}: {host or 'actieve pagina'}"
        elif tool_name == "maak_en_publiceer_creatie":
            lbl = f"🎨 Atelier ({arguments.get('soort') or 'webapp'}): {str(arguments.get('titel') or arguments.get('slug') or 'creatie')[:34]}"
        elif tool_name == "aide2_zelfontwikkeling_en_herstel":
            tgt = str(arguments.get("doel_pad_of_id") or "")[:30]
            lbl = f"🧬 AIDE² ({arguments.get('actie') or 'diagnose'}){': ' + tgt if tgt else ''}"
        elif tool_name == "voer_systeem_en_engineering_uit":
            tgt = str(arguments.get("titel") or arguments.get("doel_bestand_of_slug") or "")[:32]
            lbl = f"⚙️ Engineering ({arguments.get('actie') or 'engineering'}){': ' + tgt if tgt else ''}"
        elif tool_name == "beheer_gezinsbord":
            lbl = f"🏡 Gezinsbord ({arguments.get('actie') or 'bijwerken'})"
        elif tool_name == "beheer_gezins_kennisbank":
            lbl = f"📚 Kennisbank ({arguments.get('action') or 'raadplegen'})"
        elif tool_name == "toon_interactieve_kaart":
            lbl = f"✨ Kaart tonen: {str(arguments.get('titel') or 'overzicht')[:34]}"
        elif tool_name == "beheer_autonome_missies":
            lbl = f"🎯 Missie ({arguments.get('actie') or 'update'}): {str(arguments.get('titel') or '')[:30]}"
        elif tool_name == "beheer_dagelijkse_automatiseringen":
            lbl = f"⏰ Automatisering ({arguments.get('actie') or 'overzicht'}): {str(arguments.get('titel') or arguments.get('automation_id') or '')[:30]}"
        elif tool_name == "research_current_options":
            q_txt = str(arguments.get("query") or arguments.get("question") or arguments.get("topic") or "")[:36]
            lbl = f"🌐 Webonderzoek{': ' + q_txt if q_txt else ''}"
        elif tool_name in {"home_assistant_request", "read_home_assistant_inventory"}:
            lbl = "🏠 Home Assistant inspecteren" if tool_name == "read_home_assistant_inventory" else f"🏠 Home Assistant ({str(arguments.get('path') or arguments.get('action') or 'actie')[:28]})"
        elif tool_name in {"connect_service", "discover_connector_tools", "manage_connected_services"}:
            lbl = f"🔌 Koppelingen ({str(arguments.get('service_id') or arguments.get('action') or tool_name)[:32]})"
        elif tool_name == "save_work_progress":
            lbl = "📋 Uitvoerplan & voortgang bijwerken"
        elif tool_name == "beheer_github_issues":
            lbl = f"🐙 GitHub Issues ({arguments.get('actie') or 'status'})"
        elif tool_name == "beheer_wandscherm":
            lbl = f"🖥️ Wandscherm ({arguments.get('actie') or 'overzicht'})"
        elif tool_name == "beheer_werkgeheugen_en_skills":
            lbl = f"🧠 Werkgeheugen & Skills ({arguments.get('actie') or 'status'})"
        else:
            lbl = f"🛠️ {tool_name[:42]}"

        detail = ""
        if result:
            for k in ("summary_nl", "message_nl", "error", "detail", "title", "live_url"):
                val = result.get(k)
                if isinstance(val, str) and val.strip():
                    detail = re.sub(r"\s+", " ", val).strip()[:140]
                    break
            if not detail and not ok:
                detail = "Stap gaf een foutmelding terug"
        elif tool_name == "voer_systeem_en_engineering_uit":
            code_s = str(arguments.get("code_of_commando") or "").strip()
            n_lines = len(code_s.splitlines()) if code_s else 0
            detail = f"{n_lines} regels uitvoeren in werkplaats…" if n_lines > 1 else (code_s[:90] or "bezig…")
        return lbl, detail

    def _load_task_ledger_unlocked(self) -> list[dict[str, Any]]:
        raw = read_private_json(self.task_ledger_file, {"contract": "EvaTaskLedger/v1", "tasks": []})
        rows = raw.get("tasks") if isinstance(raw, dict) else []
        now_ms = int(time.time() * 1000)
        out: list[dict[str, Any]] = []
        for item in (rows if isinstance(rows, list) else []):
            if not isinstance(item, dict) or not item.get("task_id"):
                continue
            rec = dict(item)
            started_ms = int(rec.get("started_epoch_ms") or now_ms)
            last_upd_ms = int(rec.get("updated_epoch_ms") or started_ms)
            is_bg = str(rec.get("task_id") or "").startswith("tsk_bg_")
            if rec.get("status") == "running" and ((now_ms - started_ms) > 3_600_000 or (now_ms - last_upd_ms) > (45_000 if is_bg else 900_000)):
                rec["status"] = "failed"
                rec["outcome"] = "Geen bevestiging van de toolstap." if is_bg else "Maximale looptijd of wachttijd overschreden."
                rec["duration_s"] = round((now_ms - started_ms) / 1000.0, 1)
                rec["completed_at"] = utc_now_iso()
                rec["current_activity"] = ""
            out.append(rec)
        return out[:24]

    def _save_task_ledger_unlocked(self, tasks: list[dict[str, Any]]) -> None:
        write_private_json(self.task_ledger_file, {"contract": "EvaTaskLedger/v1", "updated_at": utc_now_iso(), "tasks": tasks[:24]})

    def start_task_entry(self, *, prompt: str, channel: str = "Gesprek", task_id: str = "") -> str:
        clean_p = re.sub(r"\s+", " ", str(prompt or "")).strip()[:280]
        if not clean_p:
            return ""
        tid = task_id or f"tsk_{int(time.time() * 1000)}_{secrets.token_hex(3)}"
        now_iso, now_ms = utc_now_iso(), int(time.time() * 1000)
        with self._lock, task_ledger_mutation(self.task_ledger_file):
            tasks = [t for t in self._load_task_ledger_unlocked() if t.get("task_id") != tid]
            tasks.insert(0, {
                "task_id": tid, "prompt": clean_p, "channel": str(channel or "Gesprek")[:40],
                "status": "running", "current_activity": "🧠 Eva analyseert je opdracht…",
                "started_at": now_iso, "started_epoch_ms": now_ms, "updated_epoch_ms": now_ms,
                "updated_at": now_iso, "completed_at": None, "duration_s": None, "steps": [], "outcome": "",
            })
            self._save_task_ledger_unlocked(tasks)
        return tid

    def update_task_activity(self, task_id: str, activity_nl: str) -> None:
        if not task_id:
            return
        now_iso, now_ms = utc_now_iso(), int(time.time() * 1000)
        with self._lock, task_ledger_mutation(self.task_ledger_file):
            tasks = self._load_task_ledger_unlocked()
            for rec in tasks:
                if rec.get("task_id") == task_id and rec.get("status") == "running":
                    rec["current_activity"] = str(activity_nl or "")[:160]
                    rec["updated_at"], rec["updated_epoch_ms"] = now_iso, now_ms
                    self._save_task_ledger_unlocked(tasks)
                    break

    def begin_task_step(
        self, *, tool_name: str, arguments: Mapping[str, Any], task_id: str = ""
    ) -> tuple[str, str]:
        lbl, detail = self._format_tool_step_nl(tool_name, arguments, {})
        now_iso, now_ms = utc_now_iso(), int(time.time() * 1000)
        step_id = f"stp_{now_ms}_{secrets.token_hex(8)}"
        auto_tid = ""
        step_obj = {"step_id": step_id, "at": now_iso, "tool": tool_name, "label": lbl, "state": "running", "ok": True, "elapsed_ms": 0, "detail": detail or "bezig…"}
        with self._lock, task_ledger_mutation(self.task_ledger_file):
            tasks = self._load_task_ledger_unlocked()
            target = (
                next((t for t in tasks if t.get("task_id") == task_id and t.get("status") == "running"), None)
                if task_id
                else None
            )
            # A local timestamp or an unrelated running row is not a task binding.
            if task_id and target is None:
                return "", ""
            if target is None:
                auto_tid = f"tsk_bg_{now_ms}_{secrets.token_hex(8)}"
                target = {
                    "task_id": auto_tid, "prompt": lbl, "channel": "⚙️ Achtergrond-actie", "status": "running",
                    "current_activity": f"Nu bezig: {lbl}", "started_at": now_iso, "started_epoch_ms": now_ms,
                    "updated_epoch_ms": now_ms, "updated_at": now_iso, "completed_at": None, "duration_s": None, "steps": [], "outcome": "",
                }
                tasks.insert(0, target)
            target["steps"] = ([*list(target.get("steps") or []), step_obj])[-16:]
            target["current_activity"], target["updated_at"], target["updated_epoch_ms"] = f"Nu bezig: {lbl}", now_iso, now_ms
            self._save_task_ledger_unlocked(tasks)
        return step_id, auto_tid

    def complete_task_step(self, step_id: str, *, auto_task_id: str = "", tool_name: str, arguments: Mapping[str, Any], result: Mapping[str, Any], elapsed_ms: int) -> None:
        lbl, detail = self._format_tool_step_nl(tool_name, arguments, result)
        ok, now_iso, now_ms = bool(result.get("ok", True)), utc_now_iso(), int(time.time() * 1000)
        with self._lock, task_ledger_mutation(self.task_ledger_file):
            tasks = self._load_task_ledger_unlocked()
            for rec in tasks:
                steps = list(rec.get("steps") or [])
                idx = next((i for i, st in enumerate(steps) if isinstance(st, dict) and st.get("step_id") == step_id), -1)
                if idx >= 0:
                    steps[idx] = {"step_id": step_id, "at": now_iso, "tool": tool_name, "label": lbl, "state": "done" if ok else "failed", "ok": ok, "elapsed_ms": max(1, int(elapsed_ms)), "detail": detail}
                    rec["steps"], rec["updated_at"], rec["updated_epoch_ms"] = steps[-16:], now_iso, now_ms
                    if auto_task_id and rec.get("task_id") == auto_task_id:
                        started_ms = int(rec.get("started_epoch_ms") or now_ms)
                        rec.update({"status": "completed" if ok else "failed", "outcome": detail or lbl, "completed_at": now_iso, "duration_s": round(max(0.05, (now_ms - started_ms) / 1000.0), 1), "current_activity": ""})
                    else:
                        rec["current_activity"] = "✍️ Eva verwerkt het resultaat…"
                    break
            self._save_task_ledger_unlocked(tasks)

    def append_task_step(self, *, tool_name: str, arguments: Mapping[str, Any], result: Mapping[str, Any], elapsed_ms: int, task_id: str = "") -> None:
        sid, auto_tid = self.begin_task_step(tool_name=tool_name, arguments=arguments, task_id=task_id)
        if sid:
            self.complete_task_step(sid, auto_task_id=auto_tid, tool_name=tool_name, arguments=arguments, result=result, elapsed_ms=elapsed_ms)

    def finish_task_entry(self, task_id: str, *, status: str = "completed", outcome: str = "", fastpath_kind: str = "") -> None:
        if not task_id:
            return
        now_iso, now_ms = utc_now_iso(), int(time.time() * 1000)
        clean_out = re.sub(r"\s+", " ", str(outcome or "")).strip()[:420]
        with self._lock, task_ledger_mutation(self.task_ledger_file):
            tasks = self._load_task_ledger_unlocked()
            for rec in tasks:
                if rec.get("task_id") == task_id:
                    started_ms = int(rec.get("started_epoch_ms") or now_ms)
                    st_val = status if status in {"completed", "failed"} else "completed"
                    rec.update({"status": st_val, "outcome": clean_out, "completed_at": now_iso, "updated_at": now_iso, "updated_epoch_ms": now_ms, "current_activity": "", "duration_s": round(max(0.05, (now_ms - started_ms) / 1000.0), 1)})
                    if fastpath_kind and not rec.get("steps"):
                        rec["steps"] = [{"at": now_iso, "tool": fastpath_kind, "label": f"⚡ Direct uitgevoerd ({fastpath_kind})", "state": "done" if st_val == "completed" else "failed", "ok": st_val == "completed", "elapsed_ms": max(1, now_ms - started_ms), "detail": clean_out[:120]}]
                    break
            self._save_task_ledger_unlocked(tasks)

    def clear_finished_tasks(self, *, stage_only: bool = False) -> dict[str, Any]:
        with self._lock, task_ledger_mutation(self.task_ledger_file):
            rows = self._load_task_ledger_unlocked()
            retained = [
                row for row in rows
                if row.get("status") == "running" or (stage_only and not _visible_on_stage(row))
            ]
            self._save_task_ledger_unlocked(retained)
        remaining = sum(1 for row in retained if not stage_only or _visible_on_stage(row))
        return {"ok": True, "remaining": remaining}

    def get_task_ledger(self, *, stage_only: bool = False, exclude_prompt: str = "") -> dict[str, Any]:
        now_ms = int(time.time() * 1000)
        with self._lock:
            tasks = self._load_task_ledger_unlocked()
        enriched: list[dict[str, Any]] = []
        active_cnt = 0
        excluded = re.sub(r"\s+", " ", exclude_prompt).strip()[:280]
        for rec in tasks:
            if stage_only and (not _visible_on_stage(rec) or (excluded and rec.get("prompt") == excluded)):
                continue
            item = dict(rec)
            if item.get("status") == "running":
                active_cnt += 1
                item["elapsed_s"] = max(1, int(round((now_ms - int(item.get("started_epoch_ms") or now_ms)) / 1000.0)))
            else:
                item["elapsed_s"] = item.get("duration_s") or 0
            if stage_only:
                value = item["elapsed_s"]
                elapsed = min(3_600, max(0, value)) if type(value) in (int, float) else 0
                enriched.append(_stage_status(item, elapsed, now_ms))
            else:
                enriched.append(item)
        return {"active_count": active_cnt, "items": enriched[:18]}
