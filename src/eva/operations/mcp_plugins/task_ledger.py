"""Content-free status for the transitional appliance task panel."""

from __future__ import annotations

from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
import re
import secrets
import threading
import time
from typing import Any, Mapping

from eva.operations.mcp_plugins.common import read_private_json, utc_now_iso, write_private_json
from eva.operations.task_ledger_lock import task_ledger_mutation
from eva.operations.task_ledger_status import task_status_record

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

    def _load_task_ledger_unlocked(self) -> list[dict[str, Any]]:
        raw = read_private_json(self.task_ledger_file, {"contract": "EvaTaskLedger/v1", "tasks": []})
        rows = raw.get("tasks") if isinstance(raw, dict) else []
        now_ms = int(time.time() * 1000)
        out: list[dict[str, Any]] = []
        for item in (rows if isinstance(rows, list) else []):
            if not isinstance(item, dict) or not isinstance(item.get("task_id"), str) or not item["task_id"]:
                continue
            rec = task_status_record(item, now_ms)
            started_ms = int(rec.get("started_epoch_ms") or now_ms)
            last_upd_ms = int(rec.get("updated_epoch_ms") or started_ms)
            is_bg = str(rec.get("task_id") or "").startswith("tsk_bg_")
            if rec.get("status") == "running" and ((now_ms - started_ms) > 3_600_000 or (now_ms - last_upd_ms) > (45_000 if is_bg else 900_000)):
                rec["status"] = "failed"
                rec["duration_s"] = round((now_ms - started_ms) / 1000.0, 1)
            out.append(rec)
        return out[:24]

    def _save_task_ledger_unlocked(self, tasks: list[dict[str, Any]]) -> None:
        now_ms = int(time.time() * 1000)
        rows = [task_status_record(task, now_ms) for task in tasks[:24]]
        write_private_json(self.task_ledger_file, {"contract": "EvaTaskLedger/v1", "updated_at": utc_now_iso(), "tasks": rows})

    # Compatibility arguments are accepted from the existing caller but never persisted.
    def start_task_entry(self, *, prompt: str, channel: str = "Gesprek", task_id: str = "") -> str:
        if not str(prompt or "").strip():
            return ""
        tid = task_id or f"tsk_{int(time.time() * 1000)}_{secrets.token_hex(3)}"
        now_ms = int(time.time() * 1000)
        with self._lock, task_ledger_mutation(self.task_ledger_file):
            tasks = [t for t in self._load_task_ledger_unlocked() if t.get("task_id") != tid]
            tasks.insert(0, {
                "task_id": tid, "status": "running", "started_epoch_ms": now_ms,
                "updated_epoch_ms": now_ms, "steps": [],
            })
            self._save_task_ledger_unlocked(tasks)
        return tid

    def update_task_activity(self, task_id: str, activity_nl: str) -> None:
        if not task_id:
            return
        now_ms = int(time.time() * 1000)
        with self._lock, task_ledger_mutation(self.task_ledger_file):
            tasks = self._load_task_ledger_unlocked()
            for rec in tasks:
                if rec.get("task_id") == task_id and rec.get("status") == "running":
                    rec["updated_epoch_ms"] = now_ms
                    self._save_task_ledger_unlocked(tasks)
                    break

    def begin_task_step(
        self, *, tool_name: str, arguments: Mapping[str, Any], task_id: str = ""
    ) -> tuple[str, str]:
        now_ms = int(time.time() * 1000)
        step_id = f"stp_{now_ms}_{secrets.token_hex(8)}"
        auto_tid = ""
        step_obj = {"step_id": step_id, "state": "running"}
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
                    "task_id": auto_tid, "status": "running", "started_epoch_ms": now_ms,
                    "updated_epoch_ms": now_ms, "steps": [],
                }
                tasks.insert(0, target)
            target["steps"] = ([*list(target.get("steps") or []), step_obj])[-16:]
            target["updated_epoch_ms"] = now_ms
            self._save_task_ledger_unlocked(tasks)
        return step_id, auto_tid

    def complete_task_step(self, step_id: str, *, auto_task_id: str = "", tool_name: str, arguments: Mapping[str, Any], result: Mapping[str, Any], elapsed_ms: int) -> None:
        ok, now_ms = bool(result.get("ok", True)), int(time.time() * 1000)
        with self._lock, task_ledger_mutation(self.task_ledger_file):
            tasks = self._load_task_ledger_unlocked()
            for rec in tasks:
                steps = list(rec.get("steps") or [])
                idx = next((i for i, st in enumerate(steps) if isinstance(st, dict) and st.get("step_id") == step_id), -1)
                if idx >= 0:
                    steps[idx] = {"step_id": step_id, "state": "done" if ok else "failed"}
                    rec["steps"], rec["updated_epoch_ms"] = steps[-16:], now_ms
                    if auto_task_id and rec.get("task_id") == auto_task_id:
                        rec["status"] = "completed" if ok else "failed"
                    break
            self._save_task_ledger_unlocked(tasks)

    def append_task_step(self, *, tool_name: str, arguments: Mapping[str, Any], result: Mapping[str, Any], elapsed_ms: int, task_id: str = "") -> None:
        sid, auto_tid = self.begin_task_step(tool_name=tool_name, arguments=arguments, task_id=task_id)
        if sid:
            self.complete_task_step(sid, auto_task_id=auto_tid, tool_name=tool_name, arguments=arguments, result=result, elapsed_ms=elapsed_ms)

    def finish_task_entry(self, task_id: str, *, status: str = "completed", outcome: str = "", fastpath_kind: str = "") -> None:
        if not task_id:
            return
        now_ms = int(time.time() * 1000)
        with self._lock, task_ledger_mutation(self.task_ledger_file):
            tasks = self._load_task_ledger_unlocked()
            for rec in tasks:
                if rec.get("task_id") == task_id:
                    st_val = status if status in {"completed", "failed"} else "completed"
                    rec.update({"status": st_val, "updated_epoch_ms": now_ms})
                    if fastpath_kind and not rec.get("steps"):
                        rec["steps"] = [{"state": "done" if st_val == "completed" else "failed"}]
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

    def get_task_ledger(self, *, stage_only: bool = False, exclude_task_id: str = "") -> dict[str, Any]:
        now_ms = int(time.time() * 1000)
        with self._lock:
            tasks = self._load_task_ledger_unlocked()
        enriched: list[dict[str, Any]] = []
        active_cnt = 0
        for rec in tasks:
            if stage_only and (not _visible_on_stage(rec) or rec.get("task_id") == exclude_task_id):
                continue
            running = rec.get("status") == "running"
            if running:
                active_cnt += 1
            if len(enriched) >= 18:
                continue
            item = dict(rec)
            if running:
                item["elapsed_s"] = max(1, int(round((now_ms - int(item.get("started_epoch_ms") or now_ms)) / 1000.0)))
            else:
                item["elapsed_s"] = item.get("duration_s") or 0
            if stage_only:
                value = item["elapsed_s"]
                elapsed = min(3_600, max(0, value)) if type(value) in (int, float) else 0
                enriched.append(_stage_status(item, elapsed, now_ms))
            else:
                enriched.append(item)
        return {"active_count": active_cnt, "items": enriched}
