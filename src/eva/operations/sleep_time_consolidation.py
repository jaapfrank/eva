"""Nightly Letta-style Sleep-Time Memory Consolidation & Fase 5B 7-Day Acceptance Tracker (#16).

Runs once per night during the quiet window (`03:00–04:59` local time, gated by
`lean_policy_gate.decide_background_budget` with >=20h cooldown and >=30m conversation
idle guard) at **0 LLM token burn**:
1. Deduplicates & prunes `owner-person-card.json` near-duplicate facts.
2. Cleans completed jobs (`[x]`, `(afgerond)`, `klaar:`) and duplicates from
   `hermes-working-memory.json` while preserving strict per-person boundaries.
3. Reconciles `learned-skills-index.json` against `learned-skills/*.md` and deduplicates
   exact duplicate items in `knowledge-bank.json`.
4. Prunes finished `task-ledger.json` entries without reading legacy transcripts
   older than 48 hours to prevent state/memory rot.
5. Appends an audited daily health entry to `fase5b-acceptance-status.json`
   (`EvaFase5BAcceptance/v1`) tracking consecutive problem-free days toward the
   7-day Fase 5B family acceptance sign-off.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
import threading
import time
from typing import Any
from zoneinfo import ZoneInfo

from eva.domain.lean_policy_gate import (
    BudgetConfig,
    BudgetRequest,
    BudgetState,
    decide_background_budget,
)
from eva.operations.hermes_working_memory import (
    MAX_ENV_CARD_CHARS,
    MAX_ENV_CARD_ITEMS,
    MAX_PERSON_CARD_CHARS,
    MAX_PERSON_CARD_ITEMS,
    SKILL_ID_RE,
    normalize_person_key,
)
from eva.operations.task_ledger_lock import task_ledger_mutation
from eva.operations.task_ledger_status import task_status_record

SLEEP_BUDGET_CONFIG = BudgetConfig(
    max_tokens=1500,
    max_steps=1,
    min_cooldown_sec=20 * 3600,  # At most once every 20 hours in automatic mode
)
CONVERSATION_IDLE_REQUIRED_SEC = 1800  # 30 minutes quiet before automatic sleep run
TARGET_ACCEPTANCE_DAYS = 7

_COMPLETED_JOB_RE = re.compile(
    r"^(?:\[x\]|\(afgerond\)|\(klaar\)|afgerond:|klaar:|done:)\s*",
    re.IGNORECASE,
)


def _utc_now(now: datetime | None = None) -> datetime:
    cur = now or datetime.now(UTC)
    return cur.astimezone(UTC) if cur.tzinfo else cur.replace(tzinfo=UTC)


def _iso(dt: datetime) -> str:
    return dt.astimezone(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _ensure_private_dir(path: Path) -> Path:
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        if path.stat().st_mode & 0o077:
            os.chmod(path, 0o700)
    except OSError:
        pass
    return path


def _read_json(path: Path) -> dict[str, Any] | None:
    if not path.is_file() or path.is_symlink():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _atomic_write_json_0600(path: Path, payload: dict[str, Any]) -> None:
    if path.is_symlink():
        raise PermissionError(f"Refusing symlink write: {path}")
    parent = _ensure_private_dir(path.parent)
    raw = (json.dumps(payload, indent=2, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")
    fd, tmp_str = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(parent))
    tmp_path = Path(tmp_str)
    try:
        try:
            os.chmod(tmp_path, 0o600)
        except OSError:
            pass
        with os.fdopen(fd, "wb", closefd=True) as fh:
            fh.write(raw)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        os.replace(tmp_path, path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def _token_set(text: str) -> set[str]:
    return {w for w in re.split(r"\W+", text.lower()) if len(w) >= 3}


def _near_duplicate(a: str, b: str) -> bool:
    na = re.sub(r"\s+", " ", a.strip().lower())
    nb = re.sub(r"\s+", " ", b.strip().lower())
    if na == nb:
        return True
    ta, tb = _token_set(na), _token_set(nb)
    if len(ta) >= 4 and len(tb) >= 4:
        union = len(ta | tb)
        if union > 0 and (len(ta & tb) / union) >= 0.85:
            return True
    return False


def _dedupe_strings(items: list[str], *, max_items: int, max_chars: int | None = None) -> tuple[list[str], int]:
    kept: list[str] = []
    removed = 0
    for raw in items:
        clean = re.sub(r"\s+", " ", str(raw or "")).strip()
        if not clean:
            removed += 1
            continue
        if any(_near_duplicate(clean, prev) for prev in kept):
            removed += 1
            continue
        if len(kept) >= max_items:
            removed += 1
            continue
        if max_chars is not None:
            cand_chars = sum(len(x) for x in [*kept, clean]) + len(kept) * 3
            if cand_chars > max_chars:
                removed += 1
                continue
        kept.append(clean)
    return kept, removed


class SleepTimeConsolidator:
    """Bounded nightly memory consolidation & 7-day Fase 5B acceptance tracker."""

    def __init__(self, runtime_root: Path, *, time_zone: str = "Europe/Amsterdam") -> None:
        self.runtime_root = runtime_root
        self.mp_dir = _ensure_private_dir(runtime_root / "work" / "model-providers")
        self.state_file = self.mp_dir / "sleep-consolidation-state.json"
        self.fase5b_file = self.mp_dir / "fase5b-acceptance-status.json"
        self.time_zone = time_zone
        self._lock = threading.Lock()

    def _local_dt(self, now_utc: datetime) -> datetime:
        try:
            return now_utc.astimezone(ZoneInfo(self.time_zone))
        except Exception:
            return now_utc

    def _seconds_since_last_turn(self, now_utc: datetime) -> int:
        try:
            path = self.mp_dir / "stage-last-active.txt"
            value = path.read_text(encoding="utf-8").strip()
            dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
            return max(0, int((now_utc - _utc_now(dt)).total_seconds()))
        except (OSError, ValueError):
            return 999_999

    def _state_fingerprint(self) -> str:
        h = hashlib.sha256()
        for name in (
            "owner-person-card.json",
            "hermes-working-memory.json",
            "learned-skills-index.json",
            "knowledge-bank.json",
            "stage-last-active.txt",
            "task-ledger.json",
        ):
            p = self.mp_dir / name
            try:
                st = p.stat()
                h.update(f"{name}:{st.st_mtime_ns}:{st.st_size};".encode("utf-8"))
            except OSError:
                h.update(f"{name}:absent;".encode("utf-8"))
        return h.hexdigest()[:32]

    def status(self, *, now: datetime | None = None) -> dict[str, Any]:
        ts = _utc_now(now)
        sleep_state = _read_json(self.state_file) or {
            "contract": "EvaSleepConsolidationState/v1",
            "last_run_at": "",
            "last_fingerprint": "",
            "total_runs": 0,
            "last_summary": {},
        }
        fase5b = _read_json(self.fase5b_file)
        if fase5b is None:
            fase5b = self._compute_fase5b_snapshot(ts, pruned_today=0, persist=False)
        else:
            # Never trust a cached pre-upgrade streak or one from a previous release.
            self._verify_streak(fase5b, ts)
        return {
            "ok": True,
            "sleep_consolidation": sleep_state,
            "fase5b_acceptance": fase5b,
        }

    def maybe_run_nightly(self, *, now: datetime | None = None) -> dict[str, Any]:
        """Run automatic Sleep-Time consolidation only inside 03:00–04:59 local quiet window."""
        ts = _utc_now(now)
        local_dt = self._local_dt(ts)
        if local_dt.hour not in (3, 4):
            return {"ok": True, "ran": False, "reason": "outside_quiet_window"}
        if self._seconds_since_last_turn(ts) < CONVERSATION_IDLE_REQUIRED_SEC:
            return {"ok": True, "ran": False, "reason": "conversation_recently_active"}
        return self.run_consolidation(now=ts, manual=False)

    def run_consolidation(self, *, now: datetime | None = None, manual: bool = False) -> dict[str, Any]:
        ts = _utc_now(now)
        with self._lock:
            prev_state = _read_json(self.state_file) or {}
            last_run_raw = str(prev_state.get("last_run_at") or "").strip()
            elapsed_sec = 999_999
            if last_run_raw:
                try:
                    prev_dt = datetime.fromisoformat(last_run_raw.replace("Z", "+00:00"))
                    elapsed_sec = max(0, int((ts - _utc_now(prev_dt)).total_seconds()))
                except Exception:
                    elapsed_sec = 999_999

            fp_before = self._state_fingerprint()
            local_day = self._local_dt(ts).strftime("%Y-%m-%d")
            prev_day = str(prev_state.get("last_local_date") or "")
            is_duplicate = (not manual) and (fp_before == prev_state.get("last_fingerprint")) and (local_day == prev_day)

            if not manual:
                gate = decide_background_budget(
                    SLEEP_BUDGET_CONFIG,
                    BudgetState(tokens_spent=0, steps_taken=0),
                    BudgetRequest(
                        requested_tokens=0,
                        elapsed_cooldown_sec=elapsed_sec,
                        duplicate_payload=is_duplicate,
                    ),
                )
                if gate != "allow":
                    return {"ok": True, "ran": False, "reason": "budget_or_cooldown_gate_denied"}

            pruned_person_facts = self._consolidate_owner_person_card()
            pruned_working_mem = self._consolidate_hermes_working_memory()
            pruned_skills = self._consolidate_learned_skills()
            pruned_kb = self._consolidate_knowledge_bank()
            pruned_turns_tasks = self._consolidate_tasks(ts)

            total_pruned = (
                pruned_person_facts
                + pruned_working_mem
                + pruned_skills
                + pruned_kb
                + pruned_turns_tasks
            )
            fase5b_snap = self._compute_fase5b_snapshot(ts, pruned_today=total_pruned, persist=True)
            fp_after = self._state_fingerprint()

            summary = {
                "ran_at": _iso(ts),
                "local_date": local_day,
                "manual": manual,
                "llm_tokens_spent": 0,
                "pruned_person_facts": pruned_person_facts,
                "pruned_working_memory": pruned_working_mem,
                "reconciled_skills": pruned_skills,
                "pruned_knowledge_bank": pruned_kb,
                "pruned_turns_and_tasks": pruned_turns_tasks,
                "total_pruned": total_pruned,
            }
            new_state = {
                "contract": "EvaSleepConsolidationState/v1",
                "last_run_at": _iso(ts),
                "last_local_date": local_day,
                "last_fingerprint": fp_after,
                "total_runs": int(prev_state.get("total_runs") or 0) + 1,
                "last_summary": summary,
            }
            _atomic_write_json_0600(self.state_file, new_state)
            return {
                "ok": True,
                "ran": True,
                "summary": summary,
                "fase5b_acceptance": fase5b_snap,
                "summary_nl": (
                    f"Sleep-Time consolidatie voltooid (0 LLM-tokens, {total_pruned} verouderde/dubbele items opgeschoond; "
                    f"Fase 5B: {fase5b_snap['consecutive_healthy_days']}/{TARGET_ACCEPTANCE_DAYS} stabiele dagen)."
                ),
            }

    def _consolidate_owner_person_card(self) -> int:
        path = self.mp_dir / "owner-person-card.json"
        doc = _read_json(path)
        if not isinstance(doc, dict):
            return 0
        raw_facts = doc.get("facts")
        if not isinstance(raw_facts, list):
            return 0
        deduped, removed = _dedupe_strings([str(x) for x in raw_facts], max_items=16)
        if removed > 0 or deduped != raw_facts:
            doc["facts"] = deduped
            _atomic_write_json_0600(path, doc)
        return removed

    def _consolidate_hermes_working_memory(self) -> int:
        path = self.mp_dir / "hermes-working-memory.json"
        doc = _read_json(path)
        if not isinstance(doc, dict):
            return 0
        removed_total = 0

        raw_env = doc.get("environment_and_active_jobs")
        env_in: list[str] = []
        if isinstance(raw_env, list):
            for item in raw_env:
                s = str(item or "").strip()
                if not s or _COMPLETED_JOB_RE.match(s):
                    removed_total += 1
                    continue
                env_in.append(s)
        clean_env, rem_env = _dedupe_strings(
            env_in, max_items=MAX_ENV_CARD_ITEMS, max_chars=MAX_ENV_CARD_CHARS
        )
        removed_total += rem_env

        raw_prefs = doc.get("person_preferences")
        clean_prefs: dict[str, list[str]] = {}
        if isinstance(raw_prefs, dict):
            for k, v in raw_prefs.items():
                if not isinstance(k, str) or not isinstance(v, list):
                    continue
                pkey = normalize_person_key(k)
                merged_for_key = [*clean_prefs.get(pkey, []), *(str(x) for x in v)]
                dedup_v, rem_v = _dedupe_strings(
                    merged_for_key,
                    max_items=MAX_PERSON_CARD_ITEMS,
                    max_chars=MAX_PERSON_CARD_CHARS,
                )
                removed_total += rem_v
                if dedup_v:
                    clean_prefs[pkey] = dedup_v

        if removed_total > 0:
            doc["environment_and_active_jobs"] = clean_env
            doc["person_preferences"] = clean_prefs
            doc["updated_at"] = _iso(_utc_now())
            _atomic_write_json_0600(path, doc)
        return removed_total

    def _consolidate_learned_skills(self) -> int:
        idx_path = self.mp_dir / "learned-skills-index.json"
        skills_dir = self.mp_dir / "learned-skills"
        doc = _read_json(idx_path)
        if not isinstance(doc, dict):
            return 0
        skills_map = doc.get("skills")
        if not isinstance(skills_map, dict):
            return 0
        removed = 0
        kept: dict[str, Any] = {}
        skills_dir_ok = not skills_dir.is_symlink() and skills_dir.is_dir()
        for sid, meta in skills_map.items():
            if not isinstance(sid, str) or not isinstance(meta, dict) or not SKILL_ID_RE.fullmatch(sid):
                removed += 1
                continue
            if not skills_dir_ok:
                removed += 1
                continue
            skill_folder = skills_dir / sid
            skill_md = skill_folder / "SKILL.md"
            legacy_md = skills_dir / f"{sid}.md"
            has_skill_md = (
                not skill_folder.is_symlink()
                and skill_folder.is_dir()
                and not skill_md.is_symlink()
                and skill_md.is_file()
            )
            has_legacy_md = not legacy_md.is_symlink() and legacy_md.is_file()
            if not (has_skill_md or has_legacy_md):
                removed += 1
                continue
            kept[sid] = meta
        if removed > 0:
            doc["skills"] = kept
            doc["updated_at"] = _iso(_utc_now())
            _atomic_write_json_0600(idx_path, doc)
        return removed

    def _consolidate_knowledge_bank(self) -> int:
        path = self.mp_dir / "knowledge-bank.json"
        with task_ledger_mutation(path):
            return self._prune_knowledge(path)

    def _prune_knowledge(self, path: Path) -> int:
        doc = _read_json(path)
        if not isinstance(doc, dict) or not isinstance(doc.get("items"), dict):
            return 0
        items_map: dict[str, Any] = doc["items"]
        seen_sigs: set[str] = set()
        kept: dict[str, Any] = {}
        removed = 0
        for item_id, rec in items_map.items():
            if not isinstance(rec, dict):
                removed += 1
                continue
            sig = (
                f"{str(rec.get('category') or '').strip().lower()}|"
                f"{re.sub(r'\\s+', ' ', str(rec.get('title') or '').strip().lower())}|"
                f"{re.sub(r'\\s+', ' ', str(rec.get('content') or '').strip().lower())}"
            )
            if sig in seen_sigs:
                removed += 1
                continue
            seen_sigs.add(sig)
            kept[item_id] = rec
        if removed > 0:
            doc["items"] = kept
            _atomic_write_json_0600(path, doc)
        return removed

    def _consolidate_tasks(self, now_utc: datetime) -> int:
        removed = 0
        ledger_path = self.mp_dir / "task-ledger.json"
        if not ledger_path.is_file() or ledger_path.is_symlink():
            return 0
        with task_ledger_mutation(ledger_path):
            ledger_doc = _read_json(ledger_path)
            if isinstance(ledger_doc, dict) and isinstance(ledger_doc.get("tasks"), list):
                now_ms = int(now_utc.timestamp() * 1000)
                cutoff_ms = now_ms - 48 * 3600 * 1000
                originals = ledger_doc["tasks"]
                tasks = [
                    task_status_record(t, now_ms) for t in originals
                    if isinstance(t, dict) and isinstance(t.get("task_id"), str) and t["task_id"]
                ]
                kept_tasks = [
                    t for t in tasks if t["status"] == "running" or t["updated_epoch_ms"] >= cutoff_ms
                ][:36]
                removed += len(originals) - len(kept_tasks)
                if kept_tasks != originals:
                    _atomic_write_json_0600(ledger_path, {
                        "contract": "EvaTaskLedger/v1", "updated_at": _iso(now_utc), "tasks": kept_tasks,
                    })
        return removed

    def _verify_streak(self, snap: dict[str, Any], now: datetime, *, recording: bool = False) -> None:
        """Pair consecutive nightly checks with completed UTC days in the existing Core ledger."""
        snap.update(consecutive_healthy_days=0, ready_for_owner_signoff=False)
        configured = os.environ.get("EVA_HOUSEHOLD_OBSERVATION_FILE", "").strip()
        path = Path(configured) if configured else self.runtime_root / "work/household-observation/ledger-v1.json"
        ledger = _read_json(path) if not path.parent.is_symlink() else None
        if not ledger or ledger.get("contract") != "EvaHouseholdObservationLedger/v1":
            return
        release = ledger.get("current_release_id")
        buckets = ledger.get("daily_buckets")
        if (not isinstance(release, str) or not re.fullmatch(r"rel-[a-f0-9]{16}-[a-f0-9]{16}", release)
                or not isinstance(buckets, dict) or type(ledger.get("unresolved_critical_errors")) is not int
                or ledger.get("unresolved_critical_errors") != 0):
            return
        try:
            started = datetime.strptime(str(ledger.get("release_started_at")), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
        except ValueError:
            return
        # The Core keeps buckets across upgrades. Exclude a partial first day
        # because its counts may include turns from the preceding release.
        history = snap.get("daily_log")
        if not isinstance(history, list) or not history:
            return
        night = self._local_dt(now).date()
        if not recording and isinstance(history[-1], dict) and history[-1].get("date") != night.isoformat():
            night -= timedelta(days=1)
        from collections import Counter
        dates = Counter(row.get("date") for row in history
                        if isinstance(row, dict) and isinstance(row.get("date"), str))
        previous = None
        for row in reversed(history):
            if (not isinstance(row, dict) or row.get("date") != night.isoformat()
                    or dates[night.isoformat()] != 1):
                break
            if recording and row is history[-1]:
                row["release_id"] = release
            if row.get("release_id") != release or row.get("day_healthy") is not True:
                break
            try:
                at = datetime.strptime(str(row.get("updated_at")), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
            except ValueError:
                break
            day = at.replace(hour=0, minute=0, second=0) - timedelta(days=1)
            if (at > now or self._local_dt(at).date() != night or day < started
                    or (previous is not None and day != previous - timedelta(days=1))):
                break
            bucket = buckets.get(day.date().isoformat())
            if not isinstance(bucket, dict) or bucket.get("date") != day.date().isoformat():
                break
            from eva.application.household_observation import household_day_used
            from eva.application.household_usage import complete
            used = household_day_used(day.date().isoformat(), bucket) and complete(bucket, release)
            if recording and row is history[-1]:
                row["usage_observed"] = used
            if not used or row.get("usage_observed") is not True or bucket.get("runtime_errors_detected") != 0:
                break
            snap["consecutive_healthy_days"] += 1
            previous = day
            night -= timedelta(days=1)
        snap["ready_for_owner_signoff"] = snap["consecutive_healthy_days"] >= TARGET_ACCEPTANCE_DAYS

    def _compute_fase5b_snapshot(
        self, now_utc: datetime, *, pruned_today: int, persist: bool
    ) -> dict[str, Any]:
        local_date = self._local_dt(now_utc).strftime("%Y-%m-%d")
        pc_doc = _read_json(self.mp_dir / "owner-person-card.json") or {}
        hwm_doc = _read_json(self.mp_dir / "hermes-working-memory.json") or {}
        sk_doc = _read_json(self.mp_dir / "learned-skills-index.json") or {}
        vp_doc = _read_json(self.mp_dir / "biometric-voiceprints.json") or {}
        ledger_doc = _read_json(self.mp_dir / "task-ledger.json") or {}

        cutoff_24h_ms = int((now_utc.timestamp() - 24 * 3600) * 1000)
        failed_24h = sum(
            1
            for t in (ledger_doc.get("tasks") or [])
            if isinstance(t, dict)
            and t.get("status") == "failed"
            and int(t.get("updated_epoch_ms") or 0) >= cutoff_24h_ms
        )

        items = pc_doc.get("entries" if pc_doc.get("contract") == "EvaOwnerPersonCard/v2" else "facts")
        pc_facts = len(items) if isinstance(items, list) else 0
        wm_jobs = (
            len(hwm_doc.get("environment_and_active_jobs") or [])
            if isinstance(hwm_doc.get("environment_and_active_jobs"), list)
            else 0
        )
        skills_cnt = len(sk_doc.get("skills") or {}) if isinstance(sk_doc.get("skills"), dict) else 0
        voice_members = len(vp_doc.get("profiles") or {}) if isinstance(vp_doc.get("profiles"), dict) else 0
        rust_edge_live = self._probe_live_rust_edge_active()

        day_entry = {
            "date": local_date,
            "updated_at": _iso(now_utc),
            "day_healthy": failed_24h == 0,
            "usage_observed": None,
            "person_card_facts": pc_facts,
            "working_memory_jobs": wm_jobs,
            "learned_skills": skills_cnt,
            "enrolled_voiceprint_members": voice_members,
            "failed_tasks_24h": failed_24h,
            "consolidation_pruned": pruned_today,
            "rust_edge_active": rust_edge_live,
        }

        existing = _read_json(self.fase5b_file) or {}
        history_map: dict[str, dict[str, Any]] = {}
        for item in existing.get("daily_log") or []:
            if isinstance(item, dict) and isinstance(item.get("date"), str):
                key = item["date"]
                history_map[key] = (item if key not in history_map else
                                    {"date": key, "day_healthy": False, "duplicate": True})
        if persist or local_date not in history_map:
            prev_pruned = int((history_map.get(local_date) or {}).get("consolidation_pruned") or 0)
            day_entry["consolidation_pruned"] = prev_pruned + pruned_today
            history_map[local_date] = day_entry

        ordered_days = [history_map[k] for k in sorted(history_map.keys())][-14:]
        snap = {
            "contract": "EvaFase5BAcceptance/v1",
            "updated_at": _iso(now_utc),
            "target_days": TARGET_ACCEPTANCE_DAYS,
            "daily_log": ordered_days,
        }
        self._verify_streak(snap, now_utc, recording=persist)
        day_entry["day_healthy"] = bool(snap["consecutive_healthy_days"])
        if persist:
            _atomic_write_json_0600(self.fase5b_file, snap)
        return snap

    @staticmethod
    def _probe_live_rust_edge_active() -> bool:
        """Verify `eva-edge-rs` AND `libeva_native_rs.so` are actually loaded and responding live (#68)."""
        import urllib.request

        from eva.operations.native_rust_bridge import get_native_rust_lib

        bin_p = Path("/usr/local/bin/eva-edge-rs")
        if not (bin_p.is_file() and os.access(bin_p, os.X_OK)):
            return False
        if get_native_rust_lib() is None:
            return False
        try:
            with urllib.request.urlopen("http://127.0.0.1:44711/metrics", timeout=1.5) as resp:
                if int(resp.status) != 200:
                    return False
                payload = json.loads(resp.read(4096).decode("utf-8", errors="replace"))
                return bool(isinstance(payload, dict) and payload.get("rust_edge_active") is True)
        except Exception:
            return False


def start_sleep_consolidation_daemon(runtime_root: Path, *, interval_sec: float = 900.0) -> threading.Thread:
    """Start a quiet 15-minute daemon thread checking the 03:00–04:59 nightly window."""
    consolidator = SleepTimeConsolidator(runtime_root)

    def _loop() -> None:
        while True:
            time.sleep(interval_sec)
            try:
                consolidator.maybe_run_nightly()
            except Exception:
                pass

    t = threading.Thread(target=_loop, name="eva-sleep-consolidator", daemon=True)
    t.start()
    return t
