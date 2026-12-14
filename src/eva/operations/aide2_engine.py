"""AIDE² Evolutionary Tree-Search, Self-Healing & Atomic Self-Update Engine for Eva.

Connects Eva's live brain and autonomous mind directly to `UnifiedSandboxEvaluator`
and `AtomicOverlayInstaller` (`eva.operations.unified_sandbox`) so Eva can:
1. Record and diagnose runtime/tool/integration faults automatically (`incidents`) and
   actively self-heal degraded leases, daemons, permissions, and capabilities.
2. Read her own source modules (`src/eva/...`) and evolve verified patches or new
   modules inside an isolated sandbox (`AST + import-closure + pytest/oracle`),
   promoting winners atomically via `AtomicOverlayInstaller` with SHA-256 backups
   and automatic rollback on any health/test failure.
3. Run genuine AIDE² tree search (`draft -> debug -> improve` nodes with parent links,
   hypotheses, benchmark test cases, and quantitative scores) to continuously improve
   her own capabilities and creations over time.
"""

from __future__ import annotations

from datetime import UTC, datetime
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Callable, Mapping

from eva.data_paths import appliance_state_candidates
from eva.operations.model_credentials import _jwt_expiry_epoch, maybe_refresh_codex_authority
from eva.operations.unified_sandbox import (
    AtomicOverlayInstaller,
    SandboxCandidateFile,
    SandboxEvaluationMode,
    UnifiedSandboxEvaluator,
)

# Security boundary: Eva may inspect & evolve operational, adapter, and application modules,
# while cryptographic authority, secret loaders, and core safety gates remain immutable.
_PROTECTED_SOURCE_PREFIXES: tuple[str, ...] = (
    "adapters/credentials/",
    "bootstrap/restore_",
    "operations/restore_activation.py",
    "operations/installer_identity_storage.py",
    "application/conversation.py",
    "adapters/model/tool_namespaces.py",
    "providers/runtime.py",
    "bootstrap/runtime.py",
)


def _utc_now_iso() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    raw = (json.dumps(payload, indent=2, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        try:
            os.chmod(tmp_path, 0o600)
        except OSError:
            pass
        with os.fdopen(fd, "wb", closefd=True) as fh:
            fh.write(raw)
            fh.flush()
        os.replace(tmp_path, path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


class Aide2SelfEvolutionEngine:
    """Persistent AIDE² solution-tree, active self-healing, and sandboxed self-update engine."""

    _LOCK = threading.Lock()

    def __init__(
        self,
        *,
        runtime_root: Path,
        repo_root: Path | None = None,
        codex_auth_file: Path | None = None,
    ) -> None:
        self.runtime_root = Path(runtime_root)
        self.mp_dir = self.runtime_root / "work" / "model-providers"
        self.state_file = self.mp_dir / "aide2-state.json"
        self.backups_dir = self.mp_dir / "aide2-backups"
        if repo_root is not None:
            self.repo_root = Path(repo_root).resolve()
        else:
            # Resolve from .../src/eva/operations/aide2_engine.py -> repo root
            self.repo_root = Path(__file__).resolve().parents[3]
        self.eva_src_root = (self.repo_root / "src" / "eva").resolve()
        self.codex_auth_file = (
            Path(codex_auth_file)
            if codex_auth_file is not None
            else Path(os.environ.get("HOME", "/home/jaapfrank")) / ".codex" / "auth.json"
        )

    def _load_state_unlocked(self) -> dict[str, Any]:
        default_doc: dict[str, Any] = {
            "contract": "EvaAide2EvolutionState/v1",
            "updated_at": "",
            "incidents": [],
            "trees": {},
            "installed_updates": [],
            "self_heal_actions": [],
        }
        if not self.state_file.is_file() or self.state_file.is_symlink():
            return default_doc
        try:
            parsed = json.loads(self.state_file.read_text(encoding="utf-8"))
            if isinstance(parsed, dict):
                for k, v in default_doc.items():
                    parsed.setdefault(k, v)
                # Auto-close legacy one-off scratch-script incidents (`engineering:*`) so they never trigger endless 4h AIDE² loops!
                changed_legacy = False
                for inc_item in parsed.get("incidents") or []:
                    if (
                        isinstance(inc_item, dict)
                        and inc_item.get("status") != "resolved"
                        and str(inc_item.get("source") or "").startswith("engineering:")
                    ):
                        inc_item["status"] = "resolved"
                        inc_item["resolved_at"] = _utc_now_iso()
                        inc_item["resolution_note"] = "Tijdelijke engineering-scriptfout automatisch afgesloten"
                        changed_legacy = True
                if changed_legacy:
                    try:
                        self._save_state_unlocked(parsed)
                    except OSError:
                        pass
                return parsed
        except (OSError, ValueError):
            pass
        return default_doc

    def _save_state_unlocked(self, doc: dict[str, Any]) -> None:
        doc["updated_at"] = _utc_now_iso()
        _atomic_write_json(self.state_file, doc)

    def queue_skill_check(self, cid, digest, cases):
        """Keep a failed synthetic example separate from the installed skill."""
        with self._LOCK:
            doc = self._load_state_unlocked()
            pending = doc.setdefault("pending_skill_checks", {})
            pending[cid] = {"sha256": digest, "cases": cases, "at": _utc_now_iso()}
            if len(pending) > 64:
                oldest = min((k for k in pending if k != cid), key=lambda k: pending[k]["at"])
                del pending[oldest]
            self._save_state_unlocked(doc)

    def pending_skill_checks(self):
        with self._LOCK:
            return self._load_state_unlocked().get("pending_skill_checks", {})

    def clear_skill_check(self, cid, digest):
        with self._LOCK:
            doc = self._load_state_unlocked()
            pending = doc.get("pending_skill_checks", {})
            if pending.get(cid, {}).get("sha256") == digest:
                del pending[cid]
                self._save_state_unlocked(doc)

    def select_tested_skill(self, result, digest):
        """Record the selected version only after the installed file was read back."""
        with self._LOCK:
            doc = self._load_state_unlocked()
            tree = doc.get("trees", {}).get(result["tree_id"])
            if not tree:
                return
            node = next((item for item in tree["nodes"] if item["node_id"] == result["node"]["node_id"]), None)
            if not node or not node["passed"] or node["candidate_sha256"] != digest:
                return
            # A perfect score on an older suite is not a comparable reference.
            tree.update(best_node_id=node["node_id"], best_score=node["score"])
            self._save_state_unlocked(doc)
            result.update(promoted_as_best=True, best_node_id=node["node_id"], best_score=node["score"])

    def record_skill_check(self, report: Mapping[str, Any]) -> None:
        """Publish aggregate measurements only. Never copy inputs, results or source."""
        with self._LOCK:
            doc = self._load_state_unlocked()
            doc["skill_check"] = dict(report)
            self._save_state_unlocked(doc)

    def summary(self) -> dict[str, Any]:
        """Compact summary for Eva's 3D Stage, Living Cortex, and MCP status."""
        with self._LOCK:
            doc = self._load_state_unlocked()
        incidents = [i for i in (doc.get("incidents") or []) if isinstance(i, dict)]
        open_inc = [i for i in incidents if i.get("status") != "resolved"]
        trees = doc["trees"] if isinstance(doc.get("trees"), dict) else {}
        tree_summaries = []
        for tid, t in sorted(trees.items(), key=lambda pair: str(pair[1].get("updated_at", "")) if isinstance(pair[1], dict) else "")[-8:]:
            if not isinstance(t, dict):
                continue
            nodes = t.get("nodes") if isinstance(t.get("nodes"), list) else []
            tree_summaries.append(
                {
                    "tree_id": tid,
                    "goal": str(t.get("goal") or "")[:120],
                    "target_kind": str(t.get("target_kind") or "capability"),
                    "node_count": len(nodes),
                    "best_node_id": str(t.get("best_node_id") or ""),
                    "best_score": t.get("best_score", 0),
                    "updated_at": str(t.get("updated_at") or ""),
                }
            )
        updates = [u for u in (doc.get("installed_updates") or []) if isinstance(u, dict)]
        heals = [h for h in (doc.get("self_heal_actions") or []) if isinstance(h, dict)]
        return {
            "open_incidents_count": len(open_inc),
            "open_incidents": open_inc[-6:],
            "trees_count": len(trees),
            "skill_check": doc.get("skill_check") or {},
            "trees": list(reversed(tree_summaries)),
            "installed_updates": updates[-6:],
            "recent_self_heals": heals[-6:],
            "updated_at": str(doc.get("updated_at") or ""),
        }

    # ------------------------------------------------------------------
    # 1. Automatic Fault / Incident Capture & Resolution
    # ------------------------------------------------------------------

    def record_incident(
        self,
        *,
        source: str,
        error_text: str,
        context: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        clean_err = re.sub(r"\s+", " ", str(error_text or "")).strip()[:600]
        if not clean_err:
            return {"recorded": False}
        fp = hashlib.sha256(f"{source}:{clean_err[:180]}".encode("utf-8")).hexdigest()[:16]
        now_iso = _utc_now_iso()
        with self._LOCK:
            doc = self._load_state_unlocked()
            incidents: list[dict[str, Any]] = [
                dict(x) for x in (doc.get("incidents") or []) if isinstance(x, dict)
            ]
            existing = next((x for x in incidents if x.get("fingerprint") == fp), None)
            if existing is not None:
                existing["occurrences"] = int(existing.get("occurrences", 1)) + 1
                existing["last_seen_at"] = now_iso
                existing["error_text"] = clean_err
                if existing.get("status") == "resolved":
                    existing["status"] = "open"
                if context:
                    existing["context"] = {str(k): str(v)[:200] for k, v in list(context.items())[:8]}
                entry = existing
            else:
                entry = {
                    "incident_id": f"inc_{fp}",
                    "fingerprint": fp,
                    "source": str(source)[:80],
                    "error_text": clean_err,
                    "status": "open",
                    "occurrences": 1,
                    "first_seen_at": now_iso,
                    "last_seen_at": now_iso,
                    "context": {str(k): str(v)[:200] for k, v in list((context or {}).items())[:8]},
                }
                incidents.append(entry)
            doc["incidents"] = incidents[-32:]
            self._save_state_unlocked(doc)
        return {"recorded": True, "incident": entry}

    def mark_incident_resolved(self, incident_id_or_source: str, resolution_note: str) -> bool:
        needle = str(incident_id_or_source or "").strip().lower()
        if not needle:
            return False
        changed = False
        now_iso = _utc_now_iso()
        with self._LOCK:
            doc = self._load_state_unlocked()
            for item in doc.get("incidents") or []:
                if not isinstance(item, dict) or item.get("status") == "resolved":
                    continue
                if (
                    str(item.get("incident_id") or "").lower() == needle
                    or str(item.get("fingerprint") or "").lower() == needle
                    or (str(item.get("source") or "").lower() == needle if needle.startswith("capability:")
                        else needle in str(item.get("source") or "").lower())
                ):
                    item["status"] = "resolved"
                    item["resolved_at"] = now_iso
                    item["resolution_note"] = str(resolution_note)[:260]
                    changed = True
            if changed:
                self._save_state_unlocked(doc)
        return changed

    # ------------------------------------------------------------------
    # 2. Hardware, Audio, Network & Runtime Diagnostics + Active Self-Healing
    # ------------------------------------------------------------------

    def diagnose_and_self_heal(self, *, auto_repair: bool = True) -> dict[str, Any]:
        """Inspect host hardware, audio/wake-word, model lease, containers & services, and self-heal faults."""
        checks: dict[str, Any] = {}
        repaired_actions: list[str] = []

        # A. Host CPU / RAM / Disk / Audio / Video Hardware
        cpu_count = os.cpu_count() or 1
        load_1m = round(os.getloadavg()[0], 2) if hasattr(os, "getloadavg") else 0.0
        ram_total_gib = 0.0
        ram_avail_gib = 0.0
        meminfo = Path("/proc/meminfo")
        if meminfo.is_file():
            try:
                raw_mem = meminfo.read_text(encoding="utf-8", errors="ignore")
                mt = re.search(r"MemTotal:\s+(\d+)\s+kB", raw_mem)
                ma = re.search(r"MemAvailable:\s+(\d+)\s+kB", raw_mem)
                if mt:
                    ram_total_gib = round(int(mt.group(1)) / (1024 * 1024), 2)
                if ma:
                    ram_avail_gib = round(int(ma.group(1)) / (1024 * 1024), 2)
            except OSError:
                pass
        disk_usage = shutil.disk_usage(str(self.runtime_root if self.runtime_root.exists() else Path("/")))
        disk_free_gib = round(disk_usage.free / (1024**3), 2)

        sound_cards: list[str] = []
        asound = Path("/proc/asound/cards")
        if asound.is_file():
            try:
                sound_cards = [ln.strip() for ln in asound.read_text(encoding="utf-8", errors="ignore").splitlines() if ln.strip()][:6]
            except OSError:
                pass
        video_devs = [p.name for p in sorted(Path("/dev").glob("video*"))][:6] if Path("/dev").is_dir() else []
        vosk_ready = (self.runtime_root / "wakeword" / "vosk-model-small-nl-0.22" / "conf").is_dir()

        checks["hardware"] = {
            "cpu_cores": cpu_count,
            "load_1m": load_1m,
            "ram_total_gib": ram_total_gib,
            "ram_available_gib": ram_avail_gib,
            "disk_free_gib": disk_free_gib,
            "alsa_sound_cards": sound_cards,
            "video_devices": video_devs,
            "vosk_nl_wakeword_model_ready": vosk_ready,
            "healthy": disk_free_gib >= 1.5 and (ram_avail_gib == 0.0 or ram_avail_gib >= 0.35),
        }

        # B. Model OAuth Lease Health + Automatic Self-Healing Refresh
        lease_file = self.runtime_root / "model-lease" / "auth.json"
        lease_valid = False
        lease_hours_remaining: float | None = None
        for cand in (lease_file, self.codex_auth_file):
            if cand.is_file():
                try:
                    raw_auth = json.loads(cand.read_text(encoding="utf-8"))
                    tok_obj = raw_auth.get("tokens") if isinstance(raw_auth.get("tokens"), dict) else raw_auth
                    acc_tok = str(tok_obj.get("access_token") or "")
                    exp_ts = _jwt_expiry_epoch(acc_tok) if acc_tok else None
                    if exp_ts is not None:
                        rem_h = round((exp_ts - time.time()) / 3600.0, 2)
                        lease_hours_remaining = rem_h
                        if rem_h > 0.2:
                            lease_valid = True
                            break
                except Exception:
                    pass

        if auto_repair and (not lease_valid or (lease_hours_remaining is not None and lease_hours_remaining < 24.0)):
            if self.codex_auth_file.is_file() and maybe_refresh_codex_authority(self.codex_auth_file, renew_within_seconds=86400.0):
                repaired_actions.append("Codex OAuth model-lease proactief vernieuwd vóór verloop")
                lease_valid = True
                self.mark_incident_resolved("model_lease", "Automatisch vernieuwd via AIDE² self-heal")

        checks["model_lease"] = {
            "valid": lease_valid,
            "hours_remaining": lease_hours_remaining,
            "lease_bytes": lease_file.stat().st_size if lease_file.is_file() else 0,
        }

        # C. TCP Port Probes (Core :44710, Owner :44711, Gateway :44712, Hindsight :8888, Stage :8765/:8766)
        def _tcp_ok(host: str, port: int) -> bool:
            try:
                with socket.create_connection((host, port), timeout=1.0):
                    return True
            except OSError:
                return False

        ports_status = {
            "living_core_44710": _tcp_ok("127.0.0.1", 44710),
            "owner_proxy_44711": _tcp_ok("127.0.0.1", 44711),
            "mcp_gateway_44712": _tcp_ok("127.0.0.1", 44712),
            "hindsight_memory_8888": _tcp_ok("127.0.0.1", 8888) or _tcp_ok("127.0.0.1", 44672),
            "stage_http_8765": _tcp_ok("127.0.0.1", 8765),
            "stage_https_8766": _tcp_ok("127.0.0.1", 8766),
        }

        # Auto-restart down background services on Linux when sudo systemctl is available (never kill self!)
        if auto_repair:
            try:
                from eva.contracts.canonical_json import canonical_json_bytes
                from eva.operations.appliance_mcp_gateway import build_appliance_gateway_catalog
                from eva.operations.installer_identity_storage import atomic_write_private

                priv_dir = self.runtime_root / "private"
                if priv_dir.is_dir():
                    os.chmod(priv_dir, 0o700)
                    cat_file = priv_dir / "mcp-gateway-catalog.json"
                    fresh_cat = canonical_json_bytes(build_appliance_gateway_catalog())
                    if cat_file.is_file() and cat_file.read_bytes() != fresh_cat:
                        os.chmod(cat_file, 0o600)
                        atomic_write_private(cat_file, fresh_cat)
                        repaired_actions.append("Verzegelde `mcp-gateway-catalog.json` automatisch bijgewerkt")
            except Exception:
                pass

        if auto_repair and os.name != "nt" and shutil.which("systemctl"):
            svc_port_map = (
                ("owner_proxy_44711", "eva2-local-owner.service"),
                ("living_core_44710", "eva2-local-core.service"),
            )
            for key, unit_name in svc_port_map:
                if not ports_status[key]:
                    subprocess.run(
                        ["sudo", "-n", "systemctl", "reset-failed", unit_name],  # noqa: S603,S607
                        capture_output=True,
                        text=True,
                        timeout=6.0,
                        check=False,
                    )
                    res = subprocess.run(
                        ["sudo", "-n", "systemctl", "restart", unit_name],  # noqa: S603,S607
                        capture_output=True,
                        text=True,
                        timeout=12.0,
                        check=False,
                    )
                    if res.returncode == 0:
                        time.sleep(1.2)
                        ports_status[key] = _tcp_ok("127.0.0.1", int(key.rsplit("_", 1)[1]))
                        repaired_actions.append(f"Service `{unit_name}` automatisch herstart en hersteld")

            if Path("/etc/systemd/system/eva2-local-worker.service").is_file():
                w_st = subprocess.run(
                    ["systemctl", "is-active", "eva2-local-worker.service"],  # noqa: S603,S607
                    capture_output=True,
                    text=True,
                    timeout=4.0,
                    check=False,
                )
                ports_status["delegated_worker"] = (w_st.stdout or "").strip() == "active"
                if not ports_status["delegated_worker"]:
                    subprocess.run(
                        ["sudo", "-n", "systemctl", "reset-failed", "eva2-local-worker.service"],  # noqa: S603,S607
                        capture_output=True,
                        text=True,
                        timeout=6.0,
                        check=False,
                    )
                    w_res = subprocess.run(
                        ["sudo", "-n", "systemctl", "restart", "eva2-local-worker.service"],  # noqa: S603,S607
                        capture_output=True,
                        text=True,
                        timeout=12.0,
                        check=False,
                    )
                    if w_res.returncode == 0:
                        ports_status["delegated_worker"] = True
                        repaired_actions.append("Service `eva2-local-worker.service` automatisch herstart en gesynchroniseerd")

        checks["services_and_ports"] = ports_status

        # D. Home Assistant LAN & Token Probe
        ha_info: dict[str, Any] = {"configured": False, "reachable": False, "token_status": "unconfigured"}
        app_state_candidates = appliance_state_candidates(self.runtime_root, include_legacy_workspace=False)
        ha_url = os.environ.get("EVA_HOME_ASSISTANT_URL", "").strip()
        for st_p in app_state_candidates:
            if st_p.is_file():
                try:
                    st_d = json.loads(st_p.read_text(encoding="utf-8"))
                    ha_url = str((st_d.get("modules") or {}).get("smart_home", {}).get("url") or ha_url).strip()
                    break
                except Exception:
                    pass
        ha_tok_file = self.runtime_root / "secrets" / "home-assistant-token"
        if ha_url:
            ha_info["url"] = ha_url
            ha_info["configured"] = ha_tok_file.is_file()
            try:
                from urllib.parse import urlsplit
                p_ha = urlsplit(ha_url)
                ha_host = p_ha.hostname or "homeassistant.local"
                ha_port = p_ha.port or (443 if p_ha.scheme == "https" else 8123)
                ha_info["reachable"] = _tcp_ok(ha_host, ha_port)
                if ha_info["reachable"] and ha_tok_file.is_file():
                    from eva.adapters.connectors.home_assistant_rooms import ha_http_request
                    tok_s = ha_tok_file.read_text(encoding="utf-8").strip()
                    st_c, _, _ = ha_http_request(ha_url.rstrip("/"), tok_s, "GET", "/api/", timeout=2.0, max_bytes=4096)
                    if 200 <= st_c < 300:
                        ha_info["token_status"] = "ok"
                    elif st_c in {401, 403}:
                        ha_info["token_status"] = f"auth_invalid_http_{st_c}"
                    else:
                        ha_info["token_status"] = f"http_{st_c}"
            except Exception as exc:
                ha_info["error"] = str(exc)[:120]
        checks["smart_home_bridge"] = ha_info

        if repaired_actions:
            now_iso = _utc_now_iso()
            with self._LOCK:
                doc = self._load_state_unlocked()
                heals = [dict(h) for h in (doc.get("self_heal_actions") or []) if isinstance(h, dict)]
                for act in repaired_actions:
                    heals.append({"action": act, "healed_at": now_iso})
                doc["self_heal_actions"] = heals[-24:]
                self._save_state_unlocked(doc)

        state_sum = self.summary()
        return {
            "ok": True,
            "checks": checks,
            "repaired_actions": repaired_actions,
            "open_incidents": state_sum["open_incidents"],
            "evolution_trees": state_sum["trees"][:4],
        }

    # ------------------------------------------------------------------
    # 3. Safe Self-Inspection of Eva's Own Codebase (`src/eva/...`)
    # ------------------------------------------------------------------

    @staticmethod
    def _normalize_eva_rel_path(rel_path: str) -> str:
        clean = str(rel_path or "").strip().replace("\\", "/").lstrip("/")
        for prefix in ("src/eva/", "eva/"):
            if clean.startswith(prefix):
                clean = clean[len(prefix) :]
        return clean

    @classmethod
    def is_protected_source_path(cls, rel_path: str) -> bool:
        norm = cls._normalize_eva_rel_path(rel_path)
        return any(norm == p.rstrip("/") or norm.startswith(p) for p in _PROTECTED_SOURCE_PREFIXES)

    @classmethod
    def is_worker_sealed_source_path(cls, rel_path: str) -> bool:
        """Protect all `eva2-core` <-> `eva2-local-worker` SHA-256 sealed modules (digital, research, household, providers)."""
        norm = cls._normalize_eva_rel_path(rel_path)
        try:
            from eva.bootstrap.delegated_digital_composition import _EXECUTION_SOURCES
            from eva.bootstrap.delegated_work_provider import _source_hashes
            from eva.providers.bundled import bundled_provider_factories

            sealed: set[str] = set(_EXECUTION_SOURCES) | set(_source_hashes().keys()) | {
                "bootstrap/delegated_research.py",
                "bootstrap/delegated_work_owner_service.py",
                "adapters/postgres/delegated_work_actions.py",
                "application/research.py",
                "adapters/model/research_tools.py",
                "adapters/model/pydantic_conversation.py",
                "adapters/model/research_transport.py",
                "adapters/postgres/external_conversation_tools.py",
                "adapters/postgres/conversation_actions.py",
                "adapters/postgres/conversation_journal.py",
                "application/cancellation.py",
                "application/orchestration.py",
                "bootstrap/household_research_policy.py",
                "bootstrap/household_work.py",
                "bootstrap/household_voice.py",
                "application/memory_audience.py",
                "adapters/postgres/household_work_sessions.py",
                "bootstrap/household_work_composition.py",
                "adapters/postgres/scoped_delegated_work_actions.py",
            }
            for fac in bundled_provider_factories():
                sealed.update(str(x) for x in getattr(fac, "execution_sources", ()))
            return norm in sealed
        except Exception:
            return True

    def read_own_source(
        self,
        relative_path: str,
        *,
        start_line: int = 1,
        end_line: int = 220,
    ) -> dict[str, Any]:
        raw_in = str(relative_path or "").strip()
        if raw_in.lower().startswith(("zoek:", "search:", "grep:")):
            query = raw_in.split(":", 1)[1].strip()
            return self.search_own_source(query)
        norm = self._normalize_eva_rel_path(raw_in)
        if not norm or ".." in Path(norm).parts or not norm.endswith(".py"):
            if norm and ".." not in Path(norm).parts:
                return self.search_own_source(norm)
            return {
                "ok": False,
                "message_nl": (
                    "Geef een relatief `.py`-pad onder `src/eva/` op (bijv. `operations/appliance_fastpath.py`, "
                    "`adapters/api/immersive_stage_html.py`, `operations/appliance_realtime_voice.py`) "
                    "of gebruik `zoek:<trefwoord>` om door alle bronbestanden te zoeken."
                ),
            }
        target = (self.eva_src_root / norm).resolve()
        if not target.is_relative_to(self.eva_src_root) or not target.is_file():
            # Automatic fuzzy filename + content search across all non-protected Eva modules
            stem_q = Path(norm).stem
            search_hit = self.search_own_source(stem_q)
            avail = sorted(
                str(p.relative_to(self.eva_src_root)).replace("\\", "/")
                for sub in ("operations", "adapters/api", "bootstrap")
                if (self.eva_src_root / sub).is_dir()
                for p in (self.eva_src_root / sub).glob("*.py")
                if not self.is_protected_source_path(str(p.relative_to(self.eva_src_root)))
            )[:45]
            return {
                "ok": False,
                "message_nl": f"Bronbestand `{norm}` niet exact gevonden onder `src/eva/`; zie `zoekresultaten` en `beschikbare_modules`.",
                "zoekresultaten": search_hit.get("matches", [])[:12],
                "beschikbare_modules": avail,
            }
        lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
        s_idx = max(1, int(start_line or 1))
        e_idx = min(len(lines), max(s_idx, min(s_idx + 260, int(end_line or (s_idx + 200)))))
        numbered = "\n".join(f"{ln_no}: {lines[ln_no - 1]}" for ln_no in range(s_idx, e_idx + 1))
        return {
            "ok": True,
            "relative_path": norm,
            "total_lines": len(lines),
            "start_line": s_idx,
            "end_line": e_idx,
            "protected_from_write": self.is_protected_source_path(norm),
            "source_excerpt": numbered,
        }

    def search_own_source(self, query: str) -> dict[str, Any]:
        """Search across Eva's readable `src/eva/` Python codebase (`operations/`, `adapters/`, `bootstrap/`, `application/`)."""
        q = str(query or "").strip()
        if not q:
            return {"ok": False, "matches": [], "message_nl": "Geef een zoekterm op."}
        q_low = q.lower()
        tokens = [t for t in re.split(r"\W+", q_low) if len(t) >= 3][:6]
        matches: list[dict[str, Any]] = []
        if self.eva_src_root.is_dir():
            for py_file in sorted(self.eva_src_root.rglob("*.py")):
                rel = str(py_file.relative_to(self.eva_src_root)).replace("\\", "/")
                if "__pycache__" in rel or self.is_protected_source_path(rel):
                    continue
                try:
                    txt = py_file.read_text(encoding="utf-8", errors="ignore")
                except OSError:
                    continue
                low_txt = txt.lower()
                if q_low in rel.lower() or q_low in low_txt or (tokens and all(t in low_txt for t in tokens)):
                    hit_lines: list[str] = []
                    for idx, ln in enumerate(txt.splitlines(), 1):
                        ln_low = ln.lower()
                        if q_low in ln_low or any(t in ln_low for t in tokens):
                            hit_lines.append(f"L{idx}: {ln.strip()[:140]}")
                            if len(hit_lines) >= 4:
                                break
                    matches.append({"relative_path": rel, "matching_lines": hit_lines})
                    if len(matches) >= 20:
                        break
        return {
            "ok": True,
            "query": q,
            "match_count": len(matches),
            "matches": matches,
        }

    # ------------------------------------------------------------------
    # 4. AIDE² Tree Node Recording & Quantitative Scoring
    # ------------------------------------------------------------------

    def record_aide2_node(
        self,
        *,
        tree_id: str,
        goal: str,
        target_kind: str,
        stage: str,
        hypothesis: str,
        passed: bool,
        score: float,
        candidate_sha256: str,
        parent_node_id: str = "",
        metrics: Mapping[str, Any] | None = None,
        error_trace: str = "",
    ) -> dict[str, Any]:
        clean_tid = re.sub(r"[^a-z0-9_-]+", "_", (tree_id or "aide2_default").lower()).strip("_-")[:60] or "aide2_tree"
        node_id = f"n_{secrets.token_hex(4)}"
        now_iso = _utc_now_iso()
        bounded_score = round(max(0.0, min(1.0, float(score))), 4)

        with self._LOCK:
            doc = self._load_state_unlocked()
            trees = doc.setdefault("trees", {})
            tree = trees.get(clean_tid)
            if not isinstance(tree, dict):
                tree = {
                    "tree_id": clean_tid,
                    "goal": str(goal or clean_tid)[:200],
                    "target_kind": str(target_kind or "capability"),
                    "created_at": now_iso,
                    "updated_at": now_iso,
                    "best_node_id": "",
                    "best_score": -1.0,
                    "nodes": [],
                }
                trees[clean_tid] = tree

            nodes = [dict(n) for n in (tree.get("nodes") or []) if isinstance(n, dict)]
            eff_parent = parent_node_id or str(tree.get("best_node_id") or (nodes[-1]["node_id"] if nodes else ""))
            node = {
                "node_id": node_id,
                "parent_node_id": eff_parent,
                "stage": stage if stage in {"draft", "debug", "improve"} else "draft",
                "hypothesis": str(hypothesis or "")[:280],
                "passed": bool(passed),
                "score": bounded_score,
                "candidate_sha256": str(candidate_sha256)[:64],
                "metrics": dict(metrics or {}),
                "error_trace": str(error_trace or "")[:400],
                "created_at": now_iso,
            }
            nodes.append(node)
            tree["nodes"] = nodes[-24:]
            tree["updated_at"] = now_iso
            if goal:
                tree["goal"] = str(goal)[:200]

            promoted_as_best = False
            if passed and not node["metrics"].get("suite_sha256") and bounded_score > float(tree.get("best_score", -1.0)):
                tree["best_node_id"] = node_id
                tree["best_score"] = bounded_score
                promoted_as_best = True

            self._save_state_unlocked(doc)

        return {
            "tree_id": clean_tid,
            "node": node,
            "promoted_as_best": promoted_as_best,
            "best_node_id": tree["best_node_id"],
            "best_score": tree["best_score"],
            "total_nodes": len(tree["nodes"]),
        }

    # ------------------------------------------------------------------
    # 5. Sandboxed Self-Update (`UnifiedSandboxEvaluator` + `AtomicOverlayInstaller`)
    # ------------------------------------------------------------------

    def evaluate_and_apply_self_update(
        self,
        *,
        tree_id: str,
        goal: str,
        hypothesis: str,
        mode: SandboxEvaluationMode,
        candidate_files: Mapping[str, str],
        validation_python: str = "",
        pytest_target: str = "",
        apply_live: bool = False,
        post_install_callback: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        """Evaluate a multi-file Eva source patch/module in `UnifiedSandboxEvaluator` and optionally install with rollback."""
        if not candidate_files:
            return {"ok": False, "message_nl": "Geen kandidaat-bronbestanden opgegeven."}
        if not self.eva_src_root.is_dir():
            return {"ok": False, "message_nl": f"Bronmap `{self.eva_src_root}` niet beschikbaar."}

        files_list: list[SandboxCandidateFile] = []
        for raw_rel, content in candidate_files.items():
            norm = self._normalize_eva_rel_path(raw_rel)
            if self.is_protected_source_path(norm):
                return {
                    "ok": False,
                    "status": "protected_boundary_refused",
                    "message_nl": (
                        f"Veiligheidsgrens: `{norm}` valt onder Eva's beschermde autoriteits-/geheimengrens "
                        "en mag niet door zelf-updates worden overschreven."
                    ),
                }
            if apply_live and self.is_worker_sealed_source_path(norm):
                return {
                    "ok": False,
                    "status": "worker_seal_protected",
                    "message_nl": (
                        f"Release-seal bescherming: `{norm}` is onderdeel van de gedeelde SHA-256 koppeling met "
                        "`eva2-local-worker`. Gebruik `evolueer_vaardigheid` (`build_and_run_capability`), "
                        "`maak_en_publiceer_creatie` of een losse `operations/`-plugin zodat de worker actief blijft."
                    ),
                }
            try:
                files_list.append(SandboxCandidateFile(relative_path=norm, content=str(content)))
            except ValueError as exc:
                return {"ok": False, "message_nl": f"Ongeldig kandidaatpad `{raw_rel}`: {exc}"}

        files_tuple = tuple(files_list)
        clean_pytest = str(pytest_target or "").strip().replace("\\", "/").lstrip("/")

        def _sandbox_runner(sandbox_eva_root: Path) -> tuple[int, int, str | None]:
            # `sandbox_eva_root` is `<tmp>/eva`, so `<tmp>` on PYTHONPATH shadows `eva.*` cleanly!
            sandbox_parent = sandbox_eva_root.parent
            env = dict(os.environ)
            existing_pp = env.get("PYTHONPATH", "")
            env["PYTHONPATH"] = (
                f"{sandbox_parent}{os.pathsep}{self.repo_root / 'src'}"
                + (f"{os.pathsep}{existing_pp}" if existing_pp else "")
            )

            passed_checks = 0
            # 1. Import every modified module inside an isolated subprocess against the sandbox tree
            mod_names = [
                "eva." + f.relative_path[:-3].replace("/", ".").removesuffix(".__init__")
                for f in files_tuple
            ]
            imp_code = (
                "import importlib\n"
                + "\n".join(f"importlib.import_module({m!r})" for m in mod_names)
                + ("\n" + validation_python if validation_python.strip() else "")
            )
            proc = subprocess.run(
                [sys.executable, "-c", imp_code],  # noqa: S603
                cwd=str(self.repo_root),
                env=env,
                capture_output=True,
                text=True,
                timeout=25.0,
                check=False,
            )
            if proc.returncode != 0:
                err_out = (proc.stderr or proc.stdout or "Sandbox import/validatie faalde").strip()[-400:]
                return 0, 1, err_out
            passed_checks += len(mod_names) + (1 if validation_python.strip() else 0)

            # 2. Optional targeted pytest verification inside the sandbox PYTHONPATH
            if clean_pytest:
                pt_path = (self.repo_root / clean_pytest).resolve()
                if not pt_path.is_relative_to(self.repo_root) or not pt_path.exists():
                    return passed_checks, 1, f"Pytest pad niet gevonden: {clean_pytest}"
                pt_proc = subprocess.run(
                    [sys.executable, "-m", "pytest", "-q", str(pt_path)],  # noqa: S603
                    cwd=str(self.repo_root),
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=45.0,
                    check=False,
                )
                if pt_proc.returncode != 0:
                    err_pt = (pt_proc.stdout + "\n" + pt_proc.stderr).strip()[-450:]
                    return passed_checks, 1, f"Pytest faalde in sandbox: {err_pt}"
                passed_checks += 3

            return max(1, passed_checks), 0, None

        t0 = time.monotonic()
        evaluator = UnifiedSandboxEvaluator(self.eva_src_root)
        eval_res = evaluator.evaluate(
            mode=mode,
            files=files_tuple,
            test_runner=_sandbox_runner,
        )
        elapsed_ms = round((time.monotonic() - t0) * 1000)
        score = 1.0 if eval_res.passed else (0.35 if eval_res.closure_imports else 0.0)

        tree_info = self.record_aide2_node(
            tree_id=tree_id or "eva_self_update",
            goal=goal or "Eva zelf-update / zelfherstel",
            target_kind="eva_source_patch",
            stage="improve" if mode == "dream_evolution" else ("debug" if mode == "self_repair" else "draft"),
            hypothesis=hypothesis,
            passed=eval_res.passed,
            score=score,
            candidate_sha256=eval_res.candidate_sha256,
            metrics={
                "closure_modules": len(eval_res.closure_imports),
                "test_passed": eval_res.test_passed,
                "elapsed_ms": elapsed_ms,
            },
            error_trace=eval_res.failure_reason or "",
        )

        if not eval_res.passed:
            return {
                "ok": False,
                "status": "sandbox_rejected",
                "candidate_sha256": eval_res.candidate_sha256,
                "failure_reason": eval_res.failure_reason,
                "aide2_tree": tree_info,
                "message_nl": (
                    f"Sandbox-evaluatie ving een fout op (niets geïnstalleerd, 100% veilig): {eval_res.failure_reason}. "
                    "Gebruik deze foutmelding voor een `debug`-stap in AIDE²."
                ),
            }

        if not apply_live:
            return {
                "ok": True,
                "status": "sandbox_verified_dry_run",
                "installed": False,
                "candidate_sha256": eval_res.candidate_sha256,
                "closure_count": len(eval_res.closure_imports),
                "aide2_tree": tree_info,
                "message_nl": "Kandidaat-update slaagde volledig voor AST-, import-closure- en sandboxtests (dry-run).",
            }

        # Persist durable rollback archive BEFORE AtomicOverlayInstaller mutates live tree
        update_id = f"upd_{int(time.time())}_{secrets.token_hex(3)}"
        snap_dir = self.backups_dir / update_id
        snap_manifest: dict[str, Any] = {"update_id": update_id, "files": {}}
        for item in files_tuple:
            live_target = self.eva_src_root / item.relative_path
            if live_target.is_file():
                bak_file = snap_dir / item.relative_path
                bak_file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                bak_file.write_bytes(live_target.read_bytes())
                snap_manifest["files"][item.relative_path] = "present"
            else:
                snap_manifest["files"][item.relative_path] = "absent"
        _atomic_write_json(snap_dir / "manifest.json", snap_manifest)

        def _post_install_verify() -> tuple[bool, str | None]:
            env = dict(os.environ)
            env["PYTHONPATH"] = str(self.repo_root / "src")
            mod_names = [
                "eva." + f.relative_path[:-3].replace("/", ".").removesuffix(".__init__")
                for f in files_tuple
            ]
            chk = subprocess.run(
                [
                    sys.executable,
                    "-c",
                    "import importlib\n" + "\n".join(f"importlib.import_module({m!r})" for m in mod_names),
                ],  # noqa: S603
                cwd=str(self.repo_root),
                env=env,
                capture_output=True,
                text=True,
                timeout=15.0,
                check=False,
            )
            if chk.returncode != 0:
                return False, (chk.stderr or chk.stdout or "Post-install import mislukte")[-300:]
            return True, None

        installer = AtomicOverlayInstaller(self.eva_src_root)
        receipt = installer.apply_with_rollback(
            evaluation=eval_res,
            files=files_tuple,
            post_install_verifier=_post_install_verify,
        )
        if not receipt.installed:
            return {
                "ok": False,
                "status": "rolled_back_automatically",
                "rolled_back": receipt.rolled_back,
                "failure_reason": receipt.failure_reason,
                "aide2_tree": tree_info,
                "message_nl": f"Post-install verificatie faalde; automatisch teruggedraaid: {receipt.failure_reason}",
            }

        with self._LOCK:
            doc = self._load_state_unlocked()
            updates = [dict(u) for u in (doc.get("installed_updates") or []) if isinstance(u, dict)]
            updates.append(
                {
                    "update_id": update_id,
                    "tree_id": tree_info["tree_id"],
                    "goal": goal[:180],
                    "hypothesis": hypothesis[:240],
                    "files": [f.relative_path for f in files_tuple],
                    "candidate_sha256": receipt.candidate_sha256,
                    "installed_at": _utc_now_iso(),
                    "rolled_back": False,
                }
            )
            doc["installed_updates"] = updates[-20:]
            self._save_state_unlocked(doc)

        if post_install_callback is not None:
            try:
                post_install_callback()
            except Exception:
                pass

        return {
            "ok": True,
            "status": "installed_and_verified",
            "installed": True,
            "update_id": update_id,
            "files": [f.relative_path for f in files_tuple],
            "candidate_sha256": receipt.candidate_sha256,
            "aide2_tree": tree_info,
            "message_nl": (
                f"Zelf-update `{update_id}` geslaagd in UnifiedSandbox en atomair geïnstalleerd "
                f"voor {', '.join(f.relative_path for f in files_tuple)} (inclusief automatische rollback-backup)!"
            ),
        }

    def rollback_self_update(self, update_id: str = "") -> dict[str, Any]:
        """Restore the exact pre-update files from `aide2-backups/<update_id>`."""
        with self._LOCK:
            doc = self._load_state_unlocked()
            updates = [dict(u) for u in (doc.get("installed_updates") or []) if isinstance(u, dict)]
            active = [u for u in updates if not u.get("rolled_back")]
            target_upd = (
                next((u for u in reversed(active) if u.get("update_id") == update_id), None)
                if update_id
                else (active[-1] if active else None)
            )
        if target_upd is None:
            return {"ok": False, "message_nl": "Geen actieve zelf-update gevonden om terug te draaien."}

        uid = str(target_upd["update_id"])
        snap_dir = self.backups_dir / uid
        man_path = snap_dir / "manifest.json"
        if not man_path.is_file():
            return {"ok": False, "message_nl": f"Rollback-backup voor `{uid}` niet gevonden op schijf."}

        manifest = json.loads(man_path.read_text(encoding="utf-8"))
        restored_files: list[str] = []
        for rel_path, status in (manifest.get("files") or {}).items():
            norm = self._normalize_eva_rel_path(rel_path)
            if self.is_protected_source_path(norm):
                continue
            dest = (self.eva_src_root / norm).resolve()
            if not dest.is_relative_to(self.eva_src_root):
                continue
            if status == "absent":
                dest.unlink(missing_ok=True)
            else:
                bak_f = snap_dir / norm
                if bak_f.is_file():
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    dest.write_bytes(bak_f.read_bytes())
            restored_files.append(norm)

        with self._LOCK:
            doc = self._load_state_unlocked()
            for u in doc.get("installed_updates") or []:
                if isinstance(u, dict) and u.get("update_id") == uid:
                    u["rolled_back"] = True
                    u["rolled_back_at"] = _utc_now_iso()
            self._save_state_unlocked(doc)

        return {
            "ok": True,
            "rolled_back_update_id": uid,
            "restored_files": restored_files,
            "message_nl": f"Zelf-update `{uid}` is veilig en volledig teruggedraaid ({', '.join(restored_files)}).",
        }


__all__ = ["Aide2SelfEvolutionEngine"]
