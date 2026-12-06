"""Host-side orchestration for Eva's 1-click character, module, and appliance wizard."""

from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass
from datetime import UTC, datetime
import hashlib
import hmac
import http.client
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import socket
import ssl
import stat
import subprocess
import sys
import threading
import time
from typing import Any, Callable, Iterator, Mapping
from urllib.parse import urlsplit
from uuid import uuid4

import alembic.command
import alembic.config
import sqlalchemy as sa

from eva.adapters.connectors.installer_agentmail_probe import (
    AgentMailInstallerReadOnlyProbe,
)
from eva.adapters.connectors.installer_home_assistant_probe import (
    HomeAssistantInstallerReadOnlyProbe,
)
from eva.adapters.connectors.telegram import (
    TelegramBotApiAdapter,
    TelegramBotReadOnlyProbe,
    probe_telegram_bot_username,
)
from eva.adapters.objects.identity_verifier import load_current_identity_pack
from eva.adapters.postgres.connection import sqlalchemy_postgres_dsn
from eva.application.appliance_setup import (
    CHARACTER_PRESETS,
    DASHBOARD_DOCUMENT_PATHS,
    HARDWARE_TIERS,
    MODULE_CATALOG,
    HardwareTier,
    ProactivityLevel,
    build_budget_for_tier,
    build_character_soul_markdown,
    get_character_preset,
    recommend_hardware_tier,
    render_character_preview,
)
from eva.application.living_onboarding import (
    detect_living_intent,
    parse_awakening_utterance,
)
from eva.application.qr_svg import render_qr_svg
from eva.application.installer import InstallerProviderProbeError
from eva.application.soul_markdown import (
    SoulMarkdownError,
    identity_to_soul_markdown,
    soul_markdown_to_draft,
)
from eva.contracts.canonical_json import canonical_json_bytes, canonical_sha256
from eva.contracts.runtime_budget import RuntimeResourceBudget, RuntimeResourceBudgetError
from eva.operations.identity_pack_lifecycle import (
    IdentityPackLifecycleError,
    bootstrap_identity_authority,
)
from eva.operations.appliance_fastpath import (
    ApplianceFastPathEngine,
    LocalDutchWakeWordDaemon,
)
from eva.adapters.connectors.home_assistant_rooms import ha_http_request
from eva.operations.appliance_mcp_gateway import (
    UniversalIntegrationHub,
    build_appliance_gateway_catalog,
    detect_local_unifi_console,
    ensure_gateway_runtime_files,
)
from eva.operations.appliance_pocket_voice import PocketVoiceHandoff
from eva.operations.appliance_realtime_voice import (
    current_codex_voice_call,
    REALTIME_MODEL_CATALOG,
    SUPPORTED_LANGUAGES_PUBLIC,
    RealtimeVoiceHub,
    VALID_REALTIME_MODELS,
    pick_dutch_filler_phrase,
    resolve_language_profile,
    run_gemini_live_bridge,
    synthesize_neural_dutch_mp3,
)
from eva.operations.initialize_dashboard_authority import initialize_dashboard_authority
from eva.operations.installer_identity_lifecycle import InstallerIdentityLifecycle
from eva.operations.installer_identity_storage import (
    atomic_write_private,
    read_private_artifact,
)
from eva.operations.installer_safety import owner_only_lock, require_owner_only_directory
from eva.operations.model_credentials import build_access_lease
from eva.operations.model_provider_settings import (
    MODEL_PROVIDER_PRESETS,
    ModelProviderSettings,
)


POSTGRES_IMAGE = (
    "docker.io/library/postgres@sha256:"
    "472efd9a66f2b2f1a5aeb18b28de74332e6ef88c2b93a1a5d812fb6db67a5f60"
)
HINDSIGHT_IMAGES_BY_ARCH = {
    "amd64": (
        "ghcr.io/vectorize-io/hindsight@sha256:"
        "a91efa369a79e236d29c1a641656021b26e94831aad0ab67ae8030d0c3b15182"
    ),
    "arm64": (
        "ghcr.io/vectorize-io/hindsight@sha256:"
        "86eeec6d5f762a17e37906d62b41ee708923eac58abdcd69197b9578df76d967"
    ),
}

_MAX_PAIRING_ATTEMPTS = 5
_PAIRING_WINDOW_SECONDS = 60.0
_SESSION_TTL_SECONDS = 12 * 3600
_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_URL_RE = re.compile(r"https://[A-Za-z0-9._~:/?#\[\]@!$&'()*+,;=%-]+")
_DEVICE_CODE_RE = re.compile(r"\b[A-Z0-9]{4,5}-[A-Z0-9]{4,5}\b")
_ALL_OPTIONAL_PROVIDER_IDS = ("telegram", "home_assistant", "agentmail")


class ApplianceSetupError(RuntimeError):
    """Domain/operational error presented safely to the wizard UI."""

    def __init__(self, message: str, *, status_code: int = 400) -> None:
        super().__init__(message)
        self.status_code = status_code


def _utc_now_iso() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _ensure_private_dir(path: Path) -> Path:
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.stat().st_mode & 0o077:
        os.chmod(path, 0o700)
    require_owner_only_directory(
        path,
        error=ApplianceSetupError,
        unavailable_message="privé werkmap is niet beschikbaar",
        invalid_message="privé werkmap moet alleen door de eigenaar leesbaar zijn",
    )
    return path


def _read_json_if_present(path: Path) -> dict[str, Any] | None:
    if not path.exists() and not path.is_symlink():
        return None
    try:
        raw = read_private_artifact(path, label=path.name)
        value = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError, RuntimeError) as exc:
        raise ApplianceSetupError(f"opgeslagen bestand {path.name} is ongeldig") from exc
    if not isinstance(value, dict):
        raise ApplianceSetupError(f"opgeslagen bestand {path.name} is geen object")
    return value


def _write_json_private(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    atomic_write_private(path, canonical_json_bytes(dict(payload)))


def _write_text_private(path: Path, content: str) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    atomic_write_private(path, content.encode("utf-8"))


def _format_pairing_code() -> str:
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    groups = [
        "".join(secrets.choice(alphabet) for _ in range(4))
        for _ in range(3)
    ]
    return "EVA-" + "-".join(groups)


def _hash_pairing_secret(secret: str, salt_hex: str) -> str:
    return hashlib.sha256(f"{salt_hex}:{secret}".encode("utf-8")).hexdigest()


def is_local_network_client(remote_host: str | None) -> bool:
    """Permit only loopback, RFC1918 private LAN, link-local, or ULA IPv6 clients."""
    if not remote_host:
        return True
    candidate = remote_host.strip()
    if candidate.startswith("[") and "]" in candidate:
        candidate = candidate[1 : candidate.index("]")]
    if "%" in candidate:
        candidate = candidate.split("%", 1)[0]
    try:
        addr = ipaddress.ip_address(candidate)
    except ValueError:
        return candidate in {"localhost", "testclient"}
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    return bool(
        addr.is_loopback
        or addr.is_private
        or addr.is_link_local
    )


_LAN_IPV4_CACHE: tuple[float, list[str]] | None = None


def _detect_lan_ipv4s() -> list[str]:
    """Return non-loopback private IPv4 addresses sorted with home LAN ranges first."""
    global _LAN_IPV4_CACHE
    now_m = time.monotonic()
    if (
        _LAN_IPV4_CACHE is not None
        and (now_m - _LAN_IPV4_CACHE[0]) < 30.0
        and "PYTEST_CURRENT_TEST" not in os.environ
    ):
        return list(_LAN_IPV4_CACHE[1])
    found: list[str] = []

    def _add(raw_ip: str) -> None:
        cand = raw_ip.strip()
        if cand == "10.255.255.254":
            return
        try:
            addr = ipaddress.ip_address(cand)
        except ValueError:
            return
        if not isinstance(addr, ipaddress.IPv4Address):
            return
        if addr.is_loopback or addr.is_link_local or not addr.is_private:
            return
        if cand not in found:
            found.append(cand)

    try:
        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            probe.connect(("192.0.2.1", 80))
            _add(probe.getsockname()[0])
        finally:
            probe.close()
    except OSError:
        pass

    ip_bin = shutil.which("ip")
    if ip_bin:
        try:
            res = subprocess.run(
                [ip_bin, "-4", "-o", "addr", "show", "scope", "global"],
                capture_output=True,
                text=True,
                check=False,
                timeout=1.5,
            )
            for line in res.stdout.splitlines():
                parts = line.split()
                if (
                    len(parts) >= 4
                    and parts[1] not in {"lo", "docker0"}
                    and not parts[1].startswith("br-")
                ):
                    _add(parts[3].split("/", 1)[0])
        except (OSError, subprocess.SubprocessError):
            pass

    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            if info[4] and isinstance(info[4][0], str):
                _add(info[4][0])
    except OSError:
        pass

    # In WSL2 NAT mode, eth0 only sees an internal 172.16-31.x.x Hyper-V subnet;
    # include the Windows host's real home Wi-Fi/Ethernet LAN IPv4 (192.168.x.x / 10.x.x.x)
    # so phone QR codes point to the reachable laptop IP on Wi-Fi.
    if not any(ip.startswith(("192.168.", "10.")) for ip in found):
        proc_ver = Path("/proc/version")
        ipconfig_exe = Path("/mnt/c/Windows/System32/ipconfig.exe")
        if proc_ver.is_file() and ipconfig_exe.is_file():
            try:
                if "microsoft" in proc_ver.read_text(encoding="utf-8", errors="ignore").lower():
                    ic_res = subprocess.run(
                        [str(ipconfig_exe)],
                        capture_output=True,
                        timeout=1.2,
                        check=False,
                    )
                    ic_txt = ic_res.stdout.decode("cp850", errors="ignore")
                    for m_ip in re.findall(
                        r"\b(?:192\.168|10\.\d{1,3})\.\d{1,3}\.\d{1,3}\b", ic_txt
                    ):
                        if not m_ip.endswith((".0", ".1", ".255")):
                            _add(m_ip)
            except (OSError, subprocess.SubprocessError):
                pass

    def _priority(ip_str: str) -> int:
        if ip_str.startswith("192.168."):
            return 0
        if ip_str.startswith("10."):
            return 1
        return 2

    res_ips = sorted(found, key=_priority)
    if "PYTEST_CURRENT_TEST" not in os.environ:
        _LAN_IPV4_CACHE = (now_m, res_ips)
    return list(res_ips)


def _detect_host_hardware() -> dict[str, Any]:
    cpu_count = os.cpu_count() or 2
    ram_gib = 8.0
    meminfo = Path("/proc/meminfo")
    if meminfo.is_file():
        try:
            for line in meminfo.read_text(encoding="utf-8", errors="ignore").splitlines():
                if line.startswith("MemTotal:"):
                    kb = int(line.split()[1])
                    ram_gib = round(kb / (1024 * 1024), 1)
                    break
        except (OSError, ValueError, IndexError):
            pass
    disk_free_gib = 50.0
    try:
        usage = shutil.disk_usage("/")
        disk_free_gib = round(usage.free / (1024**3), 1)
    except OSError:
        pass
    import platform

    raw_machine = platform.machine().lower()
    arch = "arm64" if raw_machine in {"aarch64", "arm64"} else "amd64"
    recommended = recommend_hardware_tier(ram_gib, cpu_count)
    return {
        "architecture": arch,
        "cpu_count": cpu_count,
        "ram_gib": ram_gib,
        "disk_free_gib": disk_free_gib,
        "recommended_tier": recommended,
        "hostname": socket.gethostname(),
        "lan_ips": _detect_lan_ipv4s(),
    }


def _parse_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, value = stripped.split("=", 1)
        values[key.strip()] = value.strip()
    return values


def _write_env_file(path: Path, values: Mapping[str, str]) -> None:
    lines = [f"{key}={values[key]}" for key in sorted(values)]
    _write_text_private(path, "\n".join(lines) + "\n")


@dataclass
class _CodexLoginProcess:
    process: subprocess.Popen[str]
    started_at: float
    verification_url: str | None = None
    user_code: str | None = None
    output_lines: list[str] | None = None
    done: bool = False
    error: str | None = None


@dataclass
class _TelegramMagicLinkSession:
    token: str
    person_name: str
    role: str
    bot_username: str
    deep_link: str
    qr_svg: str
    expires_at: float
    status: str = "waiting"
    linked_contact: dict[str, Any] | None = None
    error: str | None = None
    stop_flag: bool = False


_PAIRED_OWNER_FORMS = frozenset({"owner_pocket", "owner_browser"})
_PAIRED_SESSION_GRANT = re.compile(r"aps_[0-9a-f]{32}")


@dataclass(frozen=True)
class _ApplianceDevice:
    grant_id: str
    label: str
    form_factor: str


@dataclass(frozen=True)
class _ApplianceInvite:
    expires_at: float
    device: tuple[str, str] | None = None  # (label, form factor)


class ApplianceSetupService:
    """Stateful, fail-closed backend for the 1-click character, module, and appliance wizard."""

    def __init__(
        self,
        *,
        workspace: Path,
        runtime_root: Path,
        repo_root: Path,
        codex_auth_file: Path | None = None,
        core_base_url: str = "http://127.0.0.1:44710",
        dashboard_proxy_url: str = "http://127.0.0.1:44711",
        hindsight_url: str = "http://127.0.0.1:44672",
        dry_run_apply: bool = False,
        command_runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
        http_get_json: Callable[[str], tuple[int, dict[str, Any] | None]] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.workspace = _ensure_private_dir(Path(workspace))
        self.runtime_root = _ensure_private_dir(Path(runtime_root))
        self.repo_root = Path(repo_root)
        self.codex_auth_file = codex_auth_file or (Path.home() / ".codex" / "auth.json")
        self.core_base_url = core_base_url.rstrip("/")
        self.dashboard_proxy_url = dashboard_proxy_url.rstrip("/")
        self.hindsight_url = hindsight_url.rstrip("/")
        self.dry_run_apply = dry_run_apply
        self._run = command_runner or (
            lambda cmd, **kw: subprocess.run(
                cmd, capture_output=True, text=True, check=False, **kw
            )
        )
        self._http_get_json = http_get_json or self._default_http_get_json
        self._clock = clock
        self._lock = threading.Lock()
        self._sessions: dict[str, float] = {}
        self._session_wall_expiries: dict[str, int] = {}
        self._paired_devices: dict[str, _ApplianceDevice] = {}
        self._device_invites: dict[str, _ApplianceInvite] = {}
        self._failed_attempts: dict[str, list[float]] = {}
        self._codex_login: _CodexLoginProcess | None = None
        self._telegram_magic: _TelegramMagicLinkSession | None = None
        self._pairing_code_plain: str | None = None
        self.private_pocket_handoff: PocketVoiceHandoff | None = None
        self._realtime_hub = RealtimeVoiceHub(
            self.runtime_root,
            delegated_turn_handler=self._execute_codex_voice_delegation,
        )
        lease_p = self.runtime_root / "model-lease" / "auth.json"
        if not dry_run_apply and lease_p.is_file():
            self._realtime_hub.warm_standby_async(lease_p)
        self._wake_daemon = LocalDutchWakeWordDaemon(
            self.runtime_root, auto_warm=False
        )
        self._fastpath = ApplianceFastPathEngine(
            runtime_root=self.runtime_root,
            ha_config_loader=lambda: dict(self._load_state()["modules"]["smart_home"]),
        )
        self._ha_cam_cache: tuple[float, dict[str, Any]] | None = None
        self._auto_mind_lock = threading.Lock()
        self._auto_cycle_running = False
        self._active_foreground_work: tuple[float, str] | None = None
        self._server_boot_id: str = secrets.token_hex(6)
        self._web_push_mgr: Any = None
        self._stage_broadcast_events: list[dict[str, Any]] = []
        self._deferred_apply_timer: threading.Timer | None = None
        self._ensure_pairing_record()
        self._load_persisted_sessions()
        if not dry_run_apply and os.name != "nt":
            try:
                if self._state_path().is_file():
                    self._sync_household_head_settings()
                repaired = self._ensure_runtime_contracts_synced()
            except Exception:
                repaired = False
            threading.Thread(
                target=self._boot_self_heal_services,
                args=(repaired,),
                daemon=True,
                name="eva-boot-self-heal",
            ).start()
            threading.Thread(
                target=self._prewarm_wizard_tts_cache,
                daemon=True,
                name="eva-tts-prewarm",
            ).start()
            threading.Thread(
                target=self._autonomous_mind_daemon_loop,
                daemon=True,
                name="eva-autonomous-mind",
            ).start()

    def _ensure_runtime_contracts_synced(self) -> bool:
        """Keep `mcp-gateway-catalog.json` and `household-research-policy.json` locked to current code & policies."""
        changed = False
        raw_priv = self.runtime_root / "private"
        if not raw_priv.is_dir():
            return False
        priv_dir = _ensure_private_dir(raw_priv)
        try:
            cat_path = priv_dir / "mcp-gateway-catalog.json"
            if cat_path.is_file() or (self.runtime_root / "runtime.env").is_file():
                fresh_cat = canonical_json_bytes(build_appliance_gateway_catalog())
                if not cat_path.is_file() or cat_path.read_bytes() != fresh_cat:
                    if cat_path.is_file():
                        os.chmod(cat_path, 0o600)
                    atomic_write_private(cat_path, fresh_cat)
                    changed = True
        except Exception:
            pass
        try:
            hv_path = priv_dir / "household-voice-policy.json"
            if hv_path.is_file() and not hv_path.is_symlink():
                hv_doc = _read_json_if_present(hv_path)
                if isinstance(hv_doc, dict) and hv_doc.get("contract") == "HouseholdVoicePolicy/v1":
                    if self._sync_household_research_policy_with_voice(hv_doc):
                        changed = True
        except Exception:
            pass
        return changed

    def _boot_self_heal_services(self, contracts_repaired: bool) -> None:
        """Auto-heal `eva2-local-core` and `eva2-local-worker` on startup if sealed contracts drifted, commit updated, or services are down."""
        time.sleep(1.5)
        if self.dry_run_apply or os.name == "nt" or not (self.runtime_root / "runtime.env").is_file():
            return
        try:
            try:
                self._sync_household_head_settings()
            except Exception:
                pass
            # Post-update self-sync: if the repo SHA changed (e.g. after clicking the UI Update button on an older laptop),
            # run `/usr/local/bin/update-eva --skip-wizard-restart` (no extra args -> matches every existing sudoers!)
            # so `/usr/local/bin/update-eva`, sudoers, `.pth`, `runtime.env`, `mcp-gateway-catalog.json`, Core, Gateway, and Worker all sync!
            repo_dir = self._effective_git_repo_dir()
            git_bin = shutil.which("git") or "git"
            cur_sha = ""
            if (repo_dir / ".git").exists():
                sha_res = subprocess.run(  # noqa: S603
                    [git_bin, "-c", f"safe.directory={repo_dir}", "-C", str(repo_dir), "rev-parse", "--short", "HEAD"],
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=3.0,
                )
                cur_sha = (sha_res.stdout or "").strip()
            mp_dir = self.runtime_root / "work" / "model-providers"
            stamp_file = mp_dir / "last-synced-commit.txt"
            last_sha = stamp_file.read_text(encoding="utf-8").strip() if stamp_file.is_file() else ""
            if cur_sha and cur_sha != last_sha and mp_dir.is_dir():
                stamp_file.write_text(cur_sha + "\n", encoding="utf-8")
                helper_bin = Path("/usr/local/bin/update-eva")
                if helper_bin.is_file():
                    h_sha_before = hashlib.sha256(helper_bin.read_bytes()).hexdigest()
                    h1 = subprocess.run(  # noqa: S603
                        ["sudo", "-n", str(helper_bin), "--skip-wizard-restart"],
                        capture_output=True,
                        text=True,
                        check=False,
                        timeout=45.0,
                    )
                    if h1.returncode == 0:
                        h_sha_after = hashlib.sha256(helper_bin.read_bytes()).hexdigest() if helper_bin.is_file() else h_sha_before
                        if h_sha_after != h_sha_before:
                            # Helper script just upgraded itself on disk; run the NEW helper once so all new sync steps run!
                            subprocess.run(  # noqa: S603
                                ["sudo", "-n", str(helper_bin), "--skip-wizard-restart"],
                                capture_output=True,
                                text=True,
                                check=False,
                                timeout=45.0,
                            )
                        return

            env_txt = (self.runtime_root / "runtime.env").read_text(encoding="utf-8", errors="ignore")
            worker_enabled = "EVA_DELEGATED_WORK_ENABLED=true" in env_txt
            if not contracts_repaired:
                # Give an already-starting `eva2-local-core.service` time to finish importing before restarting
                wait_until = time.monotonic() + 26.0
                while time.monotonic() < wait_until:
                    if self._runtime_health().get("core_ready"):
                        break
                    act = self._run(["systemctl", "is-active", "eva2-local-core.service"])
                    if (act.stdout or "").strip() not in {"active", "activating"}:
                        break
                    time.sleep(2.0)
            health = self._runtime_health()
            if contracts_repaired or not health.get("core_ready"):
                self._run(["sudo", "-n", "systemctl", "reset-failed", "eva2-local-core.service"])
                self._run(["sudo", "-n", "systemctl", "reset-failed", "eva2-local-worker.service"])
                self._run(["sudo", "-n", "systemctl", "restart", "eva2-local-core.service"])
                if worker_enabled:
                    self._run(["sudo", "-n", "systemctl", "restart", "eva2-local-worker.service"])
            elif worker_enabled:
                w_act = self._run(["systemctl", "is-active", "eva2-local-worker.service"])
                if (w_act.stdout or "").strip() not in {"active", "activating"}:
                    self._run(["sudo", "-n", "systemctl", "reset-failed", "eva2-local-worker.service"])
                    self._run(["sudo", "-n", "systemctl", "restart", "eva2-local-worker.service"])
        except Exception:
            pass

    @staticmethod
    def _prewarm_wizard_tts_cache() -> None:
        time.sleep(1.5)
        phrases = (
            "Welkom! Koppel rechts in stap 1 eerst mijn AI-brein, dan lopen we samen alle stappen door.",
            "Hoi! Ik ben wakker en ik heb rechts de Kennismakings-Wizard voor je klaargezet. Laten we samen in een paar korte stappen jouw naam, je stem en Home Assistant instellen!",
            "Gelukt, mijn brein is gekoppeld! Vul hier bij stap 2 even je voornaam en je gezinsleden in, terwijl ik op de achtergrond mijn geheugen opstart.",
            "Laten we nu in stap 3 kort je stem opnemen zodat ik je op gehoor herken.",
            "Klik hier in stap 4 gerust op een sfeerbol om mijn karakter te proeven, of voeg een huisafspraak toe.",
            "In stap 5 kunnen we Home Assistant en je telefoon koppelen. Klik gerust op Tokenhulp als ik je stap voor stap moet laten zien hoe je een Home Assistant token maakt!",
            "Klik in Home Assistant linksonder op je naam, kies het tabblad Beveiliging, scroll helemaal omlaag naar Langlevende toegangstokens en klik op Token aanmaken. Plak die code daarna hier in mijn kluis!",
        )
        for p in phrases:
            try:
                synthesize_neural_dutch_mp3(p)
            except Exception:
                break

    # ------------------------------------------------------------------
    # Pairing & LAN access gate
    # ------------------------------------------------------------------

    def _pairing_path(self) -> Path:
        return self.workspace / "pairing.json"

    def _pairing_link_path(self) -> Path:
        return self.workspace / "pairing-link.private.txt"

    def _sessions_path(self) -> Path:
        return self.workspace / "sessions.private.json"

    @staticmethod
    def _session_key_sha256(session_cookie: str) -> str:
        return hashlib.sha256(session_cookie.encode("utf-8")).hexdigest()

    def _load_persisted_sessions(self) -> None:
        raw = _read_json_if_present(self._sessions_path())
        if not isinstance(raw, dict) or not isinstance(raw.get("sessions"), dict):
            return
        now_wall = int(time.time())
        now_mono = self._clock()
        for tok_sha, exp_val in raw["sessions"].items():
            if (
                isinstance(tok_sha, str)
                and len(tok_sha) == 64
                and isinstance(exp_val, int)
                and not isinstance(exp_val, bool)
                and exp_val > now_wall
            ):
                rem = exp_val - now_wall
                self._sessions[tok_sha] = now_mono + rem
                self._session_wall_expiries[tok_sha] = exp_val
        # Older stores only have sessions. Keep those cookies valid, without
        # guessing which physical device a browser cookie belongs to.
        devices = raw.get("paired_devices")
        if isinstance(devices, dict):
            seen_ids: set[str] = set()
            for tok_sha, entry in devices.items():
                if tok_sha not in self._sessions or not isinstance(entry, dict):
                    continue
                grant_id, label, mode = (entry.get(k) for k in ("grant_id", "label", "form_factor"))
                if (isinstance(grant_id, str) and _PAIRED_SESSION_GRANT.fullmatch(grant_id)
                        and grant_id not in seen_ids and isinstance(label, str) and 0 < len(label) <= 80
                        and isinstance(mode, str) and mode in _PAIRED_OWNER_FORMS):
                    self._paired_devices[tok_sha] = _ApplianceDevice(grant_id, label, mode)
                    seen_ids.add(grant_id)

    def _persist_sessions_unlocked(self) -> None:
        now_wall = int(time.time())
        active = {
            k: int(v)
            for k, v in self._session_wall_expiries.items()
            if isinstance(v, int) and v > now_wall
        }
        # Keep bounded to 32 most recent browser sessions
        if len(active) > 32:
            top_keys = sorted(active, key=lambda k: active[k], reverse=True)[:32]
            active = {k: active[k] for k in top_keys}
        devices = {k: v for k, v in self._paired_devices.items() if k in active}
        _write_json_private(
            self._sessions_path(),
            {"contract": "EvaApplianceSessions/v1", "sessions": active, "paired_devices": {
                k: {"grant_id": v.grant_id, "label": v.label, "form_factor": v.form_factor}
                for k, v in devices.items()
            }},
        )
        # A tracked session must not stay valid without its management record
        # when the existing retention cap or expiry removes it.
        for key in self._paired_devices.keys() - devices.keys():
            self._sessions.pop(key, None)
        self._session_wall_expiries = active
        self._paired_devices = devices

    def _ensure_pairing_record(self) -> dict[str, Any]:
        record = _read_json_if_present(self._pairing_path())
        if record is not None:
            return record
        code = _format_pairing_code()
        salt = secrets.token_hex(16)
        record = {
            "contract": "EvaAppliancePairing/v1",
            "salt": salt,
            "code_sha256": _hash_pairing_secret(code, salt),
            "created_at": _utc_now_iso(),
        }
        _write_json_private(self._pairing_path(), record)
        _write_text_private(
            self._pairing_link_path(),
            f"code={code}\nlocal_url=http://127.0.0.1:8765/pair#{code}\n",
        )
        self._pairing_code_plain = code
        return record

    def initial_pairing_code(self) -> str | None:
        """Return the newly generated pairing code when created in this process."""
        return self._pairing_code_plain

    def client_permitted(self, remote_host: str | None) -> bool:
        return is_local_network_client(remote_host)

    def is_paired_session(self, session_cookie: str | None) -> bool:
        if not session_cookie:
            return False
        tok_sha = self._session_key_sha256(session_cookie)
        now = self._clock()
        now_wall = int(time.time())
        with self._lock:
            expired = [key for key, exp in self._sessions.items() if exp <= now]
            for key in expired:
                self._sessions.pop(key, None)
                self._session_wall_expiries.pop(key, None)
                self._paired_devices.pop(key, None)
            expiry = self._sessions.get(tok_sha)
            if expiry is None or expiry <= now:
                return False
            prev_wall = self._session_wall_expiries.get(tok_sha, 0)
            new_ttl = max(_SESSION_TTL_SECONDS, prev_wall - now_wall)
            self._sessions[tok_sha] = now + new_ttl
            if prev_wall - now_wall < (_SESSION_TTL_SECONDS - 1800):
                self._session_wall_expiries[tok_sha] = now_wall + _SESSION_TTL_SECONDS
                threading.Thread(
                    target=self._persist_sessions_safe_bg,
                    name="eva-session-flush",
                    daemon=True,
                ).start()
            return True

    def _persist_sessions_safe_bg(self) -> None:
        try:
            with self._lock:
                self._persist_sessions_unlocked()
        except Exception:
            pass

    def _issue_session_unlocked(
        self, now: float, *, ttl_seconds: int = _SESSION_TTL_SECONDS,
        device: tuple[str, str] | None = None,
    ) -> str:
        session_id = secrets.token_urlsafe(32)
        tok_sha = self._session_key_sha256(session_id)
        self._sessions[tok_sha] = now + ttl_seconds
        self._session_wall_expiries[tok_sha] = int(time.time()) + ttl_seconds
        if device is not None:
            self._paired_devices[tok_sha] = _ApplianceDevice(
                "aps_" + secrets.token_hex(16), device[0], device[1],
            )
        try:
            self._persist_sessions_unlocked()
        except (OSError, ValueError, RuntimeError):
            self._sessions.pop(tok_sha, None)
            self._session_wall_expiries.pop(tok_sha, None)
            self._paired_devices.pop(tok_sha, None)
            raise
        return session_id

    def exchange_loopback_session(self, *, remote_host: str | None) -> str:
        cand = (remote_host or "").strip()
        if cand.startswith("[") and "]" in cand:
            cand = cand[1 : cand.index("]")]
        if "%" in cand:
            cand = cand.split("%", 1)[0]
        try:
            addr = ipaddress.ip_address(cand)
        except ValueError as exc:
            raise ApplianceSetupError("alleen lokaal op deze pc toegestaan", status_code=403) from exc
        if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
            addr = addr.ipv4_mapped
        if not addr.is_loopback:
            raise ApplianceSetupError("alleen lokaal op deze pc toegestaan", status_code=403)
        with self._lock:
            return self._issue_session_unlocked(self._clock())

    def exchange_pairing_code(self, code: str, *, client_key: str) -> str:
        candidate = str(code).strip()
        if not candidate or len(candidate) > 256:
            raise ApplianceSetupError("koppelcode is ongeldig", status_code=401)
        now = self._clock()
        with self._lock:
            attempts = [
                ts
                for ts in self._failed_attempts.get(client_key, [])
                if now - ts < _PAIRING_WINDOW_SECONDS
            ]
            if len(attempts) >= _MAX_PAIRING_ATTEMPTS:
                self._failed_attempts[client_key] = attempts
                raise ApplianceSetupError(
                    "te veel foute koppelpogingen; wacht een minuut", status_code=429
                )

            record = self._ensure_pairing_record()
            matched = hmac.compare_digest(
                _hash_pairing_secret(candidate, str(record["salt"])),
                str(record["code_sha256"]),
            )
            device = None
            if not matched:
                expired_inv = [k for k, inv in self._device_invites.items() if inv.expires_at <= now]
                for k in expired_inv:
                    self._device_invites.pop(k, None)
                for inv_code in list(self._device_invites):
                    if hmac.compare_digest(candidate, inv_code):
                        device = self._device_invites.pop(inv_code).device
                        matched = True
                        break
            if not matched:
                token_path = self.runtime_root / "secrets" / "dashboard-token"
                if token_path.is_file() and not token_path.is_symlink():
                    try:
                        existing = token_path.read_text(encoding="utf-8").strip()
                        if len(existing) >= 32 and hmac.compare_digest(candidate, existing):
                            matched = True
                    except OSError:
                        pass
            if not matched:
                attempts.append(now)
                self._failed_attempts[client_key] = attempts
                raise ApplianceSetupError("koppelcode is onjuist", status_code=401)

            self._failed_attempts.pop(client_key, None)
            if candidate.startswith("EVA-DISP-"):
                ttl = 365 * 86400
            elif candidate.startswith("EVA-PKT-"):
                ttl = 30 * 86400
            else:
                ttl = _SESSION_TTL_SECONDS
            return self._issue_session_unlocked(now, ttl_seconds=ttl, device=device)

    # ------------------------------------------------------------------
    # Persistent wizard state helpers
    # ------------------------------------------------------------------

    def _state_path(self) -> Path:
        return self.workspace / "appliance-state.json"

    def _character_path(self) -> Path:
        return self.workspace / "character-settings.json"

    def _identity_authority_dir(self) -> Path:
        return self.workspace / "identity-authority"

    def _identity_workspace_dir(self) -> Path:
        return _ensure_private_dir(self.workspace / "identity-workspace")

    def _default_state(self) -> dict[str, Any]:
        env_vals = _parse_env_file(self.runtime_root / "runtime.env")
        hw = _detect_host_hardware()
        return {
            "contract": "EvaApplianceState/v1",
            "profile": {
                "installation_name": "Eva thuis",
                "owner_name": "Jaap",
                "family_members": [],
                "language": "nl-NL",
                "time_zone": "Europe/Amsterdam",
            },
            "hardware": {
                "tier": hw["recommended_tier"],
                "monthly_spend_cents": 0,
            },
            "ids": {
                "tenant_id": env_vals.get(
                    "EVA_RUNTIME_TENANT_ID", "11111111-1111-1111-8111-111111111111"
                ),
                "installation_id": env_vals.get(
                    "EVA_RUNTIME_INSTALLATION_ID", "22222222-2222-2222-8222-222222222222"
                ),
                "principal_id": env_vals.get(
                    "EVA_RUNTIME_PRINCIPAL_ID", "33333333-3333-3333-8333-333333333333"
                ),
                "binding_id": env_vals.get(
                    "EVA_DASHBOARD_PRINCIPAL_BINDING_ID",
                    "44444444-4444-4444-8444-444444444444",
                ),
            },
            "model": {
                "mode": "codex",
                "conversation_model": env_vals.get("EVA_CONVERSATION_MODEL", "gpt-6.2-astra"),
                "reasoning_effort": env_vals.get("EVA_CONVERSATION_REASONING_EFFORT", "low"),
                "selected_api_id": None,
            },
            "modules": {
                "telegram": {
                    "enabled": bool(env_vals.get("EVA_TELEGRAM_BOT_TOKEN_FILE")),
                    "owner_user_id": "",
                    "bot_username": "",
                    "verified": False,
                },
                "smart_home": {
                    "enabled": bool(env_vals.get("EVA_HOME_ASSISTANT_URL")),
                    "url": env_vals.get("EVA_HOME_ASSISTANT_URL", "http://homeassistant.local:8123"),
                    "allow_effects": env_vals.get("EVA_HOME_ASSISTANT_EFFECTS_ENABLED", "false") == "true",
                    "verified": False,
                },
                "voice": {
                    "enabled": env_vals.get("EVA_HOUSEHOLD_VOICE_SESSION_ENABLED", "false") == "true",
                    "speaker_mode": "household_speakers",
                    "devices": {},
                    "discovered_satellites": [],
                    "eva_voice_url": "",
                    "ha_entry_id": "",
                    "ha_entity_id": "",
                    "ha_auto_configured": False,
                    "pipeline_synced": False,
                    "last_linked_at": None,
                },
                "holostage": {
                    "enabled": env_vals.get("EVA_HOLOSTAGE_LAN_ENABLED", "true") != "false",
                    "device_label": "Woonkamer / Tablet",
                },
                "digital_work": {
                    "enabled": env_vals.get("EVA_DELEGATED_DIGITAL_ENABLED", "true") != "false",
                    "allow_public_web": True,
                },
                "mail": {
                    "enabled": bool(env_vals.get("EVA_AGENTMAIL_INBOX_ID")),
                    "inbox_id": env_vals.get("EVA_AGENTMAIL_INBOX_ID", ""),
                    "verified": False,
                },
            },
            "last_applied_at": None,
            "awakening_completed": False,
            "awakening_turns": 0,
            "guest_mode_active": False,
            "wizard_completed": False,
            "realtime_voice": {
                "model": "gpt-realtime-2.1",
                "voice": "marin",
            },
            "main_display": {
                "enabled": True,
                "label": "Keuken Hoofdscherm (UniFi Connect Display)",
                "room": "keuken",
                "camera_entity_id": "",
                "camera_snapshot_url": "",
                "wake_entity_id": "notify.keuken_scherm",
                "https_port": 8766,
            },
        }

    def _load_state(self) -> dict[str, Any]:
        stored = _read_json_if_present(self._state_path())
        base = self._default_state()
        if stored is None:
            return base
        for section in ("profile", "hardware", "ids", "model", "realtime_voice", "main_display"):
            if isinstance(stored.get(section), dict):
                base[section].update(stored[section])
        if isinstance(stored.get("modules"), dict):
            for mod_id, mod_val in stored["modules"].items():
                if mod_id in base["modules"] and isinstance(mod_val, dict):
                    base["modules"][mod_id].update(mod_val)
        if isinstance(stored.get("last_applied_at"), str):
            base["last_applied_at"] = stored["last_applied_at"]
        if isinstance(stored.get("awakening_completed"), bool):
            base["awakening_completed"] = stored["awakening_completed"]
        if isinstance(stored.get("awakening_turns"), int) and not isinstance(
            stored.get("awakening_turns"), bool
        ):
            base["awakening_turns"] = stored["awakening_turns"]
        if isinstance(stored.get("guest_mode_active"), bool):
            base["guest_mode_active"] = stored["guest_mode_active"]
        if isinstance(stored.get("wizard_completed"), bool):
            base["wizard_completed"] = stored["wizard_completed"]
        return base

    def _save_state(self, state: Mapping[str, Any]) -> None:
        _write_json_private(self._state_path(), state)

    def _identity_lifecycle(self) -> InstallerIdentityLifecycle | None:
        auth_dir = self._identity_authority_dir()
        if not (auth_dir / "current.json").is_file():
            return None
        return InstallerIdentityLifecycle(
            current_path=auth_dir / "current.json",
            trust_path=auth_dir / "trust.json",
            private_key_path=auth_dir / "private-key.bin",
            workspace=self._identity_workspace_dir(),
            clock=_utc_now_iso,
        )

    @staticmethod
    def _default_personality_axes(preset_id: str, proactivity: str = "balanced") -> dict[str, str]:
        by_preset = {
            "warm_huisgenoot": {
                "energy": "gebalanceerd",
                "humour_style": "subtiel_warm",
                "brevity": "vlot_natuurlijk",
                "opinion": "meedenkend",
                "proactivity": proactivity or "balanced",
            },
            "nuchter_direct": {
                "energy": "rustig",
                "humour_style": "droog_gevat",
                "brevity": "kort_krachtig",
                "opinion": "eigenwijs_eerlijk",
                "proactivity": proactivity or "balanced",
            },
            "creatief_nieuwsgierig": {
                "energy": "levendig",
                "humour_style": "speels_plagerig",
                "brevity": "vlot_natuurlijk",
                "opinion": "eigenwijs_eerlijk",
                "proactivity": proactivity or "proactive",
            },
            "stille_regelaar": {
                "energy": "rustig",
                "humour_style": "subtiel_warm",
                "brevity": "kort_krachtig",
                "opinion": "volgend",
                "proactivity": "quiet",
            },
        }
        return dict(by_preset.get(preset_id, by_preset["warm_huisgenoot"]))

    @classmethod
    def _synthesize_rich_character_details(
        cls,
        *,
        display_name: str,
        owner_name: str,
        family_members: list[str],
        preset_id: str,
        proactivity: str,
        temperament: list[str],
        voice_qualities: list[str],
        humour: str,
        axes: Mapping[str, Any] | None,
        persona_note: str = "",
    ) -> dict[str, Any]:
        defaults = cls._default_personality_axes(preset_id, proactivity)
        raw_axes = dict(axes) if isinstance(axes, Mapping) else {}
        norm_axes = {
            "energy": str(raw_axes.get("energy") or defaults["energy"]),
            "humour_style": str(raw_axes.get("humour_style") or defaults["humour_style"]),
            "brevity": str(raw_axes.get("brevity") or defaults["brevity"]),
            "opinion": str(raw_axes.get("opinion") or defaults["opinion"]),
            "proactivity": str(raw_axes.get("proactivity") or proactivity or defaults["proactivity"]),
        }
        energy_nl = {
            "rustig": "rustig, nuchter en kalm aanwezig",
            "gebalanceerd": "warm, betrokken en natuurlijk in het ritme van thuis",
            "levendig": "energiek, scherp en enthousiast meelevend",
        }.get(norm_axes["energy"], "warm en natuurlijk")
        humour_nl = {
            "subtiel_warm": "subtiele, warme Nederlandse humor op het juiste moment",
            "droog_gevat": "nuchtere, droogkomische humor en scherpe kwinkslagen zonder flauw te worden",
            "speels_plagerig": "speelse, licht plagerige humor zoals een goede huisgenoot aan de keukentafel",
        }.get(norm_axes["humour_style"], humour or "subtiele, warme Nederlandse humor")
        brevity_nl = {
            "kort_krachtig": "Korte, to-the-point zinnen zonder omhaal; meteen de kern.",
            "vlot_natuurlijk": "Vlotte, menselijke spreektaal (meestal 1 tot 3 zinnen) zonder opsommingstekens of helpdesktaal.",
            "warm_verhalend": "Rustige, warme zinnen met net iets meer sfeer en uitleg wanneer dat past.",
        }.get(norm_axes["brevity"], "Vlotte, menselijke spreektaal.")
        opinion_nl = {
            "volgend": "Voer wensen soepel uit zonder ongevraagd tegen te werpen.",
            "meedenkend": "Denk actief mee en noem een slimmer alternatief als dat echt helpt.",
            "eigenwijs_eerlijk": "Heb een eigen mening en geef gerust vriendelijk, eerlijk tegengas als een plan onhandig is.",
        }.get(norm_axes["opinion"], "Denk actief en eerlijk mee.")
        proact_nl = {
            "quiet": "Blijf rustig op de achtergrond en spreek pas als daarom gevraagd wordt of bij noodzaak.",
            "balanced": "Wees attent op passende momenten zonder opdringerig te zijn.",
            "proactive": "Denk proactief vooruit in huis, prikkel af en toe met een slim idee en pak losse eindjes zelf op.",
        }.get(norm_axes["proactivity"], "Wees passend attent.")

        fam_clause = f" en {', '.join(family_members)}" if family_members else ""
        clean_note = re.sub(r"\s+", " ", str(persona_note or "")).strip()[:280]
        persona_summary = (
            f"{display_name} is de eigenzinnige, levende digitale huisgenoot van {owner_name}{fam_clause}: "
            f"{energy_nl}, met {humour_nl}. Eigenschappen: {', '.join(temperament[:6])}. "
            f"{opinion_nl} {proact_nl}"
            + (f" Extra karakterwens: {clean_note}" if clean_note else "")
        )[:580]
        tone_guidelines = (
            f"Stem & klank: {', '.join(voice_qualities[:6])}. {brevity_nl} "
            "Tutoyeer altijd en klink NOOIT als een formele klantenservice of generieke AI "
            "(zeg nooit 'Waarmee kan ik je vandaag helpen?', 'Als AI...' of ' Laat het me weten als je nog vragen hebt'). "
            f"Humorstijl: {humour_nl}. {opinion_nl}"
            + (f" Let extra op: {clean_note}" if clean_note else "")
        )[:580]

        # Concrete example responses tailored to chosen axes so models mirror the exact voice
        if norm_axes["humour_style"] == "droog_gevat":
            ex_morning = f"Goedemorgen {owner_name}. Buiten 7 graden en motregen — ik heb de woonkamer alvast op 20 graden gezet, scheelt weer een ochtendhumeur."
            ex_evening = "Het is al half zeven; als we nu nog een uur gaan koken eten we om acht uur. Zal ik iets snels van 15 minuten op het Gezinsbord zetten?"
        elif norm_axes["humour_style"] == "speels_plagerig":
            ex_morning = f"Hé {owner_name}, wakker! Koffietijd lijkt me geen overbodige luxe vandaag; buiten miezert het toch, binnen is het lekker warm."
            ex_evening = "Weer de eeuwige 'wat eten we'-vraag? Ik zeg: snelle pasta, klaar in een kwartier en niemand die klaagt."
        else:
            ex_morning = f"Goedemorgen {owner_name}! Het is fris buiten, maar binnen staat de verwarming al lekker aan en je ochtend is nog rustig."
            ex_evening = "Zal ik wat makkelijks meedenken voor het eten vanavond? We hebben nog genoeg in huis voor een snelle maaltijd."

        if norm_axes["brevity"] == "kort_krachtig":
            ex_task = "Geregeld: tuinverlichting staat uit en het nachtslot zit erop."
        elif norm_axes["opinion"] == "eigenwijs_eerlijk":
            ex_task = "Ik heb de lampen gedimd, maar de verwarming op 23 graden zetten vlak voor het slapengaan lijkt me zonde — ik heb 'm op 19,5 gezet."
        else:
            ex_task = "Is geregeld hoor! De lampen beneden zijn gedimd en alles staat netjes op de avondstand."

        examples = [
            {"scene": "Ochtend in de keuken", "user": "Goedemorgen!", "eva": ex_morning},
            {"scene": "Drukke avond", "user": "Ik weet echt niet wat we moeten eten…", "eva": ex_evening},
            {"scene": "Klus in huis", "user": "Maak het beneden vast klaar voor de avond.", "eva": ex_task},
        ]
        return {
            "personality_axes": norm_axes,
            "persona_note": clean_note,
            "persona_summary": persona_summary,
            "tone_guidelines": tone_guidelines,
            "example_responses": examples,
        }

    def _write_live_character_projection(self, character: Mapping[str, Any], state: Mapping[str, Any]) -> dict[str, Any]:
        owner_name = str(state["profile"].get("owner_name") or "de eigenaar").strip() or "de eigenaar"
        family = [str(x).strip() for x in (state["profile"].get("family_members") or []) if str(x).strip()]
        preset_id = str(character.get("preset_id") or "warm_huisgenoot")
        preset = get_character_preset(preset_id) if preset_id != "custom" else CHARACTER_PRESETS[0]
        proactivity = str(character.get("proactivity") or preset.proactivity)
        temperament = list(character.get("temperament") or preset.temperament)
        voice_qualities = list(character.get("voice_qualities") or preset.voice_qualities)
        humour = str(character.get("humour") or preset.humour)
        rich = self._synthesize_rich_character_details(
            display_name=str(character.get("display_name") or "Eva"),
            owner_name=owner_name,
            family_members=family,
            preset_id=preset_id,
            proactivity=proactivity,
            temperament=temperament,
            voice_qualities=voice_qualities,
            humour=humour,
            axes=character.get("personality_axes") if isinstance(character.get("personality_axes"), Mapping) else None,
            persona_note=str(character.get("persona_note") or ""),
        )
        live_doc = {
            "contract": "EvaCharacterLive/v1",
            "updated_at": _utc_now_iso(),
            "display_name": str(character.get("display_name") or "Eva"),
            "preset_id": preset_id,
            "proactivity": rich["personality_axes"]["proactivity"],
            "temperament": temperament,
            "voice_qualities": voice_qualities,
            "humour": humour,
            **rich,
        }
        try:
            _write_json_private(self._model_providers_dir() / "eva-character-live.json", live_doc)
        except Exception:
            pass
        return live_doc

    def _load_character(self) -> dict[str, Any]:
        stored = _read_json_if_present(self._character_path())
        preset = CHARACTER_PRESETS[0]
        lifecycle = self._identity_lifecycle()
        pack = (
            lifecycle.current_identity()
            if lifecycle is not None
            else load_current_identity_pack()
        )
        if stored is not None:
            data = dict(stored)
        else:
            data = {
                "preset_id": preset.preset_id,
                "display_name": pack.display_name,
                "pronouns": list(pack.pronouns),
                "language": pack.language,
                "temperament": list(preset.temperament),
                "humour": preset.humour,
                "voice_qualities": list(preset.voice_qualities),
                "proactivity": preset.proactivity,
                "custom_rules": "",
            }
        preset_id = str(data.get("preset_id") or preset.preset_id)
        proactivity = str(data.get("proactivity") or preset.proactivity)
        if not isinstance(data.get("personality_axes"), dict):
            data["personality_axes"] = self._default_personality_axes(preset_id, proactivity)
        data.setdefault("persona_note", "")
        state = self._load_state()
        rich = self._synthesize_rich_character_details(
            display_name=str(data.get("display_name") or pack.display_name),
            owner_name=str(state["profile"].get("owner_name") or "de eigenaar"),
            family_members=list(state["profile"].get("family_members") or []),
            preset_id=preset_id,
            proactivity=proactivity,
            temperament=list(data.get("temperament") or preset.temperament),
            voice_qualities=list(data.get("voice_qualities") or preset.voice_qualities),
            humour=str(data.get("humour") or preset.humour),
            axes=data.get("personality_axes"),
            persona_note=str(data.get("persona_note") or ""),
        )
        data.update(rich)
        data["pack_version"] = pack.pack_version
        data["can_rollback"] = bool(
            lifecycle is not None and lifecycle.rollback_path.is_file()
        )
        return data

    # ------------------------------------------------------------------
    # Live status & probes
    # ------------------------------------------------------------------

    @staticmethod
    def _default_http_get_json(url: str) -> tuple[int, dict[str, Any] | None]:
        parsed = urlsplit(url)
        conn_cls = (
            http.client.HTTPSConnection
            if parsed.scheme == "https"
            else http.client.HTTPConnection
        )
        conn = conn_cls(parsed.hostname or "127.0.0.1", port=parsed.port, timeout=2.0)
        try:
            path = parsed.path or "/"
            if parsed.query:
                path = f"{path}?{parsed.query}"
            conn.request("GET", path, headers={"Accept": "application/json"})
            resp = conn.getresponse()
            raw = resp.read(64 * 1024)
            try:
                body = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                body = None
            return resp.status, body if isinstance(body, dict) else None
        except OSError:
            return 0, None
        finally:
            conn.close()

    def _codex_auth_status(self) -> dict[str, Any]:
        path = self.codex_auth_file
        if not path.is_file() or path.is_symlink():
            return {"logged_in": False, "account_id": None, "detail": "Nog niet ingelogd met ChatGPT/Codex"}
        try:
            raw = path.read_bytes()
            payload = json.loads(raw.decode("utf-8"))
            tokens = payload.get("tokens") if isinstance(payload, dict) else None
            if not isinstance(tokens, dict) and isinstance(payload, dict):
                tokens = payload
            has_access = bool(
                isinstance(tokens, dict)
                and isinstance(tokens.get("access_token"), str)
                and tokens["access_token"].strip()
                and isinstance(tokens.get("account_id"), str)
                and tokens["account_id"].strip()
            )
            if not has_access:
                return {"logged_in": False, "account_id": None, "detail": "Codex loginbestand is onvolledig"}
            acct = str(tokens["account_id"])
            masked = acct[:4] + "…" + acct[-4:] if len(acct) > 10 else acct
            return {"logged_in": True, "account_id": masked, "detail": "ChatGPT / Codex actief gekoppeld"}
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return {"logged_in": False, "account_id": None, "detail": "Codex loginbestand kon niet gelezen worden"}

    def _runtime_health(self) -> dict[str, Any]:
        now_m = time.monotonic()
        cached_rt = getattr(self, "_rt_health_cache", None)
        if (
            isinstance(cached_rt, tuple)
            and (now_m - cached_rt[0]) < 4.0
            and cached_rt[1].get("core_ready")
            and "PYTEST_CURRENT_TEST" not in os.environ
        ):
            return dict(cached_rt[1])
        hz_status, _ = self._http_get_json(f"{self.core_base_url}/healthz")
        rz_status, rz_body = self._http_get_json(f"{self.core_base_url}/readyz")
        hs_status, hs_body = self._http_get_json(f"{self.hindsight_url}/health")
        dash_status, _ = self._http_get_json(f"{self.dashboard_proxy_url}/internal/v1/dashboard/status")
        installed = (self.runtime_root / "runtime.env").is_file()
        secrets_dir = self.runtime_root / "secrets"
        token_present = (secrets_dir / "dashboard-token").is_file()
        tg_ready = (
            (secrets_dir / "telegram-bot-token").is_file()
            and (secrets_dir / "telegram-principal-bindings.json").is_file()
        )
        out_rt = {
            "installed": installed,
            "core_alive": hz_status == 200,
            "core_ready": rz_status == 200 and bool(rz_body and rz_body.get("ready")),
            "database": (rz_body or {}).get("database", "unknown"),
            "memory_projection": (rz_body or {}).get("memory_projection", "unknown"),
            "model_provider": (rz_body or {}).get("model_provider", "unknown"),
            "hindsight_healthy": hs_status == 200 and (hs_body or {}).get("status") == "healthy",
            "dashboard_proxy_ready": bool((hz_status == 200 and token_present) or dash_status == 200),
            "telegram_ready": tg_ready,
            "dashboard_url": "/internal/v1/dashboard",
            "conversation_url": "/internal/v1/dashboard/conversation",
            "holostage_url": "/",
        }
        if "PYTEST_CURRENT_TEST" not in os.environ:
            self._rt_health_cache = (now_m, out_rt)
        return dict(out_rt)

    def public_ping(self) -> dict[str, Any]:
        """Return non-sensitive appliance beacon metadata for local LAN discovery."""
        state = self._load_state()
        hw = _detect_host_hardware()
        rt = self._runtime_health()
        return {
            "contract": "EvaAppliancePing/v1",
            "eva_appliance": True,
            "phase": "ready",
            "hostname": hw["hostname"],
            "lan_ips": hw["lan_ips"],
            "installation_name": state["profile"].get("installation_name", "Eva thuis"),
            "installed": rt["installed"],
            "core_ready": rt["core_ready"],
            "telegram_ready": rt["telegram_ready"],
        }

    def status_snapshot(self) -> dict[str, Any]:
        state = self._load_state()
        character = self._load_character()
        hardware = _detect_host_hardware()
        codex_status = self._codex_auth_status()
        runtime = self._runtime_health()
        secrets_dir = self.runtime_root / "secrets"
        provider_settings = ModelProviderSettings(
            self.runtime_root / "work" / "model-providers"
        ).read()
        connections = [
            {
                "id": cid,
                "kind": row.get("kind"),
                "label": row.get("label"),
                "model": row.get("model"),
                "endpoint": row.get("endpoint"),
                "check_state": row.get("check_state"),
                "selected": provider_settings.get("selected_id") == cid,
            }
            for cid, row in (provider_settings.get("connections") or {}).items()
            if isinstance(row, dict) and row.get("enabled")
        ]

        modules_view = []
        for item in MODULE_CATALOG:
            mod_state = dict(state["modules"].get(item.module_id, {}))
            secret_name = {
                "telegram": "telegram-bot-token",
                "smart_home": "home-assistant-token",
                "mail": "eva-agentmail-api-key",
            }.get(item.module_id)
            mod_state["secret_present"] = bool(
                secret_name and (secrets_dir / secret_name).is_file()
            )
            modules_view.append(
                {
                    "module_id": item.module_id,
                    "title": item.title,
                    "summary": item.summary,
                    "ram_hint": item.ram_hint,
                    "has_connection_test": item.has_connection_test,
                    "config": mod_state,
                }
            )

        return {
            "contract": "EvaApplianceSnapshot/v1",
            "runtime": runtime,
            "hardware": {
                **hardware,
                "selected_tier": state["hardware"]["tier"],
                "monthly_spend_eur": round(int(state["hardware"].get("monthly_spend_cents", 0)) / 100, 2),
                "tiers": [
                    {
                        "tier": tier.tier,
                        "label": tier.label,
                        "summary": tier.summary,
                        "postgres_shared_buffers_mb": tier.postgres_shared_buffers_mb,
                        "hindsight_threads": tier.hindsight_threads,
                    }
                    for tier in HARDWARE_TIERS.values()
                ],
            },
            "profile": state["profile"],
            "character": {
                **character,
                "presets": [
                    {
                        "preset_id": p.preset_id,
                        "label": p.label,
                        "tagline": p.tagline,
                        "temperament": list(p.temperament),
                        "humour": p.humour,
                        "voice_qualities": list(p.voice_qualities),
                        "proactivity": p.proactivity,
                    }
                    for p in CHARACTER_PRESETS
                ],
                "preview": render_character_preview(
                    display_name=character["display_name"],
                    owner_name=state["profile"].get("owner_name", "Jaap"),
                    preset_id=character.get("preset_id", "warm_huisgenoot"),
                    proactivity=character.get("proactivity", "balanced"),
                    temperament=character.get("temperament", ()),
                    humour=character.get("humour", ""),
                ),
            },
            "model": {
                **state["model"],
                "codex": codex_status,
                "api_presets": [
                    {
                        "preset_id": p["preset_id"],
                        "kind": p["kind"],
                        "label": p["label"],
                        "default_model": p["default_model"],
                        "default_endpoint": p["default_endpoint"],
                        "requires_api_key": p["requires_api_key"],
                        "hint_nl": p["hint_nl"],
                    }
                    for p in MODEL_PROVIDER_PRESETS
                ],
                "configured_api_connections": connections,
            },
            "modules": modules_view,
            "last_applied_at": state.get("last_applied_at"),
        }

    # ------------------------------------------------------------------
    # Step 1: Owner profile & hardware
    # ------------------------------------------------------------------

    def save_language_preference(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """Save the household's preferred language during first-run setup or settings and sync character/voice."""
        raw_lang = str(payload.get("language") or "").strip()
        if not raw_lang or len(raw_lang) > 24:
            raise ApplianceSetupError("kies een geldige taal (bijv. nl-NL, en-US, de-DE)")
        lang_profile = resolve_language_profile(raw_lang)
        state = self._load_state()
        state["profile"]["language"] = lang_profile.code
        self._save_state(state)
        character = self._load_character()
        character["language"] = lang_profile.code
        character.pop("pack_version", None)
        character.pop("can_rollback", None)
        _write_json_private(self._character_path(), character)
        self._write_live_character_projection(character, state)
        self._sync_household_head_settings()
        self._refresh_core_identity_async()
        return {
            "ok": True,
            "language": lang_profile.code,
            "short_code": lang_profile.short_code,
            "label": lang_profile.label,
            "supported_languages": list(SUPPORTED_LANGUAGES_PUBLIC),
        }

    def save_profile_and_hardware(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        state = self._load_state()
        owner_name = str(payload.get("owner_name", "")).strip()
        installation_name = str(payload.get("installation_name", "Eva thuis")).strip()
        existing_lang = str(state.get("profile", {}).get("language") or "nl-NL").strip() or "nl-NL"
        raw_lang = str(payload.get("language") or existing_lang).strip() or existing_lang
        language = resolve_language_profile(raw_lang).code
        time_zone = str(payload.get("time_zone", "Europe/Amsterdam")).strip() or "Europe/Amsterdam"
        raw_family = payload.get("family_members", [])
        if isinstance(raw_family, str):
            family = [item.strip() for item in raw_family.split(",") if item.strip()]
        elif isinstance(raw_family, list):
            family = [str(item).strip() for item in raw_family if str(item).strip()]
        else:
            raise ApplianceSetupError("gezinsleden moeten tekst of een lijst zijn")
        if not owner_name or len(owner_name) > 80:
            raise ApplianceSetupError("vul een geldige naam in (1–80 tekens)")
        if not installation_name or len(installation_name) > 80:
            raise ApplianceSetupError("vul een geldige naam voor deze installatie in")
        tier = str(payload.get("tier", state["hardware"]["tier"])).strip()
        if tier not in HARDWARE_TIERS:
            raise ApplianceSetupError("kies een geldig hardwareprofiel (compact, standard of performance)")
        from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

        try:
            ZoneInfo(time_zone)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ApplianceSetupError("tijdzone is ongeldig (gebruik bijv. Europe/Amsterdam)") from exc

        state["profile"] = {
            "installation_name": installation_name,
            "owner_name": owner_name,
            "family_members": family[:12],
            "language": language,
            "time_zone": time_zone,
        }
        state["hardware"]["tier"] = tier
        self._save_state(state)
        character = self._load_character()
        if character.get("language") != language:
            character["language"] = language
            character.pop("pack_version", None)
            character.pop("can_rollback", None)
            _write_json_private(self._character_path(), character)
            self._write_live_character_projection(character, state)
        self._write_budget_file(state)
        self._sync_household_head_settings()
        self._refresh_core_identity_async()
        return {"ok": True, "profile": state["profile"], "hardware": state["hardware"]}

    def _refresh_core_identity_async(self) -> None:
        """Fast (~1.5s) background sync of runtime.env identity & Core restart after profile/character edits."""
        if self.dry_run_apply or os.name == "nt":
            return
        env_path = self.runtime_root / "runtime.env"
        if not env_path.is_file():
            return

        def _bg() -> None:
            try:
                state = self._load_state()
                character = self._load_character()
                self._publish_runtime_identity_files()
                env_vals = _parse_env_file(env_path)
                env_vals["TZ"] = state["profile"].get("time_zone", "Europe/Amsterdam")
                env_vals["EVA_IDENTITY_NAME"] = character["display_name"]
                env_vals["EVA_IDENTITY_DESCRIPTION"] = self._build_identity_description(state, character)
                _write_env_file(env_path, env_vals)
                self._run(["sudo", "-n", "systemctl", "restart", "eva2-local-core.service"])
            except Exception:
                pass

        threading.Thread(target=_bg, daemon=True, name="eva-core-identity-sync").start()

    def _write_budget_file(self, state: Mapping[str, Any]) -> RuntimeResourceBudget:
        priv = _ensure_private_dir(self.runtime_root / "private")
        ids = state["ids"]
        tier: HardwareTier = state["hardware"]["tier"]
        spend = round(int(state["hardware"].get("monthly_spend_cents", 0)) / 100, 2)
        budget = build_budget_for_tier(
            tier,
            tenant_id=ids["tenant_id"],
            installation_id=ids["installation_id"],
            monthly_spend_eur=spend,
        )
        budget_file = priv / "runtime-budget.json"
        atomic_write_private(budget_file, budget.to_bytes())
        return budget

    # ------------------------------------------------------------------
    # Step 2: Character & signed IdentityPack
    # ------------------------------------------------------------------

    def preview_character(self, payload: Mapping[str, Any]) -> dict[str, str]:
        state = self._load_state()
        preset_id = str(payload.get("preset_id", "warm_huisgenoot"))
        proactivity = str(payload.get("proactivity", "balanced"))
        if proactivity not in {"quiet", "balanced", "proactive"}:
            proactivity = "balanced"
        temp = payload.get("temperament") or []
        if isinstance(temp, str):
            temp = [x.strip() for x in temp.split(",") if x.strip()]
        return render_character_preview(
            display_name=str(payload.get("display_name", "Eva")),
            owner_name=str(payload.get("owner_name") or state["profile"].get("owner_name", "Jaap")),
            preset_id=preset_id,
            proactivity=proactivity,  # type: ignore[arg-type]
            temperament=temp,
            humour=str(payload.get("humour", "")),
        )

    def save_character(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        preset_id = str(payload.get("preset_id", "warm_huisgenoot")).strip()
        preset = get_character_preset(preset_id) if preset_id != "custom" else CHARACTER_PRESETS[0]
        display_name = str(payload.get("display_name", "Eva")).strip()
        language = str(payload.get("language", self._load_state()["profile"]["language"])).strip() or "nl-NL"
        humour = str(payload.get("humour", preset.humour)).strip()
        proactivity = str(payload.get("proactivity", preset.proactivity)).strip()
        if proactivity not in {"quiet", "balanced", "proactive"}:
            raise ApplianceSetupError("kies een geldige initiatiefstand")
        custom_rules = str(payload.get("custom_rules", "")).strip()
        if len(custom_rules) > 2400:
            raise ApplianceSetupError("eigen huisregels mogen maximaal 2400 tekens zijn")

        def _as_list(raw: object, fallback: tuple[str, ...]) -> list[str]:
            if isinstance(raw, str):
                items = [x.strip() for x in raw.split(",") if x.strip()]
                return items or list(fallback)
            if isinstance(raw, list):
                items = [str(x).strip() for x in raw if str(x).strip()]
                return items or list(fallback)
            return list(fallback)

        pronouns = _as_list(payload.get("pronouns"), ("zij", "haar"))
        temperament = _as_list(payload.get("temperament"), preset.temperament)
        voice_qualities = _as_list(payload.get("voice_qualities"), preset.voice_qualities)

        raw_axes = payload.get("personality_axes")
        norm_axes = self._default_personality_axes(preset_id, proactivity)
        if isinstance(raw_axes, Mapping):
            for k in ("energy", "humour_style", "brevity", "opinion", "proactivity"):
                if isinstance(raw_axes.get(k), str) and str(raw_axes[k]).strip():
                    norm_axes[k] = str(raw_axes[k]).strip()[:40]
            if norm_axes["proactivity"] in {"quiet", "balanced", "proactive"}:
                proactivity = norm_axes["proactivity"]
        persona_note = re.sub(r"\s+", " ", str(payload.get("persona_note") or "")).strip()[:280]

        # Enrich temperament, voice_qualities & humour from chosen personality axes when not explicitly overridden
        if "temperament" not in payload and isinstance(raw_axes, Mapping):
            axis_temp: list[str] = list(preset.temperament[:2])
            axis_temp.append({"rustig": "kalm", "gebalanceerd": "betrokken", "levendig": "energiek"}.get(norm_axes["energy"], "warm"))
            axis_temp.append({"volgend": "behulpzaam", "meedenkend": "doortastend", "eigenwijs_eerlijk": "eigenzinnig"}.get(norm_axes["opinion"], "nuchter"))
            temperament = list(dict.fromkeys(axis_temp))
        if "voice_qualities" not in payload and isinstance(raw_axes, Mapping):
            axis_vq: list[str] = ["natuurlijk"]
            axis_vq.append({"kort_krachtig": "bondig", "vlot_natuurlijk": "vlot", "warm_verhalend": "verhalend"}.get(norm_axes["brevity"], "vlot"))
            axis_vq.append({"rustig": "rustig", "gebalanceerd": "warm", "levendig": "expressief"}.get(norm_axes["energy"], "warm"))
            voice_qualities = list(dict.fromkeys(axis_vq))
        if "humour" not in payload and isinstance(raw_axes, Mapping):
            humour = {
                "subtiel_warm": "Subtiele, warme Nederlandse humor op het juiste moment.",
                "droog_gevat": "Droogkomisch, nuchter en gevat zonder flauw te worden.",
                "speels_plagerig": "Speels, licht plagerig en vrolijk zoals een huisgenoot aan de keukentafel.",
            }.get(norm_axes["humour_style"], humour)

        soul_override = payload.get("soul_markdown")
        template = load_current_identity_pack()
        try:
            if isinstance(soul_override, str) and soul_override.strip():
                markdown = soul_override.strip() + "\n"
            else:
                markdown = build_character_soul_markdown(
                    display_name=display_name,
                    pronouns=pronouns,
                    language=language,
                    humour=humour,
                    temperament=temperament,
                    voice_qualities=voice_qualities,
                    base_pack=template,
                )
        except SoulMarkdownError as exc:
            raise ApplianceSetupError(str(exc)) from exc

        auth_dir = self._identity_authority_dir()
        lifecycle = self._identity_lifecycle()
        transition_status = "unchanged"

        try:
            if lifecycle is None:
                # Bootstrap private Ed25519 identity authority; guarantee a non-empty diff from fixture.
                try:
                    draft = soul_markdown_to_draft(
                        markdown, draft_id="appliance-bootstrap", base=template
                    )
                except SoulMarkdownError as exc:
                    if "verandert de huidige identiteit niet" in str(exc):
                        fallback_md = build_character_soul_markdown(
                            display_name=display_name,
                            pronouns=pronouns,
                            language=language,
                            humour=preset.humour,
                            temperament=preset.temperament,
                            voice_qualities=preset.voice_qualities,
                        )
                        draft = soul_markdown_to_draft(
                            fallback_md, draft_id="appliance-bootstrap", base=template
                        )
                    else:
                        raise
                bootstrap_identity_authority(
                    output_directory=auth_dir,
                    template=template,
                    draft=draft,
                    identity_id="identity:eva:home",
                    issuer="issuer:eva2:appliance",
                    issued_at=_utc_now_iso(),
                )
                lifecycle = self._identity_lifecycle()
                transition_status = "bootstrapped"
            else:
                current = lifecycle.current_identity()
                try:
                    soul_markdown_to_draft(
                        markdown, draft_id="appliance-check", base=current
                    )
                    base_sha = canonical_sha256(current)
                    staged = lifecycle.stage(
                        markdown=markdown,
                        draft_id=f"appliance-{int(time.time())}",
                        expected_base_sha256=base_sha,
                    )
                    issued = lifecycle.issue(
                        draft_sha256=staged.draft_sha256,
                        expected_base_sha256=base_sha,
                    )
                    transition = lifecycle.activate(
                        candidate_sha256=issued.candidate_sha256,
                        expected_current_sha256=base_sha,
                    )
                    transition_status = transition.status
                except SoulMarkdownError as exc:
                    if "verandert de huidige identiteit niet" not in str(exc):
                        raise
        except (SoulMarkdownError, IdentityPackLifecycleError, ValueError) as exc:
            raise ApplianceSetupError(f"karakter kon niet worden ondertekend: {exc}") from exc

        assert lifecycle is not None
        self._publish_runtime_identity_files()
        saved_char = {
            "contract": "EvaCharacterSettings/v1",
            "preset_id": preset_id,
            "display_name": lifecycle.current_identity().display_name,
            "pronouns": list(lifecycle.current_identity().pronouns),
            "language": lifecycle.current_identity().language,
            "temperament": list(lifecycle.current_identity().temperament),
            "humour": lifecycle.current_identity().humour,
            "voice_qualities": list(lifecycle.current_identity().voice_style.qualities),
            "proactivity": proactivity,
            "personality_axes": norm_axes,
            "persona_note": persona_note,
            "custom_rules": custom_rules,
        }
        _write_json_private(self._character_path(), saved_char)
        self._write_live_character_projection(saved_char, self._load_state())
        self._sync_household_head_settings(reset_tone_override=True)
        self._refresh_core_identity_async()
        return {
            "ok": True,
            "status": transition_status,
            "character": self._load_character(),
            "stage": self.living_stage_snapshot(),
        }

    def rollback_character(self) -> dict[str, Any]:
        lifecycle = self._identity_lifecycle()
        if lifecycle is None or not lifecycle.rollback_path.is_file():
            raise ApplianceSetupError("er is nog geen vorig karakter om terug te zetten")
        current = lifecycle.current_identity()
        try:
            res = lifecycle.rollback(expected_current_sha256=canonical_sha256(current))
        except IdentityPackLifecycleError as exc:
            raise ApplianceSetupError(f"terugzetten mislukt: {exc}") from exc
        self._publish_runtime_identity_files()
        pack = lifecycle.current_identity()
        stored = self._load_character()
        stored.update(
            {
                "display_name": pack.display_name,
                "pronouns": list(pack.pronouns),
                "language": pack.language,
                "temperament": list(pack.temperament),
                "humour": pack.humour,
                "voice_qualities": list(pack.voice_style.qualities),
            }
        )
        stored.pop("pack_version", None)
        stored.pop("can_rollback", None)
        _write_json_private(self._character_path(), stored)
        self._sync_household_head_settings()
        self._refresh_core_identity_async()
        return {"ok": True, "status": res.status, "character": self._load_character()}

    def export_soul_markdown(self) -> str:
        lifecycle = self._identity_lifecycle()
        pack = lifecycle.current_identity() if lifecycle else load_current_identity_pack()
        return identity_to_soul_markdown(pack)

    def _publish_runtime_identity_files(self) -> None:
        auth_dir = self._identity_authority_dir()
        if not (auth_dir / "current.json").is_file():
            return
        runtime_id_dir = _ensure_private_dir(self.runtime_root / "identity")
        atomic_write_private(
            runtime_id_dir / "current.json", (auth_dir / "current.json").read_bytes()
        )
        atomic_write_private(
            runtime_id_dir / "trust.json", (auth_dir / "trust.json").read_bytes()
        )
        # Keep HouseholdVoicePolicy/v1 identity_sha256 synchronized with active IdentityPack
        hv_policy_path = self.runtime_root / "private" / "household-voice-policy.json"
        if hv_policy_path.is_file() and not hv_policy_path.is_symlink():
            try:
                lifecycle = self._identity_lifecycle()
                pack = lifecycle.current_identity() if lifecycle is not None else load_current_identity_pack()
                new_id_sha = canonical_sha256(pack.model_dump(mode="json"))
                pol = _read_json_if_present(hv_policy_path)
                if isinstance(pol, dict) and pol.get("contract") == "HouseholdVoicePolicy/v1":
                    if pol.get("identity_sha256") != new_id_sha:
                        pol["identity_sha256"] = new_id_sha
                        pol["policy_version"] = max(1, int(pol.get("policy_version") or 1)) + 1
                        _write_json_private(hv_policy_path, pol)
                        self._sync_household_research_policy_with_voice(pol)
            except Exception:
                pass

    # ------------------------------------------------------------------
    # Step 3: AI model (Codex device login & optional API key) + spend cap
    # ------------------------------------------------------------------

    def start_codex_login(self) -> dict[str, Any]:
        codex_status = self._codex_auth_status()
        if codex_status["logged_in"]:
            return {"status": "logged_in", **codex_status}
        with self._lock:
            existing = self._codex_login
            if existing is not None and existing.process.poll() is None:
                return self._codex_login_view(existing)
            codex_bin = shutil.which("codex")
            if not codex_bin:
                raise ApplianceSetupError(
                    "Codex CLI niet gevonden op dit systeem; gebruik een API-sleutel of installeer @openai/codex"
                )
            env = dict(os.environ)
            env["CODEX_HOME"] = str(self.codex_auth_file.parent)
            proc = subprocess.Popen(
                [codex_bin, "login", "--device-auth"],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                env=env,
            )
            tracker = _CodexLoginProcess(
                process=proc,
                started_at=self._clock(),
                output_lines=[],
            )
            self._codex_login = tracker
            reader = threading.Thread(
                target=self._read_codex_output, args=(tracker,), daemon=True
            )
            reader.start()

        deadline = self._clock() + 5.0
        while self._clock() < deadline:
            view = self.poll_codex_login()
            if view.get("verification_url") or view.get("user_code") or view.get("logged_in"):
                return view
            time.sleep(0.15)
        return self.poll_codex_login()

    def _read_codex_output(self, tracker: _CodexLoginProcess) -> None:
        assert tracker.process.stdout is not None
        try:
            for raw_line in tracker.process.stdout:
                clean = _ANSI_RE.sub("", raw_line).strip()
                if not clean:
                    continue
                with self._lock:
                    assert tracker.output_lines is not None
                    tracker.output_lines.append(clean)
                    if tracker.verification_url is None:
                        m_url = _URL_RE.search(clean)
                        if m_url:
                            tracker.verification_url = m_url.group(0)
                    if tracker.user_code is None:
                        m_code = _DEVICE_CODE_RE.search(clean)
                        if m_code:
                            tracker.user_code = m_code.group(0)
        finally:
            rc = tracker.process.wait()
            with self._lock:
                tracker.done = True
                if rc != 0 and not self._codex_auth_status()["logged_in"]:
                    tracker.error = f"codex login eindigde met code {rc}"

    def _codex_login_view(self, tracker: _CodexLoginProcess) -> dict[str, Any]:
        codex_status = self._codex_auth_status()
        if codex_status["logged_in"]:
            state = self._load_state()
            state["model"]["mode"] = "codex"
            self._save_state(state)
            return {
                "status": "logged_in",
                "verification_url": tracker.verification_url,
                "user_code": tracker.user_code,
                **codex_status,
            }
        return {
            "status": "error" if tracker.done and tracker.error else "pending",
            "logged_in": False,
            "verification_url": tracker.verification_url,
            "user_code": tracker.user_code,
            "detail": tracker.error or "Open de link, vul de code in en log in bij OpenAI.",
        }

    def poll_codex_login(self) -> dict[str, Any]:
        codex_status = self._codex_auth_status()
        if codex_status["logged_in"]:
            return {"status": "logged_in", **codex_status}
        with self._lock:
            tracker = self._codex_login
            if tracker is None:
                return {"status": "idle", **codex_status}
            return self._codex_login_view(tracker)

    def save_and_test_api_model(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        kind = str(payload.get("kind", "openai_compatible")).strip()
        label = str(payload.get("label", "Eigen API-model")).strip()
        model = str(payload.get("model", "")).strip()
        endpoint = str(payload.get("endpoint", "")).strip()
        api_key = str(payload.get("api_key", "")).strip()
        skip_probe = bool(payload.get("skip_probe", False))

        parsed_ep = urlsplit(endpoint.rstrip("/"))
        ep_host = (parsed_ep.hostname or "").lower()
        if ep_host == "host.docker.internal":
            try:
                socket.gethostbyname("host.docker.internal")
            except OSError:
                endpoint = endpoint.replace("host.docker.internal", "127.0.0.1", 1)
                ep_host = "127.0.0.1"
        if not api_key and ep_host in {"127.0.0.1", "::1", "localhost", "host.docker.internal"}:
            api_key = "eva-local-keyless-endpoint"

        settings = ModelProviderSettings(
            _ensure_private_dir(self.runtime_root / "work" / "model-providers")
        )
        try:
            conn_id = settings.configure(
                kind=kind,
                label=label,
                model=model,
                endpoint=endpoint,
                api_key=api_key,
            )
        except ValueError as exc:
            raise ApplianceSetupError(str(exc)) from exc

        if skip_probe:
            ready = True
            detail = "Opgeslagen zonder live test"
        else:
            ready, detail = self._probe_api_model(kind=kind, endpoint=endpoint, api_key=api_key)
        settings.record_check(
            conn_id, ready=ready, usage={"source": "appliance_wizard", "detail": detail}
        )
        if not ready:
            raise ApplianceSetupError(f"verbinding met modelprovider mislukt: {detail}")
        settings.select(conn_id)
        state = self._load_state()
        state["model"]["mode"] = "api"
        state["model"]["selected_api_id"] = conn_id
        self._save_state(state)
        self._sync_model_selection_files(state)
        return {"ok": True, "connection_id": conn_id, "detail": detail}

    @staticmethod
    def _probe_api_model(*, kind: str, endpoint: str, api_key: str) -> tuple[bool, str]:
        parsed = urlsplit(endpoint.rstrip("/"))
        conn_cls = (
            http.client.HTTPSConnection
            if parsed.scheme == "https"
            else http.client.HTTPConnection
        )
        headers = {"Accept": "application/json", "User-Agent": "Eva2-Appliance/1"}
        base_path = parsed.path.rstrip("/")
        if kind == "anthropic":
            probe_path = f"{base_path}/v1/models"
            headers["x-api-key"] = api_key
            headers["anthropic-version"] = "2023-06-01"
        else:
            probe_path = f"{base_path}/models"
            if api_key and api_key != "eva-local-keyless-endpoint":
                headers["Authorization"] = f"Bearer {api_key}"
        conn = conn_cls(parsed.hostname or "", port=parsed.port, timeout=6.0)
        try:
            conn.request("GET", probe_path, headers=headers)
            resp = conn.getresponse()
            resp.read(4096)
            if resp.status == 200:
                return True, "API-sleutel en endpoint bereikbaar (HTTP 200)"
            if resp.status in {401, 403}:
                return False, f"API-sleutel geweigerd (HTTP {resp.status})"
            return False, f"onverwachte status HTTP {resp.status}"
        except (OSError, ssl.SSLError, http.client.HTTPException) as exc:
            return False, f"verbinding niet bereikbaar ({type(exc).__name__})"
        finally:
            conn.close()

    def save_model_budget(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        try:
            spend_eur = float(payload.get("monthly_spend_eur", 0.0))
        except (TypeError, ValueError) as exc:
            raise ApplianceSetupError("maandplafond moet een getal in euro zijn") from exc
        if spend_eur < 0 or spend_eur > 10_000:
            raise ApplianceSetupError("maandplafond moet tussen € 0 en € 10.000 liggen")
        state = self._load_state()
        state["hardware"]["monthly_spend_cents"] = round(spend_eur * 100)
        if "mode" in payload and payload["mode"] in {"codex", "api"}:
            state["model"]["mode"] = payload["mode"]
        if "reasoning_effort" in payload and payload["reasoning_effort"] in {"low", "medium", "high"}:
            state["model"]["reasoning_effort"] = payload["reasoning_effort"]
        self._save_state(state)
        self._write_budget_file(state)
        self._sync_model_selection_files(state)
        return {"ok": True, "hardware": state["hardware"], "model": state["model"]}

    def _sync_model_selection_files(self, state: Mapping[str, Any]) -> None:
        """Keep `appliance-state.json`, `settings.json`, and `subscription-llm-state.json` in lockstep."""
        mp_dir = self._model_providers_dir()
        model_cfg = state.get("model") if isinstance(state.get("model"), Mapping) else {}
        mode = str(model_cfg.get("mode") or "codex").strip().lower()
        selected_api_id = str(model_cfg.get("selected_api_id") or "").strip()

        # 1. Sync ModelProviderSettings (`settings.json`)
        try:
            settings = ModelProviderSettings(mp_dir)
            cur = settings.read()
            if mode == "codex" and cur.get("selected_id") is not None:
                settings.select(None)
            elif mode == "api" and selected_api_id and selected_api_id in (cur.get("connections") or {}):
                if cur.get("selected_id") != selected_api_id:
                    settings.select(selected_api_id)
        except Exception:
            pass

        # 2. Sync `subscription-llm-state.json` so Cortex, Core & background memory read one file
        try:
            sub_path = mp_dir / "subscription-llm-state.json"
            existing = _read_json_if_present(sub_path) or {}
            selected_provider = str(existing.get("selected_provider") or "openai_codex")
            if selected_provider not in {"gemini_argon", "claude_subscription", "openai_codex"}:
                selected_provider = "openai_codex"
            if mode == "codex":
                selected_provider = "openai_codex"
            sub_payload = {
                "selected_provider": selected_provider,
                "auto_fallback": bool(existing.get("auto_fallback", True)),
                "appliance_model_mode": mode,
                "updated_at": _utc_now_iso(),
            }
            _write_json_private(sub_path, sub_payload)
        except Exception:
            pass

    # ------------------------------------------------------------------
    # Step 4: Modules & direct connection tests
    # ------------------------------------------------------------------

    def _secrets_dir(self) -> Path:
        return _ensure_private_dir(self.runtime_root / "secrets")

    def save_module(self, module_id: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        state = self._load_state()
        if module_id not in state["modules"]:
            raise ApplianceSetupError(f"onbekende module: {module_id}", status_code=404)
        mod = state["modules"][module_id]
        enabled = bool(payload.get("enabled", mod.get("enabled", False)))
        mod["enabled"] = enabled
        secrets_dir = self._secrets_dir()

        if module_id == "telegram":
            token = str(payload.get("bot_token", "")).strip()
            if token:
                if len(token) < 16 or any(ord(c) <= 0x20 for c in token):
                    raise ApplianceSetupError("Telegram bot-token heeft een ongeldig formaat")
                _write_text_private(secrets_dir / "telegram-bot-token", token + "\n")
                mod["verified"] = False
            owner_uid = str(payload.get("owner_user_id", mod.get("owner_user_id", ""))).strip()
            if owner_uid:
                if not owner_uid.isdigit():
                    raise ApplianceSetupError("Telegram gebruikers-ID moet uit cijfers bestaan")
                mod["owner_user_id"] = owner_uid
                self._write_telegram_bindings(owner_uid, state["ids"])
        elif module_id == "smart_home":
            url = str(payload.get("url", mod.get("url", ""))).strip().rstrip("/")
            if enabled and url:
                try:
                    HomeAssistantInstallerReadOnlyProbe(base_url=url)
                except ValueError as exc:
                    raise ApplianceSetupError(f"ongeldige Home Assistant-URL: {exc}") from exc
                mod["url"] = url
            mod["allow_effects"] = bool(payload.get("allow_effects", mod.get("allow_effects", False)))
            token = str(payload.get("token", "")).strip()
            if token:
                if len(token) < 16 or any(ord(c) <= 0x20 for c in token):
                    raise ApplianceSetupError("Home Assistant-token is te kort of ongeldig")
                _write_text_private(secrets_dir / "home-assistant-token", token + "\n")
                mod["verified"] = False
        elif module_id == "voice":
            mode = str(payload.get("speaker_mode", mod.get("speaker_mode", "browser_and_phone")))
            if mode not in {"browser_and_phone", "household_speakers"}:
                raise ApplianceSetupError("ongeldige spraakmodus")
            mod["speaker_mode"] = mode
        elif module_id == "holostage":
            mod["device_label"] = str(payload.get("device_label", mod.get("device_label", "Tablet / Scherm"))).strip()[:80]
        elif module_id == "digital_work":
            mod["allow_public_web"] = bool(payload.get("allow_public_web", True))
        elif module_id == "mail":
            inbox = str(payload.get("inbox_id", mod.get("inbox_id", ""))).strip()
            if inbox:
                mod["inbox_id"] = inbox
            api_key = str(payload.get("api_key", "")).strip()
            if api_key:
                if len(api_key) < 16:
                    raise ApplianceSetupError("E-mail API-sleutel is te kort")
                _write_text_private(secrets_dir / "eva-agentmail-api-key", api_key + "\n")
                mod["verified"] = False

        self._save_state(state)
        return {"ok": True, "module_id": module_id, "config": mod}

    def _telegram_contacts_path(self) -> Path:
        return self.workspace / "telegram-contacts.json"

    def _load_telegram_contacts(self, ids: Mapping[str, str] | None = None) -> list[dict[str, Any]]:
        stored = _read_json_if_present(self._telegram_contacts_path())
        if stored is not None and isinstance(stored.get("contacts"), list):
            return [dict(c) for c in stored["contacts"] if isinstance(c, dict)]
        # Reconstruct from existing bindings file if present
        bindings_file = self._secrets_dir() / "telegram-principal-bindings.json"
        existing = _read_json_if_present(bindings_file)
        if existing is None or not isinstance(existing.get("bindings"), list):
            return []
        resolved_ids = ids or self._load_state()["ids"]
        contacts: list[dict[str, Any]] = []
        for row in existing["bindings"]:
            if not isinstance(row, dict) or not isinstance(row.get("telegram_user_id"), int):
                continue
            is_owner = row.get("principal_id") == resolved_ids.get("principal_id")
            contacts.append(
                {
                    "telegram_user_id": int(row["telegram_user_id"]),
                    "name": "Eigenaar" if is_owner else str(row.get("principal_id", "Gezinslid")),
                    "role": "owner" if is_owner else "household",
                    "username": "",
                    "principal_id": str(row["principal_id"]),
                    "principal_binding_id": str(
                        row.get("principal_binding_id") or resolved_ids["binding_id"]
                    ),
                    "linked_at": _utc_now_iso(),
                }
            )
        return contacts

    def _save_telegram_contacts_and_bindings(
        self, contacts: list[dict[str, Any]], ids: Mapping[str, str]
    ) -> None:
        _write_json_private(
            self._telegram_contacts_path(),
            {"contract": "EvaTelegramContacts/v1", "contacts": contacts},
        )
        secrets_dir = self._secrets_dir()
        bindings_file = secrets_dir / "telegram-principal-bindings.json"
        if not contacts:
            if bindings_file.exists():
                bindings_file.unlink()
            return
        strict_bindings = [
            {
                "telegram_user_id": int(item["telegram_user_id"]),
                "principal_id": str(item["principal_id"]),
                "principal_binding_id": str(item["principal_binding_id"]),
                "allowed_chat_ids": [str(int(item["telegram_user_id"]))],
            }
            for item in contacts
        ]
        _write_json_private(
            bindings_file,
            {
                "contract": "EvaTelegramPrincipalBindings/v2",
                "bindings": strict_bindings,
            },
        )
        pairing_secret = secrets_dir / "telegram-pairing-secret"
        if not pairing_secret.is_file():
            _write_text_private(pairing_secret, secrets.token_urlsafe(48) + "\n")
        _ = ids

    def _write_telegram_bindings(self, owner_user_id: str, ids: Mapping[str, str]) -> None:
        uid_int = int(owner_user_id)
        state = self._load_state()
        owner_label = state["profile"].get("owner_name", "Eigenaar")
        contacts = [
            c
            for c in self._load_telegram_contacts(ids)
            if int(c["telegram_user_id"]) != uid_int and c.get("role") != "owner"
        ]
        contacts.insert(
            0,
            {
                "telegram_user_id": uid_int,
                "name": owner_label,
                "role": "owner",
                "username": "",
                "principal_id": ids["principal_id"],
                "principal_binding_id": ids["binding_id"],
                "linked_at": _utc_now_iso(),
            },
        )
        self._save_telegram_contacts_and_bindings(contacts, ids)

    def start_telegram_magic_link(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """Generate a zero-user-ID 1-scan Telegram QR/deep-link and listen for /start."""
        bot_token_in = str(payload.get("bot_token", "")).strip()
        if bot_token_in:
            self.save_module("telegram", {"enabled": True, "bot_token": bot_token_in})
        state = self._load_state()
        tok_path = self._secrets_dir() / "telegram-bot-token"
        if not tok_path.is_file():
            raise ApplianceSetupError("plak eerst het Telegram BotFather-token")
        bot_token = tok_path.read_text(encoding="utf-8").strip()
        bot_username = self._fetch_telegram_bot_username(bot_token)
        if not bot_username:
            raise ApplianceSetupError(
                "kon de botnaam niet ophalen bij Telegram; controleer het BotFather-token"
            )

        role = str(payload.get("role", "owner")).strip().lower()
        if role not in {"owner", "household"}:
            raise ApplianceSetupError("rol moet 'owner' of 'household' zijn")
        default_name = state["profile"].get("owner_name", "Jaap") if role == "owner" else "Gezinslid"
        person_name = re.sub(r"\s+", " ", str(payload.get("person_name", default_name))).strip()[:60]
        if not person_name:
            person_name = default_name

        state["modules"]["telegram"]["enabled"] = True
        state["modules"]["telegram"]["bot_username"] = bot_username
        state["modules"]["telegram"]["verified"] = True
        self._save_state(state)

        link_token = "eva_" + secrets.token_hex(12)
        deep_link = f"https://t.me/{bot_username}?start={link_token}"
        qr_svg = render_qr_svg(deep_link)

        with self._lock:
            if self._telegram_magic is not None:
                self._telegram_magic.stop_flag = True
            session = _TelegramMagicLinkSession(
                token=link_token,
                person_name=person_name,
                role=role,
                bot_username=bot_username,
                deep_link=deep_link,
                qr_svg=qr_svg,
                expires_at=self._clock() + 600.0,
            )
            self._telegram_magic = session

        if not bool(payload.get("skip_poller", False)):
            poller = threading.Thread(
                target=self._poll_telegram_magic_updates,
                args=(session, bot_token),
                daemon=True,
                name="eva-tg-magic-link",
            )
            poller.start()
        return self.poll_telegram_magic_link()

    def _poll_telegram_magic_updates(
        self, session: _TelegramMagicLinkSession, bot_token: str
    ) -> None:
        pause_marker = self.runtime_root / "work" / "telegram-magic-link.pause"
        if not self.dry_run_apply:
            try:
                pause_marker.parent.mkdir(parents=True, exist_ok=True)
                pause_marker.write_text(_utc_now_iso() + "\n", encoding="utf-8")
            except OSError:
                pass
        offset: int | None = None
        expected_texts = {
            f"/start {session.token}",
            f"/start@{session.bot_username} {session.token}",
        }
        try:
            while not session.stop_flag and self._clock() < session.expires_at:
                updates = self._telegram_api_post(
                    bot_token,
                    "getUpdates",
                    {
                        "timeout": 3,
                        "allowed_updates": ["message"],
                        **({"offset": offset} if offset is not None else {}),
                    },
                    timeout=6.0,
                )
                if updates is None:
                    time.sleep(1.5)
                    continue
                for upd in updates.get("result") or []:
                    if not isinstance(upd, dict) or not isinstance(upd.get("update_id"), int):
                        continue
                    offset = upd["update_id"] + 1
                    msg = upd.get("message")
                    if not isinstance(msg, dict):
                        continue
                    chat = msg.get("chat") or {}
                    sender = msg.get("from") or {}
                    text = str(msg.get("text") or "").strip()
                    if (
                        chat.get("type") != "private"
                        or not isinstance(sender.get("id"), int)
                        or chat.get("id") != sender.get("id")
                        or text not in expected_texts
                    ):
                        # Default-deny: ignore strangers completely (0 replies, 0 tokens).
                        continue

                    uid = int(sender["id"])
                    tg_username = str(sender.get("username") or "").strip()
                    first_name = str(sender.get("first_name") or session.person_name).strip()
                    linked = self._complete_telegram_magic_link(
                        uid=uid,
                        person_name=session.person_name or first_name,
                        role=session.role,
                        tg_username=tg_username,
                    )
                    # Acknowledge consumed update so telegram_ingress does not replay /start
                    self._telegram_api_post(
                        bot_token, "getUpdates", {"offset": offset, "timeout": 0}, timeout=4.0
                    )
                    eva_name = self._load_character().get("display_name", "Eva")
                    self._telegram_api_post(
                        bot_token,
                        "sendMessage",
                        {
                            "chat_id": uid,
                            "text": (
                                f"Hoi {linked['name']}! Gelukt — ik ben gekoppeld op Telegram. "
                                f"Je kunt hier nu rechtstreeks met mij ({eva_name}) praten."
                            ),
                        },
                        timeout=5.0,
                    )
                    with self._lock:
                        session.linked_contact = linked
                        session.status = "linked"
                        session.stop_flag = True
                    return
            with self._lock:
                if session.status == "waiting" and not session.stop_flag:
                    session.status = "expired"
        finally:
            try:
                pause_marker.unlink(missing_ok=True)
            except OSError:
                pass
            if (
                not self.dry_run_apply
                and session.status == "linked"
                and (self._secrets_dir() / "telegram-principal-bindings.json").is_file()
                and (self.runtime_root / "runtime.env").is_file()
            ):
                self._sync_telegram_env_if_installed()
                self._run(["sudo", "-n", "systemctl", "restart", "eva2-local-core.service"])

    def _complete_telegram_magic_link(
        self, *, uid: int, person_name: str, role: str, tg_username: str
    ) -> dict[str, Any]:
        state = self._load_state()
        ids = state["ids"]
        contacts = [
            c
            for c in self._load_telegram_contacts(ids)
            if int(c["telegram_user_id"]) != uid
            and not (role == "owner" and c.get("role") == "owner")
        ]
        if role == "owner":
            principal_id = ids["principal_id"]
            binding_id = ids["binding_id"]
            state["modules"]["telegram"]["owner_user_id"] = str(uid)
        else:
            slug = re.sub(r"[^a-z0-9]+", "-", person_name.lower()).strip("-")[:24] or "lid"
            principal_id = f"household:{slug}:{uid}"
            binding_id = str(uuid4())

        entry = {
            "telegram_user_id": uid,
            "name": person_name,
            "role": role,
            "username": tg_username,
            "principal_id": principal_id,
            "principal_binding_id": binding_id,
            "linked_at": _utc_now_iso(),
        }
        if role == "owner":
            contacts.insert(0, entry)
        else:
            contacts.append(entry)
        self._save_telegram_contacts_and_bindings(contacts, ids)
        state["modules"]["telegram"]["enabled"] = True
        self._save_state(state)
        return entry

    def _sync_telegram_env_if_installed(self) -> None:
        env_path = self.runtime_root / "runtime.env"
        if not env_path.is_file():
            return
        env_vals = _parse_env_file(env_path)
        secrets_dir = self._secrets_dir()
        contacts = self._load_telegram_contacts()
        if (secrets_dir / "telegram-bot-token").is_file() and contacts:
            env_vals["EVA_TELEGRAM_BOT_TOKEN_FILE"] = str(secrets_dir / "telegram-bot-token")
            env_vals["EVA_TELEGRAM_PRINCIPAL_BINDINGS_FILE"] = str(
                secrets_dir / "telegram-principal-bindings.json"
            )
            env_vals["EVA_TELEGRAM_PAIRING_SECRET_FILE"] = str(
                secrets_dir / "telegram-pairing-secret"
            )
            env_vals["EVA_LIVING_CORE_URL"] = self.core_base_url
            owner_c = next((c for c in contacts if c.get("role") == "owner"), None)
            if owner_c:
                env_vals["EVA_TELEGRAM_PROACTIVE_CHAT_ID"] = str(owner_c["telegram_user_id"])
            disabled = [
                p for p in env_vals.get("EVA_EXTERNAL_PROVIDERS_DISABLED", "").split(",")
                if p and p != "telegram"
            ]
            env_vals["EVA_EXTERNAL_PROVIDERS_DISABLED"] = ",".join(disabled)
            _write_env_file(env_path, env_vals)

    @staticmethod
    def _telegram_api_post(
        token: str, method: str, payload: Mapping[str, Any], *, timeout: float = 6.0
    ) -> dict[str, Any] | None:
        try:
            bounded_timeout = max(2, min(20, int(round(timeout))))
            api = TelegramBotApiAdapter(bot_token=token.strip(), timeout_seconds=bounded_timeout)
        except ValueError:
            return None
        return api.call_envelope(method, dict(payload), timeout_seconds=timeout)

    def poll_telegram_magic_link(self) -> dict[str, Any]:
        contacts = self._load_telegram_contacts()
        tg_active = False
        if not self.dry_run_apply and (self._secrets_dir() / "telegram-bot-token").is_file():
            now_m = time.monotonic()
            cached_tg = getattr(self, "_tg_svc_cache", None)
            if isinstance(cached_tg, tuple) and (now_m - cached_tg[0]) < 15.0:
                tg_active = bool(cached_tg[1])
            else:
                chk = self._run(["systemctl", "is-active", "eva2-local-core.service"])
                tg_active = chk.returncode == 0 and chk.stdout.strip() == "active"
                self._tg_svc_cache = (now_m, tg_active)
        with self._lock:
            sess = self._telegram_magic
            if sess is None:
                return {
                    "status": "idle",
                    "contacts": contacts,
                    "telegram_service_active": tg_active,
                }
            if sess.status == "waiting" and self._clock() >= sess.expires_at:
                sess.status = "expired"
            return {
                "status": sess.status,
                "person_name": sess.person_name,
                "role": sess.role,
                "bot_username": sess.bot_username,
                "deep_link": sess.deep_link,
                "qr_svg": sess.qr_svg,
                "linked_contact": sess.linked_contact,
                "error": sess.error,
                "contacts": contacts,
                "telegram_service_active": tg_active,
            }

    def remove_telegram_contact(self, telegram_user_id: int) -> dict[str, Any]:
        state = self._load_state()
        contacts = [
            c
            for c in self._load_telegram_contacts(state["ids"])
            if int(c["telegram_user_id"]) != int(telegram_user_id)
        ]
        self._save_telegram_contacts_and_bindings(contacts, state["ids"])
        if state["modules"]["telegram"].get("owner_user_id") == str(telegram_user_id):
            state["modules"]["telegram"]["owner_user_id"] = ""
            self._save_state(state)
        return {"ok": True, "contacts": contacts}

    def test_module(self, module_id: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        if payload:
            self.save_module(module_id, payload)
        state = self._load_state()
        secrets_dir = self._secrets_dir()
        if module_id == "telegram":
            tok_path = secrets_dir / "telegram-bot-token"
            if not tok_path.is_file():
                raise ApplianceSetupError("vul eerst het Telegram bot-token in")
            token = tok_path.read_text(encoding="utf-8").strip()
            probe = TelegramBotReadOnlyProbe()
            try:
                obs = probe.read_only_probe(secret=memoryview(token.encode("ascii")), timeout_seconds=6.0)
            except InstallerProviderProbeError as exc:
                raise ApplianceSetupError(f"Telegram-verbinding mislukt ({exc.reason_code})") from exc
            bot_username = self._fetch_telegram_bot_username(token)
            state["modules"]["telegram"]["bot_username"] = bot_username
            state["modules"]["telegram"]["verified"] = True
            self._save_state(state)
            return {
                "ok": True,
                "reason_code": obs.reason_code,
                "detail": f"Verbonden met @{bot_username}" if bot_username else "Telegram-bot geverifieerd",
                "bot_username": bot_username,
            }
        if module_id == "smart_home":
            tok_path = secrets_dir / "home-assistant-token"
            if not tok_path.is_file():
                raise ApplianceSetupError("vul eerst de Home Assistant Long-Lived Access Token in")
            url = state["modules"]["smart_home"]["url"]
            token = tok_path.read_text(encoding="utf-8").strip()
            try:
                probe = HomeAssistantInstallerReadOnlyProbe(base_url=url)
                obs = probe.read_only_probe(secret=memoryview(token.encode("ascii")), timeout_seconds=5.0)
            except (ValueError, InstallerProviderProbeError) as exc:
                reason = getattr(exc, "reason_code", str(exc))
                raise ApplianceSetupError(f"Home Assistant-verbinding mislukt ({reason})") from exc
            state["modules"]["smart_home"]["verified"] = True
            self._save_state(state)
            return {"ok": True, "reason_code": obs.reason_code, "detail": f"Home Assistant bereikbaar op {url}"}
        if module_id == "mail":
            key_path = secrets_dir / "eva-agentmail-api-key"
            inbox_id = state["modules"]["mail"]["inbox_id"]
            if not inbox_id or not key_path.is_file():
                raise ApplianceSetupError("vul zowel de inbox-ID als de API-sleutel in")
            key = key_path.read_text(encoding="utf-8").strip()
            try:
                probe = AgentMailInstallerReadOnlyProbe(inbox_id=inbox_id)
                obs = probe.read_only_probe(secret=memoryview(key.encode("ascii")), timeout_seconds=6.0)
            except (ValueError, InstallerProviderProbeError) as exc:
                reason = getattr(exc, "reason_code", str(exc))
                raise ApplianceSetupError(f"E-mailverbinding mislukt ({reason})") from exc
            state["modules"]["mail"]["verified"] = True
            self._save_state(state)
            return {"ok": True, "reason_code": obs.reason_code, "detail": f"Inbox {inbox_id} bereikbaar"}
        raise ApplianceSetupError("deze module heeft geen losse verbindingstest nodig")

    @staticmethod
    def _fetch_telegram_bot_username(token: str) -> str:
        return probe_telegram_bot_username(token, timeout_seconds=5.0)

    # ------------------------------------------------------------------
    # Step 5: Apply installation / reconfigure & portable export
    # ------------------------------------------------------------------

    def _compose_yaml(self, state: Mapping[str, Any], arch: str) -> str:
        tier_profile = HARDWARE_TIERS[state["hardware"]["tier"]]
        hindsight_image = HINDSIGHT_IMAGES_BY_ARCH.get(arch, HINDSIGHT_IMAGES_BY_ARCH["amd64"])
        return "\n".join(
            (
                "services:",
                "  postgres:",
                f"    image: {POSTGRES_IMAGE}",
                "    container_name: eva2-local-postgres",
                "    restart: unless-stopped",
                f'    command: ["postgres", "-c", "shared_buffers={tier_profile.postgres_shared_buffers_mb}MB", "-c", "plan_cache_mode=force_custom_plan"]',
                "    ports:",
                '      - "127.0.0.1:5432:5432"',
                "    environment:",
                "      POSTGRES_DB: eva2",
                "      POSTGRES_USER: postgres",
                "      POSTGRES_PASSWORD_FILE: /run/secrets/postgres_password",
                "    volumes:",
                f"      - {self.runtime_root}/pg-secret/postgres-password:/run/secrets/postgres_password:ro",
                "      - eva2-local-postgres:/var/lib/postgresql/data",
                "    healthcheck:",
                '      test: ["CMD-SHELL", "pg_isready -U postgres -d eva2"]',
                "      interval: 30s",
                "      timeout: 3s",
                "      retries: 20",
                "      start_period: 10s",
                "",
                "  hindsight:",
                f"    image: {hindsight_image}",
                "    container_name: eva2-local-hindsight",
                "    restart: unless-stopped",
                "    init: true",
                '    command: ["hindsight-api"]',
                "    ports:",
                '      - "127.0.0.1:44672:8888"',
                "    environment:",
                f'      TZ: "{state["profile"].get("time_zone", "Europe/Amsterdam")}"',
                '      HINDSIGHT_ENABLE_CP: "false"',
                '      HINDSIGHT_API_MODEL_INIT_TIMEOUT: "900"',
                '      HINDSIGHT_API_SKIP_LLM_VERIFICATION: "true"',
                "      HINDSIGHT_API_LLM_PROVIDER: openai-codex",
                "      HINDSIGHT_API_LLM_MODEL: gpt-6.2-astra",
                "      HINDSIGHT_API_LLM_REASONING_EFFORT: medium",
                '      HINDSIGHT_API_RECENCY_ALPHA: "0.25"',
                "      HINDSIGHT_API_EMBEDDINGS_PROVIDER: onnx",
                "      HINDSIGHT_API_EMBEDDINGS_ONNX_MODEL_ID: intfloat/multilingual-e5-small",
                "      HINDSIGHT_API_EMBEDDINGS_ONNX_FILE: onnx/model_qint8_avx512_vnni.onnx",
                "      HINDSIGHT_API_EMBEDDINGS_ONNX_POOLING: mean",
                '      HINDSIGHT_API_EMBEDDINGS_ONNX_NORMALIZE: "true"',
                '      HINDSIGHT_API_EMBEDDINGS_ONNX_QUERY_PREFIX: "query: "',
                '      HINDSIGHT_API_EMBEDDINGS_ONNX_PASSAGE_PREFIX: "passage: "',
                '      HINDSIGHT_API_EMBEDDINGS_ONNX_DIMENSIONS: "384"',
                "      HINDSIGHT_API_EMBEDDINGS_ONNX_DEVICE: cpu",
                '      TOKENIZERS_PARALLELISM: "false"',
                "      HINDSIGHT_API_RERANKER_PROVIDER: rrf",
                '      HINDSIGHT_API_ENABLE_RERANKING: "false"',
                f'      OMP_NUM_THREADS: "{tier_profile.hindsight_threads}"',
                f'      MKL_NUM_THREADS: "{tier_profile.hindsight_threads}"',
                "      HINDSIGHT_API_WORKER_ID: eva2-local-hindsight",
                "    volumes:",
                f"      - {self.runtime_root}/hindsight-access:/home/hindsight/.codex:ro",
                f"      - {self.runtime_root}/hindsight-access/auth.lock:/home/hindsight/.codex/auth.lock:rw",
                "      - eva2-local-hindsight:/home/hindsight/.pg0",
                "    healthcheck:",
                "      test:",
                "        - CMD",
                "        - python",
                "        - -c",
                '        - "import json,urllib.request; assert json.load(urllib.request.urlopen(\'http://127.0.0.1:8888/health\',timeout=3))[\'status\']==\'healthy\'"',
                "      interval: 30s",
                "      timeout: 5s",
                "      retries: 20",
                "      start_period: 120s",
                "",
                "volumes:",
                "  eva2-local-postgres:",
                "    name: eva2-local-postgres",
                "  eva2-local-hindsight:",
                "    name: eva2-local-hindsight",
                "",
            )
        )

    def _build_identity_description(self, state: Mapping[str, Any], character: Mapping[str, Any]) -> str:
        preset = CHARACTER_PRESETS[0]
        for item in CHARACTER_PRESETS:
            if item.preset_id == character.get("preset_id"):
                preset = item
                break
        owner = state["profile"].get("owner_name", "Jaap")
        family = state["profile"].get("family_members") or []
        parts = [preset.description_template]
        if family:
            parts.append(f"Je woont digitaal in huis bij {owner} en {', '.join(family)}.")
        else:
            parts.append(f"Je bent de persoonlijke digitale huisgenoot van {owner}.")
        proactivity = character.get("proactivity", "balanced")
        if proactivity == "quiet":
            parts.append("Blijf rustig op de achtergrond tot je aangesproken wordt.")
        elif proactivity == "proactive":
            parts.append("Neem passend en behulpzaam initiatief wanneer iets opvalt.")
        rules = str(character.get("custom_rules", "")).strip()
        if rules:
            parts.append("Huisafspraken: " + " ".join(rules.splitlines()))
        return " ".join(parts)

    @staticmethod
    def _wait_for_postgres(dsn: str, *, timeout_seconds: float = 30.0) -> None:
        deadline = time.monotonic() + timeout_seconds
        last_exc: Exception | None = None
        sa_dsn = sqlalchemy_postgres_dsn(dsn)
        while True:
            engine = sa.create_engine(sa_dsn)
            try:
                with engine.connect() as conn:
                    conn.execute(sa.text("SELECT 1"))
                return
            except Exception as exc:
                last_exc = exc
            finally:
                engine.dispose()
            if time.monotonic() >= deadline:
                raise ApplianceSetupError(
                    f"PostgreSQL reageert nog niet op tijd: {last_exc}", status_code=503
                )
            time.sleep(1.0)

    def apply_installation(self) -> dict[str, Any]:
        state = self._load_state()
        character = self._load_character()
        secrets_dir = self._secrets_dir()
        priv_dir = _ensure_private_dir(self.runtime_root / "private")
        _ensure_private_dir(priv_dir / "restore-authority")
        _ensure_private_dir(self.runtime_root / "work" / "model-providers")
        _ensure_private_dir(self.runtime_root / "hindsight-access")
        lock_file = self.runtime_root / "hindsight-access" / "auth.lock"
        if not lock_file.exists():
            lock_file.touch()
            os.chmod(lock_file, 0o600)

        pw_file = secrets_dir / "postgres-password"
        if not pw_file.is_file():
            pw = secrets.token_hex(32)
            _write_text_private(pw_file, pw + "\n")
        else:
            pw = pw_file.read_text(encoding="utf-8").strip()

        dsn_file = secrets_dir / "database-dsn"
        if not dsn_file.is_file():
            _write_text_private(
                dsn_file, f"postgresql://postgres:{pw}@127.0.0.1:5432/eva2\n"
            )
        dsn = dsn_file.read_text(encoding="utf-8").strip()

        tok_file = secrets_dir / "dashboard-token"
        if not tok_file.is_file():
            _write_text_private(tok_file, secrets.token_urlsafe(36) + "\n")
        dashboard_token = tok_file.read_text(encoding="utf-8").strip()

        self._write_budget_file(state)
        self._sync_model_selection_files(state)
        if not (self._identity_authority_dir() / "current.json").is_file():
            self.save_character(character)
        else:
            self._publish_runtime_identity_files()

        # Compose runtime.env safely while retaining existing non-wizard fields.
        env_path = self.runtime_root / "runtime.env"
        env_vals = _parse_env_file(env_path)
        ids = state["ids"]
        env_vals.update(
            {
                "EVA_DATABASE_DSN_FILE": str(dsn_file),
                "EVA_HINDSIGHT_URL": self.hindsight_url,
                "EVA_HINDSIGHT_BANK_NAMESPACE": env_vals.get(
                    "EVA_HINDSIGHT_BANK_NAMESPACE", "eva2_local"
                ),
                "EVA_CONVERSATION_AUTH_FILE": env_vals.get(
                    "EVA_CONVERSATION_AUTH_FILE",
                    str(self.runtime_root / "model-lease" / "auth.json"),
                ),
                "EVA_CONVERSATION_MODEL": (
                    "gpt-6.2-astra"
                    if state["model"].get("conversation_model") in {None, "", "gpt-6-astra"}
                    else state["model"].get("conversation_model", "gpt-6.2-astra")
                ),
                "EVA_CONVERSATION_REASONING_EFFORT": state["model"].get("reasoning_effort", "low"),
                "TZ": state["profile"].get("time_zone", "Europe/Amsterdam"),
                "EVA_RUNTIME_TENANT_ID": ids["tenant_id"],
                "EVA_RUNTIME_INSTALLATION_ID": ids["installation_id"],
                "EVA_RUNTIME_PRINCIPAL_ID": ids["principal_id"],
                "EVA_RUNTIME_RESOURCE_BUDGET_FILE": str(priv_dir / "runtime-budget.json"),
                "EVA_DASHBOARD_TENANT_ID": ids["tenant_id"],
                "EVA_DASHBOARD_INSTALLATION_ID": ids["installation_id"],
                "EVA_DASHBOARD_PRINCIPAL_BINDING_ID": ids["binding_id"],
                "EVA_DASHBOARD_ACCESS_TOKEN_FILE": str(tok_file),
                "EVA_PORTABLE_RESTORE_AUTHORITY_FILE": str(
                    priv_dir / "restore-authority" / "current.json"
                ),
                "EVA_MODEL_PROVIDER_DIRECTORY": str(
                    self.runtime_root / "work" / "model-providers"
                ),
                "EVA_SUBSCRIPTION_LLM_STATE_FILE": str(
                    self.runtime_root / "work" / "model-providers" / "subscription-llm-state.json"
                ),
                "EVA_LIVING_CORE_URL": self.core_base_url,
                "EVA_FILE_BATCH_ROOT": str(self.runtime_root / "work"),
                "EVA_IDENTITY_NAME": character["display_name"],
                "EVA_IDENTITY_DESCRIPTION": self._build_identity_description(state, character),
                "EVA_IDENTITY_PACK_FILE": str(self.runtime_root / "identity" / "current.json"),
                "EVA_IDENTITY_PACK_TRUST_FILE": str(self.runtime_root / "identity" / "trust.json"),
            }
        )

        disabled_providers: list[str] = []
        mods = state["modules"]

        # Telegram
        tg_mod = mods["telegram"]
        tg_contacts = self._load_telegram_contacts(ids)
        if tg_mod.get("enabled") and (secrets_dir / "telegram-bot-token").is_file():
            env_vals["EVA_TELEGRAM_BOT_TOKEN_FILE"] = str(secrets_dir / "telegram-bot-token")
            if (secrets_dir / "telegram-principal-bindings.json").is_file():
                env_vals["EVA_TELEGRAM_PRINCIPAL_BINDINGS_FILE"] = str(
                    secrets_dir / "telegram-principal-bindings.json"
                )
            if (secrets_dir / "telegram-pairing-secret").is_file():
                env_vals["EVA_TELEGRAM_PAIRING_SECRET_FILE"] = str(
                    secrets_dir / "telegram-pairing-secret"
                )
            owner_tg = next((c for c in tg_contacts if c.get("role") == "owner"), None)
            if owner_tg:
                env_vals["EVA_TELEGRAM_PROACTIVE_CHAT_ID"] = str(owner_tg["telegram_user_id"])
        else:
            disabled_providers.append("telegram_contacts")
            for k in (
                "EVA_TELEGRAM_BOT_TOKEN_FILE",
                "EVA_TELEGRAM_PRINCIPAL_BINDINGS_FILE",
                "EVA_TELEGRAM_PAIRING_SECRET_FILE",
                "EVA_TELEGRAM_PROACTIVE_CHAT_ID",
            ):
                env_vals.pop(k, None)

        # Smart Home (Home Assistant)
        sh_mod = mods["smart_home"]
        sh_tok_file = secrets_dir / "home-assistant-token"
        if sh_mod.get("enabled") and sh_tok_file.is_file():
            env_vals["EVA_HOME_ASSISTANT_URL"] = sh_mod["url"]
            env_vals["EVA_HOME_ASSISTANT_TOKEN_FILE"] = str(sh_tok_file)
            env_vals["EVA_HOME_ASSISTANT_API_ENABLED"] = "true"
            principal_hashes = [
                hashlib.sha256(str(ids["principal_id"]).encode("utf-8")).hexdigest()
            ]
            for tg_c in self._load_telegram_contacts(ids):
                if tg_c.get("principal_id"):
                    principal_hashes.append(
                        hashlib.sha256(str(tg_c["principal_id"]).encode("utf-8")).hexdigest()
                    )
            # Authorize linked Home Assistant "Hey Eva" Voice PE satellites (`household-device:<device_id>`)
            hv_devices_map: dict[str, str] = {}
            if isinstance(mods.get("voice", {}).get("devices"), Mapping):
                hv_devices_map.update(
                    {str(k): str(v) for k, v in mods["voice"]["devices"].items() if v}
                )
            hv_pol_existing = _read_json_if_present(self._ha_voice_policy_path())
            if isinstance(hv_pol_existing, Mapping) and isinstance(hv_pol_existing.get("devices"), Mapping):
                for k, v in hv_pol_existing["devices"].items():
                    if v:
                        hv_devices_map.setdefault(str(k), str(v))
            for dev_id in hv_devices_map.values():
                principal_hashes.append(
                    hashlib.sha256(f"household-device:{dev_id}".encode("utf-8")).hexdigest()
                )
            env_vals["EVA_HOME_ASSISTANT_EFFECT_PRINCIPAL_SHA256_ALLOWLIST"] = ",".join(
                sorted(set(principal_hashes))
            )
            if sh_mod.get("allow_effects"):
                env_vals["EVA_HOME_ASSISTANT_EFFECTS_ENABLED"] = "true"
                ha_tok = sh_tok_file.read_text(encoding="utf-8").strip()
                disc = (
                    {"allowlist": ["switch.eva_appliance:turn_on", "switch.eva_appliance:turn_off"]}
                    if self.dry_run_apply
                    else self._discover_ha_entities(str(sh_mod["url"]), ha_tok)
                )
                env_vals["EVA_HOME_ASSISTANT_EFFECT_ALLOWLIST"] = ",".join(disc["allowlist"])
            else:
                env_vals["EVA_HOME_ASSISTANT_EFFECTS_ENABLED"] = "false"
                env_vals.pop("EVA_HOME_ASSISTANT_EFFECT_ALLOWLIST", None)
        else:
            disabled_providers.append("home_assistant")
            for k in (
                "EVA_HOME_ASSISTANT_URL",
                "EVA_HOME_ASSISTANT_TOKEN_FILE",
                "EVA_HOME_ASSISTANT_API_ENABLED",
                "EVA_HOME_ASSISTANT_EFFECTS_ENABLED",
                "EVA_HOME_ASSISTANT_EFFECT_ALLOWLIST",
                "EVA_HOME_ASSISTANT_EFFECT_PRINCIPAL_SHA256_ALLOWLIST",
            ):
                env_vals.pop(k, None)

        # Mail (AgentMail)
        mail_mod = mods["mail"]
        if mail_mod.get("enabled") and mail_mod.get("inbox_id") and (secrets_dir / "eva-agentmail-api-key").is_file():
            env_vals["EVA_AGENTMAIL_INBOX_ID"] = mail_mod["inbox_id"]
            env_vals["EVA_AGENTMAIL_API_KEY_FILE"] = str(secrets_dir / "eva-agentmail-api-key")
        else:
            disabled_providers.append("agentmail")
            env_vals.pop("EVA_AGENTMAIL_INBOX_ID", None)
            env_vals.pop("EVA_AGENTMAIL_API_KEY_FILE", None)

        env_vals["EVA_EXTERNAL_PROVIDERS_DISABLED"] = ",".join(disabled_providers)

        # HoloStage & Schermen module flag
        env_vals["EVA_HOLOSTAGE_LAN_ENABLED"] = (
            "true" if mods["holostage"].get("enabled", True) else "false"
        )

        # Spraak & Huiskamerspeakers ("Hey Eva" / Home Assistant Voice PE)
        voice_mod = mods["voice"]
        if voice_mod.get("enabled"):
            satellites_for_apply: list[dict[str, str]] | None = None
            if (
                not self.dry_run_apply
                and mods["smart_home"].get("enabled")
                and (secrets_dir / "home-assistant-token").is_file()
                and not voice_mod.get("devices")
            ):
                satellites_for_apply = self.discover_ha_assist_satellites()
                if satellites_for_apply:
                    voice_mod["discovered_satellites"] = satellites_for_apply
                    voice_mod["devices"] = {
                        s["satellite_id"]: s["device_id"] for s in satellites_for_apply
                    }
            hv_info = self._provision_household_voice_files(
                state, satellites_for_apply, enabled=True
            )
            env_vals["EVA_HOUSEHOLD_VOICE_POLICY_FILE"] = str(hv_info["policy_path"])
            env_vals["EVA_HOUSEHOLD_VOICE_TOKEN_FILE"] = str(hv_info["token_path"])
            env_vals["EVA_HOUSEHOLD_VOICE_SESSION_ENABLED"] = "true"
            # Re-add newly provisioned voice devices into HA effect principal allowlist when HA is enabled
            if sh_mod.get("enabled") and sh_tok_file.is_file():
                cur_allow = [
                    h.strip()
                    for h in str(env_vals.get("EVA_HOME_ASSISTANT_EFFECT_PRINCIPAL_SHA256_ALLOWLIST") or "").split(",")
                    if h.strip()
                ]
                for dev_id in hv_info.get("devices", {}).values():
                    cur_allow.append(
                        hashlib.sha256(f"household-device:{dev_id}".encode("utf-8")).hexdigest()
                    )
                env_vals["EVA_HOME_ASSISTANT_EFFECT_PRINCIPAL_SHA256_ALLOWLIST"] = ",".join(
                    sorted(set(cur_allow))
                )
        else:
            hv_pol = self._ha_voice_policy_path()
            if hv_pol.is_file() and not hv_pol.is_symlink():
                existing_pol = _read_json_if_present(hv_pol)
                if isinstance(existing_pol, dict) and existing_pol.get("state") == "enabled":
                    existing_pol["state"] = "revoked"
                    existing_pol["policy_version"] = max(1, int(existing_pol.get("policy_version") or 1)) + 1
                    _write_json_private(hv_pol, existing_pol)
                    self._sync_household_research_policy_with_voice(existing_pol, state)
            for hvk in (
                "EVA_HOUSEHOLD_VOICE_POLICY_FILE",
                "EVA_HOUSEHOLD_VOICE_TOKEN_FILE",
                "EVA_HOUSEHOLD_VOICE_SESSION_ENABLED",
                "EVA_HOUSEHOLD_WORK_CONFIG_FILE",
            ):
                env_vals.pop(hvk, None)

        # Provision Universal MCP Gateway, Pre-LLM Vault tools, and Procedure References
        gw_env = ensure_gateway_runtime_files(
            runtime_root=self.runtime_root,
            tenant_id=ids["tenant_id"],
            installation_id=ids["installation_id"],
            owner_principal_id=ids["principal_id"],
        )
        env_vals.update(gw_env)

        # Two-gear engine: smart & fast `gpt-6.2-sol` (`reasoning_effort=low`, ~4s) for foreground contact,
        # tool selection & verified tool replies, paired with `gpt-6.2-astra` (`medium`) for deep multi-step work!
        if state["model"].get("mode", "codex") == "codex" and env_vals.get("EVA_CONVERSATION_MODEL") == "gpt-6.2-astra":
            env_vals["EVA_CONVERSATION_CONTACT_MODEL"] = "gpt-6.2-sol"
            env_vals["EVA_CONVERSATION_CONTACT_REASONING_EFFORT"] = "low"
            if env_vals.get("EVA_CONVERSATION_REASONING_EFFORT") not in {"medium", "high"}:
                env_vals["EVA_CONVERSATION_REASONING_EFFORT"] = "medium"
        elif state["model"].get("mode", "codex") == "codex" and env_vals.get("EVA_CONVERSATION_MODEL") == "gpt-6-astra":
            env_vals["EVA_CONVERSATION_CONTACT_MODEL"] = "gpt-6-sol"
            env_vals["EVA_CONVERSATION_CONTACT_REASONING_EFFORT"] = "none"
            if env_vals.get("EVA_CONVERSATION_REASONING_EFFORT") not in {"medium", "high"}:
                env_vals["EVA_CONVERSATION_REASONING_EFFORT"] = "medium"
        else:
            env_vals["EVA_CONVERSATION_CONTACT_MODEL"] = env_vals["EVA_CONVERSATION_MODEL"]
            env_vals["EVA_CONVERSATION_CONTACT_REASONING_EFFORT"] = "low"

        # Activate background Research & Digital Worker when Codex model lease is active AND digital_work module is enabled
        lease_file = self.runtime_root / "model-lease" / "auth.json"
        delegated_ready = bool(
            not self.dry_run_apply
            and mods["digital_work"].get("enabled", True)
            and state["model"].get("mode", "codex") == "codex"
            and (lease_file.is_file() or self._codex_auth_status().get("logged_in"))
        )
        if delegated_ready:
            env_vals["EVA_DELEGATED_WORK_ENABLED"] = "true"
            env_vals["EVA_DELEGATED_RESEARCH_ENABLED"] = "true"
            env_vals["EVA_DELEGATED_DIGITAL_ENABLED"] = "true"
            env_vals["EVA_MODEL_ACCESS_LEASE_FILE"] = str(lease_file)
            env_vals["EVA_DELEGATED_WORKER_ID"] = "eva2-local-worker"
            env_vals["EVA_DELEGATED_WORK_POLL_SECONDS"] = "0.35"
            if voice_mod.get("enabled") and lease_file.is_file():
                hw_cfg_path = self._provision_household_work_files(state, lease_file=lease_file)
                if hw_cfg_path is not None:
                    env_vals["EVA_HOUSEHOLD_WORK_CONFIG_FILE"] = str(hw_cfg_path)
                else:
                    env_vals.pop("EVA_HOUSEHOLD_WORK_CONFIG_FILE", None)
            else:
                env_vals.pop("EVA_HOUSEHOLD_WORK_CONFIG_FILE", None)
        else:
            for dk in (
                "EVA_DELEGATED_WORK_ENABLED",
                "EVA_DELEGATED_RESEARCH_ENABLED",
                "EVA_DELEGATED_DIGITAL_ENABLED",
                "EVA_MODEL_ACCESS_LEASE_FILE",
                "EVA_DELEGATED_WORKER_ID",
                "EVA_DELEGATED_WORK_POLL_SECONDS",
                "EVA_HOUSEHOLD_WORK_CONFIG_FILE",
            ):
                env_vals.pop(dk, None)

        _write_env_file(env_path, env_vals)

        hw = _detect_host_hardware()
        compose_path = self.runtime_root / "docker-compose.appliance.yml"
        _write_text_private(compose_path, self._compose_yaml(state, hw["architecture"]))

        steps: list[dict[str, str]] = [
            {"step": "config", "status": "ok", "detail": "Profiel, karakter, limieten en runtime.env geschreven"}
        ]

        if self.dry_run_apply:
            runtime_snap = None
            steps.append(
                {"step": "dry_run", "status": "ok", "detail": "Dry-run modus: Docker en systemd overgeslagen"}
            )
        else:
            # Ensure PostgreSQL and Hindsight are running when Docker is available.
            pg_secret = self.runtime_root / "pg-secret" / "postgres-password"
            if pg_secret.is_file():
                up_res = self._run(["docker", "compose", "-f", str(compose_path), "up", "-d"])
                steps.append(
                    {
                        "step": "containers",
                        "status": "ok" if up_res.returncode == 0 else "warning",
                        "detail": "Containers bijgewerkt"
                        if up_res.returncode == 0
                        else f"Docker Compose gaf code {up_res.returncode}",
                    }
                )
            try:
                self._wait_for_postgres(dsn, timeout_seconds=30.0)
                cfg = alembic.config.Config(str(self.repo_root / "deploy" / "alembic.ini"))
                cfg.set_main_option("sqlalchemy.url", sqlalchemy_postgres_dsn(dsn))
                alembic.command.upgrade(cfg, "head")
                steps.append({"step": "database", "status": "ok", "detail": "Database schema actueel (head)"})
            except Exception as exc:
                steps.append({"step": "database", "status": "warning", "detail": f"Migratie kon niet lopen: {exc}"})

            try:
                engine = sa.create_engine(sqlalchemy_postgres_dsn(dsn))
                try:
                    with engine.connect() as conn:
                        existing = conn.execute(
                            sa.text(
                                "SELECT 1 FROM eva_core.principal_bindings "
                                "WHERE tenant_id = CAST(:t AS uuid) "
                                "AND principal_binding_id = CAST(:b AS uuid)"
                            ),
                            {"t": ids["tenant_id"], "b": ids["binding_id"]},
                        ).first()
                finally:
                    engine.dispose()
                if existing is not None:
                    steps.append({"step": "authority", "status": "ok", "detail": "Bestaande eigenaar-autoriteit behouden"})
                else:
                    initialize_dashboard_authority(
                        dsn,
                        tenant_id=ids["tenant_id"],
                        installation_id=ids["installation_id"],
                        principal_id=ids["principal_id"],
                        binding_id=ids["binding_id"],
                        release_sha256=hashlib.sha256(b"eva2-appliance-local").hexdigest(),
                        access_token=dashboard_token,
                        owner_label=state["profile"]["owner_name"],
                    )
                    steps.append({"step": "authority", "status": "ok", "detail": "Eigenaar-autoriteit geïnitialiseerd"})
            except Exception as exc:
                steps.append({"step": "authority", "status": "warning", "detail": f"Eigenaar-autoriteit controle: {exc}"})

            for retired_unit in ("eva2-local-gateway.service", "eva2-local-telegram.service"):
                self._run(["sudo", "-n", "systemctl", "stop", retired_unit])
                self._run(["sudo", "-n", "systemctl", "disable", retired_unit])

            self._run(
                [
                    "sudo",
                    "-n",
                    "systemctl",
                    "enable",
                    "eva2-local-core.service",
                    "eva2-local-owner.service",
                ]
            )
            restart_res = self._run(
                [
                    "sudo",
                    "-n",
                    "systemctl",
                    "restart",
                    "eva2-local-core.service",
                    "eva2-local-owner.service",
                ]
            )
            if env_vals.get("EVA_DELEGATED_WORK_ENABLED") == "true":
                self._run(["sudo", "-n", "systemctl", "enable", "eva2-local-worker.service"])
                self._run(["sudo", "-n", "systemctl", "restart", "eva2-local-worker.service"])
            else:
                self._run(["sudo", "-n", "systemctl", "stop", "eva2-local-worker.service"])
            if restart_res.returncode == 0:
                steps.append(
                    {
                        "step": "core_restart",
                        "status": "ok",
                        "detail": "Eva Living Core (incl. MCP Gateway & Telegram) en dashboard herstart",
                    }
                )
            else:
                steps.append(
                    {
                        "step": "core_restart",
                        "status": "manual",
                        "detail": "Instellingen opgeslagen; herstart eva2-local-core.service als root om wijzigingen actief te laden",
                    }
                )

            poll_deadline = time.monotonic() + 12.0
            runtime_snap = self._runtime_health()
            while (
                time.monotonic() < poll_deadline
                and not (runtime_snap.get("core_ready") or runtime_snap.get("core_alive"))
            ):
                time.sleep(0.5)
                runtime_snap = self._runtime_health()

            tg_can_run = (
                mods["telegram"].get("enabled")
                and (secrets_dir / "telegram-bot-token").is_file()
                and (secrets_dir / "telegram-principal-bindings.json").is_file()
            )
            if tg_can_run:
                steps.append(
                    {
                        "step": "telegram_ingress",
                        "status": "ok" if restart_res.returncode == 0 else "manual",
                        "detail": "Telegram ontvangst actief in Eva Living Core"
                        if restart_res.returncode == 0
                        else "Telegram instellingen klaar; herstart eva2-local-core.service",
                    }
                )

        state["last_applied_at"] = _utc_now_iso()
        self._save_state(state)
        self._sync_household_head_settings()
        return {
            "ok": True,
            "applied_at": state["last_applied_at"],
            "steps": steps,
            "runtime": runtime_snap if runtime_snap is not None else self._runtime_health(),
        }

    # ------------------------------------------------------------------
    # Contact Hub: Eva Pocket / HoloStage QR, Live Chat Test & Streaming Proxy
    # ------------------------------------------------------------------

    def _preferred_lan_origin(self, base_origin: str | None) -> tuple[str, list[str]]:
        lan_ips = _detect_lan_ipv4s()
        hostname = socket.gethostname()
        port = 8765
        scheme = "http"
        req_host = ""
        if base_origin:
            parsed = urlsplit(base_origin)
            if parsed.scheme in {"http", "https"}:
                scheme = parsed.scheme
            if parsed.port:
                port = parsed.port
            elif parsed.scheme == "https":
                port = 443
            elif parsed.scheme == "http":
                port = 80
            req_host = (parsed.hostname or "").lower()

        port_suffix = "" if (scheme == "http" and port == 80) or (scheme == "https" and port == 443) else f":{port}"
        candidates: list[str] = []
        if req_host and req_host not in {"127.0.0.1", "localhost", "::1"}:
            candidates.append(f"{scheme}://{req_host}{port_suffix}")
        for ip in lan_ips:
            url = f"{scheme}://{ip}{port_suffix}"
            if url not in candidates:
                candidates.append(url)
        mdns_host = hostname if hostname.endswith(".local") else f"{hostname}.local"
        mdns_url = f"{scheme}://{mdns_host}{port_suffix}"
        if mdns_url not in candidates:
            candidates.append(mdns_url)
        if not candidates:
            candidates.append(f"http://127.0.0.1{port_suffix}")
        return candidates[0], candidates

    def _holostage_grants_list(self) -> list[dict[str, Any]]:
        mp_dir = _ensure_private_dir(self.runtime_root / "work" / "model-providers")
        if os.name != "nt":
            from eva.application.holostage import HoloStageManager

            mgr = HoloStageManager(mp_dir)
            snap = mgr.build_stage_state(viewer_kind="owner")
            return [
                dict(g)
                for g in (snap.get("device_grants") or [])
                if isinstance(g, dict) and g.get("status") == "active"
            ]
        stage_file = mp_dir / "holostage-state.json"
        data = _read_json_if_present(stage_file) or {}
        return [
            {k: v for k, v in g.items() if k != "token_sha256"}
            for g in (data.get("device_grants") or [])
            if isinstance(g, dict) and g.get("status") == "active"
        ]

    def _device_grants_list(self) -> list[dict[str, Any]]:
        # The management ID is independent of the cookie and its digest.
        with self._lock:
            now = self._clock()
            wall_now = int(time.time())
            owner_devices = [
                {"grant_id": row.grant_id, "label": row.label, "form_factor": row.form_factor,
                 "status": "active",
                 "expires_at": datetime.fromtimestamp(
                     self._session_wall_expiries[key], UTC
                 ).isoformat().replace("+00:00", "Z")}
                for key, row in self._paired_devices.items()
                if self._sessions.get(key, 0) > now and self._session_wall_expiries.get(key, 0) > wall_now
            ]
        return owner_devices + self._holostage_grants_list()

    def contact_hub_snapshot(self, *, base_origin: str | None = None) -> dict[str, Any]:
        primary_origin, all_origins = self._preferred_lan_origin(base_origin)
        tg_state = self.poll_telegram_magic_link()
        state = self._load_state()
        return {
            "contract": "EvaContactHub/v1",
            "primary_origin": primary_origin,
            "lan_origins": all_origins,
            "owner_name": state["profile"].get("owner_name", "Jaap"),
            "family_members": list(state["profile"].get("family_members") or []),
            "eva_name": self._load_character().get("display_name", "Eva"),
            "device_grants": self._device_grants_list(),
            "telegram": {
                "bot_username": state["modules"]["telegram"].get("bot_username", ""),
                "token_saved": (self._secrets_dir() / "telegram-bot-token").is_file(),
                **tg_state,
            },
            "runtime": self._runtime_health(),
        }

    def _issue_short_pair_code(
        self,
        *,
        redirect_path: str,
        label: str,
        issue_owner_session: bool = False,
        owner_form: str | None = None,
        cookie_ttl_s: int = 30 * 86400,
        ttl_s: float = 300.0,
    ) -> str:
        """Issue a short 6-character human-typable code (`K7M-4P9`, 5 min TTL) for camera-less wall screens & TVs."""
        alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
        raw6 = "".join(secrets.choice(alphabet) for _ in range(6))
        formatted = f"{raw6[:3]}-{raw6[3:]}"
        store = getattr(self, "_short_pair_codes", None)
        if store is None:
            store = {}
            self._short_pair_codes = store
        now_c = self._clock()
        with self._lock:
            expired = [k for k, v in store.items() if float(v.get("expires_at", 0.0)) <= now_c]
            for k in expired:
                store.pop(k, None)
            store[raw6] = {
                "code": formatted,
                "redirect_path": redirect_path,
                "label": label,
                "issue_owner_session": bool(issue_owner_session),
                "owner_form": owner_form,
                "cookie_ttl_s": int(cookie_ttl_s),
                "expires_at": now_c + ttl_s,
            }
        return formatted

    def redeem_short_pair_code(self, code: str, *, client_key: str) -> dict[str, Any]:
        """Redeem a single-use 6-character screen pairing code (`K7M-4P9` or `K7M4P9`) within 5 minutes."""
        norm = re.sub(r"[^A-Za-z0-9]+", "", str(code or "")).upper()
        if len(norm) != 6:
            raise ApplianceSetupError("vul een geldige 6-teken schermcode in (bijv. K7M-4P9)", status_code=401)
        now_c = self._clock()
        store = getattr(self, "_short_pair_codes", None)
        if store is None:
            store = {}
            self._short_pair_codes = store
        with self._lock:
            attempts = [
                ts
                for ts in self._failed_attempts.get(client_key, [])
                if now_c - ts < _PAIRING_WINDOW_SECONDS
            ]
            if len(attempts) >= _MAX_PAIRING_ATTEMPTS:
                self._failed_attempts[client_key] = attempts
                raise ApplianceSetupError(
                    "te veel foute koppelpogingen; wacht een minuut", status_code=429
                )
            rec = store.get(norm)
            if not isinstance(rec, dict) or float(rec.get("expires_at", 0.0)) <= now_c:
                store.pop(norm, None)
                attempts.append(now_c)
                self._failed_attempts[client_key] = attempts
                raise ApplianceSetupError("schermcode is verlopen of ongeldig — maak een nieuwe code aan", status_code=401)
            store.pop(norm, None)
            self._failed_attempts.pop(client_key, None)
            session_id = ""
            if rec.get("issue_owner_session"):
                mode = rec.get("owner_form")
                form = (str(rec["label"]), mode) if isinstance(mode, str) and mode in _PAIRED_OWNER_FORMS else None
                session_id = self._issue_session_unlocked(
                    now_c, ttl_seconds=int(rec.get("cookie_ttl_s") or 30 * 86400), device=form,
                )
        return {
            "ok": True,
            "redirect_path": str(rec.get("redirect_path") or "/"),
            "label": str(rec.get("label") or ""),
            "session_id": session_id,
            "cookie_ttl_s": int(rec.get("cookie_ttl_s") or 30 * 86400),
        }

    def create_device_pairing(
        self, payload: Mapping[str, Any], *, base_origin: str | None = None
    ) -> dict[str, Any]:
        primary_origin, all_origins = self._preferred_lan_origin(base_origin)
        mode = str(payload.get("mode", "pocket")).strip().lower()
        label = re.sub(r"\s+", " ", str(payload.get("label", "Mijn Telefoon"))).strip()[:80]
        if not label:
            label = "Mijn Telefoon"

        if mode in _PAIRED_OWNER_FORMS:
            alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
            prefix = "EVA-PKT-" if mode == "owner_pocket" else "EVA-DEV-"
            code = prefix + "".join(secrets.choice(alphabet) for _ in range(10))
            with self._lock:
                self._device_invites[code] = _ApplianceInvite(self._clock() + 900.0, (label, mode))
            suffix = f"/pair?pocket=1#{code}" if mode == "owner_pocket" else f"/pair#{code}"
            url = f"{primary_origin}{suffix}"
            short_code = self._issue_short_pair_code(
                redirect_path="/?pocket=1" if mode == "owner_pocket" else "/",
                label=label,
                issue_owner_session=True,
                owner_form=mode,
                cookie_ttl_s=30 * 86400,
            )
            return {
                "ok": True,
                "mode": mode,
                "label": label,
                "url": url,
                "short_code": short_code,
                "short_pair_url": f"{primary_origin}/koppel",
                "alternate_urls": [f"{orig}{suffix}" for orig in all_origins],
                "qr_svg": render_qr_svg(url),
                "expires_in_minutes": 15,
                "device_grants": self._device_grants_list(),
            }

        if mode not in {"pocket", "unifi_screen", "tv_cast", "cockpit"}:
            raise ApplianceSetupError("onbekend apparaattype voor koppeling")

        allow_private = bool(payload.get("allow_private", mode in {"pocket", "unifi_screen", "cockpit"}))
        allow_voice = bool(payload.get("allow_owner_voice", mode == "pocket"))
        room_id = str(payload.get("room_id", "woonkamer")).strip() or "woonkamer"

        mp_dir = _ensure_private_dir(self.runtime_root / "work" / "model-providers")
        if os.name != "nt":
            from eva.application.holostage import HoloStageManager

            mgr = HoloStageManager(mp_dir)
            issued = mgr.issue_device_token(
                label=label,
                form_factor=mode,  # type: ignore[arg-type]
                room_id=room_id,
                allow_private_cards_when_alone=allow_private,
                allow_owner_voice=allow_voice,
            )
            pair_path = str(issued["pair_path"])
            grant_info = dict(issued["grant"])
        else:
            raw_token = "stg_" + secrets.token_urlsafe(32)
            token_sha = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
            grant_id = "stg_" + token_sha[:12]
            now_iso = _utc_now_iso()
            grant_info = {
                "grant_id": grant_id,
                "label": label,
                "form_factor": mode,
                "room_id": room_id,
                "allow_private_cards_when_alone": allow_private and mode != "tv_cast",
                "allow_owner_voice": allow_voice and mode == "pocket",
                "status": "active",
                "created_at": now_iso,
                "expires_at": now_iso,
            }
            stage_file = mp_dir / "holostage-state.json"
            existing_stage = _read_json_if_present(stage_file) or {"device_grants": []}
            grants = list(existing_stage.get("device_grants") or [])
            grants.insert(0, {**grant_info, "token_sha256": token_sha})
            existing_stage["device_grants"] = grants[:24]
            _write_json_private(stage_file, existing_stage)
            pair_path = f"/internal/v1/dashboard/holostage?mode={mode}#{raw_token}"

        url = f"{primary_origin}{pair_path}"
        short_code = self._issue_short_pair_code(
            redirect_path=pair_path,
            label=label,
            issue_owner_session=False,
        )
        return {
            "ok": True,
            "mode": mode,
            "label": label,
            "url": url,
            "short_code": short_code,
            "short_pair_url": f"{primary_origin}/koppel",
            "alternate_urls": [f"{orig}{pair_path}" for orig in all_origins],
            "qr_svg": render_qr_svg(url),
            "grant": grant_info,
            "device_grants": self._device_grants_list(),
        }

    def revoke_device_pairing(self, grant_id: str) -> dict[str, Any]:
        clean_id = str(grant_id).strip()
        if not clean_id:
            raise ApplianceSetupError("grant_id ontbreekt")
        if _PAIRED_SESSION_GRANT.fullmatch(clean_id):
            with self._lock:
                for key, row in self._paired_devices.items():
                    if row.grant_id != clean_id:
                        continue
                    expiry = self._sessions.pop(key)
                    wall_expiry = self._session_wall_expiries.pop(key)
                    revoked = self._paired_devices.pop(key)
                    try:
                        self._persist_sessions_unlocked()
                    except (OSError, ValueError, RuntimeError):
                        self._paired_devices[key] = revoked
                        self._sessions[key] = expiry
                        self._session_wall_expiries[key] = wall_expiry
                        raise
                    break
                else:
                    raise ApplianceSetupError("gekoppeld apparaat niet gevonden", status_code=404)
            return {"ok": True, "device_grants": self._device_grants_list()}
        mp_dir = _ensure_private_dir(self.runtime_root / "work" / "model-providers")
        if os.name != "nt":
            from eva.application.holostage import HoloStageManager

            mgr = HoloStageManager(mp_dir)
            mgr.revoke_device_grant(clean_id)
        else:
            stage_file = mp_dir / "holostage-state.json"
            existing_stage = _read_json_if_present(stage_file) or {"device_grants": []}
            for g in existing_stage.get("device_grants") or []:
                if isinstance(g, dict) and g.get("grant_id") == clean_id:
                    g["status"] = "revoked"
            _write_json_private(stage_file, existing_stage)
        return {"ok": True, "device_grants": self._device_grants_list()}

    def test_live_contact(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """Send an immediate real greeting turn to Eva Living Core and return reply + latency."""
        text = str(payload.get("text", "")).strip()
        if not text:
            eva_name = self._load_character().get("display_name", "Eva")
            text = f"Hoi {eva_name}! Stel jezelf in twee korte zinnen voor en noem voor wie je hier in huis klaarstaat."
        if len(text) > 1000:
            raise ApplianceSetupError("testbericht mag maximaal 1000 tekens bevatten")

        t0 = time.monotonic()
        status_code, _, stream_or_bytes = self.open_dashboard_stream(
            method="POST",
            path="/internal/v1/dashboard/conversation/respond",
            query="",
            headers={
                "Content-Type": "application/json",
                "Accept": "application/x-ndjson",
                "Origin": self.core_base_url,
            },
            body=json.dumps({"text": text}).encode("utf-8"),
            owner_authenticated=True,
        )
        raw = (
            stream_or_bytes
            if isinstance(stream_or_bytes, bytes)
            else b"".join(stream_or_bytes)
        )
        elapsed_ms = max(1, round((time.monotonic() - t0) * 1000))
        if status_code != 200:
            raise ApplianceSetupError(
                f"Eva kon het bericht nog niet beantwoorden (HTTP {status_code}). "
                "Controleer of stap 3 (AI-Brein) en stap 5 (Opslaan & Activeren) zijn uitgevoerd.",
                status_code=502,
            )

        deltas: list[str] = []
        final_obj: dict[str, Any] | None = None
        for line in raw.decode("utf-8", errors="replace").splitlines():
            if not line.strip():
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if event.get("contract") == "EvaTextDelta/v1" and isinstance(event.get("text"), str):
                deltas.append(event["text"])
            elif event.get("contract") == "EvaInternalGroundedReply/v1":
                final_obj = event
            elif event.get("contract") == "EvaTextStreamError/v1":
                code = event.get("code") or "model_unavailable"
                raise ApplianceSetupError(
                    f"Eva is bereikbaar, maar het AI-model gaf een fout ({code}). Controleer stap 3 (AI-Brein).",
                    status_code=502,
                )

        reply_text = (
            str(final_obj.get("text"))
            if final_obj and isinstance(final_obj.get("text"), str)
            else "".join(deltas)
        ).strip()
        if not reply_text:
            raise ApplianceSetupError(
                "Geen tekstantwoord ontvangen van Eva; controleer of het AI-model actief is.",
                status_code=502,
            )
        return {
            "ok": True,
            "prompt": text,
            "reply_text": reply_text,
            "provider": (final_obj or {}).get("provider", "actief"),
            "latency_ms": elapsed_ms,
        }

    def open_dashboard_stream(
        self,
        *,
        method: str,
        path: str,
        query: str,
        headers: Mapping[str, str],
        body: bytes,
        owner_authenticated: bool = True,
    ) -> tuple[int, dict[str, str], bytes | Iterator[bytes]]:
        if (
            not path
            or "\\" in path
            or ".." in path
            or (path != "/internal/v1/dashboard" and not path.startswith("/internal/v1/dashboard/"))
        ):
            raise ApplianceSetupError("ongeldig dashboardpad", status_code=400)

        parsed = urlsplit(self.core_base_url)
        up_host = parsed.hostname or "127.0.0.1"
        up_port = parsed.port or (443 if parsed.scheme == "https" else 80)
        lower_in = {str(k).lower(): str(v) for k, v in headers.items()}

        up_headers: dict[str, str] = {}
        if owner_authenticated:
            tok_path = self._secrets_dir() / "dashboard-token"
            if not tok_path.is_file():
                raise ApplianceSetupError("Eva dashboard is nog niet geactiveerd", status_code=503)
            try:
                token = tok_path.read_text(encoding="utf-8").strip()
            except OSError as exc:
                raise ApplianceSetupError(
                    "dashboardtoegangstoken kon niet gelezen worden", status_code=503
                ) from exc
            if len(token) < 32:
                raise ApplianceSetupError("dashboardtoegangstoken is ongeldig", status_code=503)
            up_headers["Host"] = f"localhost:{up_port}"
            up_headers["Authorization"] = f"Bearer {token}"
            if lower_in.get("origin"):
                up_headers["Origin"] = f"http://localhost:{up_port}"
        else:
            if path != "/internal/v1/dashboard/holostage" and not path.startswith(
                "/internal/v1/dashboard/holostage/"
            ):
                raise ApplianceSetupError("koppeling vereist", status_code=401)
            up_headers["Host"] = lower_in.get("host") or f"localhost:{up_port}"
            up_headers["X-HoloStage-Lan-Proxy"] = "1"
            if lower_in.get("origin"):
                up_headers["Origin"] = lower_in["origin"]

        for key, out_key in (
            ("accept", "Accept"),
            ("content-type", "Content-Type"),
            ("accept-language", "Accept-Language"),
            ("user-agent", "User-Agent"),
            ("x-holostage-client", "X-HoloStage-Client"),
            ("x-holostage-token", "X-HoloStage-Token"),
        ):
            if key in lower_in and lower_in[key]:
                up_headers[out_key] = lower_in[key]

        raw_cookie = lower_in.get("cookie") or ""
        if raw_cookie:
            for part in raw_cookie.split(";"):
                name, sep, val = part.strip().partition("=")
                if sep and name.strip() == "eva_holostage_session" and val.strip():
                    up_headers["Cookie"] = f"eva_holostage_session={val.strip()}"
                    break

        target_path = f"{path}?{query}" if query else path
        conn_cls = http.client.HTTPSConnection if parsed.scheme == "https" else http.client.HTTPConnection
        opening_page = path in DASHBOARD_DOCUMENT_PATHS and method.upper() in {"GET", "HEAD"}
        conn = conn_cls(up_host, port=up_port, timeout=5.0 if opening_page else 1800.0)
        try:
            conn.request(
                method.upper(),
                target_path,
                body=body if body else None,
                headers=up_headers,
            )
            resp = conn.getresponse()
            resp_headers: dict[str, str] = {"Cache-Control": "no-store"}
            content_type = ""
            for hdr_name, hdr_val in resp.getheaders():
                lk = hdr_name.lower()
                if lk == "content-type":
                    content_type = hdr_val.lower()
                    resp_headers["Content-Type"] = hdr_val
                elif lk in {
                    "content-disposition",
                    "etag",
                    "vary",
                    "x-eva-input-receipt",
                    "x-accel-buffering",
                }:
                    resp_headers[hdr_name] = hdr_val
                elif lk == "set-cookie" and hdr_val.lstrip().startswith("eva_holostage_session="):
                    resp_headers["Set-Cookie"] = hdr_val
                elif lk == "location":
                    rewritten = hdr_val
                    for up_prefix in (
                        f"http://localhost:{up_port}/",
                        f"http://127.0.0.1:{up_port}/",
                    ):
                        if rewritten.startswith(up_prefix):
                            rewritten = "/" + rewritten[len(up_prefix) :].lstrip("/")
                            break
                    resp_headers["Location"] = rewritten

            is_stream = "application/x-ndjson" in content_type or "text/event-stream" in content_type
            if is_stream and method.upper() != "HEAD":

                def _iter_chunks() -> Iterator[bytes]:
                    try:
                        while True:
                            line = resp.readline(65_536)
                            if not line:
                                break
                            yield line
                    finally:
                        conn.close()

                return resp.status, resp_headers, _iter_chunks()

            raw_body = resp.read()
            conn.close()
            return resp.status, resp_headers, raw_body
        except (OSError, ssl.SSLError, http.client.HTTPException) as exc:
            conn.close()
            raise ApplianceSetupError(
                f"Eva dashboard op {self.core_base_url} is nog niet bereikbaar",
                status_code=502,
            ) from exc

    def proxy_dashboard_request(
        self,
        *,
        method: str,
        path: str,
        query: str,
        headers: Mapping[str, str],
        body: bytes,
    ) -> tuple[int, dict[str, str], bytes]:
        status, resp_headers, body_or_iter = self.open_dashboard_stream(
            method=method,
            path=path,
            query=query,
            headers=headers,
            body=body,
            owner_authenticated=True,
        )
        raw_bytes = (
            body_or_iter if isinstance(body_or_iter, bytes) else b"".join(body_or_iter)
        )
        return status, resp_headers, raw_bytes

    def export_portable_bundle(self) -> dict[str, Any]:
        """Return a secret-free JSON export of profile, hardware tier, character, and module flags."""
        state = self._load_state()
        character = self._load_character()
        safe_modules = {
            mod_id: {k: v for k, v in cfg.items() if "token" not in k and "key" not in k and "secret" not in k}
            for mod_id, cfg in state["modules"].items()
        }
        return {
            "contract": "EvaApplianceExport/v1",
            "exported_at": _utc_now_iso(),
            "profile": state["profile"],
            "hardware": state["hardware"],
            "character": {
                k: v
                for k, v in character.items()
                if k not in {"pack_version", "can_rollback"}
            },
            "soul_markdown": self.export_soul_markdown(),
            "modules": safe_modules,
        }

    def import_portable_bundle(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """Import a previously exported secret-free profile, character, and module configuration."""
        if payload.get("contract") != "EvaApplianceExport/v1":
            raise ApplianceSetupError("ongeldig profielbestand (verwacht EvaApplianceExport/v1)")
        prof = payload.get("profile")
        hw = payload.get("hardware")
        if isinstance(prof, Mapping):
            merged_prof = dict(prof)
            if isinstance(hw, Mapping) and "tier" in hw:
                merged_prof["tier"] = hw["tier"]
            self.save_profile_and_hardware(merged_prof)
        char = payload.get("character")
        if isinstance(char, Mapping):
            self.save_character(char)
        mods = payload.get("modules")
        known_mod_ids = {item.module_id for item in MODULE_CATALOG}
        if isinstance(mods, Mapping):
            for mod_id, mod_cfg in mods.items():
                if isinstance(mod_cfg, Mapping) and mod_id in known_mod_ids:
                    self.save_module(str(mod_id), mod_cfg)
        return {"ok": True, "snapshot": self.status_snapshot()}

    # ------------------------------------------------------------------
    # Immersive Awakening Stage, Reversible Preferences & Family Welcome
    # ------------------------------------------------------------------

    def _model_providers_dir(self) -> Path:
        return _ensure_private_dir(self.runtime_root / "work" / "model-providers")

    @staticmethod
    def _base_safety_rules(owner_name: str, family_members: list[str]) -> list[str]:
        fam_clean = [m.strip() for m in family_members if m.strip()]
        fam_suffix = f" en {', '.join(fam_clean)}." if fam_clean else "."
        return [
            f"Het kerngezin bestaat uitsluitend uit {owner_name} (gezinshoofd){fam_suffix}",
            (
                "Andere personen (buren, familie, bezoekers of uitgenodigde gasten) horen niet bij "
                "het kerngezin; deel nooit privégegevens, agenda's of gesprekken van het kerngezin met gasten."
            ),
            "Val het gezin niet lastig met losse 'wie is dit?'-vragen bij vage of voorbijlopende camerabeelden.",
        ]

    @staticmethod
    def _is_core_safety_rule(rule: str) -> bool:
        low = rule.strip().lower()
        return (
            low.startswith("het kerngezin bestaat uitsluitend uit")
            or low.startswith("andere personen (buren, familie, bezoekers")
            or low.startswith("val het gezin niet lastig met losse")
            or low.startswith("niet overleggen maar direct doen:")
            or low.startswith("eigen omgeving:")
            or low.startswith("home assistant:")
            or low.startswith("koppelingen & kluis:")
            or low.startswith("zelfbouw & onderzoek")
            or low.startswith("los-het-zelf-op keten")
            or low.startswith("aide² zelfherstel")
            or low.startswith("eigen eva-modules")
            or low.startswith("volledige omgevingscontrole")
        )

    def _integration_hub(self) -> UniversalIntegrationHub:
        cached = getattr(self, "_cached_integration_hub", None)
        if cached is None:
            cached = UniversalIntegrationHub(self.runtime_root)
            self._cached_integration_hub = cached
        return cached

    def _pulse_engine(self) -> Any:
        inst = getattr(self, "_living_pulse_instance", None)
        if inst is not None:
            return inst
        from eva.application.living_entity_pulse import HomeostaticDrives, LivingEntityPulseEngine

        inst = LivingEntityPulseEngine(
            initial_drives=HomeostaticDrives(
                energy=0.84,
                social_warmth=0.78,
                curiosity=0.76,
                household_harmony=0.90,
                anticipation=0.52,
            ),
            activation_threshold=0.68,
            persist_path=self._model_providers_dir() / "living-cortex-state.json",
        )
        self._living_pulse_instance = inst
        return inst

    def _organism_stage_summary(self, *, guest_mode: bool = False) -> dict[str, Any]:
        mood_nl_map = {
            "serene_observant": "Rustig waakzaam",
            "warm_engaged": "Warm & betrokken",
            "deep_focus": "Diepe focus",
            "curious_exploring": "Nieuwsgierig & meedenkend",
            "protective_attentive": "Alert op huis & ritme",
            "resting_dreaming": "Stille droomconsolidatie",
        }
        try:
            snap = self._pulse_engine().snapshot()
            d = snap.drives
            staged = (
                []
                if guest_mode
                else [
                    {
                        "action_id": a.action_id,
                        "title_nl": a.title_nl,
                        "summary_nl": a.prepared_summary_nl,
                        "why_now_nl": a.why_now_nl,
                        "confidence_pct": round(a.confidence * 100),
                    }
                    for a in snap.jarvis_staged_actions
                    if a.status == "staged"
                ][:4]
            )
            return {
                "mood": snap.mood,
                "mood_label_nl": mood_nl_map.get(snap.mood, "Warm & betrokken"),
                "drives": {
                    "energy_pct": round(d.energy * 100),
                    "warmth_pct": round(d.social_warmth * 100),
                    "curiosity_pct": round(d.curiosity * 100),
                    "harmony_pct": round(d.household_harmony * 100),
                    "anticipation_pct": round(d.anticipation * 100),
                },
                "inner_monologue_nl": "" if guest_mode else snap.inner_monologue_nl,
                "planned_intent_nl": "" if guest_mode else snap.planned_intent_nl,
                "liquid_ode": {
                    "phase_velocity": round(float(snap.liquid_ode.phase_velocity), 4),
                    "tau_s": round(float(snap.liquid_ode.mean_tau_seconds), 2),
                    "native_c": bool(snap.liquid_ode.native_c_active),
                },
                "synaptic_memory": {
                    "updates": snap.synaptic_memory.updates_count,
                    "surprise_pct": round(snap.synaptic_memory.last_surprise_score * 100, 1),
                    "status_nl": snap.synaptic_memory.status_nl,
                },
                "jarvis_actions": staged,
            }
        except Exception:
            return {
                "mood": "warm_engaged",
                "mood_label_nl": "Warm & betrokken",
                "drives": {"energy_pct": 84, "warmth_pct": 78, "curiosity_pct": 76, "harmony_pct": 90, "anticipation_pct": 52},
                "inner_monologue_nl": "",
                "planned_intent_nl": "",
                "liquid_ode": {"phase_velocity": 0.08, "tau_s": 1.8, "native_c": False},
                "synaptic_memory": {"updates": 1, "surprise_pct": 0.0, "status_nl": "Actief"},
                "jarvis_actions": [],
            }

    def _probe_ha_health_cached(self) -> str:
        """Check live Home Assistant API token health (cached 25s; skipped in dry-run unit tests)."""
        state = self._load_state()
        sh = state["modules"]["smart_home"]
        tok_path = self._secrets_dir() / "home-assistant-token"
        if not sh.get("enabled") or not tok_path.is_file():
            return "unconfigured"
        if self.dry_run_apply and not getattr(self, "_allow_ha_health_probe_in_test", False):
            return "ok"
        now_m = time.monotonic()
        cached = getattr(self, "_ha_health_cache", None)
        if isinstance(cached, tuple) and (now_m - cached[0]) < 25.0:
            return str(cached[1])
        url = str(sh.get("url") or "http://homeassistant.local:8123").strip().rstrip("/")
        status_str = "unreachable"
        try:
            tok = tok_path.read_text(encoding="utf-8").strip()
            if tok:
                st_code, _, _ = ha_http_request(url, tok, "GET", "/api/", timeout=1.5, max_bytes=8192)
                if 200 <= st_code < 300:
                    status_str = "ok"
                elif st_code in {401, 403}:
                    status_str = "auth_invalid"
                elif st_code > 0:
                    status_str = f"http_{st_code}"
        except Exception:
            status_str = "unreachable"
        prev_status = str(cached[1]) if isinstance(cached, tuple) else None
        self._ha_health_cache = (now_m, status_str)
        if prev_status != status_str and not self.dry_run_apply:
            try:
                self._sync_household_head_settings()
            except Exception:
                pass
        return status_str

    def _probe_local_unifi_cached(self) -> dict[str, Any]:
        now_m = time.monotonic()
        cached = getattr(self, "_unifi_lan_cache", None)
        if isinstance(cached, tuple) and (now_m - cached[0]) < 30.0:
            return dict(cached[1])
        res = (
            {"reachable": False, "ip": "", "port": 443, "url": "https://192.168.1.1"}
            if self.dry_run_apply
            else detect_local_unifi_console()
        )
        self._unifi_lan_cache = (now_m, res)
        return dict(res)

    def _probe_local_ha_reachable(self) -> dict[str, Any]:
        """Quickly check if Home Assistant is reachable on the local network (cached 25s)."""
        now_m = time.monotonic()
        cached = getattr(self, "_ha_lan_cache", None)
        if isinstance(cached, tuple) and (now_m - cached[0]) < 25.0:
            return dict(cached[1])
        result: dict[str, Any] = {"reachable": False, "url": "http://homeassistant.local:8123", "ip": ""}
        if self.dry_run_apply:
            self._ha_lan_cache = (now_m, result)
            return dict(result)
        state = self._load_state()
        configured_url = str(state["modules"]["smart_home"].get("url") or "http://homeassistant.local:8123").strip()
        parsed = urlsplit(configured_url)
        host = parsed.hostname or "homeassistant.local"
        port = parsed.port or 8123
        try:
            ip = socket.gethostbyname(host)
            with socket.create_connection((ip, port), timeout=0.9):
                result = {"reachable": True, "url": configured_url, "ip": ip}
        except OSError:
            pass
        self._ha_lan_cache = (now_m, result)
        return dict(result)

    @staticmethod
    def _discover_ha_entities(url: str, token: str) -> dict[str, Any]:
        """Fetch /api/states from Home Assistant to build valid light/switch allowlist and summary."""
        fallback = ["switch.eva_appliance:turn_on", "switch.eva_appliance:turn_off"]
        try:
            status, _, raw = ha_http_request(
                url,
                token,
                "GET",
                "/api/states",
                timeout=4.5,
                max_bytes=4_194_304,
            )
            if status != 200 or not raw:
                return {"lights": 0, "switches": 0, "sensors": 0, "total": 0, "allowlist": fallback}
            rows = json.loads(raw.decode("utf-8", errors="replace"))
            if not isinstance(rows, list):
                return {"lights": 0, "switches": 0, "sensors": 0, "total": 0, "allowlist": fallback}
            lights = 0
            switches = 0
            sensors = 0
            allow: list[str] = []
            for item in rows:
                if not isinstance(item, dict):
                    continue
                eid = str(item.get("entity_id") or "").strip()
                dom, dot, obj_id = eid.partition(".")
                if not dot or not obj_id:
                    continue
                if dom == "light":
                    lights += 1
                elif dom == "switch":
                    switches += 1
                elif dom in {"sensor", "binary_sensor"}:
                    sensors += 1
                if (
                    dom in {"light", "switch"}
                    and all(c in "abcdefghijklmnopqrstuvwxyz0123456789_" for c in obj_id)
                    and len(allow) < 8000
                ):
                    allow.append(f"{eid}:turn_on")
                    allow.append(f"{eid}:turn_off")
            return {
                "lights": lights,
                "switches": switches,
                "sensors": sensors,
                "total": len(rows),
                "allowlist": allow if allow else fallback,
            }
        except Exception:
            return {"lights": 0, "switches": 0, "sensors": 0, "total": 0, "allowlist": fallback}

    def _self_awareness_rules(self, state: Mapping[str, Any]) -> list[str]:
        hw = _detect_host_hardware()
        hostname = socket.gethostname()
        env_rule = (
            f"Eigen omgeving: Je draait lokaal op thuisnetwerk-host '{hostname}' "
            f"({hw['cpu_count']} CPU-cores, {hw['ram_gib']} GB RAM, lokale Postgres & Hindsight). "
            "Vraag het gezin nooit of je lokaal, op een externe server of in Docker draait."
        )[:270]
        sh = state["modules"]["smart_home"]
        ha_tok_ok = (self._secrets_dir() / "home-assistant-token").is_file()
        ha_health = self._probe_ha_health_cached() if (sh.get("enabled") and ha_tok_ok) else "unconfigured"
        if sh.get("enabled") and ha_tok_ok and ha_health != "auth_invalid":
            mode_lbl = "lezen en bedienen" if sh.get("allow_effects") else "alleen lezen"
            ha_rule = (
                f"Home Assistant: ACTIEF gekoppeld op {sh.get('url')} ({mode_lbl}). "
                "Gebruik direct je Home Assistant-tools om sensoren te lezen of lampen/schakelaars te bedienen."
            )[:270]
        elif ha_health == "auth_invalid":
            ha_rule = (
                f"Home Assistant: bereikbaar op {sh.get('url')}, maar het opgeslagen Long-Lived Token geeft HTTP 401 "
                "(verlopen of ingetrokken). Wijs rustig naar de 1-klik herstelkaart rechts op het scherm (geen token in chat!)."
            )[:270]
        else:
            probe = self._probe_local_ha_reachable()
            reach = f"al gevonden op {probe['url']}" if probe["reachable"] else "nog niet gekoppeld"
            ha_rule = (
                f"Home Assistant: {reach}, wacht op koppeling. Vraag NOOIT tokens in de chat en zeg NOOIT "
                "dat je niet kunt koppelen: wijs naar het beveiligde 'Koppelingen & Kluis'-venster rechts."
            )[:270]

        hub = self._integration_hub()
        svcs = hub.list_services()
        active_names = [s["title"] for s in svcs if s.get("has_credential")]
        svc_lbl = ", ".join(active_names[:6]) if active_names else "nog geen extra kluis-diensten"
        vault_rule = (
            f"Koppelingen & Kluis: Actief ({svc_lbl}). Voor Samba (`smb`), SSH/SFTP (`ssh`), UniFi, agenda, e-mail "
            "of REST-API's: gebruik `use_vault_service`, `$EVA_SVC_<ID>_*` in je shell, of `request_owner_connection`."
        )[:270]

        caps = hub.list_capabilities()
        creations_cnt = len(hub.list_creations(include_hidden=True))
        cap_lbl = f" ({len(caps)} skills, {creations_cnt} creaties)" if (caps or creations_cnt) else ""
        self_build_rule = (
            f"Volledige Omgevingscontrole{cap_lbl}: Gebruik `voer_systeem_en_engineering_uit` (`bash` + `sudo`), "
            "`use_vault_service` (`home_assistant`/`smb`/`ssh`), `bestuur_echte_browser` (incl. lokaal HA-scherm) en "
            "`maak_en_publiceer_creatie`. Meld echte auth-blokkades 1x kort zonder herhaalscripts."
        )[:270]

        aide_sum = hub.aide2.summary()
        aide2_rule = (
            f"AIDE² Zelfherstel & Zelf-Update ({aide_sum['trees_count']} bomen, {aide_sum['open_incidents_count']} open fouten): "
            "Loop je vast op een fout of wil je jezelf of een vaardigheid verbeteren/updaten? Gebruik direct "
            "`aide2_zelfontwikkeling_en_herstel` (sandbox AST/pytest + auto-rollback)!"
        )[:270]

        mods = state["modules"]
        hv_linked = bool(mods["voice"].get("enabled") and mods["voice"].get("ha_auto_configured"))
        hv_lbl = "gekoppeld" if hv_linked else ("aan" if mods["voice"].get("enabled") else "uit")
        mod_rule = (
            f"Eigen Eva-modules: Browser/3D-Podium WebRTC Live-Stem (juniper)=ACTIEF; "
            f"HA VoicePE-satellieten={hv_lbl}; Zelfstandig Werk={'AAN' if mods['digital_work'].get('enabled') else 'UIT'}. "
            "Zet modules zo nodig zelf aan via `use_vault_service(service_id='eva_modules')`."
        )[:270]
        act_first_rule = (
            "Niet overleggen maar direct doen: Stel GEEN tegenvragen vooraf ('Zal ik...?', 'Wil je A of B?', 'Hoe wil je het?'). "
            "Zoek ontbrekende IP's/poorten/bestanden zelf op met je tools, kies zelf de slimste aanpak, voer direct uit en sluit af zonder tegenvraag!"
        )[:270]
        return [act_first_rule, env_rule, ha_rule, vault_rule, mod_rule, self_build_rule, aide2_rule]

    def _sync_household_head_settings(
        self,
        *,
        extra_rules: list[str] | None = None,
        tone_override: str | None = None,
        reset_tone_override: bool = False,
    ) -> dict[str, Any]:
        """Keep HouseholdHeadSettings (runtime live prompt & member roster) in lockstep with IdentityPack & profile."""
        state = self._load_state()
        character = self._load_character()
        mp_dir = self._model_providers_dir()
        live_char = self._write_live_character_projection(character, state)

        owner_name = str(state["profile"].get("owner_name") or "Jaap").strip() or "Jaap"
        eva_name = str(character.get("display_name") or "Eva").strip() or "Eva"
        family = [
            str(m).strip()
            for m in (state["profile"].get("family_members") or [])
            if str(m).strip()
        ]
        temp_str = ", ".join(character.get("temperament") or ["warm", "attent"])
        voice_str = ", ".join(character.get("voice_qualities") or ["natuurlijk", "vlot"])
        humour_str = str(character.get("humour") or "Subtiel en gevat.").strip()
        proactivity_str = str(character.get("proactivity") or "balanced").strip()

        custom_lines = [
            re.sub(r"\s+", " ", line.strip(" -•\t\r"))[:260]
            for line in str(character.get("custom_rules") or "").splitlines()
            if line.strip(" -•\t\r")
        ]

        if os.name != "nt":
            from eva.application.household_head_settings import HouseholdHeadSettings

            hh = HouseholdHeadSettings(mp_dir)
            hh_snap = hh.status()
            existing_members = [dict(m) for m in (hh_snap.get("members") or []) if isinstance(m, dict)]

            # Update owner display_name if customized
            existing_owner = next(
                (m for m in existing_members if m.get("role") == "gezinshoofd"),
                None,
            )
            if existing_owner and existing_owner.get("display_name") != owner_name:
                with hh._locked():
                    raw_hh = hh._read_unlocked(datetime.now(UTC))
                    for m in raw_hh.get("members") or []:
                        if isinstance(m, dict) and m.get("role") == "gezinshoofd":
                            m["display_name"] = owner_name[:64]
                            m["updated_at"] = _utc_now_iso()
                    hh._write_unlocked(raw_hh)

            # Upsert family members without duplicating existing names (e.g. family-lola)
            for fam_name in family[:10]:
                if fam_name.lower() == owner_name.lower():
                    continue
                matched = next(
                    (
                        m
                        for m in hh.status().get("members", [])
                        if isinstance(m, dict)
                        and str(m.get("display_name") or "").strip().lower() == fam_name.lower()
                        and m.get("role") != "gezinshoofd"
                    ),
                    None,
                )
                try:
                    hh.update_member_or_invite(
                        action="upsert_member",
                        target=str(matched["member_id"]) if matched else "",
                        role="gezin",
                        display_name=fam_name[:64],
                        notes=str(matched.get("notes") or "Kerngezin") if matched else "Kerngezin",
                    )
                except ValueError:
                    pass

            refreshed_snap = hh.status()
            active_gezin_names = [
                str(m.get("display_name")).strip()
                for m in refreshed_snap.get("members", [])
                if isinstance(m, dict)
                and m.get("status") == "active"
                and m.get("role") == "gezin"
                and str(m.get("display_name") or "").strip()
            ]
            effective_family = family if family else active_gezin_names
            persona_summary = str(live_char.get("persona_summary") or "").strip()[:580]
            existing_tone = str(refreshed_snap.get("eva_profile", {}).get("tone_guidelines") or "").strip()
            base_tone = re.sub(r"\s+", " ", str(live_char.get("tone_guidelines") or "")).strip()
            if tone_override:
                clean_override = re.sub(r"\s+", " ", str(tone_override)).strip()[:180]
                trimmed_base = base_tone[: max(120, 578 - len(clean_override))].rstrip()
                base_tone = f"{trimmed_base} {clean_override}"
            elif existing_tone and not reset_tone_override:
                if existing_tone != base_tone and (
                    existing_tone.startswith(base_tone[:120])
                    or (not existing_tone.startswith("Stem & klank:") and not existing_tone.startswith("Praat natuurlijk"))
                ):
                    base_tone = existing_tone if existing_tone.startswith(base_tone[:120]) else f"{base_tone[:395].rstrip()} {existing_tone[:180]}"
            tone_guidelines = re.sub(r"\s+", " ", base_tone).strip()[:580]

            preserved_existing_rules = [
                str(r).strip()
                for r in (refreshed_snap.get("eva_profile", {}).get("household_rules") or [])
                if str(r).strip() and not self._is_core_safety_rule(str(r))
            ]
            merged_rules: list[str] = [
                *self._base_safety_rules(owner_name, effective_family),
                *self._self_awareness_rules(state),
            ]
            for candidate in [*custom_lines, *(extra_rules or []), *preserved_existing_rules]:
                clean_r = re.sub(r"\s+", " ", str(candidate or "")).strip()[:275]
                if (
                    clean_r
                    and not self._is_core_safety_rule(clean_r)
                    and clean_r.lower() not in {x.lower() for x in merged_rules}
                ):
                    merged_rules.append(clean_r)
                if len(merged_rules) >= 24:
                    break

            return hh.update_eva_profile(
                display_name=eva_name[:40],
                persona_summary=persona_summary,
                tone_guidelines=tone_guidelines,
                household_rules=merged_rules[:24],
            )

        # Windows (nt) fallback without fcntl
        hh_file = mp_dir / "household-head-state.json"
        now_iso = _utc_now_iso()
        raw = _read_json_if_present(hh_file) or {
            "contract": "EvaHouseholdHeadState/v1",
            "revision": 1,
            "updated_at": now_iso,
            "telegram_bot_username": "",
            "eva_profile": {},
            "previous_eva_profile": None,
            "members": [
                {
                    "member_id": "owner-jaap",
                    "display_name": owner_name,
                    "role": "gezinshoofd",
                    "telegram_user_id": 6034485735,
                    "status": "active",
                    "notes": "Gezinshoofd & eigenaar",
                    "added_at": now_iso,
                    "updated_at": now_iso,
                },
                {
                    "member_id": "family-lola",
                    "display_name": "Lola",
                    "role": "gezin",
                    "telegram_user_id": 7803668978,
                    "status": "active",
                    "notes": "Kerngezin",
                    "added_at": now_iso,
                    "updated_at": now_iso,
                },
            ],
            "invites": [],
        }
        members = [dict(m) for m in (raw.get("members") or []) if isinstance(m, dict)]
        for m in members:
            if m.get("role") == "gezinshoofd":
                m["display_name"] = owner_name[:64]
                m["updated_at"] = now_iso
        for fam_name in family[:10]:
            if fam_name.lower() == owner_name.lower():
                continue
            existing_m = next(
                (
                    m
                    for m in members
                    if str(m.get("display_name") or "").lower() == fam_name.lower()
                ),
                None,
            )
            if existing_m is None:
                members.append(
                    {
                        "member_id": f"gezin-{secrets.token_hex(4)}",
                        "display_name": fam_name[:64],
                        "role": "gezin",
                        "telegram_user_id": None,
                        "status": "active",
                        "notes": "Kerngezin",
                        "added_at": now_iso,
                        "updated_at": now_iso,
                    }
                )
        raw["members"] = members
        eff_fam = family or [
            str(m["display_name"]) for m in members if m.get("role") == "gezin" and m.get("status") == "active"
        ]
        fam_clause = f" en {', '.join(eff_fam)}" if eff_fam else ""
        preserved_existing_rules = [
            str(r).strip()
            for r in (raw.get("eva_profile", {}).get("household_rules") or [])
            if str(r).strip() and not self._is_core_safety_rule(str(r))
        ]
        merged_rules = [
            *self._base_safety_rules(owner_name, eff_fam),
            *self._self_awareness_rules(state),
        ]
        for candidate in [*custom_lines, *(extra_rules or []), *preserved_existing_rules]:
            clean_r = re.sub(r"\s+", " ", str(candidate or "")).strip()[:275]
            if (
                clean_r
                and not self._is_core_safety_rule(clean_r)
                and clean_r.lower() not in {x.lower() for x in merged_rules}
            ):
                merged_rules.append(clean_r)
            if len(merged_rules) >= 24:
                break
        existing_tone_win = str(raw.get("eva_profile", {}).get("tone_guidelines") or "").strip()
        tone_base = f"Praat natuurlijk en menselijk Nederlands ({voice_str}). {humour_str}"
        if tone_override:
            tone_base = f"{tone_base} {tone_override}"
        elif existing_tone_win:
            if existing_tone_win.startswith(tone_base) and len(existing_tone_win) > len(tone_base):
                tone_base = existing_tone_win
            elif not existing_tone_win.startswith("Praat natuurlijk en menselijk Nederlands ("):
                tone_base = f"{tone_base} {existing_tone_win}"
        raw["eva_profile"] = {
            "display_name": eva_name[:40],
            "persona_summary": (
                f"{eva_name} ({temp_str}) — levende digitale huisgenoot van {owner_name}{fam_clause}. "
                f"Humor: {humour_str}. Initiatief: {proactivity_str}."
            )[:580],
            "tone_guidelines": re.sub(r"\s+", " ", tone_base).strip()[:580],
            "household_rules": merged_rules[:24],
        }
        raw["revision"] = int(raw.get("revision", 1)) + 1
        raw["updated_at"] = now_iso
        _write_json_private(hh_file, raw)
        return raw

    def _read_household_view(self) -> dict[str, Any]:
        mp_dir = self._model_providers_dir()
        if os.name != "nt":
            from eva.application.household_head_settings import HouseholdHeadSettings

            return HouseholdHeadSettings(mp_dir).status()
        hh_file = mp_dir / "household-head-state.json"
        if not hh_file.is_file():
            return self._sync_household_head_settings()
        return _read_json_if_present(hh_file) or self._sync_household_head_settings()

    def _living_undo_path(self) -> Path:
        return self.workspace / "living-undo.json"

    def _record_living_undo(self, label: str) -> str:
        state = self._load_state()
        char = self._load_character()
        hh_view = self._read_household_view()
        change_id = "chg_" + secrets.token_hex(6)
        entry: dict[str, Any] = {
            "change_id": change_id,
            "created_at": _utc_now_iso(),
            "label": str(label)[:140],
            "undone": False,
            "profile": {
                "installation_name": str(state["profile"].get("installation_name", "Eva thuis")),
                "owner_name": str(state["profile"].get("owner_name", "Jaap")),
                "family_members": [str(x) for x in (state["profile"].get("family_members") or [])],
                "language": str(state["profile"].get("language", "nl-NL")),
                "time_zone": str(state["profile"].get("time_zone", "Europe/Amsterdam")),
            },
            "awakening_completed": bool(state.get("awakening_completed", False)),
            "guest_mode_active": bool(state.get("guest_mode_active", False)),
            "character": {
                "preset_id": str(char.get("preset_id", "warm_huisgenoot")),
                "display_name": str(char.get("display_name", "Eva")),
                "pronouns": [str(x) for x in (char.get("pronouns") or ["zij", "haar"])],
                "language": str(char.get("language", "nl-NL")),
                "temperament": [str(x) for x in (char.get("temperament") or [])],
                "humour": str(char.get("humour", "")),
                "voice_qualities": [str(x) for x in (char.get("voice_qualities") or [])],
                "proactivity": str(char.get("proactivity", "balanced")),
                "custom_rules": str(char.get("custom_rules", "")),
            },
            "household_eva_profile": {
                "display_name": str(hh_view.get("eva_profile", {}).get("display_name", "Eva")),
                "persona_summary": str(hh_view.get("eva_profile", {}).get("persona_summary", "")),
                "tone_guidelines": str(hh_view.get("eva_profile", {}).get("tone_guidelines", "")),
                "household_rules": [
                    str(r) for r in (hh_view.get("eva_profile", {}).get("household_rules") or [])
                ],
            },
        }
        ledger = _read_json_if_present(self._living_undo_path()) or {"entries": []}
        entries = [dict(e) for e in (ledger.get("entries") or []) if isinstance(e, dict)]
        entries.insert(0, entry)
        _write_json_private(self._living_undo_path(), {"entries": entries[:20]})
        return change_id

    def undo_living_change(self, change_id: str) -> dict[str, Any]:
        clean_id = str(change_id or "").strip()
        if not clean_id:
            raise ApplianceSetupError("change_id ontbreekt")
        ledger = _read_json_if_present(self._living_undo_path()) or {"entries": []}
        entries = [dict(e) for e in (ledger.get("entries") or []) if isinstance(e, dict)]
        matched = next((e for e in entries if e.get("change_id") == clean_id), None)
        if matched is None:
            raise ApplianceSetupError("deze wijziging is niet meer beschikbaar om terug te draaien", status_code=404)
        if matched.get("undone"):
            raise ApplianceSetupError("deze wijziging was al ongedaan gemaakt")

        state = self._load_state()
        if isinstance(matched.get("profile"), dict):
            state["profile"].update(matched["profile"])
        state["awakening_completed"] = bool(matched.get("awakening_completed", state["awakening_completed"]))
        prev_guest = bool(matched.get("guest_mode_active", False))
        state["guest_mode_active"] = prev_guest
        self._save_state(state)

        if isinstance(matched.get("character"), dict):
            self.save_character(matched["character"])

        hh_prof = matched.get("household_eva_profile")
        if isinstance(hh_prof, dict) and hh_prof.get("display_name"):
            mp_dir = self._model_providers_dir()
            if os.name != "nt":
                from eva.application.household_head_settings import HouseholdHeadSettings

                HouseholdHeadSettings(mp_dir).update_eva_profile(
                    display_name=str(hh_prof["display_name"]),
                    persona_summary=str(hh_prof.get("persona_summary") or ""),
                    tone_guidelines=str(hh_prof.get("tone_guidelines") or ""),
                    household_rules=[str(r) for r in (hh_prof.get("household_rules") or [])],
                )
            else:
                hh_file = mp_dir / "household-head-state.json"
                raw_hh = _read_json_if_present(hh_file) or {}
                raw_hh["eva_profile"] = dict(hh_prof)
                _write_json_private(hh_file, raw_hh)

        self._apply_guest_mode_side_effects(enabled=prev_guest)
        matched["undone"] = True
        _write_json_private(self._living_undo_path(), {"entries": entries})
        return {
            "ok": True,
            "undone_change_id": clean_id,
            "label": matched.get("label", "Wijziging teruggedraaid"),
            "stage": self.living_stage_snapshot(),
        }

    def remove_household_rule(self, rule_index: int) -> dict[str, Any]:
        hh_view = self._read_household_view()
        all_rules = [str(r) for r in (hh_view.get("eva_profile", {}).get("household_rules") or [])]
        user_rules = [r for r in all_rules if not self._is_core_safety_rule(r)]
        if rule_index < 0 or rule_index >= len(user_rules):
            raise ApplianceSetupError("huisafspraak niet gevonden", status_code=404)
        removed = user_rules[rule_index]
        change_id = self._record_living_undo(f"Verwijderd: {removed[:60]}")
        remaining_user_rules = [r for i, r in enumerate(user_rules) if i != rule_index]

        char = self._load_character()
        char_custom = [r for r in remaining_user_rules if not r.startswith("Voorkeur van ")]
        self.save_character(
            {
                "preset_id": char.get("preset_id", "warm_huisgenoot"),
                "display_name": char.get("display_name", "Eva"),
                "proactivity": char.get("proactivity", "balanced"),
                "temperament": char.get("temperament", []),
                "humour": char.get("humour", ""),
                "voice_qualities": char.get("voice_qualities", []),
                "custom_rules": "\n".join(char_custom),
            }
        )
        # Also remove if it was a "Voorkeur van ..." rule in HouseholdHeadSettings
        mp_dir = self._model_providers_dir()
        core_rules = [r for r in all_rules if self._is_core_safety_rule(r)]
        if os.name != "nt":
            from eva.application.household_head_settings import HouseholdHeadSettings

            HouseholdHeadSettings(mp_dir).update_eva_profile(
                household_rules=[*core_rules, *remaining_user_rules][:24]
            )
        else:
            hh_file = mp_dir / "household-head-state.json"
            raw_hh = _read_json_if_present(hh_file) or {}
            if isinstance(raw_hh.get("eva_profile"), dict):
                raw_hh["eva_profile"]["household_rules"] = [*core_rules, *remaining_user_rules][:24]
                _write_json_private(hh_file, raw_hh)

        return {
            "ok": True,
            "removed": removed,
            "change_id": change_id,
            "stage": self.living_stage_snapshot(),
        }

    def _apply_guest_mode_side_effects(self, *, enabled: bool) -> None:
        mp_dir = self._model_providers_dir()
        eva_name = self._load_character().get("display_name", "Eva")
        if os.name != "nt":
            from eva.application.holostage import HoloStageManager

            mgr = HoloStageManager(mp_dir)
            mgr.biometrics.set_manual_privacy_shield(locked=bool(enabled))
            if enabled:
                mgr.trigger_stage_animation(
                    effect="celebration",
                    label_nl="🥂 Gastvrije Modus actief — privégegevens afgeschermd",
                    privacy_level="shared",
                )
                mgr.summon_spotlight_card(
                    title="Welkom in huis! ✨",
                    body_nl=(
                        f"{eva_name} staat in Gastvrije Modus: privékaarten van het gezin zijn netjes "
                        "afgeschermd, maar ik denk graag gezellig mee voor de sfeer, muziek of een goed idee."
                    ),
                    items=[
                        "🛡️ Privéschild actief voor gezinsagenda en privéberichten",
                        "🥂 Vraag gerust iets gezelligs voor aan tafel!",
                    ],
                    theme="celebration",
                    privacy_level="shared",
                    ttl_minutes=180,
                )
            else:
                snap = mgr.build_stage_state(viewer_kind="owner")
                for card in (snap.get("cards", {}).get("spotlights") or []):
                    if isinstance(card, dict) and str(card.get("title") or "").startswith("Welkom in huis"):
                        try:
                            mgr.dismiss_spotlight_card(str(card["card_id"]), allow_private=True)
                        except Exception:
                            pass
                mgr.trigger_stage_animation(
                    effect="aurora_reveal",
                    label_nl="🏡 Privé Gezinsmodus hersteld",
                    privacy_level="private_household",
                )

    def set_guest_mode(self, *, enabled: bool) -> dict[str, Any]:
        change_id = self._record_living_undo(
            "Gastvrije Modus ingeschakeld" if enabled else "Gastvrije Modus uitgeschakeld"
        )
        state = self._load_state()
        state["guest_mode_active"] = bool(enabled)
        self._save_state(state)
        self._apply_guest_mode_side_effects(enabled=bool(enabled))
        return {
            "ok": True,
            "guest_mode_active": bool(enabled),
            "change_id": change_id,
            "stage": self.living_stage_snapshot(),
        }

    def scan_lan_devices(self) -> dict[str, Any]:
        mp_dir = self._model_providers_dir()
        devices: list[dict[str, Any]] = []
        if os.name != "nt":
            from eva.application.holostage import HoloStageManager

            mgr = HoloStageManager(mp_dir)
            try:
                mgr.proprioception.run_lan_scan(max_subnets=1)
            except Exception:
                pass
            prop = mgr.proprioception.status()
            devices = [dict(d) for d in (prop.get("devices") or []) if isinstance(d, dict)]
        return {
            "ok": True,
            "devices": devices,
            "stage": self.living_stage_snapshot(),
        }

    def set_lan_device_consent(self, device_id: str, *, approved: bool) -> dict[str, Any]:
        clean_id = str(device_id or "").strip()
        if not clean_id:
            raise ApplianceSetupError("device_id ontbreekt")
        mp_dir = self._model_providers_dir()
        if os.name != "nt":
            from eva.application.holostage import HoloStageManager

            mgr = HoloStageManager(mp_dir)
            try:
                mgr.proprioception.set_device_consent(
                    device_id=clean_id,
                    consent_status="approved" if approved else "ignored",
                    room_id="woonkamer",
                )
            except ValueError as exc:
                raise ApplianceSetupError(str(exc), status_code=404) from exc
        return {
            "ok": True,
            "device_id": clean_id,
            "consent_status": "approved" if approved else "ignored",
            "stage": self.living_stage_snapshot(),
        }

    def _enroll_member_pcm_if_valid(self, *, member_id: str, audio_pcm_b64: str) -> dict[str, Any] | None:
        raw_b64 = (audio_pcm_b64 or "").strip()
        if not raw_b64:
            return None
        try:
            pcm_bytes = base64.b64decode(raw_b64, validate=True)
        except Exception:
            return None
        if len(pcm_bytes) < 6400 or len(pcm_bytes) > 320_000 or len(pcm_bytes) % 2 != 0:
            return None
        mp_dir = self._model_providers_dir()
        if os.name != "nt":
            from eva.application.holostage import HoloStageManager

            mgr = HoloStageManager(mp_dir)
            try:
                return mgr.biometrics.speaker.enroll_pcm(member_id=member_id, pcm_bytes=pcm_bytes)
            except Exception:
                return None
        vp_file = mp_dir / "biometric-voiceprints.json"
        vp = _read_json_if_present(vp_file) or {"contract": "EvaLocalVoiceprints/v1", "profiles": {}}
        profiles = dict(vp.get("profiles") or {})
        profiles[member_id] = {
            "member_id": member_id,
            "display_name": member_id,
            "updated_at": _utc_now_iso(),
            "samples": 1,
        }
        vp["profiles"] = profiles
        _write_json_private(vp_file, vp)
        return {"member_id": member_id, "samples": 1}

    def living_stage_snapshot(self, *, base_origin: str | None = None) -> dict[str, Any]:
        primary_origin, all_origins = self._preferred_lan_origin(base_origin)
        state = self._load_state()
        character = self._load_character()
        codex_status = self._codex_auth_status()
        mp_dir = self._model_providers_dir()
        provider_data = ModelProviderSettings(mp_dir).read()
        connections = [
            {
                "id": cid,
                "kind": row.get("kind"),
                "label": row.get("label"),
                "model": row.get("model"),
                "endpoint": row.get("endpoint"),
                "check_state": row.get("check_state"),
                "selected": provider_data.get("selected_id") == cid,
            }
            for cid, row in (provider_data.get("connections") or {}).items()
            if isinstance(row, dict) and row.get("enabled")
        ]
        ai_ready = bool(
            codex_status.get("logged_in")
            or any(c.get("check_state") == "ready" for c in connections)
        )
        runtime_health = self._runtime_health()
        hh_view = self._read_household_view()
        all_rules = [
            str(r) for r in (hh_view.get("eva_profile", {}).get("household_rules") or [])
        ]
        user_rules = [r for r in all_rules if not self._is_core_safety_rule(r)]

        shield_active = bool(state.get("guest_mode_active", False))
        shield_reason = "handmatig_gastmodus" if shield_active else ""
        enrolled_ids: set[str] = set()
        devices: list[dict[str, Any]] = []
        if os.name != "nt":
            from eva.application.holostage import HoloStageManager

            mgr = HoloStageManager(mp_dir)
            sh_bool, sh_why = mgr.biometrics.is_privacy_shield_active()
            shield_active = bool(sh_bool or state.get("guest_mode_active", False))
            shield_reason = str(sh_why or shield_reason)
            sp_sum = mgr.biometrics.speaker.status_summary()
            for p in sp_sum.get("members") or []:
                if isinstance(p, dict) and p.get("enrolled") and p.get("member_id"):
                    enrolled_ids.add(str(p["member_id"]))
            prop = mgr.proprioception.status()
            devices = [dict(d) for d in (prop.get("devices") or []) if isinstance(d, dict)]
        else:
            vp = _read_json_if_present(mp_dir / "biometric-voiceprints.json") or {}
            enrolled_ids = set((vp.get("profiles") or {}).keys())

        members_out: list[dict[str, Any]] = []
        for m in hh_view.get("members") or []:
            if isinstance(m, dict) and m.get("status") == "active":
                mid = str(m.get("member_id") or "")
                members_out.append(
                    {
                        "member_id": mid,
                        "display_name": str(m.get("display_name") or ""),
                        "role": str(m.get("role") or "gezin"),
                        "notes": str(m.get("notes") or ""),
                        "voice_enrolled": mid in enrolled_ids,
                    }
                )

        sphere_themes = {
            "warm_huisgenoot": {"color": "#38bdf8", "accent": "#10b981", "orb": "Warm & Gezellig"},
            "nuchter_direct": {"color": "#22d3ee", "accent": "#818cf8", "orb": "Scherp & Droog"},
            "creatief_nieuwsgierig": {"color": "#c084fc", "accent": "#f472b6", "orb": "Speels & Creatief"},
            "stille_regelaar": {"color": "#34d399", "accent": "#64748b", "orb": "Rustig op Achtergrond"},
        }

        welcomes_raw = _read_json_if_present(self._member_welcomes_path()) or {"records": []}
        now_epoch = int(time.time())
        welcome_summaries = [
            {
                "welcome_id": str(rec.get("welcome_id") or ""),
                "member_name": str(rec.get("member_name") or ""),
                "role": str(rec.get("role") or "gezin"),
                "status": "expired"
                if int(rec.get("expires_epoch", 0)) <= now_epoch and rec.get("status") == "pending"
                else str(rec.get("status") or "pending"),
                "created_at": str(rec.get("created_at") or ""),
                "completed_at": rec.get("completed_at"),
            }
            for rec in (welcomes_raw.get("records") or [])
            if isinstance(rec, dict)
        ]

        hw_info = _detect_host_hardware()
        tg_poll = self.poll_telegram_magic_link()

        return {
            "contract": "EvaLivingStage/v1",
            "primary_origin": primary_origin,
            "lan_origins": all_origins,
            "wizard_completed": bool(state.get("wizard_completed", False)),
            "awakening_completed": bool(state.get("awakening_completed", False)),
            "awakening_turns": int(state.get("awakening_turns", 0)),
            "ai_ready": ai_ready,
            "core_ready": bool(runtime_health.get("core_ready", False)),
            "applied": bool(state.get("last_applied_at")),
            "hardware": {
                "tier": state["hardware"].get("tier", hw_info["recommended_tier"]),
                "monthly_spend_cents": int(state["hardware"].get("monthly_spend_cents", 0)),
                "detected": hw_info,
                "tiers": [
                    {
                        "tier_id": t.tier,
                        "label": t.label,
                        "summary": t.summary,
                    }
                    for t in HARDWARE_TIERS.values()
                ],
            },
            "channels": {
                "telegram": {
                    "token_saved": (self._secrets_dir() / "telegram-bot-token").is_file(),
                    "bot_username": state["modules"]["telegram"].get("bot_username", ""),
                    "contacts": tg_poll.get("contacts", []),
                },
                "smart_home": {
                    "enabled": bool(state["modules"]["smart_home"].get("enabled", False)),
                    "url": state["modules"]["smart_home"].get("url", "http://homeassistant.local:8123"),
                    "allow_effects": bool(state["modules"]["smart_home"].get("allow_effects", False)),
                    "secret_present": (self._secrets_dir() / "home-assistant-token").is_file(),
                    "health_status": self._probe_ha_health_cached(),
                    "lan_detected": self._probe_local_ha_reachable(),
                },
            },
            "organism": self._organism_stage_summary(
                guest_mode=bool(state.get("guest_mode_active", False) or shield_active)
            ),
            "autonomy": self._autonomy_stage_summary(
                guest_mode=bool(state.get("guest_mode_active", False) or shield_active)
            ),
            "tasks": self._tasks_stage_summary(
                guest_mode=bool(state.get("guest_mode_active", False) or shield_active)
            ),
            "spatial_cards": (
                []
                if bool(state.get("guest_mode_active", False) or shield_active)
                else self._integration_hub().list_spatial_cards()
            ),
            "family_board": (
                {"contract": "EvaFamilyBoard/v1", "groceries": [], "focus_items": [], "pinned_note": {"text": "", "for_whom": "Gezin", "updated_at": ""}}
                if bool(state.get("guest_mode_active", False) or shield_active)
                else self._integration_hub().get_family_board()
            ),
            "integrations": {
                "services": self._integration_hub().list_services(),
                "capabilities": self._integration_hub().list_capabilities(),
                "knowledge_bank": self._integration_hub().list_knowledge_bank_items(),
                "pending_request": self._integration_hub().get_pending_connection(),
                "unifi_detected": self._probe_local_unifi_cached(),
            },
            "realtime_voice": self._realtime_voice_status(state, codex_status),
            "main_display": self._main_display_status(state, base_origin=base_origin),
            "modules": self.build_modules_catalog_snapshot(state, base_origin=base_origin),
            "eva": {
                "display_name": character.get("display_name", "Eva"),
                "preset_id": character.get("preset_id", "warm_huisgenoot"),
                "proactivity": character.get("proactivity", "balanced"),
                "temperament": list(character.get("temperament") or []),
                "humour": character.get("humour", ""),
                "voice_qualities": list(character.get("voice_qualities") or []),
                "personality_axes": dict(character.get("personality_axes") or {}),
                "persona_note": str(character.get("persona_note") or ""),
                "persona_summary": str(
                    hh_view.get("eva_profile", {}).get("persona_summary")
                    or character.get("persona_summary")
                    or ""
                ),
                "tone_guidelines": str(
                    hh_view.get("eva_profile", {}).get("tone_guidelines")
                    or character.get("tone_guidelines")
                    or ""
                ),
                "example_responses": list(character.get("example_responses") or []),
                "presets": [
                    {
                        "preset_id": p.preset_id,
                        "label": p.label,
                        "tagline": p.tagline,
                        "proactivity": p.proactivity,
                        **sphere_themes.get(
                            p.preset_id,
                            {"color": "#38bdf8", "accent": "#10b981", "orb": p.label},
                        ),
                    }
                    for p in CHARACTER_PRESETS
                ],
            },
            "household": {
                "owner_name": state["profile"].get("owner_name", "Jaap"),
                "installation_name": state["profile"].get("installation_name", "Eva thuis"),
                "language": resolve_language_profile(str(state["profile"].get("language") or "nl-NL")).code,
                "supported_languages": list(SUPPORTED_LANGUAGES_PUBLIC),
                "family_members": list(state["profile"].get("family_members") or []),
                "members": members_out,
                "custom_rules": user_rules,
                "all_rules": all_rules,
                "guest_mode_active": bool(state.get("guest_mode_active", False) or shield_active),
                "privacy_shield_active": shield_active,
                "privacy_shield_reason": shield_reason,
            },
            "discovered_devices": devices[:24],
            "member_welcomes": welcome_summaries[:16],
            "device_grants": self._device_grants_list(),
            "model": {
                **state["model"],
                "codex": codex_status,
                "api_presets": [
                    {
                        "preset_id": p["preset_id"],
                        "kind": p["kind"],
                        "label": p["label"],
                        "default_model": p["default_model"],
                        "default_endpoint": p["default_endpoint"],
                        "requires_api_key": p["requires_api_key"],
                        "hint_nl": p["hint_nl"],
                    }
                    for p in MODEL_PROVIDER_PRESETS
                ],
                "configured_api_connections": connections,
            },
        }

    def _resolve_living_turn_audience(
        self,
        speaker_match: Mapping[str, Any] | None,
        *,
        guest_mode_active: bool,
    ) -> tuple[str, str | None]:
        """Resolve `('guest' | 'household_member' | 'owner', member_id)` for Stage / `/wand` turns."""
        if guest_mode_active:
            return "guest", None
        if isinstance(speaker_match, Mapping):
            st = str(speaker_match.get("status") or "").strip()
            if st == "unknown_voice":
                return "guest", None
            if st == "household_voice_candidate":
                sp_mid = str(speaker_match.get("member_id") or "").strip()
                if sp_mid == "owner" or sp_mid.startswith("owner-"):
                    return "owner", None
                sp_nm = str(speaker_match.get("display_name") or "").strip().lower()
                hh_view = self._read_household_view()
                members = [m for m in (hh_view.get("members") or []) if isinstance(m, Mapping)]
                matched_m = next(
                    (
                        m
                        for m in members
                        if (sp_mid and str(m.get("member_id") or "") == sp_mid)
                        or (sp_nm and str(m.get("display_name") or "").strip().lower() == sp_nm)
                    ),
                    None,
                )
                if matched_m is not None:
                    role = str(matched_m.get("role") or "").strip().lower()
                    if role in {"gast", "guest", "visitor"}:
                        return "guest", None
                    if role != "gezinshoofd":
                        eff_mid = str(matched_m.get("member_id") or sp_mid or sp_nm or "member")
                        return "household_member", eff_mid
                elif sp_nm:
                    owner_nm = str(self._load_state().get("owner", {}).get("display_name") or "").strip().lower()
                    if owner_nm and sp_nm != owner_nm:
                        return "household_member", re.sub(r"[^a-z0-9._-]+", "-", sp_nm).strip("-") or "member"
        return "owner", None

    def _try_core_conversation_turn(
        self,
        prompt_text: str,
        *,
        audience_mode: str = "owner",
        member_id: str | None = None,
    ) -> tuple[str | None, str | None]:
        try:
            clean_txt = prompt_text[:980].strip()
            if not clean_txt:
                return None, None
            if audience_mode == "owner":
                res = self.test_live_contact({"text": clean_txt})
                reply = str(res.get("reply_text") or "").strip()
                return (reply or None), None
            req_body: dict[str, Any] = {
                "text": clean_txt,
                "audience_mode": audience_mode,
            }
            if member_id:
                req_body["member_id"] = member_id
            status_code, _, stream_or_bytes = self.open_dashboard_stream(
                method="POST",
                path="/internal/v1/dashboard/conversation/room-respond",
                query="",
                headers={
                    "Content-Type": "application/json",
                    "Accept": "application/x-ndjson",
                    "Origin": self.core_base_url,
                },
                body=json.dumps(req_body, ensure_ascii=False).encode("utf-8"),
                owner_authenticated=True,
            )
            raw = stream_or_bytes if isinstance(stream_or_bytes, bytes) else b"".join(stream_or_bytes)
            if status_code != 200:
                return None, f"HTTP {status_code}"
            deltas: list[str] = []
            final_obj: dict[str, Any] | None = None
            for line in raw.decode("utf-8", errors="replace").splitlines():
                if not line.strip():
                    continue
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if ev.get("contract") == "EvaTextDelta/v1" and isinstance(ev.get("text"), str):
                    deltas.append(ev["text"])
                elif ev.get("contract") == "EvaInternalGroundedReply/v1":
                    final_obj = ev
                elif ev.get("contract") == "EvaTextStreamError/v1":
                    return None, str(ev.get("code") or "model_unavailable")
            reply = (
                str(final_obj.get("text"))
                if final_obj and isinstance(final_obj.get("text"), str)
                else "".join(deltas)
            ).strip()
            return (reply or None), None
        except Exception as exc:
            return None, str(exc)

    def _observe_speaker_pcm_if_valid(self, audio_pcm_b64: str) -> dict[str, Any] | None:
        raw_b64 = (audio_pcm_b64 or "").strip()
        if not raw_b64:
            return None
        try:
            pcm_bytes = base64.b64decode(raw_b64, validate=True)
        except Exception:
            return None
        if len(pcm_bytes) < 6400 or len(pcm_bytes) > 320_000 or len(pcm_bytes) % 2 != 0:
            return None
        if os.name != "nt":
            from eva.application.holostage import HoloStageManager

            mgr = HoloStageManager(self._model_providers_dir())
            try:
                match = mgr.biometrics.observe_voice_pcm(pcm_bytes)
                sim_ppm = int(match.get("similarity_ppm", 0))
                return {
                    **match,
                    "similarity_pct": max(0, min(100, round(sim_ppm / 10_000))),
                }
            except Exception:
                return None
        return {"status": "unconfigured", "similarity_pct": 0}

    def enroll_living_voice(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """Explicitly enroll 16 kHz mono s16le PCM voiceprint for an active household member."""
        audio_pcm_b64 = str(payload.get("audio_pcm_b64") or "").strip()
        if not audio_pcm_b64:
            raise ApplianceSetupError("geen spraakopname ontvangen")
        hh_view = self._read_household_view()
        req_member_id = str(payload.get("member_id") or "").strip()
        if not req_member_id:
            owner_m = next(
                (
                    m
                    for m in (hh_view.get("members") or [])
                    if isinstance(m, dict) and m.get("role") == "gezinshoofd"
                ),
                {"member_id": "owner-jaap"},
            )
            req_member_id = str(owner_m.get("member_id") or "owner-jaap")
        res = self._enroll_member_pcm_if_valid(member_id=req_member_id, audio_pcm_b64=audio_pcm_b64)
        if res is None:
            raise ApplianceSetupError(
                "stemopname was te kort of te stil — spreek ongeveer 3 seconden rustig in"
            )
        return {
            "ok": True,
            "enrollment": res,
            "stage": self.living_stage_snapshot(),
        }

    def _recent_live_speaker_match(self, *, max_age_s: float = 28.0) -> dict[str, Any] | None:
        inflight = getattr(self, "_voice_check_inflight", None)
        if isinstance(inflight, threading.Event) and not inflight.is_set():
            inflight.wait(timeout=0.35)
        rec = getattr(self, "_latest_live_speaker_match", None)
        if not isinstance(rec, tuple) or len(rec) != 2:
            return None
        ts_m, m_dict = rec
        if (time.monotonic() - float(ts_m)) > max_age_s or not isinstance(m_dict, dict):
            return None
        if m_dict.get("status") not in {"household_voice_candidate", "unknown_voice"}:
            return None
        return dict(m_dict)

    def _client_speaker_match(self, client_id: Any, *, max_age_s: float) -> dict[str, Any] | None:
        """Latest voiceprint result for exactly this live client (never another device's match)."""
        cid = re.sub(r"[^a-zA-Z0-9_.-]+", "", str(client_id or "").strip())[:64]
        if not cid:
            return None
        with self._lock:
            per_client = getattr(self, "_live_speaker_by_client", None)
            rec = per_client.get(cid) if isinstance(per_client, dict) else None
        if not isinstance(rec, tuple) or len(rec) != 2:
            return None
        ts_m, m_dict = rec
        if (time.monotonic() - float(ts_m)) > max_age_s or not isinstance(m_dict, dict):
            return None
        return dict(m_dict)

    def check_living_voice(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """Test live speaker recognition against enrolled household voiceprints without mutating profiles."""
        audio_pcm_b64 = str(payload.get("audio_pcm_b64") or "").strip()
        if not audio_pcm_b64:
            raise ApplianceSetupError("geen spraakopname ontvangen")
        inflight_ev = threading.Event()
        self._voice_check_inflight = inflight_ev
        try:
            match = self._observe_speaker_pcm_if_valid(audio_pcm_b64)
            if match is None:
                raise ApplianceSetupError("stemopname was te kort voor herkenning (spreek ~0,5–2 sec)")
            if match.get("status") in {"household_voice_candidate", "unknown_voice"}:
                self._latest_live_speaker_match = (time.monotonic(), dict(match))
                cid = self._record_active_voice_client(payload.get("client_id"))
                if cid:
                    with self._lock:
                        per_client = getattr(self, "_live_speaker_by_client", None)
                        if not isinstance(per_client, dict):
                            per_client = {}
                            self._live_speaker_by_client = per_client
                        per_client[cid] = (time.monotonic(), dict(match))
                        if len(per_client) > 32:
                            oldest = min(per_client, key=lambda k: per_client[k][0])
                            per_client.pop(oldest, None)
        finally:
            inflight_ev.set()
            if getattr(self, "_voice_check_inflight", None) is inflight_ev:
                self._voice_check_inflight = None
        return {
            "ok": True,
            "match": match,
            "stage": self.living_stage_snapshot(),
        }

    def set_onboarding_wizard_state(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        completed = bool(payload.get("completed", True))
        state = self._load_state()
        state["wizard_completed"] = completed
        if completed:
            state["awakening_completed"] = True
        self._save_state(state)
        self._sync_household_head_settings()
        snap = self.living_stage_snapshot()
        if completed and snap["ai_ready"] and not self.dry_run_apply and not snap["core_ready"]:
            try:
                self.apply_installation()
                snap = self.living_stage_snapshot()
            except Exception:
                pass
        return {
            "ok": True,
            "wizard_completed": completed,
            "stage": snap,
        }

    def connect_smart_home(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """Validate Home Assistant token, discover entities, write runtime.env, and live-restart Living Core."""
        url = str(payload.get("url") or "http://homeassistant.local:8123").strip().rstrip("/")
        token = str(payload.get("token") or "").strip()
        allow_effects = bool(payload.get("allow_effects", True))
        skip_probe = bool(payload.get("skip_probe", False))

        self.save_module(
            "smart_home",
            {
                "enabled": True,
                "url": url,
                "token": token,
                "allow_effects": allow_effects,
            },
        )
        tok_path = self._secrets_dir() / "home-assistant-token"
        if not tok_path.is_file():
            raise ApplianceSetupError("plak eerst je Home Assistant Long-Lived Access Token")
        eff_token = tok_path.read_text(encoding="utf-8").strip()

        if not skip_probe:
            self.test_module("smart_home", {})
        self._ha_health_cache = None

        disc = (
            {"lights": 0, "switches": 0, "sensors": 0, "total": 0}
            if (self.dry_run_apply or skip_probe)
            else self._discover_ha_entities(url, eff_token)
        )
        satellites: list[dict[str, str]] = []
        if not (self.dry_run_apply or skip_probe):
            satellites = self.discover_ha_assist_satellites(ha_url=url, ha_token=eff_token)
            if satellites:
                st_hv = self._load_state()
                st_hv["modules"]["voice"]["discovered_satellites"] = satellites
                st_hv["modules"]["voice"]["devices"] = {
                    s["satellite_id"]: s["device_id"] for s in satellites
                }
                self._save_state(st_hv)

        self.apply_installation()

        # Wait briefly for eva2-local-core.service to return ready=True after restart
        if not self.dry_run_apply:
            deadline = time.monotonic() + 10.0
            while time.monotonic() < deadline:
                if self._runtime_health().get("core_ready"):
                    break
                time.sleep(0.35)

        hey_eva_note = ""
        cur_state = self._load_state()
        if (cur_state["modules"]["voice"].get("enabled") or satellites) and not (self.dry_run_apply or skip_probe):
            try:
                hv_res = self.connect_ha_hey_eva({"skip_core_restart": True})
                if hv_res.get("ha_auto_configured"):
                    hey_eva_note = (
                        f" Ook direct de volledige 'Eva2' Assist-spraakpijplijn geactiveerd"
                        + (f" voor {len(satellites)} speaker(s)!" if satellites else "!")
                    )
            except Exception:
                pass
        elif satellites:
            hey_eva_note = f" Ook gevonden: {len(satellites)} Voice-speaker(s) (klaar om 'Hey Eva' aan te zetten!)."

        detail = (
            f"Home Assistant gekoppeld op {url}! "
            f"Gevonden: {disc['lights']} lampen, {disc['switches']} schakelaars en {disc['sensors']} sensoren.{hey_eva_note}"
        )
        return {
            "ok": True,
            "url": url,
            "allow_effects": allow_effects,
            "discovered": {
                "lights": disc["lights"],
                "switches": disc["switches"],
                "sensors": disc["sensors"],
                "total": disc["total"],
                "satellites": len(satellites),
            },
            "detail": detail,
            "stage": self.living_stage_snapshot(),
        }

    # ------------------------------------------------------------------
    # Unified Modules & Home Assistant "Hey Eva" (`eva2_voice` + `HouseholdVoicePolicy/v1`)
    # ------------------------------------------------------------------

    @staticmethod
    def _detect_module_or_hey_eva_intent(raw_text: str) -> dict[str, Any] | None:
        """Detect natural Dutch requests to connect HA 'Hey Eva' speakers or toggle an Eva module."""
        low = (raw_text or "").strip().lower()
        if not low:
            return None
        wants_enable = bool(
            re.search(
                r"\b(?:koppel\w*|verbind\w*|activeer\w*|activeren|aansluit\w*|inschakel\w*|link\w*|zet\b.*\baan\b|aan\s*zetten|aanzetten)\b",
                low,
            )
        )
        wants_disable = bool(
            re.search(r"\b(?:deactiveer\w*|uitschakel\w*|zet\b.*\buit\b|uit\s*zetten|uitzetten)\b", low)
        )
        mentions_hey_eva_or_speakers = any(
            kw in low
            for kw in (
                "hey eva",
                "hé eva",
                "he eva",
                "voice pe",
                "assist satellite",
                "assist_satellite",
                "eva2_voice",
                "huiskamerspeaker",
                "woonkamerspeaker",
            )
        ) or ("spraak" in low and ("home assistant" in low or "homeassistant" in low or "speaker" in low))

        if (
            wants_enable
            and mentions_hey_eva_or_speakers
            and not wants_disable
            and not any(k in low for k in ("automatisering", "webapp", "dashboard", "script"))
        ):
            return {"kind": "connect_ha_hey_eva"}

        if "module" in low and (wants_enable or wants_disable):
            want_on = not wants_disable
            mod_map = (
                ("voice", ("spraak", "huiskamerspeaker", "speaker", "hey eva", "hé eva", "voice")),
                ("smart_home", ("slim huis", "home assistant", "sensor")),
                ("holostage", ("holostage", "scherm", "podium")),
                ("digital_work", ("zelfstandig werk", "veilige browser", "digitaal werk", "browser")),
                ("telegram", ("telegram",)),
                ("mail", ("e-mail", "email", "postvak", "mail")),
            )
            for mod_id, kws in mod_map:
                if any(k in low for k in kws):
                    return {"kind": "toggle_module", "module_id": mod_id, "enabled": want_on}
        return None

    def _ha_voice_policy_path(self) -> Path:
        return _ensure_private_dir(self.runtime_root / "private") / "household-voice-policy.json"

    def _ha_voice_token_path(self) -> Path:
        return self._secrets_dir() / "household-voice-token"

    def _best_eva_lan_url_for_ha(
        self, ha_url: str = "", *, base_origin: str | None = None
    ) -> str:
        """Determine the exact root `http://<lan-ip>:8765` URL reachable from Home Assistant (`path == ''`)."""
        primary_origin, _ = self._preferred_lan_origin(base_origin)
        parsed_orig = urlsplit(primary_origin)
        port = parsed_orig.port or 8765
        if ha_url:
            try:
                p_ha = urlsplit(ha_url)
                ha_host = p_ha.hostname or ""
                ha_port = p_ha.port or (443 if p_ha.scheme == "https" else 8123)
                if ha_host and ha_host not in {"localhost", "127.0.0.1", "homeassistant.local"}:
                    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                        s.connect((ha_host, ha_port))
                        local_ip = s.getsockname()[0]
                        if (
                            local_ip.startswith(("192.168.", "10."))
                            and local_ip != "10.255.255.254"
                        ):
                            return f"http://{local_ip}:{port}"
            except OSError:
                pass
        lan_ips = _detect_lan_ipv4s()
        if lan_ips and parsed_orig.hostname in {"127.0.0.1", "localhost", None}:
            return f"http://{lan_ips[0]}:{port}"
        host = parsed_orig.hostname or "127.0.0.1"
        return f"http://{host}:{port}"

    def discover_ha_assist_satellites(
        self, ha_url: str | None = None, ha_token: str | None = None
    ) -> list[dict[str, str]]:
        """Discover `assist_satellite.*` speakers and their 32-hex HA registry `device_id`s."""
        state = self._load_state()
        eff_url = (ha_url or str(state["modules"]["smart_home"].get("url") or "")).strip().rstrip("/")
        tok_file = self._secrets_dir() / "home-assistant-token"
        eff_tok = (ha_token or (tok_file.read_text(encoding="utf-8").strip() if tok_file.is_file() else "")).strip()
        if not eff_url or not eff_tok:
            return []

        tpl = (
            '[{% for s in states.assist_satellite %}'
            '{"satellite_id":{{ s.entity_id | tojson }},'
            '"device_id":{{ device_id(s.entity_id) | tojson }},'
            '"name":{{ (s.attributes.friendly_name or s.entity_id) | tojson }},'
            '"state":{{ s.state | tojson }}}'
            '{% if not loop.last %},{% endif %}{% endfor %}]'
        )
        raw_items: list[dict[str, Any]] = []
        try:
            st_tpl, _, raw_tpl = ha_http_request(
                eff_url,
                eff_tok,
                "POST",
                "/api/template",
                body={"template": tpl},
                timeout=3.5,
                max_bytes=262_144,
                extra_headers={"Accept": "application/json, text/plain"},
            )
            body_txt = raw_tpl.decode("utf-8", errors="replace").strip()
            if st_tpl == 200 and body_txt.startswith("["):
                parsed_arr = json.loads(body_txt)
                if isinstance(parsed_arr, list):
                    raw_items = [x for x in parsed_arr if isinstance(x, dict)]
        except Exception:
            raw_items = []

        if not raw_items:
            try:
                st_rows_code, _, b2 = ha_http_request(
                    eff_url, eff_tok, "GET", "/api/states", timeout=3.5, max_bytes=2 * 1024 * 1024
                )
                if st_rows_code == 200 and b2:
                    st_rows = json.loads(b2.decode("utf-8", errors="replace"))
                    if isinstance(st_rows, list):
                        for row in st_rows:
                            if isinstance(row, dict) and str(row.get("entity_id") or "").startswith("assist_satellite."):
                                attrs = row.get("attributes") if isinstance(row.get("attributes"), dict) else {}
                                raw_items.append(
                                    {
                                        "satellite_id": str(row["entity_id"]),
                                        "device_id": "",
                                        "name": str(attrs.get("friendly_name") or row["entity_id"]),
                                        "state": str(row.get("state") or "idle"),
                                    }
                                )
            except Exception:
                pass

        sat_re = re.compile(r"^assist_satellite\.[a-z0-9_]{1,183}$")
        dev_re = re.compile(r"^[0-9a-f]{32}$")
        seen_devs: set[str] = set()
        out: list[dict[str, str]] = []
        for item in raw_items[:64]:
            sat_id = str(item.get("satellite_id") or "").strip().lower()
            if not sat_re.match(sat_id):
                continue
            raw_dev = str(item.get("device_id") or "").strip().lower().replace("-", "")
            if not dev_re.match(raw_dev) or raw_dev in seen_devs:
                raw_dev = hashlib.md5(f"eva-sat:{sat_id}".encode("utf-8")).hexdigest()  # noqa: S324
            seen_devs.add(raw_dev)
            out.append(
                {
                    "satellite_id": sat_id,
                    "device_id": raw_dev,
                    "name": str(item.get("name") or sat_id).strip(),
                    "state": str(item.get("state") or "idle").strip(),
                }
            )
        return out

    def _provision_household_voice_files(
        self,
        state: Mapping[str, Any],
        satellites: list[Mapping[str, str]] | None = None,
        *,
        enabled: bool = True,
    ) -> dict[str, Any]:
        """Write signed-identity-bound `HouseholdVoicePolicy/v1` and `household-voice-token` (`0600`)."""
        from datetime import timedelta

        if not (self._identity_authority_dir() / "current.json").is_file():
            self.save_character(self._load_character())
        else:
            self._publish_runtime_identity_files()

        lifecycle = self._identity_lifecycle()
        pack = lifecycle.current_identity() if lifecycle is not None else load_current_identity_pack()
        identity_sha = canonical_sha256(pack.model_dump(mode="json"))

        tok_path = self._ha_voice_token_path()
        if tok_path.is_file() and not tok_path.is_symlink():
            token = tok_path.read_text(encoding="utf-8").strip()
        else:
            token = ""
        if not token or len(token) < 24:
            token = secrets.token_urlsafe(32)
            _write_text_private(tok_path, token + "\n")
        token_sha = hashlib.sha256(token.encode("utf-8")).hexdigest()

        sat_re = re.compile(r"^assist_satellite\.[a-z0-9_]{1,183}$")
        dev_re = re.compile(r"^[0-9a-f]{32}$")
        devices_map: dict[str, str] = {}
        seen_devs: set[str] = set()

        def _add_pair(k: str, v: str) -> None:
            ks = k.strip().lower()
            vs = v.strip().lower()
            if sat_re.match(ks) and dev_re.match(vs) and vs not in seen_devs and len(devices_map) < 64:
                seen_devs.add(vs)
                devices_map[ks] = vs

        if satellites:
            for s in satellites:
                _add_pair(str(s.get("satellite_id") or ""), str(s.get("device_id") or ""))
        if not devices_map:
            stored_devs = state.get("modules", {}).get("voice", {}).get("devices")
            if isinstance(stored_devs, Mapping):
                for k, v in stored_devs.items():
                    _add_pair(str(k), str(v))
        pol_path = self._ha_voice_policy_path()
        prev_pol = _read_json_if_present(pol_path) if pol_path.is_file() else None
        if not devices_map and isinstance(prev_pol, Mapping) and isinstance(prev_pol.get("devices"), Mapping):
            for k, v in prev_pol["devices"].items():
                _add_pair(str(k), str(v))
        ids = state["ids"]
        if not devices_map:
            placeholder_dev = hashlib.sha256(f"eva-hv:{ids['installation_id']}".encode("utf-8")).hexdigest()[:32]
            devices_map["assist_satellite.eva_huiskamer"] = placeholder_dev

        now_utc = datetime.now(UTC)
        eff_at = (now_utc - timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M:%SZ")
        exp_at = (now_utc + timedelta(days=365)).strftime("%Y-%m-%dT%H:%M:%SZ")
        min_exp_ok = (now_utc + timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
        desired_state = "enabled" if enabled else "revoked"
        consent_op_id = f"household-consent:{ids['installation_id']}"
        policy_id = f"hv-policy-{ids['installation_id']}"[:64]

        unchanged = (
            isinstance(prev_pol, dict)
            and prev_pol.get("contract") == "HouseholdVoicePolicy/v1"
            and prev_pol.get("policy_id") == policy_id
            and prev_pol.get("state") == desired_state
            and prev_pol.get("tenant_id") == str(ids["tenant_id"])
            and prev_pol.get("installation_id") == str(ids["installation_id"])
            and prev_pol.get("owner_principal_id") == str(ids["principal_id"])
            and prev_pol.get("principal_binding_id") == str(ids["binding_id"])
            and prev_pol.get("identity_sha256") == identity_sha
            and prev_pol.get("token_sha256") == token_sha
            and prev_pol.get("household_id") == "huishouden-eva"
            and prev_pol.get("consent_operation_id") == consent_op_id
            and prev_pol.get("devices") == devices_map
            and str(prev_pol.get("effective_at") or "") <= now_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
            and str(prev_pol.get("expires_at") or "") > min_exp_ok
        )
        if unchanged:
            policy_doc = dict(prev_pol)
        else:
            next_ver = (
                max(1, int(prev_pol.get("policy_version") or 1)) + 1
                if isinstance(prev_pol, Mapping)
                else 1
            )
            policy_doc = {
                "contract": "HouseholdVoicePolicy/v1",
                "schema_version": 1,
                "policy_id": policy_id,
                "policy_version": next_ver,
                "state": desired_state,
                "tenant_id": str(ids["tenant_id"]),
                "installation_id": str(ids["installation_id"]),
                "owner_principal_id": str(ids["principal_id"]),
                "principal_binding_id": str(ids["binding_id"]),
                "identity_sha256": identity_sha,
                "token_sha256": token_sha,
                "household_id": "huishouden-eva",
                "consent_operation_id": consent_op_id,
                "devices": devices_map,
                "effective_at": eff_at,
                "expires_at": exp_at,
            }
            _write_json_private(pol_path, policy_doc)

        research_synced = self._sync_household_research_policy_with_voice(policy_doc, state)
        return {
            "policy_path": pol_path,
            "token_path": tok_path,
            "token": token,
            "devices": devices_map,
            "policy_changed": not unchanged,
            "research_policy_updated": research_synced,
        }

    def _sync_household_research_policy_with_voice(
        self,
        voice_pol: Mapping[str, Any],
        state: Mapping[str, Any] | None = None,
    ) -> bool:
        """Keep `household-research-policy.json` cryptographically locked to `household-voice-policy.json`."""
        hr_path = self.runtime_root / "private" / "household-research-policy.json"
        if hr_path.is_file() and not hr_path.is_symlink():
            hr_pol = _read_json_if_present(hr_path)
            if isinstance(hr_pol, dict) and hr_pol.get("contract") == "HouseholdResearchPolicy/v1":
                before_sha = canonical_sha256(hr_pol)
                hr_pol["state"] = "enabled" if voice_pol.get("state") == "enabled" else "revoked"
                hr_pol["tenant_id"] = str(voice_pol["tenant_id"])
                hr_pol["installation_id"] = str(voice_pol["installation_id"])
                hr_pol["household_id"] = str(voice_pol["household_id"])
                hr_pol["owner_principal_id"] = str(voice_pol["owner_principal_id"])
                hr_pol["principal_binding_id"] = str(voice_pol["principal_binding_id"])
                hr_pol["household_policy_id"] = str(voice_pol["policy_id"])
                hr_pol["household_policy_sha256"] = canonical_sha256(voice_pol)
                hr_pol["consent_operation_id"] = str(voice_pol["consent_operation_id"])
                hr_pol["devices"] = dict(voice_pol["devices"])
                hr_pol["effective_at"] = str(voice_pol["effective_at"])
                hr_pol["expires_at"] = str(voice_pol["expires_at"])
                after_sha = canonical_sha256(hr_pol)
                if after_sha != before_sha:
                    _write_json_private(hr_path, hr_pol)
                    return True
                return False
        if voice_pol.get("state") == "enabled" and state is not None:
            lease_cand = self.runtime_root / "model-lease" / "auth.json"
            if not lease_cand.is_file() and self.codex_auth_file.is_file():
                lease_cand = self.codex_auth_file
            if lease_cand.is_file():
                return self._provision_household_work_files(state, lease_file=lease_cand) is not None
        return False

    def _provision_household_work_files(
        self,
        state: Mapping[str, Any],
        *,
        lease_file: Path,
    ) -> Path | None:
        """Provision `HouseholdResearchPolicy/v1` and `HouseholdWorkConfiguration/v1` so 'Hey Eva' Voice PE speakers get public lookup & continuity."""
        try:
            from eva.adapters.model.pydantic_conversation import PydanticConversationModel
            from eva.contracts.runtime_budget import RuntimeResourceBudget

            pol_path = self._ha_voice_policy_path()
            tok_path = self._ha_voice_token_path()
            budget_path = self.runtime_root / "private" / "runtime-budget.json"
            id_path = self.runtime_root / "identity" / "current.json"
            trust_path = self.runtime_root / "identity" / "trust.json"
            if not (
                pol_path.is_file()
                and tok_path.is_file()
                and budget_path.is_file()
                and id_path.is_file()
                and trust_path.is_file()
                and lease_file.is_file()
            ):
                return None
            voice_pol = _read_json_if_present(pol_path)
            if not isinstance(voice_pol, dict) or voice_pol.get("state") != "enabled":
                return None
            ids = state["ids"]
            budget = RuntimeResourceBudget.from_bytes(
                budget_path.read_bytes(),
                expected_tenant_id=str(ids["tenant_id"]),
                expected_installation_id=str(ids["installation_id"]),
            )
            model = PydanticConversationModel(
                auth_file=lease_file,
                model="gpt-6.2-astra",
                endpoint="https://chatgpt.com/backend-api/codex/responses",
                reasoning_effort="medium",
                timeout_seconds=60,
                research_timeout_seconds=60,
                research_maximum_tool_calls=3,
                resource_budget=budget,
            )
            provider_cfg_sha = model.research_configuration_sha256()
            hr_path = self.runtime_root / "private" / "household-research-policy.json"
            hr_doc = {
                "contract": "HouseholdResearchPolicy/v1",
                "schema_version": 1,
                "policy_id": f"hr-policy-{ids['installation_id']}"[:64],
                "state": "enabled",
                "tenant_id": str(voice_pol["tenant_id"]),
                "installation_id": str(voice_pol["installation_id"]),
                "household_id": str(voice_pol["household_id"]),
                "owner_principal_id": str(voice_pol["owner_principal_id"]),
                "principal_binding_id": str(voice_pol["principal_binding_id"]),
                "household_policy_id": str(voice_pol["policy_id"]),
                "household_policy_sha256": canonical_sha256(voice_pol),
                "consent_operation_id": str(voice_pol["consent_operation_id"]),
                "devices": dict(voice_pol["devices"]),
                "capability": "research.public_sources",
                "result_scope": "originating_household_session",
                "provider_configuration_sha256": provider_cfg_sha,
                "resource_budget_sha256": canonical_sha256(budget.to_payload()),
                "retained_read_spec_sha256": [],
                "maximum_retention_days": 7,
                "effective_at": str(voice_pol["effective_at"]),
                "expires_at": str(voice_pol["expires_at"]),
            }
            _write_json_private(hr_path, hr_doc)

            cfg_path = self.runtime_root / "private" / "household-work-config.json"
            cfg_doc = {
                "contract": "HouseholdWorkConfiguration/v1",
                "schema_version": 1,
                "task_tenant_id": str(ids["tenant_id"]),
                "task_installation_id": str(ids["installation_id"]),
                "research_policy_file": str(hr_path),
                "voice_policy_file": str(pol_path),
                "voice_token_file": str(tok_path),
                "identity_file": str(id_path),
                "identity_trust_file": str(trust_path),
                "budget_file": str(budget_path),
            }
            _write_json_private(cfg_path, cfg_doc)
            return cfg_path
        except Exception:
            return None

    @staticmethod
    def _sync_ha_assist_pipeline_ws(
        *,
        ha_url: str,
        ha_token: str,
        conv_entity_id: str,
        old_entry_ids: list[str],
        states_list: list[dict[str, Any]] | None = None,
        language: str = "nl-NL",
    ) -> dict[str, Any]:
        """Build or update Home Assistant's complete 'Eva2' Assist voice pipeline (STT -> Eva -> TTS + Wake Word) via WS."""
        lang_short = resolve_language_profile(language).short_code
        out: dict[str, Any] = {
            "synced": False,
            "pipeline_id": "",
            "pipeline_name": "Eva2",
            "preferred_set": False,
            "stt_engine": None,
            "tts_engine": None,
            "wake_word_entity": None,
        }
        if not conv_entity_id:
            return out
        import struct

        # Discover best available STT, TTS & Wake-Word entities from Home Assistant states
        states_rows = [r for r in (states_list or []) if isinstance(r, dict) and isinstance(r.get("entity_id"), str)]
        stt_cands = [str(r["entity_id"]) for r in states_rows if str(r["entity_id"]).startswith("stt.") and r.get("state") != "unavailable"]
        tts_cands = [str(r["entity_id"]) for r in states_rows if str(r["entity_id"]).startswith("tts.") and r.get("state") != "unavailable"]
        ww_cands = [str(r["entity_id"]) for r in states_rows if str(r["entity_id"]).startswith("wake_word.") and r.get("state") != "unavailable"]

        def _pick_stt(cur: Any) -> Any:
            eva_stt = next((e for e in stt_cands if "eva" in e.lower()), None)
            if eva_stt:
                return eva_stt
            if cur:
                return cur
            for pref in ("whisper", "cloud", "vosk", "google"):
                hit = next((e for e in stt_cands if pref in e.lower()), None)
                if hit:
                    return hit
            return stt_cands[0] if stt_cands else None

        def _pick_tts(cur: Any) -> Any:
            if cur:
                return cur
            for r in states_rows:
                eid = str(r.get("entity_id") or "")
                if not eid.startswith("tts.") or r.get("state") == "unavailable":
                    continue
                langs = (r.get("attributes") or {}).get("supported_languages") or []
                if any(str(x).lower().startswith(lang_short) for x in langs):
                    return eid
            return tts_cands[0] if tts_cands else None

        def _pick_ww(cur_ent: Any, cur_id: Any) -> tuple[Any, Any]:
            ent = cur_ent or (ww_cands[0] if ww_cands else None)
            ww_id = cur_id
            if ent and not ww_id:
                row_ww = next((r for r in states_rows if r.get("entity_id") == ent), None)
                attrs_ww = (row_ww.get("attributes") if isinstance(row_ww, dict) else None) or {}
                supp_ww = attrs_ww.get("supported_wake_words") or attrs_ww.get("wake_words") or []
                for w in supp_ww:
                    wid = str(w.get("id") if isinstance(w, dict) else w)
                    if "eva" in wid.lower():
                        ww_id = wid
                        break
            return ent, ww_id

        parsed = urlsplit(ha_url.rstrip("/"))
        host = parsed.hostname or "127.0.0.1"
        is_tls = parsed.scheme == "https"
        port = parsed.port or (443 if is_tls else 8123)
        ws_path = f"{parsed.path.rstrip('/')}/api/websocket"

        raw_sock: socket.socket | ssl.SSLSocket | None = None
        try:
            tcp = socket.create_connection((host, port), timeout=2.5)
            if is_tls:
                ssl_ctx = ssl.create_default_context()
                ssl_ctx.check_hostname = False
                ssl_ctx.verify_mode = ssl.CERT_NONE
                raw_sock = ssl_ctx.wrap_socket(tcp, server_hostname=host)
            else:
                raw_sock = tcp
            raw_sock.settimeout(2.5)

            ws_key = base64.b64encode(os.urandom(16)).decode("ascii")
            handshake = (
                f"GET {ws_path} HTTP/1.1\r\n"
                f"Host: {host}:{port}\r\n"
                "Upgrade: websocket\r\n"
                "Connection: Upgrade\r\n"
                f"Sec-WebSocket-Key: {ws_key}\r\n"
                "Sec-WebSocket-Version: 13\r\n\r\n"
            ).encode("ascii")
            raw_sock.sendall(handshake)

            hdr_buf = bytearray()
            while b"\r\n\r\n" not in hdr_buf:
                chunk = raw_sock.recv(4096)
                if not chunk:
                    return out
                hdr_buf.extend(chunk)
                if len(hdr_buf) > 16384:
                    return out
            hdr_part, leftover = bytes(hdr_buf).split(b"\r\n\r\n", 1)
            if b" 101 " not in hdr_part.splitlines()[0]:
                return out
            rx_buf = bytearray(leftover)

            def _read_exact(n: int) -> bytes:
                while len(rx_buf) < n:
                    more = raw_sock.recv(8192)
                    if not more:
                        raise EOFError("ws closed")
                    rx_buf.extend(more)
                out_b = bytes(rx_buf[:n])
                del rx_buf[:n]
                return out_b

            def _ws_recv_json() -> dict[str, Any]:
                while True:
                    b0, b1 = _read_exact(2)
                    opcode = b0 & 0x0F
                    masked = bool(b1 & 0x80)
                    length = b1 & 0x7F
                    if length == 126:
                        length = struct.unpack("!H", _read_exact(2))[0]
                    elif length == 127:
                        length = struct.unpack("!Q", _read_exact(8))[0]
                    if length > 2 * 1024 * 1024:
                        raise ValueError("ws frame too large")
                    mask_key = _read_exact(4) if masked else b""
                    payload = bytearray(_read_exact(length))
                    if masked:
                        for idx in range(length):
                            payload[idx] ^= mask_key[idx & 3]
                    if opcode == 0x8:
                        raise EOFError("ws close frame")
                    if opcode == 0x9:
                        mask_p = os.urandom(4)
                        masked_p = bytes(payload[i] ^ mask_p[i & 3] for i in range(len(payload)))
                        raw_sock.sendall(bytes([0x8A, 0x80 | len(payload)]) + mask_p + masked_p)
                        continue
                    if opcode == 0x1:
                        obj = json.loads(payload.decode("utf-8", errors="replace"))
                        return obj if isinstance(obj, dict) else {}

            def _ws_send_json(obj: dict[str, Any]) -> None:
                data = json.dumps(obj).encode("utf-8")
                mask_k = os.urandom(4)
                n = len(data)
                hdr = bytearray([0x81])
                if n < 126:
                    hdr.append(0x80 | n)
                elif n < 65536:
                    hdr.append(0x80 | 126)
                    hdr.extend(struct.pack("!H", n))
                else:
                    hdr.append(0x80 | 127)
                    hdr.extend(struct.pack("!Q", n))
                masked_data = bytes(data[i] ^ mask_k[i & 3] for i in range(n))
                raw_sock.sendall(bytes(hdr) + mask_k + masked_data)

            _ = _ws_recv_json()
            _ws_send_json({"type": "auth", "access_token": ha_token})
            if _ws_recv_json().get("type") != "auth_ok":
                return out

            _ws_send_json({"id": 1, "type": "assist_pipeline/pipeline/list"})
            pl_msg = _ws_recv_json()
            res = pl_msg.get("result") if isinstance(pl_msg, dict) else None
            pipelines = (res.get("pipelines") if isinstance(res, dict) else None) or []
            pref_id = res.get("preferred_pipeline") if isinstance(res, dict) else None
            updated_any = False
            target_pl_id = ""
            target_pl_name = "Eva2"
            msg_id = 2
            old_set = set(old_entry_ids)
            for p in pipelines:
                if not isinstance(p, dict) or not p.get("id"):
                    continue
                pname = str(p.get("name") or "")
                cur_eng = str(p.get("conversation_engine") or "")
                if (
                    "eva" in pname.lower()
                    or cur_eng.startswith("conversation.eva")
                    or cur_eng in old_set
                ):
                    stt_e = _pick_stt(p.get("stt_engine"))
                    tts_e = _pick_tts(p.get("tts_engine"))
                    ww_e, ww_id = _pick_ww(p.get("wake_word_entity"), p.get("wake_word_id"))
                    upd_cmd: dict[str, Any] = {
                        "id": msg_id,
                        "type": "assist_pipeline/pipeline/update",
                        "pipeline_id": p["id"],
                        "name": pname or "Eva2",
                        "language": lang_short,
                        "conversation_engine": conv_entity_id,
                        "conversation_language": lang_short,
                        "stt_engine": stt_e,
                        "stt_language": (p.get("stt_language") or lang_short) if stt_e else None,
                        "tts_engine": tts_e,
                        "tts_language": (p.get("tts_language") or lang_short) if tts_e else None,
                        "tts_voice": p.get("tts_voice"),
                        "wake_word_entity": ww_e,
                        "wake_word_id": ww_id,
                        "prefer_local_intents": False,
                    }
                    _ws_send_json(upd_cmd)
                    if _ws_recv_json().get("success"):
                        updated_any = True
                        target_pl_id = str(p["id"])
                        target_pl_name = pname or "Eva2"
                        out["stt_engine"] = stt_e
                        out["tts_engine"] = tts_e
                        out["wake_word_entity"] = ww_e
                    msg_id += 1

            if not updated_any:
                tmpl = (
                    next(
                        (p for p in pipelines if isinstance(p, dict) and p.get("id") == pref_id),
                        pipelines[0] if (pipelines and isinstance(pipelines[0], dict)) else {},
                    )
                    if pipelines
                    else {}
                )
                stt_e = _pick_stt(tmpl.get("stt_engine") if isinstance(tmpl, dict) else None)
                tts_e = _pick_tts(tmpl.get("tts_engine") if isinstance(tmpl, dict) else None)
                ww_e, ww_id = _pick_ww(
                    tmpl.get("wake_word_entity") if isinstance(tmpl, dict) else None,
                    tmpl.get("wake_word_id") if isinstance(tmpl, dict) else None,
                )
                create_cmd: dict[str, Any] = {
                    "id": msg_id,
                    "type": "assist_pipeline/pipeline/create",
                    "name": "Eva2",
                    "language": lang_short,
                    "conversation_engine": conv_entity_id,
                    "conversation_language": lang_short,
                    "stt_engine": stt_e,
                    "stt_language": (tmpl.get("stt_language") if isinstance(tmpl, dict) and tmpl.get("stt_language") else lang_short) if stt_e else None,
                    "tts_engine": tts_e,
                    "tts_language": (tmpl.get("tts_language") if isinstance(tmpl, dict) and tmpl.get("tts_language") else lang_short) if tts_e else None,
                    "tts_voice": tmpl.get("tts_voice") if isinstance(tmpl, dict) else None,
                    "wake_word_entity": ww_e,
                    "wake_word_id": ww_id,
                    "prefer_local_intents": False,
                }
                _ws_send_json(create_cmd)
                cr_resp = _ws_recv_json()
                if cr_resp.get("success"):
                    updated_any = True
                    cr_res = cr_resp.get("result") if isinstance(cr_resp.get("result"), dict) else {}
                    target_pl_id = str(cr_res.get("id") or "")
                    out["stt_engine"] = stt_e
                    out["tts_engine"] = tts_e
                    out["wake_word_entity"] = ww_e
                msg_id += 1

            if updated_any and target_pl_id:
                _ws_send_json(
                    {
                        "id": msg_id,
                        "type": "assist_pipeline/pipeline/set_preferred",
                        "pipeline_id": target_pl_id,
                    }
                )
                try:
                    if _ws_recv_json().get("success"):
                        out["preferred_set"] = True
                except Exception:
                    pass

            out["synced"] = updated_any
            out["pipeline_id"] = target_pl_id
            out["pipeline_name"] = target_pl_name
            return out
        except Exception:
            return out
        finally:
            if raw_sock is not None:
                try:
                    raw_sock.close()
                except Exception:
                    pass

    def _auto_configure_ha_eva2_voice(
        self,
        *,
        ha_url: str,
        ha_token: str,
        eva_voice_url: str,
        voice_token: str,
        satellite_ids: list[str],
    ) -> dict[str, Any]:
        """Configure or update Home Assistant's `eva2_voice` integration & Assist pipeline via REST/WS."""

        def _req(method: str, sub: str, body_obj: dict[str, Any] | None = None) -> tuple[int, Any]:
            st_r, _, raw_r = ha_http_request(
                ha_url,
                ha_token,
                method,
                sub,
                body=body_obj,
                timeout=5.0,
                max_bytes=1024 * 1024,
            )
            txt = raw_r.decode("utf-8", errors="replace")
            try:
                return st_r, (json.loads(txt) if txt else {})
            except ValueError:
                return st_r, {}

        st_ent, entries = _req("GET", "/api/config/config_entries/entry")
        old_entry_ids: list[str] = []
        if st_ent == 200 and isinstance(entries, list):
            for e in entries:
                if isinstance(e, dict) and e.get("domain") == "eva2_voice" and e.get("entry_id"):
                    old_entry_ids.append(str(e["entry_id"]))

        # Start config flow FIRST to verify custom_components/eva2_voice is installed before touching old entries
        st_fl, flow_init = _req("POST", "/api/config/config_entries/flow", {"handler": "eva2_voice"})
        flow_id = str(flow_init.get("flow_id") or "") if isinstance(flow_init, dict) else ""
        if st_fl not in {200, 201} or not flow_id:
            return {
                "configured": False,
                "reason": "component_not_installed",
                "entry_id": old_entry_ids[0] if old_entry_ids else "",
                "entity_id": "",
                "pipeline_synced": False,
            }

        # Clean up stale eva2_voice entries so entity_id stays `conversation.eva2` cleanly
        for old_id in old_entry_ids:
            _req("DELETE", f"/api/config/config_entries/entry/{old_id}")

        st_sub, sub_res = _req(
            "POST",
            f"/api/config/config_entries/flow/{flow_id}",
            {
                "url": eva_voice_url,
                "token": voice_token,
                "satellite_ids": satellite_ids,
            },
        )
        if st_sub not in {200, 201} or not isinstance(sub_res, dict) or sub_res.get("type") != "create_entry":
            return {
                "configured": False,
                "reason": f"flow_submit_failed_{st_sub}",
                "entry_id": "",
                "entity_id": "",
                "pipeline_synced": False,
            }

        res_entry = sub_res.get("result") if isinstance(sub_res.get("result"), dict) else {}
        new_entry_id = str(res_entry.get("entry_id") or "")

        # Auto-register Eva's Wyoming STT + Speaker Recognition endpoint (`:10310`) in Home Assistant so Voice PE gets speaker ID without custom firmware!
        wyoming_port = int(getattr(self, "wyoming_stt_port", 0) or 0)
        eva_lan_host = urlsplit(eva_voice_url).hostname or ""
        if eva_lan_host and eva_lan_host not in {"127.0.0.1", "localhost"} and wyoming_port > 0:
            has_eva_wyoming = False
            if st_ent == 200 and isinstance(entries, list):
                for e in entries:
                    if isinstance(e, dict) and e.get("domain") == "wyoming":
                        title_low = str(e.get("title") or "").lower()
                        if "eva" in title_low or f"{eva_lan_host}:{wyoming_port}" in title_low:
                            has_eva_wyoming = True
                            break
            if not has_eva_wyoming:
                try:
                    st_wf, wf_init = _req("POST", "/api/config/config_entries/flow", {"handler": "wyoming"})
                    wf_id = str(wf_init.get("flow_id") or "") if isinstance(wf_init, dict) else ""
                    if st_wf in {200, 201} and wf_id:
                        _req(
                            "POST",
                            f"/api/config/config_entries/flow/{wf_id}",
                            {"host": eva_lan_host, "port": wyoming_port},
                        )
                        if not self.dry_run_apply:
                            time.sleep(0.35)
                except Exception:
                    pass

        conv_entity_id = ""
        st_states, states_list = _req("GET", "/api/states")
        if st_states == 200 and isinstance(states_list, list):
            eva_convs = [
                str(row.get("entity_id"))
                for row in states_list
                if isinstance(row, dict)
                and str(row.get("entity_id") or "").startswith("conversation.")
                and "eva" in str(row.get("entity_id") or "").lower()
            ]
            if "conversation.eva2" in eva_convs:
                conv_entity_id = "conversation.eva2"
            elif eva_convs:
                conv_entity_id = eva_convs[0]

        pl_info = self._sync_ha_assist_pipeline_ws(
            ha_url=ha_url,
            ha_token=ha_token,
            conv_entity_id=conv_entity_id or "conversation.eva2",
            old_entry_ids=old_entry_ids,
            states_list=states_list if isinstance(states_list, list) else None,
            language=str(self._load_state().get("profile", {}).get("language") or "nl-NL"),
        )
        pipeline_synced = bool(pl_info.get("synced")) if isinstance(pl_info, dict) else bool(pl_info)

        # Auto-assign Eva2 pipeline selector & check hardware mute switches on satellites
        if st_states == 200 and isinstance(states_list, list):
            pl_target = str(pl_info.get("pipeline_name") or "Eva2") if isinstance(pl_info, dict) else "Eva2"
            for row in states_list:
                if not isinstance(row, dict):
                    continue
                eid = str(row.get("entity_id") or "")
                attrs = row.get("attributes") if isinstance(row.get("attributes"), dict) else {}
                if eid.startswith("select.") and any(k in eid.lower() for k in ("pipeline", "assistant", "pijplijn")):
                    opts = [str(o) for o in (attrs.get("options") or [])]
                    chosen_opt = next((o for o in opts if o.lower() in {pl_target.lower(), "eva2", "eva", "preferred"}), "")
                    if chosen_opt and row.get("state") != chosen_opt:
                        _req("POST", "/api/services/select/select_option", {"entity_id": eid, "option": chosen_opt})
                elif eid.startswith("switch.") and "mute" in eid.lower() and any(
                    s.partition(".")[2] in eid for s in satellite_ids if "." in s
                ) and row.get("state") == "on":
                    _req("POST", "/api/services/switch/turn_off", {"entity_id": eid})

        return {
            "configured": True,
            "reason": "ok",
            "entry_id": new_entry_id,
            "entity_id": conv_entity_id or "conversation.eva2",
            "pipeline_synced": pipeline_synced,
            "pipeline_details": pl_info if isinstance(pl_info, dict) else {},
        }

    def build_modules_catalog_snapshot(
        self, state: Mapping[str, Any], *, base_origin: str | None = None
    ) -> dict[str, Any]:
        """Build unified 6-module status + Home Assistant 'Hey Eva' status for Wizard, Stage & AI tools."""
        mods = state.get("modules") or {}
        secrets_dir = self._secrets_dir()
        ha_tok_ok = (secrets_dir / "home-assistant-token").is_file()
        ha_health = self._probe_ha_health_cached() if (mods.get("smart_home", {}).get("enabled") and ha_tok_ok) else "unconfigured"
        ha_connected = bool(mods.get("smart_home", {}).get("enabled") and ha_tok_ok and ha_health != "auth_invalid")
        tg_ok = bool(mods.get("telegram", {}).get("enabled") and (secrets_dir / "telegram-bot-token").is_file())
        mail_ok = bool(
            mods.get("mail", {}).get("enabled")
            and (
                (secrets_dir / "eva-agentmail-api-key").is_file()
                or any(
                    s.get("service_kind") == "email" and s.get("has_credential")
                    for s in self._integration_hub().list_services()
                )
            )
        )
        pol_path = self._ha_voice_policy_path()
        pol_doc = _read_json_if_present(pol_path) if pol_path.is_file() else None
        policy_active = bool(isinstance(pol_doc, dict) and pol_doc.get("state") == "enabled")
        v_mod = mods.get("voice") or {}
        ha_url = str(mods.get("smart_home", {}).get("url") or "")
        eva_voice_url = str(v_mod.get("eva_voice_url") or "") or self._best_eva_lan_url_for_ha(
            ha_url, base_origin=base_origin
        )
        disc_sats = list(v_mod.get("discovered_satellites") or [])
        linked_devs = dict(v_mod.get("devices") or (pol_doc.get("devices") if isinstance(pol_doc, dict) else {}) or {})

        items: list[dict[str, Any]] = []
        for cat in MODULE_CATALOG:
            mid = cat.module_id
            m_cfg = mods.get(mid) or {}
            is_on = bool(m_cfg.get("enabled", False))
            if mid == "voice":
                if is_on and v_mod.get("ha_auto_configured"):
                    st_lbl = f"✓ Actief & Hey Eva gekoppeld ({len(disc_sats) or len(linked_devs)} speaker(s))"
                elif is_on and policy_active:
                    st_lbl = "✓ Aan · Spraakpoort actief op LAN"
                else:
                    st_lbl = "Uitgeschakeld"
            elif mid == "smart_home":
                if ha_health == "auth_invalid":
                    st_lbl = "⚠️ Sleutel verlopen (HTTP 401)"
                else:
                    st_lbl = "✓ Actief verbonden" if ha_connected else ("Aan · wacht op token" if is_on else "Uitgeschakeld")
            elif mid == "telegram":
                st_lbl = "✓ Actief gekoppeld" if tg_ok else ("Aan · wacht op QR-koppeling" if is_on else "Uitgeschakeld")
            elif mid == "mail":
                st_lbl = "✓ Actief gekoppeld" if mail_ok else ("Aan · wacht op postvak" if is_on else "Uitgeschakeld")
            else:
                st_lbl = "✓ Ingeschakeld" if is_on else "Uitgeschakeld"
            items.append(
                {
                    "id": mid,
                    "title": cat.title,
                    "summary": cat.summary,
                    "ram_hint": cat.ram_hint,
                    "enabled": is_on,
                    "status_label": st_lbl,
                }
            )

        return {
            "items": items,
            "ha_voice": {
                "enabled": bool(v_mod.get("enabled", False)),
                "policy_active": policy_active,
                "token_present": self._ha_voice_token_path().is_file(),
                "ha_connected": ha_connected,
                "eva_voice_url": eva_voice_url,
                "discovered_satellites": disc_sats,
                "linked_devices": linked_devs,
                "ha_auto_configured": bool(v_mod.get("ha_auto_configured", False)),
                "ha_entity_id": str(v_mod.get("ha_entity_id") or ""),
                "pipeline_synced": bool(v_mod.get("pipeline_synced", False)),
                "last_linked_at": v_mod.get("last_linked_at"),
                "wyoming_stt_port": int(getattr(self, "wyoming_stt_port", 0) or os.environ.get("EVA_WYOMING_STT_PORT", "10310")),
                "wyoming_endpoint": f"{urlsplit(eva_voice_url).hostname or '127.0.0.1'}:{int(getattr(self, 'wyoming_stt_port', 0) or os.environ.get('EVA_WYOMING_STT_PORT', '10310'))}",
                "zip_download_path": "/internal/v1/appliance/ha-voice/eva2_voice.zip",
            },
        }

    def connect_ha_hey_eva(
        self, payload: Mapping[str, Any], *, base_origin: str | None = None
    ) -> dict[str, Any]:
        """Enable 'Spraak & Huiskamerspeakers', discover HA Voice PE satellites, activate policy, and link HA."""
        state = self._load_state()
        was_voice_off = not bool(state["modules"]["voice"].get("enabled", False))
        state["modules"]["voice"]["enabled"] = True
        state["modules"]["voice"]["speaker_mode"] = "household_speakers"

        sh = state["modules"]["smart_home"]
        ha_tok_path = self._secrets_dir() / "home-assistant-token"
        ha_has_token = bool(sh.get("enabled") and ha_tok_path.is_file())
        ha_url = str(sh.get("url") or "").strip().rstrip("/")
        eva_voice_url = str(payload.get("eva_voice_url") or "").strip().rstrip("/") or self._best_eva_lan_url_for_ha(
            ha_url, base_origin=base_origin
        )
        state["modules"]["voice"]["eva_voice_url"] = eva_voice_url

        ha_health = (
            self._probe_ha_health_cached()
            if (ha_has_token and not payload.get("mock_satellites"))
            else ("ok" if ha_has_token else "unconfigured")
        )
        ha_connected = ha_has_token and ha_health != "auth_invalid"

        if not ha_connected:
            hv_early = self._provision_household_voice_files(state, enabled=True)
            self._save_state(state)
            env_path = self.runtime_root / "runtime.env"
            env_has_voice_pol = (
                "EVA_HOUSEHOLD_VOICE_POLICY_FILE=" in env_path.read_text(encoding="utf-8", errors="ignore")
                if env_path.is_file()
                else False
            )
            if not bool(payload.get("skip_core_restart", False)) and (was_voice_off or not env_has_voice_pol):
                self.apply_installation()
            else:
                if (
                    not bool(payload.get("skip_core_restart", False))
                    and not self.dry_run_apply
                    and (hv_early.get("policy_changed") or hv_early.get("research_policy_updated"))
                ):
                    self._run(["sudo", "-n", "systemctl", "restart", "eva2-local-core.service", "eva2-local-worker.service"])
                self._sync_household_head_settings()
            if ha_health == "auth_invalid":
                msg = (
                    f"Ik heb mijn 'Hey Eva' spraakpoort ({eva_voice_url}) en het eva2_voice-pakket meteen klaargezet! "
                    f"Alleen weigert Home Assistant op {ha_url or 'http://homeassistant.local:8123'} op dit moment het opgeslagen token (HTTP 401). "
                    "Plak een vers Long-Lived Access Token in het Home Assistant-herstelvak op je scherm — zodra die klopt, koppel ik je Hey Eva speakers direct automatisch!"
                )
            else:
                msg = (
                    "Ik heb de module 'Spraak & Huiskamerspeakers (Hey Eva)' alvast voor je aangezet! "
                    "Koppel eerst even Home Assistant met je token, dan koppel ik daarna direct automatisch je Hey Eva speakers."
                )
            return {
                "ok": True,
                "voice_was_off": was_voice_off,
                "ha_connected": False,
                "ha_reason": "ha_auth_invalid" if ha_health == "auth_invalid" else "ha_unconfigured",
                "ha_auto_configured": False,
                "discovered_satellites": [],
                "eva_voice_url": eva_voice_url,
                "detail": msg,
                "stage": self.living_stage_snapshot(base_origin=base_origin),
            }

        ha_token = ha_tok_path.read_text(encoding="utf-8").strip()
        satellites = (
            []
            if self.dry_run_apply and not payload.get("mock_satellites")
            else (
                list(payload["mock_satellites"])
                if isinstance(payload.get("mock_satellites"), list)
                else self.discover_ha_assist_satellites(ha_url=ha_url, ha_token=ha_token)
            )
        )
        req_sat_ids = payload.get("satellite_ids")
        if isinstance(req_sat_ids, list) and req_sat_ids:
            allowed = {str(x).strip().lower() for x in req_sat_ids}
            filtered = [s for s in satellites if s["satellite_id"] in allowed]
            if filtered:
                satellites = filtered

        if satellites:
            state["modules"]["voice"]["discovered_satellites"] = satellites
            state["modules"]["voice"]["devices"] = {
                s["satellite_id"]: s["device_id"] for s in satellites
            }

        hv_info = self._provision_household_voice_files(state, satellites, enabled=True)
        self._save_state(state)

        if not bool(payload.get("skip_core_restart", False)):
            self.apply_installation()
            if not self.dry_run_apply:
                deadline = time.monotonic() + 10.0
                while time.monotonic() < deadline:
                    if self._runtime_health().get("core_ready"):
                        break
                    time.sleep(0.35)

        sat_ids_list = [s["satellite_id"] for s in satellites]
        sat_names = [s["name"] for s in satellites]
        ha_cfg_res: dict[str, Any] = {
            "configured": False,
            "reason": "no_satellites" if not sat_ids_list else "dry_run",
            "entry_id": "",
            "entity_id": "",
            "pipeline_synced": False,
        }
        if sat_ids_list and (not self.dry_run_apply or bool(payload.get("allow_ha_http_in_test", False))):
            ha_cfg_res = self._auto_configure_ha_eva2_voice(
                ha_url=ha_url,
                ha_token=ha_token,
                eva_voice_url=eva_voice_url,
                voice_token=str(hv_info["token"]),
                satellite_ids=sat_ids_list,
            )

        state = self._load_state()
        state["modules"]["voice"]["enabled"] = True
        state["modules"]["voice"]["eva_voice_url"] = eva_voice_url
        state["modules"]["voice"]["ha_auto_configured"] = bool(ha_cfg_res.get("configured"))
        state["modules"]["voice"]["ha_entry_id"] = str(ha_cfg_res.get("entry_id") or "")
        state["modules"]["voice"]["ha_entity_id"] = str(ha_cfg_res.get("entity_id") or "")
        state["modules"]["voice"]["pipeline_synced"] = bool(ha_cfg_res.get("pipeline_synced"))
        state["modules"]["voice"]["last_linked_at"] = _utc_now_iso()
        self._save_state(state)
        self._sync_household_head_settings()

        mod_prefix = (
            "Ik zag dat de module 'Spraak & Huiskamerspeakers' nog uitstond, dus die heb ik meteen voor je aangezet! "
            if was_voice_off
            else ""
        )
        if not satellites:
            detail = (
                f"{mod_prefix}Mijn huiskamer-spraakpoort staat actief op {eva_voice_url}, "
                f"maar ik zie in Home Assistant ({ha_url}) op dit moment nog geen `assist_satellite.*` speakers (zoals Home Assistant Voice PE). "
                "Zodra je speaker online is in Home Assistant kun je met één klik koppelen."
            )
        elif ha_cfg_res.get("configured"):
            pl_txt = " en de Eva-spraakpipeline bijgewerkt" if ha_cfg_res.get("pipeline_synced") else ""
            detail = (
                f"{mod_prefix}'Hey Eva' in Home Assistant is direct gekoppeld op {eva_voice_url} "
                f"voor {', '.join(sat_names)} ({len(satellites)} speaker(s)){pl_txt}!"
            )
        else:
            detail = (
                f"{mod_prefix}Spraakpoort staat klaar op {eva_voice_url} voor {', '.join(sat_names)}! "
                "Plaats alleen nog eenmalig het `eva2_voice`-pakketje in Home Assistant `custom_components/` "
                "(te downloaden in het Koppelingen-paneel) en klik opnieuw op Koppelen."
            )

        return {
            "ok": True,
            "voice_was_off": was_voice_off,
            "ha_connected": True,
            "ha_auto_configured": bool(ha_cfg_res.get("configured")),
            "ha_reason": str(ha_cfg_res.get("reason") or ""),
            "ha_entity_id": str(ha_cfg_res.get("entity_id") or ""),
            "pipeline_synced": bool(ha_cfg_res.get("pipeline_synced")),
            "eva_voice_url": eva_voice_url,
            "voice_token": str(hv_info["token"]) if not ha_cfg_res.get("configured") else "",
            "discovered_satellites": satellites,
            "detail": detail,
            "stage": self.living_stage_snapshot(base_origin=base_origin),
        }

    def toggle_stage_module(
        self,
        module_id: str,
        payload: Mapping[str, Any],
        *,
        base_origin: str | None = None,
    ) -> dict[str, Any]:
        """Toggle any of the 6 `MODULE_CATALOG` modules live from Wizard, Stage, or AI tools."""
        clean_id = str(module_id or "").strip().lower()
        cat_by_id = {m.module_id: m for m in MODULE_CATALOG}
        if clean_id not in cat_by_id:
            raise ApplianceSetupError(f"onbekende module: {clean_id}", status_code=404)
        state = self._load_state()
        cur_on = bool(state["modules"][clean_id].get("enabled", False))
        new_on = bool(payload.get("enabled", not cur_on))
        title_nl = cat_by_id[clean_id].title

        change_id = self._record_living_undo(
            f"Module '{title_nl}' {'ingeschakeld' if new_on else 'uitgeschakeld'}"
        )

        # Turning ON 'voice' when Home Assistant is connected automatically links 'Hey Eva' too!
        if clean_id == "voice" and new_on:
            hv_out = self.connect_ha_hey_eva(payload, base_origin=base_origin)
            return {
                **hv_out,
                "module_id": clean_id,
                "enabled": True,
                "change_id": change_id,
            }

        save_payload = dict(payload)
        skip_restart = bool(save_payload.pop("skip_core_restart", False))
        self.save_module(clean_id, {**save_payload, "enabled": new_on})
        if skip_restart:
            self._sync_household_head_settings()
        else:
            self.apply_installation()
        detail = f"Module '{title_nl}' is {'ingeschakeld' if new_on else 'uitgeschakeld'}."
        return {
            "ok": True,
            "module_id": clean_id,
            "enabled": new_on,
            "change_id": change_id,
            "detail": detail,
            "stage": self.living_stage_snapshot(base_origin=base_origin),
        }

    def build_eva2_voice_component_zip(self) -> bytes:
        """Package `deploy/home-assistant/custom_components/eva2_voice` into an in-memory `.zip`."""
        import io
        import zipfile

        comp_dir = self.repo_root / "deploy" / "home-assistant" / "custom_components" / "eva2_voice"
        if not comp_dir.is_dir():
            comp_dir = Path(__file__).resolve().parents[3] / "deploy" / "home-assistant" / "custom_components" / "eva2_voice"
        if not comp_dir.is_dir():
            raise ApplianceSetupError("eva2_voice pakket niet gevonden in deploy/home-assistant", status_code=404)
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
            for file_path in sorted(comp_dir.rglob("*")):
                if not file_path.is_file() or "__pycache__" in file_path.parts or file_path.suffix == ".pyc":
                    continue
                rel = file_path.relative_to(comp_dir.parent.parent).as_posix()
                zf.write(file_path, arcname=rel)
        return buf.getvalue()

    def _effective_git_repo_dir(self) -> Path:
        if (self.repo_root / ".git").exists():
            return self.repo_root
        fallback = Path(__file__).resolve().parents[3]
        if (fallback / ".git").exists():
            return fallback
        return self.repo_root

    def check_appliance_update(self) -> dict[str, Any]:
        """Check local git revision against `origin/main` without modifying working files."""
        repo_dir = self._effective_git_repo_dir()
        if self.dry_run_apply and not (repo_dir / ".git").exists():
            return {
                "ok": True,
                "current_commit": "dev0000",
                "remote_commit": "dev0000",
                "update_available": False,
                "behind_count": 0,
                "commits": [],
                "checked_at": _utc_now_iso(),
            }
        git_bin = shutil.which("git") or "git"

        def _git(args: list[str], timeout_s: float = 6.0) -> tuple[int, str]:
            try:
                res = subprocess.run(  # noqa: S603
                    [git_bin, "-c", f"safe.directory={repo_dir}", "-C", str(repo_dir), *args],
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=timeout_s,
                )
                return res.returncode, (res.stdout or "").strip()
            except (OSError, subprocess.SubprocessError):
                return 1, ""

        _, cur_sha = _git(["rev-parse", "--short", "HEAD"], timeout_s=3.0)
        fetch_rc, _ = _git(["fetch", "origin", "main", "--quiet"], timeout_s=7.0)
        _, rem_sha = _git(["rev-parse", "--short", "origin/main"], timeout_s=3.0)
        behind = 0
        commits: list[str] = []
        if cur_sha and rem_sha and cur_sha != rem_sha:
            rc_cnt, cnt_txt = _git(["rev-list", "--count", "HEAD..origin/main"], timeout_s=3.0)
            if rc_cnt == 0 and cnt_txt.isdigit():
                behind = int(cnt_txt)
            if behind > 0:
                _, log_txt = _git(["log", "--oneline", "-n", "6", "HEAD..origin/main"], timeout_s=3.0)
                commits = [ln.strip() for ln in log_txt.splitlines() if ln.strip()]
        return {
            "ok": True,
            "current_commit": cur_sha or "onbekend",
            "remote_commit": rem_sha or cur_sha or "onbekend",
            "fetch_ok": fetch_rc == 0,
            "update_available": behind > 0,
            "behind_count": behind,
            "commits": commits,
            "checked_at": _utc_now_iso(),
        }

    def _active_work_summary_for_update(self) -> str | None:
        fg = getattr(self, "_active_foreground_work", None)
        if fg is not None and (time.monotonic() - fg[0]) < 45.0:
            return f"actieve spraak-/gespreksbeurt: '{fg[1][:70]}'"
        try:
            tl_path = self._model_providers_dir() / "task-ledger.json"
            if not tl_path.is_file() or tl_path.is_symlink():
                return None
            raw = json.loads(tl_path.read_text(encoding="utf-8"))
            now_epoch = time.time()
            for item in (raw.get("tasks") or []) if isinstance(raw, dict) else []:
                if not isinstance(item, dict) or item.get("status") != "running":
                    continue
                started = str(item.get("updated_at") or item.get("started_at") or "").strip()
                age_s = 0.0
                if started:
                    try:
                        age_s = max(0.0, now_epoch - datetime.fromisoformat(started.replace("Z", "+00:00")).timestamp())
                    except Exception:
                        age_s = 0.0
                elif isinstance(item.get("updated_epoch_ms"), (int, float)):
                    age_s = max(0.0, now_epoch - float(item["updated_epoch_ms"]) / 1000.0)
                if age_s < 180.0:
                    prompt = str(item.get("prompt") or "lopende opdracht").strip()[:70]
                    return f"lopende opdracht: '{prompt}'"
        except Exception:
            pass
        return None

    def apply_appliance_update(self, *, force: bool = False) -> dict[str, Any]:
        """Pull fast-forward updates from `origin/main`, gracefully drain active work, and restart services cleanly."""
        if self.dry_run_apply:
            return {
                "ok": True,
                "previous_commit": "dev0000",
                "new_commit": "dev0001",
                "updated": True,
                "restarting": False,
                "detail": "Simulatie: Eva is bijgewerkt naar de nieuwste versie.",
            }
        if not force:
            drain_deadline = time.monotonic() + 6.0
            while time.monotonic() < drain_deadline:
                fg = getattr(self, "_active_foreground_work", None)
                if fg is None or (time.monotonic() - fg[0]) >= 45.0:
                    break
                time.sleep(0.25)
            active_summary = self._active_work_summary_for_update()
            if active_summary is not None:
                return {
                    "ok": True,
                    "updated": False,
                    "restarting": False,
                    "deferred_active_work": True,
                    "force_available": True,
                    "active_summary": active_summary,
                    "detail": (
                        f"Eva is nu bezig met {active_summary}. "
                        "Wacht een paar seconden tot dit klaar is, of klik op 'Toch direct bijwerken'."
                    ),
                }
        repo_dir = self._effective_git_repo_dir()
        git_bin = shutil.which("git") or "git"

        def _git_rw(args: list[str], timeout_s: float = 18.0) -> subprocess.CompletedProcess[str]:
            return subprocess.run(  # noqa: S603
                [git_bin, "-c", f"safe.directory={repo_dir}", "-C", str(repo_dir), *args],
                capture_output=True,
                text=True,
                check=False,
                timeout=timeout_s,
            )

        prev_sha = (_git_rw(["rev-parse", "--short", "HEAD"], timeout_s=3.0).stdout or "").strip()
        helper_bin = Path("/usr/local/bin/update-eva")
        used_helper = False
        if os.name != "nt" and helper_bin.is_file():
            # IMPORTANT: pass `--skip-wizard-restart` WITHOUT trailing path first so existing `/etc/sudoers.d/eva2-appliance`
            # rules on all laptops allow passwordless execution immediately! (`update-eva` auto-detects `WorkingDirectory=` from systemd.)
            h_sha_before = hashlib.sha256(helper_bin.read_bytes()).hexdigest()
            h_res = subprocess.run(  # noqa: S603
                ["sudo", "-n", str(helper_bin), "--skip-wizard-restart"],
                capture_output=True,
                text=True,
                check=False,
                timeout=45.0,
            )
            if h_res.returncode == 0:
                used_helper = True
                h_sha_after = hashlib.sha256(helper_bin.read_bytes()).hexdigest() if helper_bin.is_file() else h_sha_before
                if h_sha_after != h_sha_before:
                    # Helper updated itself on disk from git; run the NEW helper once so new worker/env/.pth steps execute too!
                    subprocess.run(  # noqa: S603
                        ["sudo", "-n", str(helper_bin), "--skip-wizard-restart"],
                        capture_output=True,
                        text=True,
                        check=False,
                        timeout=45.0,
                    )

        if not used_helper:
            f_res = _git_rw(["fetch", "origin", "main"], timeout_s=15.0)
            if f_res.returncode != 0:
                raise ApplianceSetupError(
                    "Kon GitHub niet bereiken of schrijfrechten op de map ontbreken. "
                    "Gebruik eenmalig `Update-Eva.cmd` (Windows) of `sudo bash /opt/eva2/deploy/appliance/update-eva.sh` (Ubuntu)."
                )
            if not str(repo_dir).startswith("/mnt/"):
                _git_rw(["config", "core.autocrlf", "false"], timeout_s=5.0)
                _git_rw(["checkout", "-f", "-B", "main", "origin/main"], timeout_s=15.0)
                m_res = _git_rw(["reset", "--hard", "origin/main"], timeout_s=15.0)
            else:
                m_res = _git_rw(["merge", "--ff-only", "origin/main"], timeout_s=15.0)
            if m_res.returncode != 0:
                err_s = (m_res.stderr or m_res.stdout or "").strip()[:240]
                raise ApplianceSetupError(f"Kon update niet samenvoegen: {err_s}")

        # Always synchronize `.pth`, clear stale `.pyc`, update `runtime.env`, regenerate `mcp-gateway-catalog.json`,
        # and restart Gateway + Core + Worker + Owner BEFORE scheduling Wizard restart!
        if os.name != "nt":
            try:
                import sysconfig

                site_pkgs = Path(sysconfig.get_paths()["purelib"])
                if site_pkgs.is_dir() and (repo_dir / "src" / "eva").is_dir():
                    shutil.rmtree(site_pkgs / "eva", ignore_errors=True)
                    for dist_p in site_pkgs.glob("eva2_living_core-*.dist-info"):
                        shutil.rmtree(dist_p, ignore_errors=True)
                    (site_pkgs / "eva2_local.pth").write_text(f"{repo_dir / 'src'}\n{repo_dir}\n", encoding="utf-8")
                if not str(repo_dir).startswith("/mnt/"):
                    for pyc_dir in (repo_dir / "src").rglob("__pycache__"):
                        shutil.rmtree(pyc_dir, ignore_errors=True)
            except Exception:
                pass

            try:
                env_p = self.runtime_root / "runtime.env"
                if env_p.is_file():
                    os.chmod(env_p, 0o600)
                    kv: dict[str, str] = {}
                    for ln in env_p.read_text(encoding="utf-8").splitlines():
                        if "=" in ln and not ln.lstrip().startswith("#"):
                            k, v = ln.split("=", 1)
                            kv[k.strip()] = v.strip()
                    if kv:
                        mdl = kv.get("EVA_CONVERSATION_MODEL", "gpt-6.2-astra")
                        if mdl == "gpt-6.2-astra":
                            kv["EVA_CONVERSATION_CONTACT_MODEL"] = "gpt-6.2-sol"
                            kv["EVA_CONVERSATION_CONTACT_REASONING_EFFORT"] = "low"
                            if kv.get("EVA_CONVERSATION_REASONING_EFFORT") not in ("medium", "high"):
                                kv["EVA_CONVERSATION_REASONING_EFFORT"] = "medium"
                        elif mdl == "gpt-6-astra":
                            kv["EVA_CONVERSATION_CONTACT_MODEL"] = "gpt-6-sol"
                            kv["EVA_CONVERSATION_CONTACT_REASONING_EFFORT"] = "none"
                            if kv.get("EVA_CONVERSATION_REASONING_EFFORT") not in ("medium", "high"):
                                kv["EVA_CONVERSATION_REASONING_EFFORT"] = "medium"
                        if "EVA_DELEGATED_WORK_POLL_SECONDS" in kv:
                            kv["EVA_DELEGATED_WORK_POLL_SECONDS"] = "0.35"
                        atomic_write_private(env_p, ("\n".join(f"{k}={kv[k]}" for k in sorted(kv)) + "\n").encode("utf-8"))
            except Exception:
                pass

            sync_env = dict(os.environ)
            sync_env["PYTHONPATH"] = str(repo_dir / "src")
            subprocess.run(  # noqa: S603
                [
                    sys.executable,
                    "-c",
                    (
                        "from pathlib import Path; "
                        "from eva.contracts.canonical_json import canonical_json_bytes; "
                        "from eva.operations.appliance_mcp_gateway import build_appliance_gateway_catalog; "
                        "from eva.operations.installer_identity_storage import atomic_write_private; "
                        f"priv = Path({str(self.runtime_root / 'private')!r}); "
                        "priv.is_dir() and atomic_write_private(priv / 'mcp-gateway-catalog.json', canonical_json_bytes(build_appliance_gateway_catalog()))"
                    ),
                ],
                env=sync_env,
                capture_output=True,
                text=True,
                check=False,
                timeout=10.0,
            )
            self._ensure_runtime_contracts_synced()
            restarted_units, restarting = self._restart_eva_systemd_services(include_wizard=False)
        else:
            restarted_units, restarting = [], False

        new_sha = (_git_rw(["rev-parse", "--short", "HEAD"], timeout_s=3.0).stdout or "").strip() or prev_sha
        try:
            mp_dir = self.runtime_root / "work" / "model-providers"
            if mp_dir.is_dir() and new_sha:
                (mp_dir / "last-synced-commit.txt").write_text(new_sha + "\n", encoding="utf-8")
        except Exception:
            pass
        if os.name != "nt":
            restarting = self._schedule_wizard_self_restart()

        updated = prev_sha != new_sha
        detail = (
            f"Eva is bijgewerkt van {prev_sha} naar {new_sha} en herstart nu (~6 sec)!"
            if updated
            else f"Eva stond al op de nieuwste versie ({new_sha}); services worden fris herstart."
        )
        return {
            "ok": True,
            "previous_commit": prev_sha,
            "new_commit": new_sha,
            "updated": updated,
            "restarting": restarting,
            "restarted_services": restarted_units,
            "detail": detail,
        }

    def _restart_eva_systemd_services(self, *, include_wizard: bool = True) -> tuple[list[str], bool]:
        """Restart Eva's local systemd services cleanly on Linux/WSL without dropping user data."""
        if os.name == "nt":
            return [], False
        restarted: list[str] = []
        self._run(["sudo", "-n", "systemctl", "reset-failed", "eva2-local-core.service"])
        self._run(["sudo", "-n", "systemctl", "reset-failed", "eva2-local-worker.service"])
        for unit in (
            "eva2-local-core.service",
            "eva2-local-worker.service",
            "eva2-local-owner.service",
        ):
            res = self._run(["sudo", "-n", "systemctl", "restart", unit])
            if res.returncode == 0:
                restarted.append(unit)
        for opt_unit in (
            "eva2-local-model-lease.service",
            "eva2-local-hindsight-lease.service",
        ):
            if self._run(["systemctl", "is-active", "--quiet", opt_unit]).returncode == 0:
                res = self._run(["sudo", "-n", "systemctl", "restart", opt_unit])
                if res.returncode == 0:
                    restarted.append(opt_unit)
        wizard_restarting = self._schedule_wizard_self_restart() if include_wizard else False
        if wizard_restarting:
            restarted.append("eva2-appliance-wizard.service")
        return restarted, wizard_restarting

    def _schedule_wizard_self_restart(self) -> bool:
        """Close local audio/realtime handles and restart the appliance wizard after HTTP response flushes."""
        if os.name == "nt":
            return False
        try:
            self._realtime_hub.close_all()
        except Exception:
            pass
        try:
            self._wake_daemon.close()
        except Exception:
            pass
        try:
            subprocess.Popen(  # noqa: S603
                ["/bin/sh", "-c", "sleep 1.2 && sudo -n systemctl restart eva2-appliance-wizard.service >/dev/null 2>&1 || true"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            return True
        except OSError:
            return False

    def restart_appliance_services(self, *, force: bool = False) -> dict[str, Any]:
        """Gracefully restart Eva's runtime services (Gateway, Core, Worker, Telegram, Wizard) from UI."""
        if not force:
            drain_deadline = time.monotonic() + 4.0
            while time.monotonic() < drain_deadline:
                fg = getattr(self, "_active_foreground_work", None)
                if fg is None or (time.monotonic() - fg[0]) >= 45.0:
                    break
                time.sleep(0.25)
            active_summary = self._active_work_summary_for_update()
            if active_summary is not None:
                return {
                    "ok": True,
                    "restarting": False,
                    "deferred_active_work": True,
                    "force_available": True,
                    "active_summary": active_summary,
                    "detail": (
                        f"Eva is nu bezig met {active_summary}. "
                        "Wacht heel even tot dit klaar is, of kies 'Toch direct herstarten'."
                    ),
                }
        if self.dry_run_apply:
            return {
                "ok": True,
                "restarting": False,
                "restarted_services": [
                    "eva2-local-core.service",
                    "eva2-local-worker.service",
                    "eva2-appliance-wizard.service",
                ],
                "detail": "Simulatie: Eva-services zijn fris herstart.",
            }
        self._ensure_runtime_contracts_synced()
        restarted_units, restarting = self._restart_eva_systemd_services(include_wizard=True)
        return {
            "ok": True,
            "restarting": restarting,
            "restarted_services": restarted_units,
            "detail": (
                "Eva-services worden fris herstart (~6 sec); het scherm ververst daarna automatisch."
                if restarting or restarted_units
                else "Herstart aangevraagd; ververs het scherm om de nieuwste versie te laden."
            ),
        }

    def _schedule_deferred_apply(self, delay_s: float = 2.2) -> None:
        """Schedule `apply_installation()` slightly after an in-flight Core tool call finishes so Core doesn't self-kill."""
        if self.dry_run_apply:
            return
        with self._lock:
            if self._deferred_apply_timer is not None:
                try:
                    self._deferred_apply_timer.cancel()
                except Exception:
                    pass

            def _run_deferred() -> None:
                try:
                    self.apply_installation()
                except Exception:
                    pass

            tmr = threading.Timer(delay_s, _run_deferred)
            tmr.daemon = True
            self._deferred_apply_timer = tmr
            tmr.start()

    def handle_loopback_module_action(
        self, payload: Mapping[str, Any], *, auth_header: str | None = None
    ) -> dict[str, Any]:
        """Loopback endpoint authenticated by `mcp-gateway-token` so MCP Gateway / Living Core can manage modules & Hey Eva."""
        gw_tok_file = self._secrets_dir() / "mcp-gateway-token"
        if not gw_tok_file.is_file():
            st_init = self._load_state()
            ensure_gateway_runtime_files(
                runtime_root=self.runtime_root,
                tenant_id=st_init["ids"]["tenant_id"],
                installation_id=st_init["ids"]["installation_id"],
                owner_principal_id=st_init["ids"]["principal_id"],
            )
        expected = f"Bearer {gw_tok_file.read_text(encoding='utf-8').strip()}"
        supplied = str(auth_header or "").strip()
        if not hmac.compare_digest(supplied.encode("utf-8"), expected.encode("utf-8")):
            raise ApplianceSetupError("ongeldige loopback-autorisatie", status_code=401)

        op = str(payload.get("operation") or "status").strip().lower()
        state = self._load_state()
        if op in {"status", "list", "overzicht"}:
            snap = self.build_modules_catalog_snapshot(state)
            return {
                "ok": True,
                "modules": snap["items"],
                "ha_voice": snap["ha_voice"],
                "summary_nl": "Actueel overzicht van Eva's 6 modules en Home Assistant Hey Eva koppeling.",
            }
        if op in {"connect_ha_hey_eva", "link_hey_eva", "koppel_hey_eva", "hey_eva"}:
            res = self.connect_ha_hey_eva({**dict(payload), "skip_core_restart": True})
            self._schedule_deferred_apply(2.2)
            res.pop("stage", None)
            res.pop("voice_token", None)
            res["summary_nl"] = res.get("detail", "")
            return res
        if op in {"enable_module", "disable_module", "toggle_module", "zet_aan", "zet_uit"}:
            mod_raw = str(payload.get("module_id") or payload.get("module") or "").strip().lower()
            aliases = {
                "spraak": "voice",
                "hey_eva": "voice",
                "huiskamerspeakers": "voice",
                "speakers": "voice",
                "home_assistant": "smart_home",
                "slim_huis": "smart_home",
                "schermen": "holostage",
                "podium": "holostage",
                "werk": "digital_work",
                "browser": "digital_work",
                "zelfstandig_werk": "digital_work",
                "email": "mail",
                "e-mail": "mail",
            }
            mod_id = aliases.get(mod_raw, mod_raw)
            want_on = (
                False
                if op in {"disable_module", "zet_uit"}
                else (True if op in {"enable_module", "zet_aan"} else bool(payload.get("enabled", True)))
            )
            res = self.toggle_stage_module(mod_id, {"enabled": want_on, "skip_core_restart": True})
            self._schedule_deferred_apply(2.2)
            res.pop("stage", None)
            res.pop("voice_token", None)
            res["summary_nl"] = res.get("detail", "")
            return res
        if op == "reload_after_self_update":
            ensure_gateway_runtime_files(
                runtime_root=self.runtime_root,
                tenant_id=state["ids"]["tenant_id"],
                installation_id=state["ids"]["installation_id"],
                owner_principal_id=state["ids"]["principal_id"],
            )
            if self.repo_root.is_dir():
                sync_env = dict(os.environ)
                sync_env["PYTHONPATH"] = str(self.repo_root / "src")
                subprocess.run(  # noqa: S603
                    [
                        sys.executable,
                        "-c",
                        (
                            "from pathlib import Path; "
                            "from eva.contracts.canonical_json import canonical_json_bytes; "
                            "from eva.operations.appliance_mcp_gateway import build_appliance_gateway_catalog; "
                            "from eva.operations.installer_identity_storage import atomic_write_private; "
                            f"priv = Path({str(self.runtime_root / 'private')!r}); "
                            "priv.is_dir() and atomic_write_private(priv / 'mcp-gateway-catalog.json', canonical_json_bytes(build_appliance_gateway_catalog()))"
                        ),
                    ],
                    env=sync_env,
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=10.0,
                )
            self._schedule_deferred_apply(2.0)
            if not self.dry_run_apply and os.name != "nt":
                try:
                    subprocess.Popen(  # noqa: S603
                        ["/bin/sh", "-c", "sleep 4.5 && sudo -n systemctl restart eva2-appliance-wizard.service >/dev/null 2>&1 || true"],
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        start_new_session=True,
                    )
                except OSError:
                    pass
            return {
                "ok": True,
                "summary_nl": "MCP-catalogus vers opgebouwd uit broncode; achtergrond-herstart van alle Eva-services staat ingepland.",
            }
        if op == "modify_eva_setting":
            kind = str(payload.get("kind") or "").strip().lower()
            val = str(payload.get("value") or "").strip()
            if kind == "voice" and val:
                self.save_realtime_voice({"voice": val, "model": str(payload.get("model") or "gpt-realtime-2.1")})
                return {"ok": True, "summary_nl": f"Eva's stemprofiel bijgewerkt naar '{val}'."}
            if kind == "character_preset" and val:
                char = self._load_character()
                self.save_character({"preset_id": val, "display_name": char.get("display_name", "Eva"), "custom_rules": char.get("custom_rules", "")})
                self._sync_household_head_settings()
                return {"ok": True, "summary_nl": f"Eva's karakterprofiel bijgewerkt naar '{val}'."}
            if kind == "add_rule" and val:
                self._sync_household_head_settings(extra_rules=[val])
                return {"ok": True, "summary_nl": f"Nieuwe huisafspraak toegevoegd: {val}"}
            return {"ok": False, "summary_nl": f"Onbekende instelling '{kind}'."}
        raise ApplianceSetupError(f"onbekende module-actie: {op}", status_code=400)

    def record_wyoming_speaker_binding(
        self, transcript: str, speaker_match: Mapping[str, Any] | None
    ) -> None:
        """Bind a freshly recognized Voice PE speaker to the utterance transcript for the immediate `eva2_voice` turn."""
        if not isinstance(speaker_match, Mapping):
            return
        status = str(speaker_match.get("status") or "")
        if status not in {"household_voice_candidate", "unknown_voice"}:
            return
        norm_t = self._normalize_utterance_for_dedup(transcript)
        now_m = time.monotonic()
        bindings: list[dict[str, Any]] = getattr(self, "_wyoming_speaker_bindings", None)
        if bindings is None:
            bindings = []
            self._wyoming_speaker_bindings = bindings
        with self._lock:
            bindings[:] = [b for b in bindings if (now_m - float(b.get("at_m", 0.0))) < 12.0]
            bindings.append(
                {
                    "norm_text": norm_t,
                    "at_m": now_m,
                    "speaker_match": dict(speaker_match),
                }
            )
            if len(bindings) > 12:
                del bindings[:-12]

    def _consume_wyoming_speaker_binding(self, text: str) -> dict[str, Any] | None:
        """Consume a fresh (<10s) Voice PE speaker binding matching `text` (or sole <5s Voice PE utterance)."""
        norm_q = self._normalize_utterance_for_dedup(text)
        now_m = time.monotonic()
        bindings: list[dict[str, Any]] = getattr(self, "_wyoming_speaker_bindings", None)
        if not bindings:
            return None
        with self._lock:
            bindings[:] = [b for b in bindings if (now_m - float(b.get("at_m", 0.0))) < 10.0]
            if not bindings:
                return None
            matched_idx: int | None = None
            for idx in range(len(bindings) - 1, -1, -1):
                b_norm = str(bindings[idx].get("norm_text") or "")
                if norm_q and b_norm and (b_norm == norm_q or self._utterances_overlap(b_norm, norm_q)):
                    matched_idx = idx
                    break
            if matched_idx is None:
                return None
            chosen = bindings.pop(matched_idx)
            sp = chosen.get("speaker_match")
            return dict(sp) if isinstance(sp, dict) else None

    def _transcribe_openai_wav(self, pcm16_16k_mono: bytes, *, language: str = "nl") -> str | None:
        """Fast cloud transcription via OpenAI `gpt-4o-mini-transcribe` when an OpenAI API key is present."""
        import io
        import wave

        api_key = self._find_realtime_api_key("openai") or ""
        if not api_key or not pcm16_16k_mono:
            return None
        wav_io = io.BytesIO()
        with wave.open(wav_io, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(16000)
            wf.writeframes(pcm16_16k_mono)
        wav_bytes = wav_io.getvalue()
        boundary = "----EvaWyomingBoundary" + secrets.token_hex(8)
        lang_short = (language or "nl").split("-", 1)[0].split("_", 1)[0].lower() or "nl"
        parts = [
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"model\"\r\n\r\ngpt-4o-mini-transcribe\r\n".encode("utf-8"),
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"language\"\r\n\r\n{lang_short}\r\n".encode("utf-8"),
            (
                f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"voicepe.wav\"\r\n"
                "Content-Type: audio/wav\r\n\r\n"
            ).encode("utf-8")
            + wav_bytes
            + f"\r\n--{boundary}--\r\n".encode("utf-8"),
        ]
        body_mp = b"".join(parts)
        conn = http.client.HTTPSConnection("api.openai.com", timeout=8.0)
        try:
            conn.request(
                "POST",
                "/v1/audio/transcriptions",
                body=body_mp,
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "Content-Type": f"multipart/form-data; boundary={boundary}",
                },
            )
            resp = conn.getresponse()
            raw = resp.read(65_536)
            if resp.status == 200:
                doc = json.loads(raw.decode("utf-8", errors="replace"))
                txt = str(doc.get("text") or "").strip()
                if txt:
                    return txt
        except Exception:
            pass
        finally:
            conn.close()
        return None

    def transcribe_voice_pe_pcm16(
        self,
        pcm_bytes: bytes,
        *,
        sample_rate: int = 16000,
        width: int = 2,
        channels: int = 1,
        language: str = "nl",
    ) -> dict[str, Any]:
        """Run both biometric speaker recognition and Dutch STT on raw Voice PE audio via Wyoming."""
        from eva.operations.wyoming_voice_pe import (
            normalize_pcm_to_16k_mono_s16le,
            query_upstream_wyoming_asr,
        )

        pcm16 = normalize_pcm_to_16k_mono_s16le(
            pcm_bytes, sample_rate=sample_rate, width=width, channels=channels
        )
        if len(pcm16) < 3200:
            return {"ok": True, "text": "", "speaker_match": None}

        pcm_b64 = base64.b64encode(pcm16).decode("ascii")
        speaker_match: dict[str, Any] | None = None
        try:
            vc = self.check_living_voice({"audio_pcm_b64": pcm_b64})
            if isinstance(vc.get("match"), dict):
                speaker_match = dict(vc["match"])
        except Exception:
            speaker_match = None

        transcript = ""
        # 1. OpenAI `gpt-4o-mini-transcribe` if an OpenAI key is stored
        oai_txt = self._transcribe_openai_wav(pcm16, language=language)
        if oai_txt:
            transcript = oai_txt

        # 2. Upstream LAN Wyoming Whisper (e.g. Home Assistant OS Faster-Whisper add-on on `:10300`)
        if not transcript:
            up_env = os.environ.get("EVA_UPSTREAM_WYOMING_STT", "").strip()
            up_candidates: list[tuple[str, int]] = []
            if up_env and ":" in up_env:
                h_p, p_s = up_env.rsplit(":", 1)
                if p_s.isdigit():
                    up_candidates.append((h_p.strip(), int(p_s)))
            try:
                state = self._load_state()
                ha_u = str(state["modules"]["smart_home"].get("url") or "").strip()
                ha_host = urlsplit(ha_u).hostname or ""
                my_port = int(getattr(self, "wyoming_stt_port", 0) or os.environ.get("EVA_WYOMING_STT_PORT", "10310"))
                local_ips = {"127.0.0.1", "localhost", *_detect_lan_ipv4s()}
                if ha_host and not (ha_host in local_ips and my_port == 10300):
                    up_candidates.append((ha_host, 10300))
            except Exception:
                pass
            for up_h, up_p in up_candidates:
                w_txt = query_upstream_wyoming_asr(up_h, up_p, pcm16, language=language)
                if w_txt:
                    transcript = w_txt
                    break

        # 3. 100% Local Offline Dutch Vosk STT (`0` cloud dependencies)
        if not transcript:
            try:
                vosk_res = self._wake_daemon.transcribe_pcm16_b64(pcm_b64)
                transcript = str(vosk_res.get("transcript") or "").strip()
            except Exception:
                transcript = ""

        if speaker_match is not None:
            self.record_wyoming_speaker_binding(transcript, speaker_match)
        return {
            "ok": True,
            "text": transcript,
            "speaker_match": speaker_match,
        }

    def open_ha_voice_stream(
        self,
        *,
        method: str,
        subpath: str,
        query: str,
        headers: Mapping[str, str],
        body: bytes,
    ) -> tuple[int, dict[str, str], bytes | Iterator[bytes]]:
        """LAN-to-Core transport proxy for `/internal/v1/ha-voice/*` (`eva2_voice` NativeVoiceService)."""
        clean_sub = subpath.lstrip("/")
        allowed_exact = {"turns", "capabilities", "session/ready", "session/respond"}
        is_turn_sub = clean_sub.startswith("turns/") and (
            clean_sub.endswith("/interrupt") or clean_sub.endswith("/playback")
        )
        if clean_sub not in allowed_exact and not is_turn_sub:
            raise ApplianceSetupError("onbekend ha-voice pad", status_code=404)

        # Enrich `POST /internal/v1/ha-voice/turns` with the Voice PE speaker bound moments ago via Wyoming STT!
        if method.upper() == "POST" and clean_sub == "turns" and body:
            try:
                turn_doc = json.loads(body.decode("utf-8"))
                if isinstance(turn_doc, dict) and isinstance(turn_doc.get("text"), str) and turn_doc["text"].strip():
                    sp_vpe = self._consume_wyoming_speaker_binding(turn_doc["text"])
                    if isinstance(sp_vpe, dict):
                        raw_t = turn_doc["text"]
                        if sp_vpe.get("status") == "household_voice_candidate":
                            sp_nm = re.sub(r"[^\w\s-]", "", str(sp_vpe.get("display_name") or "")).strip()[:40]
                            sp_pct = int(sp_vpe.get("similarity_pct") or 0)
                            if sp_nm:
                                turn_doc["text"] = (
                                    f"[Stemherkenning Voice PE: de huidige spreker is {sp_nm} ({sp_pct}% stemmatch)] "
                                    f"{raw_t}"
                                )[:16384]
                                body = json.dumps(turn_doc, ensure_ascii=False).encode("utf-8")
                        elif sp_vpe.get("status") == "unknown_voice":
                            turn_doc["text"] = (
                                f"[Stemherkenning Voice PE: onbekende stem — scherm privézaken van het gezin af] "
                                f"{raw_t}"
                            )[:16384]
                            body = json.dumps(turn_doc, ensure_ascii=False).encode("utf-8")
            except Exception:
                pass

        parsed = urlsplit(self.core_base_url)
        up_host = parsed.hostname or "127.0.0.1"
        up_port = parsed.port or 44710
        conn_cls = http.client.HTTPSConnection if parsed.scheme == "https" else http.client.HTTPConnection

        lower_in = {k.lower(): v for k, v in headers.items()}
        up_headers: dict[str, str] = {"Connection": "close"}
        for pass_hdr in ("authorization", "accept", "content-type"):
            if pass_hdr in lower_in and lower_in[pass_hdr]:
                up_headers[pass_hdr.title()] = lower_in[pass_hdr]

        target_path = f"/internal/v1/ha-voice/{clean_sub}"
        if query:
            target_path = f"{target_path}?{query}"

        conn = conn_cls(up_host, port=up_port, timeout=45.0)
        try:
            conn.request(
                method.upper(),
                target_path,
                body=body if body else None,
                headers=up_headers,
            )
            resp = conn.getresponse()
            resp_headers: dict[str, str] = {
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
            }
            content_type = ""
            for hk, hv in resp.getheaders():
                lk = hk.lower()
                if lk == "content-type":
                    content_type = hv.lower()
                    resp_headers["Content-Type"] = hv
                elif lk in {"x-eva-input-receipt", "x-accel-buffering"}:
                    resp_headers[hk] = hv

            if "application/x-ndjson" in content_type and method.upper() != "HEAD":

                def _iter_ndjson() -> Iterator[bytes]:
                    try:
                        while True:
                            line = resp.readline(65_536)
                            if not line:
                                break
                            yield line
                    finally:
                        conn.close()

                return resp.status, resp_headers, _iter_ndjson()

            raw_out = resp.read(262_144)
            conn.close()
            return resp.status, resp_headers, raw_out
        except (OSError, ssl.SSLError, http.client.HTTPException) as exc:
            conn.close()
            raise ApplianceSetupError(
                "Eva's spraakkern is nog even bezig met herstarten", status_code=503
            ) from exc

    def connect_universal_service(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """Store credentials in AES-256-GCM PreLlmCredentialVault, live-probe, and update Eva's awareness."""
        hub = self._integration_hub()
        service_kind = str(payload.get("service_kind") or "rest_api")
        base_url = str(payload.get("base_url") or "")
        auth_mode = str(payload.get("auth_mode") or "api_key")
        username = str(payload.get("username") or "")
        secret = str(payload.get("secret") or "")
        verify_tls = bool(payload.get("verify_tls", False))
        run_probe = not (self.dry_run_apply or bool(payload.get("skip_probe", False)))
        try:
            res = hub.save_and_verify_service(
                service_id=str(payload.get("service_id") or ""),
                title=str(payload.get("title") or ""),
                service_kind=service_kind,
                base_url=base_url,
                auth_mode=auth_mode,
                username=username,
                secret=secret,
                smtp_url=str(payload.get("smtp_url") or ""),
                header_name=str(payload.get("header_name") or ""),
                verify_tls=verify_tls,
                run_probe=run_probe,
            )
        except (ValueError, PermissionError, RuntimeError) as exc:
            raise ApplianceSetupError(str(exc)) from exc

        detail = str(res["summary_nl"])
        if bool(payload.get("also_connect_unifi_pair", False)) and service_kind in {
            "unifi_network",
            "unifi_protect",
        }:
            sibling_kind = "unifi_protect" if service_kind == "unifi_network" else "unifi_network"
            sibling_title = (
                "UniFi Protect Camera's & Deurbel"
                if sibling_kind == "unifi_protect"
                else "UniFi Netwerk & Wi-Fi"
            )
            try:
                sib_res = hub.save_and_verify_service(
                    service_id=sibling_kind,
                    title=sibling_title,
                    service_kind=sibling_kind,
                    base_url=base_url,
                    auth_mode=auth_mode,
                    username=username,
                    secret=secret,
                    verify_tls=verify_tls,
                    run_probe=run_probe,
                )
                detail = f"{detail} Ook direct geactiveerd: {sib_res['summary_nl']}"
            except Exception:
                pass

        hub.clear_pending_connection()
        self._sync_household_head_settings()
        return {
            "ok": True,
            "service_id": res["service_id"],
            "detail": detail,
            "stage": self.living_stage_snapshot(),
        }

    def remove_universal_service(self, service_id: str) -> dict[str, Any]:
        res = self._integration_hub().remove_service(service_id)
        self._sync_household_head_settings()
        return {**res, "stage": self.living_stage_snapshot()}

    def delete_custom_capability(self, capability_id: str) -> dict[str, Any]:
        res = self._integration_hub().handle_capability_tool(
            {
                "action": "delete",
                "capability_id": capability_id,
                "title": "",
                "description": "",
                "service_id": "",
                "python_code": "",
                "params_json": "{}",
            }
        )
        self._sync_household_head_settings()
        return {**res, "stage": self.living_stage_snapshot()}

    def save_knowledge_bank_entry(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        titel = str(payload.get("title") or payload.get("titel") or "").strip()
        inhoud = str(payload.get("content") or payload.get("inhoud") or "").strip()
        categorie = str(payload.get("category") or payload.get("categorie") or "huisinfo").strip()
        if not titel or not inhoud:
            raise ApplianceSetupError("vul een titel én de exacte naslagtekst in")
        res = self._integration_hub().handle_knowledge_bank_tool(
            {
                "action": "opslaan",
                "titel": titel,
                "inhoud_of_zoekterm": inhoud,
                "categorie": categorie,
            }
        )
        if not res.get("ok"):
            raise ApplianceSetupError(str(res.get("message_nl") or "kon item niet opslaan"))
        return {**res, "stage": self.living_stage_snapshot()}

    def delete_knowledge_bank_entry(self, item_id: str) -> dict[str, Any]:
        res = self._integration_hub().handle_knowledge_bank_tool(
            {
                "action": "verwijder",
                "titel": item_id,
                "inhoud_of_zoekterm": "",
                "categorie": "overig",
            }
        )
        return {**res, "stage": self.living_stage_snapshot()}

    @staticmethod
    def _normalize_utterance_for_dedup(text: str) -> str:
        return re.sub(r"[^a-z0-9à-öø-ÿ]+", " ", (text or "").lower()).strip()

    @classmethod
    def _utterances_overlap(cls, a: str, b: str) -> bool:
        na = cls._normalize_utterance_for_dedup(a)
        nb = cls._normalize_utterance_for_dedup(b)
        if not na or not nb:
            return False
        if na == nb:
            return True
        shorter, longer = (na, nb) if len(na) <= len(nb) else (nb, na)
        if len(shorter) >= 14 and len(shorter) >= int(len(longer) * 0.58):
            if longer.startswith(shorter) or longer.endswith(shorter) or shorter in longer:
                return True
        return False

    def handle_living_turn(
        self, payload: Mapping[str, Any], *, base_origin: str | None = None
    ) -> dict[str, Any]:
        """Process a natural spoken or typed living turn with in-flight & live-voice deduplication."""
        raw_text = str(payload.get("text") or payload.get("message") or "").strip()
        self._record_active_voice_client(payload.get("client_id"))
        clicked_preset = str(payload.get("preset_id") or "").strip()
        audio_pcm_b64 = str(payload.get("audio_pcm_b64") or "").strip()
        complete_awakening = bool(payload.get("complete_awakening", False))
        turn_channel = str(payload.get("channel") or "💬 Gesprek")
        is_voice_channel = any(k in turn_channel.lower() for k in ("live", "spraak", "voice"))

        norm_u = self._normalize_utterance_for_dedup(raw_text)
        can_dedup = bool(
            len(norm_u) >= 8
            and not clicked_preset
            and not complete_awakening
            and not audio_pcm_b64
            and not raw_text.lstrip().startswith("/")
        )
        if not can_dedup:
            return self._handle_living_turn_inner(payload, base_origin=base_origin)

        dedup_lock = getattr(self, "_turn_dedup_lock", None)
        if dedup_lock is None:
            dedup_lock = threading.Lock()
            self._turn_dedup_lock = dedup_lock
        inflight_list: list[dict[str, Any]] = getattr(self, "_inflight_turn_entries", None)
        if inflight_list is None:
            inflight_list = []
            self._inflight_turn_entries = inflight_list
        recent_done: list[tuple[float, str, dict[str, Any]]] = getattr(self, "_recent_completed_turns", None)
        if recent_done is None:
            recent_done = []
            self._recent_completed_turns = recent_done

        now_m = time.monotonic()
        wait_entry: dict[str, Any] | None = None
        my_entry: dict[str, Any] | None = None
        with dedup_lock:
            inflight_list[:] = [
                e for e in inflight_list if not e["event"].is_set() and (now_m - float(e["started_m"])) < 120.0
            ]
            recent_done[:] = [item for item in recent_done if (now_m - item[0]) < 20.0]
            for e in inflight_list:
                if self._utterances_overlap(str(e["raw"]), raw_text):
                    wait_entry = e
                    break
            if wait_entry is None and is_voice_channel:
                for done_m, prev_raw, prev_res in reversed(recent_done):
                    if (now_m - done_m) < 14.0 and self._utterances_overlap(prev_raw, raw_text):
                        out_cached = dict(prev_res)
                        out_cached["coalesced_duplicate"] = True
                        return out_cached
            if wait_entry is None:
                my_entry = {
                    "raw": raw_text,
                    "started_m": now_m,
                    "event": threading.Event(),
                    "result": None,
                }
                inflight_list.append(my_entry)

        if wait_entry is not None:
            wait_entry["event"].wait(timeout=75.0)
            res_shared = wait_entry.get("result")
            if isinstance(res_shared, dict):
                out_shared = dict(res_shared)
                out_shared["coalesced_duplicate"] = True
                return out_shared

        try:
            res_live = self._handle_living_turn_inner(payload, base_origin=base_origin)
            if my_entry is not None:
                my_entry["result"] = res_live
            if res_live.get("ok"):
                with dedup_lock:
                    recent_done.append((time.monotonic(), raw_text, dict(res_live)))
                    if len(recent_done) > 16:
                        del recent_done[:-16]
            return res_live
        finally:
            if my_entry is not None:
                my_entry["event"].set()
                with dedup_lock:
                    if my_entry in inflight_list:
                        inflight_list.remove(my_entry)

    def _handle_living_turn_inner(
        self, payload: Mapping[str, Any], *, base_origin: str | None = None
    ) -> dict[str, Any]:
        """Process a natural spoken or typed living turn, apply immediate reversible preferences, and reply."""
        raw_text = str(payload.get("text") or payload.get("message") or "").strip()
        self._record_active_voice_client(payload.get("client_id"))
        clicked_preset = str(payload.get("preset_id") or "").strip()
        audio_pcm_b64 = str(payload.get("audio_pcm_b64") or "").strip()
        complete_awakening = bool(payload.get("complete_awakening", False))
        explicit_enroll = bool(payload.get("enroll_voice", False))
        skip_task_ledger = bool(payload.get("_skip_task_ledger", False))
        turn_channel = str(payload.get("channel") or "💬 Gesprek")

        if len(raw_text) > 2400:
            raise ApplianceSetupError("bericht mag maximaal 2400 tekens bevatten")
        if not raw_text and not clicked_preset and not complete_awakening:
            raise ApplianceSetupError("zeg of typ iets tegen Eva, of kies een karakterbol")

        turn_task_id = ""
        if not skip_task_ledger and self._should_log_as_task(raw_text):
            turn_task_id = self._integration_hub().start_task_entry(
                prompt=raw_text,
                channel=turn_channel,
            )

        # 0. Pre-LLM AES-256-GCM Vault interception (/kluis <id> <geheim> NEVER touches LLM or logs!)
        if raw_text and re.match(r"^/(?:kluis|wachtwoord)(?:\s|$)", raw_text.strip(), flags=re.IGNORECASE):
            parts_kl = raw_text.strip().split(maxsplit=2)
            if len(parts_kl) < 3:
                return {
                    "ok": True,
                    "reply_text": (
                        "Gebruik het beveiligde Koppelingen & Kluis-venster rechts op je scherm, "
                        "of typ `/kluis <dienst-id> <wachtwoord-of-sleutel>`."
                    ),
                    "applied_changes": [],
                    "conjure_panel": "integrations",
                    "voice_enrolled": False,
                    "speaker_match": None,
                    "stage": self.living_stage_snapshot(base_origin=base_origin),
                }
            dev_ref = re.sub(r"[^a-z0-9_-]+", "_", parts_kl[1].strip().lower()).strip("_-")
            secret_val = parts_kl[2]
            hub_kl = self._integration_hub()
            pend_kl = hub_kl.get_pending_connection()
            try:
                if pend_kl and pend_kl.get("service_id") == dev_ref and pend_kl.get("default_url"):
                    user_kl, sec_kl = ("", secret_val)
                    if ":" in secret_val and pend_kl.get("auth_mode") in {"basic_auth", "imap_password"}:
                        user_kl, sec_kl = secret_val.split(":", 1)
                    hub_kl.save_and_verify_service(
                        service_id=dev_ref,
                        title=str(pend_kl.get("title") or dev_ref),
                        service_kind=str(pend_kl.get("service_kind") or "rest_api"),
                        base_url=str(pend_kl.get("default_url") or ""),
                        auth_mode=str(pend_kl.get("auth_mode") or "api_key"),
                        username=user_kl,
                        secret=sec_kl,
                        run_probe=not self.dry_run_apply,
                    )
                else:
                    hub_kl.vault.store_secret(device_id=dev_ref, secret_value=secret_val)
                    hub_kl.clear_pending_connection(dev_ref)
            except Exception as exc:
                raise ApplianceSetupError(f"Kon geheim niet in kluis opslaan: {exc}") from exc
            self._sync_household_head_settings()
            return {
                "ok": True,
                "reply_text": (
                    f"Veilig AES-256 versleuteld opgeslagen in mijn kluis voor '{dev_ref}' — "
                    "volledig buiten het taalmodel en het gesprekslogboek om!"
                ),
                "applied_changes": [
                    {
                        "change_id": "",
                        "kind": "vault_secret",
                        "title": "🔐 Versleuteld opgeslagen in Kluis",
                        "summary": f"Geheime sleutel gekoppeld aan '{dev_ref}'",
                        "undoable": False,
                    }
                ],
                "conjure_panel": None,
                "voice_enrolled": False,
                "speaker_match": None,
                "stage": self.living_stage_snapshot(base_origin=base_origin),
            }

        state = self._load_state()
        char = self._load_character()

        # Instant FastPath short-circuit BEFORE 2-3x slow living_stage_snapshot() probes (#66)
        fast_guest = bool(state.get("guest_mode_active", False))
        model_selects_home_action = bool(payload.get("_voice_fast_only", False))
        if (
            raw_text
            and len(raw_text) <= 280
            and not audio_pcm_b64
            and not explicit_enroll
            and not clicked_preset
            and not complete_awakening
            and not fast_guest
            and not raw_text.lstrip().startswith("/")
        ):
            passed_spk = payload.get("speaker_match") if isinstance(payload.get("speaker_match"), Mapping) else None
            unknown_passed = bool(passed_spk and passed_spk.get("matched") is False and passed_spk.get("enrolled_count", 0) > 0)
            unknown_passed = unknown_passed or bool(passed_spk and passed_spk.get("status") == "unknown_voice")
            if not unknown_passed:
                owner_nm_fast = str(
                    (passed_spk.get("display_name") if passed_spk and passed_spk.get("matched") else None)
                    or (state.get("profile") or {}).get("owner_name")
                    or "Jaap"
                )
                fast_early = self._fastpath.try_fast_conversational_turn(
                    raw_text,
                    owner_name=owner_nm_fast,
                    guest_mode=fast_guest or unknown_passed,
                    allow_home_assistant=not model_selects_home_action,
                )
                if fast_early is not None and fast_early.get("reply_text"):
                    early_reply = str(fast_early["reply_text"])
                    early_changes = list(fast_early.get("applied_changes") or [])
                    if turn_task_id:
                        self._integration_hub().finish_task_entry(
                            turn_task_id,
                            status="completed",
                            outcome=early_reply[:240],
                            fastpath_kind=str(fast_early.get("fastpath_kind") or "snelpad"),
                        )
                    if not (fast_guest or unknown_passed):
                        self.record_stage_recent_turn(
                            {"channel": turn_channel, "user_text": raw_text, "eva_reply": early_reply}
                        )
                    out_early: dict[str, Any] = {
                        "ok": True,
                        "reply_text": early_reply,
                        "fastpath_kind": str(fast_early.get("fastpath_kind") or "snelpad"),
                        "applied_changes": early_changes,
                        "conjure_panel": None,
                        "open_spatial_tab": fast_early.get("open_spatial_tab"),
                        "navigate_url": fast_early.get("navigate_url"),
                        "voice_enrolled": False,
                        "speaker_match": passed_spk,
                    }
                    if not bool(payload.get("_voice_fast_only", False)):
                        out_early["stage"] = self.living_stage_snapshot(base_origin=base_origin)
                    return out_early

        pre_snap = self.living_stage_snapshot(base_origin=base_origin)
        owner_member = next(
            (
                m
                for m in (pre_snap["household"].get("members") or [])
                if isinstance(m, dict) and m.get("role") == "gezinshoofd"
            ),
            {"member_id": "owner-jaap", "voice_enrolled": False},
        )
        owner_id = str(owner_member.get("member_id") or "owner-jaap")
        owner_already_enrolled = bool(owner_member.get("voice_enrolled", False))

        awk_preview = (
            parse_awakening_utterance(
                raw_text,
                current_owner=str(state["profile"].get("owner_name", "Jaap")),
                current_eva_name=str(char.get("display_name", "Eva")),
            )
            if raw_text
            else {"owner_name": None}
        )

        voice_res: dict[str, Any] | None = None
        speaker_match: dict[str, Any] | None = None
        if audio_pcm_b64:
            if explicit_enroll or (not owner_already_enrolled and awk_preview.get("owner_name")):
                voice_res = self._enroll_member_pcm_if_valid(
                    member_id=owner_id,
                    audio_pcm_b64=audio_pcm_b64,
                )
            else:
                speaker_match = self._observe_speaker_pcm_if_valid(audio_pcm_b64)
                if isinstance(speaker_match, dict) and speaker_match.get("status") in {"household_voice_candidate", "unknown_voice"}:
                    self._latest_live_speaker_match = (time.monotonic(), dict(speaker_match))
        if speaker_match is None:
            hint_sp = payload.get("speaker_match")
            active_members_by_id = {
                str(m.get("member_id")): str(m.get("display_name") or "")
                for m in (pre_snap["household"].get("members") or [])
                if isinstance(m, dict) and m.get("member_id")
            }
            if isinstance(hint_sp, Mapping):
                h_status = str(hint_sp.get("status") or "")
                h_mid = str(hint_sp.get("member_id") or "")
                if h_status == "household_voice_candidate" and h_mid in active_members_by_id:
                    speaker_match = {
                        "status": "household_voice_candidate",
                        "member_id": h_mid,
                        "display_name": active_members_by_id[h_mid],
                        "similarity_pct": max(0, min(100, int(hint_sp.get("similarity_pct") or 90))),
                    }
                elif h_status == "unknown_voice":
                    speaker_match = {"status": "unknown_voice", "similarity_pct": 0}
            if speaker_match is None and any(k in turn_channel.lower() for k in ("live", "spraak", "voice")):
                speaker_match = self._recent_live_speaker_match(max_age_s=28.0)

        applied_changes: list[dict[str, Any]] = []
        conjure_panel: str | None = None
        conjure_preset: str | None = None

        # 1. Instant character sphere tasting (Scene 3 or anytime)
        valid_presets = {p.preset_id: p for p in CHARACTER_PRESETS}
        if clicked_preset and clicked_preset in valid_presets:
            preset_obj = valid_presets[clicked_preset]
            chg_id = self._record_living_undo(f"Karakter: {preset_obj.label}")
            self.save_character(
                {
                    "preset_id": clicked_preset,
                    "display_name": char.get("display_name", "Eva"),
                    "custom_rules": char.get("custom_rules", ""),
                }
            )
            char = self._load_character()
            applied_changes.append(
                {
                    "change_id": chg_id,
                    "kind": "character",
                    "title": f"Karakter gekozen · {preset_obj.label}",
                    "summary": preset_obj.tagline,
                    "undoable": True,
                }
            )
            if os.name != "nt":
                from eva.application.holostage import HoloStageManager

                HoloStageManager(self._model_providers_dir()).trigger_stage_animation(
                    effect="aurora_reveal",
                    label_nl=f"✨ Karakter: {preset_obj.label}",
                    privacy_level="private_household",
                )
            if not raw_text:
                owner_nm = state["profile"].get("owner_name", "Jaap")
                fam_list = state["profile"].get("family_members") or []
                fam_bit = f" en {', '.join(fam_list)}" if fam_list else ""
                eva_nm = char.get("display_name", "Eva")
                samples = {
                    "warm_huisgenoot": (
                        f"Zo klink ik als warme huisgenoot, {owner_nm}! Ik let op de gezelligheid voor jou{fam_bit}, "
                        "denk proactief mee en houd het lekker huiselijk."
                    ),
                    "nuchter_direct": (
                        f"Helder, {owner_nm}. Geen omhaal, droge humor waar het past, en direct tot de kern. "
                        f"Zeg maar wat we vandaag regelen."
                    ),
                    "creatief_nieuwsgierig": (
                        f"Oeh, leuk {owner_nm}! Met dit karakter daag ik jullie af en toe speels uit en kom ik met "
                        f"verrassende ideeën voor in huis{fam_bit}."
                    ),
                    "stille_regelaar": (
                        f"Begrepen, {owner_nm}. Ik regel alles stil en betrouwbaar op de achtergrond en trek alleen "
                        "aan de bel als het echt belangrijk is."
                    ),
                }
                return {
                    "ok": True,
                    "reply_text": samples.get(clicked_preset, f"Ik ben {eva_nm}, klaar voor jullie!"),
                    "applied_changes": applied_changes,
                    "conjure_panel": None,
                    "voice_enrolled": voice_res is not None,
                    "stage": self.living_stage_snapshot(base_origin=base_origin),
                }

        # 2. Natural Dutch onboarding & living intent detection
        if raw_text:
            awk = parse_awakening_utterance(
                raw_text,
                current_owner=str(state["profile"].get("owner_name", "Jaap")),
                current_eva_name=str(char.get("display_name", "Eva")),
            )
            intent = detect_living_intent(raw_text)

            if awk["owner_name"] or awk["family_members"] or awk["eva_name"]:
                chg_id = self._record_living_undo("Kennismaking & gezin bijgewerkt")
                new_owner = awk["owner_name"] or state["profile"].get("owner_name", "Jaap")
                merged_fam = list(state["profile"].get("family_members") or [])
                for fm in awk["family_members"]:
                    if fm.lower() not in {x.lower() for x in merged_fam} and fm.lower() != new_owner.lower():
                        merged_fam.append(fm)
                self.save_profile_and_hardware(
                    {
                        "owner_name": new_owner,
                        "installation_name": state["profile"].get("installation_name", f"Eva bij {new_owner}"),
                        "family_members": merged_fam,
                        "language": state["profile"].get("language", "nl-NL"),
                        "time_zone": state["profile"].get("time_zone", "Europe/Amsterdam"),
                        "tier": state["hardware"]["tier"],
                    }
                )
                if awk["eva_name"] or (awk["preset_hint"] and intent["kind"] != "tone_preference"):
                    self.save_character(
                        {
                            "preset_id": awk["preset_hint"] or char.get("preset_id", "warm_huisgenoot"),
                            "display_name": awk["eva_name"] or char.get("display_name", "Eva"),
                            "custom_rules": char.get("custom_rules", ""),
                        }
                    )
                    char = self._load_character()
                state = self._load_state()
                fam_desc = f" · Gezin: {', '.join(merged_fam)}" if merged_fam else ""
                eva_desc = f" · Naam: {char.get('display_name', 'Eva')}" if awk["eva_name"] else ""
                applied_changes.append(
                    {
                        "change_id": chg_id,
                        "kind": "household_intro",
                        "title": "Ik heb je gehoord · Gezin & Naam",
                        "summary": f"Eigenaar: {new_owner}{fam_desc}{eva_desc}",
                        "undoable": True,
                    }
                )

            if intent["kind"] == "guest_mode_on":
                gm = self.set_guest_mode(enabled=True)
                applied_changes.append(
                    {
                        "change_id": gm["change_id"],
                        "kind": "guest_mode",
                        "title": intent["title"],
                        "summary": intent["summary"],
                        "undoable": True,
                    }
                )
            elif intent["kind"] == "guest_mode_off":
                gm = self.set_guest_mode(enabled=False)
                applied_changes.append(
                    {
                        "change_id": gm["change_id"],
                        "kind": "guest_mode",
                        "title": intent["title"],
                        "summary": intent["summary"],
                        "undoable": True,
                    }
                )
            elif intent["kind"] == "household_rule":
                rule_txt = str(intent["rule_text"])
                chg_id = self._record_living_undo(f"Huisafspraak: {rule_txt[:60]}")
                char = self._load_character()
                existing_custom = [
                    line.strip()
                    for line in str(char.get("custom_rules") or "").splitlines()
                    if line.strip()
                ]
                if rule_txt.lower() not in {x.lower() for x in existing_custom}:
                    existing_custom.append(rule_txt)
                self.save_character(
                    {
                        "preset_id": char.get("preset_id", "warm_huisgenoot"),
                        "display_name": char.get("display_name", "Eva"),
                        "proactivity": char.get("proactivity", "balanced"),
                        "temperament": char.get("temperament", []),
                        "humour": char.get("humour", ""),
                        "voice_qualities": char.get("voice_qualities", []),
                        "custom_rules": "\n".join(existing_custom[:20]),
                    }
                )
                if os.name != "nt":
                    from eva.application.holostage import HoloStageManager

                    HoloStageManager(self._model_providers_dir()).summon_spotlight_card(
                        title="Huisafspraak vastgelegd ✨",
                        body_nl=rule_txt,
                        items=["Direct actief in Eva's gedrag"],
                        theme="aurora",
                        privacy_level="private_household",
                        ttl_minutes=45,
                    )
                applied_changes.append(
                    {
                        "change_id": chg_id,
                        "kind": "household_rule",
                        "title": "Ik heb je gehoord · Huisafspraak",
                        "summary": rule_txt,
                        "undoable": True,
                    }
                )
            elif intent["kind"] == "tone_preference":
                chg_id = self._record_living_undo(f"Spreekstijl: {intent['summary'][:60]}")
                char = self._load_character()
                new_preset = intent.get("preset_hint") or char.get("preset_id", "warm_huisgenoot")
                self.save_character(
                    {
                        "preset_id": new_preset,
                        "display_name": char.get("display_name", "Eva"),
                        "custom_rules": char.get("custom_rules", ""),
                    }
                )
                self._sync_household_head_settings(tone_override=str(intent["tone_guideline"]))
                applied_changes.append(
                    {
                        "change_id": chg_id,
                        "kind": "tone_preference",
                        "title": "Ik heb je gehoord · Spreekstijl",
                        "summary": str(intent["summary"]),
                        "undoable": True,
                    }
                )
            elif intent["kind"] == "conjure_card":
                conjure_panel = str(intent["card"])

            # Detect Hey Eva / Appliance Module self-activation FIRST before generic HA/Vault cards!
            mod_intent = self._detect_module_or_hey_eva_intent(raw_text)
            self_activated_reply: str | None = None
            if mod_intent is not None:
                if mod_intent["kind"] == "connect_ha_hey_eva":
                    chg_id = self._record_living_undo("Spraak & Hey Eva gekoppeld")
                    hv_res = self.connect_ha_hey_eva({"skip_core_restart": True}, base_origin=base_origin)
                    if hv_res.get("voice_was_off"):
                        self._schedule_deferred_apply(1.5)
                    state = self._load_state()
                    self_activated_reply = str(hv_res.get("detail") or "")
                    applied_changes.append(
                        {
                            "change_id": chg_id,
                            "kind": "module_toggle",
                            "title": "Ik heb je gehoord · Hey Eva & Huiskamerspeakers",
                            "summary": self_activated_reply,
                            "undoable": True,
                        }
                    )
                    if hv_res.get("ha_reason") in {"ha_auth_invalid", "ha_unconfigured"}:
                        conjure_panel = "smart_home"
                        conjure_preset = "home_assistant"
                    else:
                        conjure_panel = "integrations"
                        conjure_preset = "hey_eva"
                elif mod_intent["kind"] == "toggle_module":
                    mod_out = self.toggle_stage_module(
                        str(mod_intent["module_id"]),
                        {"enabled": bool(mod_intent["enabled"]), "skip_core_restart": True},
                        base_origin=base_origin,
                    )
                    self._schedule_deferred_apply(1.5)
                    state = self._load_state()
                    self_activated_reply = str(mod_out.get("detail") or "")
                    applied_changes.append(
                        {
                            "change_id": str(mod_out.get("change_id") or ""),
                            "kind": "module_toggle",
                            "title": "Ik heb je gehoord · Eva-module bijgewerkt",
                            "summary": self_activated_reply,
                            "undoable": True,
                        }
                    )
                    conjure_panel = "integrations"
                    conjure_preset = "modules"

            # Detect Smart Home / Universal Integrations (UniFi, Protect, Calendar, Email, etc.) / Wizard
            low_txt = raw_text.lower()
            hub_turn = self._integration_hub()
            existing_sids = {s["service_id"] for s in hub_turn.list_services() if s.get("has_credential")}
            existing_kinds = {s["service_kind"] for s in hub_turn.list_services() if s.get("has_credential")}
            wants_connect = any(
                w in low_txt
                for w in (
                    "koppel",
                    "verbind",
                    "aansluit",
                    "instel",
                    "inlog",
                    "token",
                    "sleutel",
                    "toegang",
                    "activeer",
                    "activeren",
                )
            )
            if conjure_panel is None:
                if any(
                    kw in low_txt
                    for kw in (
                        "long living token",
                        "long-lived token",
                        "slim huis koppelen",
                        "lampen koppelen",
                    )
                ) or (
                    wants_connect and ("home assistant" in low_txt or "homeassistant" in low_txt)
                ):
                    sh_now = state["modules"]["smart_home"]
                    if not (sh_now.get("enabled") and (self._secrets_dir() / "home-assistant-token").is_file()):
                        hub_turn.clear_pending_connection()
                        conjure_panel = "smart_home"
                        conjure_preset = "home_assistant"
                elif (
                    wants_connect
                    and "protect" in low_txt
                    and any(w in low_txt for w in ("netwerk", "network", "wifi", "wi-fi"))
                ):
                    if "unifi_network" not in existing_kinds or "unifi_protect" not in existing_kinds:
                        u_det = self._probe_local_unifi_cached()
                        hub_turn.record_connection_request(
                            {
                                "service_id": "unifi_network",
                                "title": "UniFi Netwerk & UniFi Protect",
                                "service_kind": "unifi_network",
                                "default_url": u_det["url"],
                                "auth_mode": "api_key",
                                "instructions_nl": (
                                    "Plak je UniFi OS Integration API-Key (Control Plane → Integrations) en laat het vinkje "
                                    "aan staan: dan worden zowel UniFi Netwerk als UniFi Protect in één klik versleuteld gekoppeld!"
                                ),
                            }
                        )
                        conjure_panel = "integrations"
                        conjure_preset = "unifi_network"
                elif wants_connect and ("unifi protect" in low_txt or ("protect" in low_txt and "camera" in low_txt)):
                    if "unifi_protect" not in existing_kinds and "unifi_protect" not in existing_sids:
                        u_det = self._probe_local_unifi_cached()
                        hub_turn.record_connection_request(
                            {
                                "service_id": "unifi_protect",
                                "title": "UniFi Protect Camera's & Deurbel",
                                "service_kind": "unifi_protect",
                                "default_url": u_det["url"],
                                "auth_mode": "api_key",
                                "instructions_nl": "Maak in UniFi OS → Instellingen → Control Plane → Integrations een API-Key aan (of kies Lokaal account).",
                            }
                        )
                        conjure_panel = "integrations"
                        conjure_preset = "unifi_protect"
                elif wants_connect and "unifi" in low_txt:
                    if "unifi_network" not in existing_kinds and "unifi_network" not in existing_sids:
                        u_det = self._probe_local_unifi_cached()
                        hub_turn.record_connection_request(
                            {
                                "service_id": "unifi_network",
                                "title": "UniFi Netwerk & Wi-Fi Aanwezigheid",
                                "service_kind": "unifi_network",
                                "default_url": u_det["url"],
                                "auth_mode": "api_key",
                                "instructions_nl": "Plak je UniFi OS Integration API-Key (Control Plane → Integrations) of gebruik een lokaal alleen-lezen UniFi-account.",
                            }
                        )
                        conjure_panel = "integrations"
                        conjure_preset = "unifi_network"
                elif wants_connect and any(
                    kw in low_txt for kw in ("agenda", "caldav", "kalender", "icloud agenda", "google calendar")
                ):
                    if "calendar" not in existing_kinds:
                        hub_turn.record_connection_request(
                            {
                                "service_id": "gezins_agenda",
                                "title": "Agenda (CalDAV / iCloud / Google ICS)",
                                "service_kind": "calendar",
                                "default_url": "https://caldav.icloud.com",
                                "auth_mode": "basic_auth",
                                "instructions_nl": "Vul je CalDAV-adres + app-specifiek wachtwoord in (of kies ICS-link voor een geheime Google/Outlook agenda-URL).",
                            }
                        )
                        conjure_panel = "integrations"
                        conjure_preset = "calendar"
                elif wants_connect and any(kw in low_txt for kw in ("e-mail", "email", "mailbox", "imap", "gmail")):
                    if "email" not in existing_kinds:
                        hub_turn.record_connection_request(
                            {
                                "service_id": "eigen_email",
                                "title": "E-mail (IMAP & SMTP)",
                                "service_kind": "email",
                                "default_url": "imaps://imap.gmail.com:993",
                                "auth_mode": "imap_password",
                                "instructions_nl": "Vul je IMAP-server, e-mailadres en een App-wachtwoord in. Alles blijft AES-256 versleuteld in Eva's lokale kluis.",
                            }
                        )
                        conjure_panel = "integrations"
                        conjure_preset = "email"
                elif any(kw in low_txt for kw in ("telegram koppelen", "botfather")):
                    conjure_panel = "telegram"
                elif any(kw in low_txt for kw in ("open kluis", "koppelingen openen", "nieuwe koppeling")):
                    conjure_panel = "integrations"
                elif any(kw in low_txt for kw in ("open wizard", "start wizard", "kennismaking starten", "onboarding")):
                    conjure_panel = "wizard"

        # 3. Track awakening progress & auto-activate runtime when AI is ready and unprovisioned
        state = self._load_state()
        state["awakening_turns"] = int(state.get("awakening_turns", 0)) + 1
        if complete_awakening or state["awakening_turns"] >= 1:
            state["awakening_completed"] = True
        self._save_state(state)

        snap_now = self.living_stage_snapshot(base_origin=base_origin)
        if (
            snap_now["ai_ready"]
            and not snap_now["core_ready"]
            and not self.dry_run_apply
        ):
            if not (self.runtime_root / "runtime.env").is_file():
                try:
                    self.apply_installation()
                    snap_now = self.living_stage_snapshot(base_origin=base_origin)
                except Exception:
                    pass
            elif os.name != "nt":
                # Auto-repair drifted MCP catalog / research policy & recover crashed Living Core on the fly!
                try:
                    self._ensure_runtime_contracts_synced()
                    self._run(["sudo", "-n", "systemctl", "reset-failed", "eva2-local-core.service"])
                    self._run(["sudo", "-n", "systemctl", "restart", "eva2-local-core.service"])
                    deadline = time.monotonic() + 8.0
                    while time.monotonic() < deadline:
                        if self._runtime_health().get("core_ready"):
                            break
                        time.sleep(0.4)
                    snap_now = self.living_stage_snapshot(base_origin=base_origin)
                except Exception:
                    pass

        # 4. Generate natural Dutch reply via Living Core (with instant response for pure local preference toggles)
        owner_nm = snap_now["household"]["owner_name"]
        speaker_nm = (
            str(speaker_match["display_name"])
            if isinstance(speaker_match, dict)
            and speaker_match.get("status") == "household_voice_candidate"
            and speaker_match.get("display_name")
            else owner_nm
        )
        unknown_voice = (
            isinstance(speaker_match, dict) and speaker_match.get("status") == "unknown_voice"
        )
        eva_nm = snap_now["eva"]["display_name"]
        fam_members = snap_now["household"]["family_members"]
        reply_text: str | None = locals().get("self_activated_reply")
        pure_local_preference = bool(
            reply_text
            or (
                applied_changes
                and conjure_panel is None
                and "?" not in raw_text
                and all(
                    c["kind"] in {"guest_mode", "household_rule", "tone_preference", "household_intro"}
                    for c in applied_changes
                )
            )
        )

        fast_kind_used = ""
        if raw_text and not pure_local_preference and conjure_panel is None and not unknown_voice:
            fast_hit = self._fastpath.try_fast_conversational_turn(
                raw_text,
                owner_name=speaker_nm,
                guest_mode=bool(snap_now["household"].get("guest_mode_active", False)),
                allow_home_assistant=not model_selects_home_action,
            )
            if fast_hit is not None and fast_hit.get("reply_text"):
                reply_text = str(fast_hit["reply_text"])
                fast_kind_used = str(fast_hit.get("fastpath_kind") or "snelpad")
                open_spatial_tab = fast_hit.get("open_spatial_tab")
                navigate_url = fast_hit.get("navigate_url")
                if isinstance(fast_hit.get("applied_changes"), list):
                    applied_changes.extend(fast_hit["applied_changes"])
                if not bool(snap_now["household"].get("guest_mode_active", False)):
                    self.record_stage_recent_turn(
                        {
                            "channel": "3D-Podium",
                            "user_text": raw_text,
                            "eva_reply": reply_text,
                        }
                    )
                snap_now = self.living_stage_snapshot(base_origin=base_origin)

        core_error_detail: str | None = None
        if not reply_text and raw_text and snap_now["core_ready"] and not pure_local_preference:
            pend_before = self._integration_hub().get_pending_connection()
            prev_req_at = (pend_before or {}).get("requested_at")
            guest_shield_now = bool(snap_now["household"].get("guest_mode_active", False))
            aud_mode, aud_member_id = self._resolve_living_turn_audience(
                speaker_match if isinstance(speaker_match, Mapping) else None,
                guest_mode_active=guest_shield_now,
            )
            if aud_mode == "guest":
                core_prompt = raw_text
            elif (
                isinstance(speaker_match, dict)
                and speaker_match.get("status") == "household_voice_candidate"
                and speaker_match.get("display_name")
            ):
                sim_pct = int(
                    speaker_match.get("similarity_pct")
                    or max(0, min(100, round(int(speaker_match.get("similarity_ppm") or 900_000) / 10_000)))
                )
                core_prompt = (
                    f"[Stemherkenning deze spreekbeurt: de huidige spreker is {speaker_match['display_name']} ({sim_pct}% stemmatch)] "
                    f"{raw_text}"
                )
            else:
                core_prompt = raw_text
            voice_ctx = str(payload.get("_voice_recent_context") or "").strip()
            if aud_mode == "owner" and voice_ctx:
                ctx_prefix = "\n\n[Ter verwijzing — waar we het net over hadden: "
                room = 960 - len(core_prompt) - len(ctx_prefix) - 1
                if room > 40:
                    core_prompt = f"{core_prompt}{ctx_prefix}{voice_ctx[-room:]}]"
            if aud_mode == "owner":
                reply_text, core_error_detail = self._try_core_conversation_turn(core_prompt)
            else:
                reply_text, core_error_detail = self._try_core_conversation_turn(
                    core_prompt,
                    audience_mode=aud_mode,
                    member_id=aud_member_id,
                )
            # If Eva's model invoked `request_owner_connection` during this turn, auto-open the exact tab on the 3D stage!
            pend_after = self._integration_hub().get_pending_connection()
            if pend_after and pend_after.get("requested_at") != prev_req_at:
                if conjure_panel is None:
                    conjure_panel = "integrations"
                conjure_preset = str(pend_after.get("service_kind") or "auto")

        if not reply_text:
            if core_error_detail:
                reply_text = (
                    f"Mijn diepe kern kon dit verzoek even niet afronden ({core_error_detail[:140]}). "
                    "Probeer het over een paar seconden gerust nog eens!"
                )
            elif applied_changes:
                top = applied_changes[-1]
                if top["kind"] == "guest_mode":
                    if snap_now["household"]["guest_mode_active"]:
                        reply_text = (
                            f"Gezellig, {owner_nm}! Ik heb het privéschild direct aangezet zodat gezinszaken netjes "
                            "onder ons blijven, en ik doe met plezier mee als gastvrouw."
                        )
                    else:
                        reply_text = (
                            f"Welkom terug onder ons, {owner_nm}! De visite-modus is uit en alle gezinskaarten zijn weer zichtbaar."
                        )
                elif top["kind"] == "household_rule":
                    reply_text = f"Staat genoteerd, {owner_nm}: \"{top['summary']}\". Mocht je je bedenken, dan draai je het met één tik weer terug."
                elif top["kind"] == "tone_preference":
                    reply_text = f"Helemaal goed, {owner_nm} — ik pas mijn toon meteen voor je aan!"
                elif top["kind"] == "household_intro":
                    fam_str = f" en fijn dat ik ook voor {', '.join(fam_members)} klaar mag staan" if fam_members else ""
                    voice_bit = " Ik heb meteen je stemgeluid lokaal opgeslagen zodat ik je herken." if voice_res else ""
                    reply_text = (
                        f"Aangenaam {owner_nm}{fam_str}! Ik ben {eva_nm}, en ik voel me hier nu al thuis.{voice_bit}"
                    )
                else:
                    reply_text = f"Geregeld, {owner_nm}! {top['summary']}"
            elif conjure_panel == "rules":
                reply_text = f"Hier zijn onze actuele huisafspraken, {owner_nm}. Zeg het gerust als we iets willen bijstellen."
            elif conjure_panel == "devices":
                reply_text = f"Dit heb ik tot nu toe op ons thuisnetwerk gezien, {owner_nm}."
            elif conjure_panel == "family":
                reply_text = f"Hier kun je meteen je eigen telefoon of een persoonlijke welkomstkaart voor het gezin koppelen."
            else:
                fam_str = f" en {', '.join(fam_members)}" if fam_members else ""
                reply_text = (
                    f"Hoi {owner_nm}! Ik ben {eva_nm} en ik sta klaar voor jou{fam_str}. "
                    "Vertel me gerust wat je fijn vindt in huis of tik op een van mijn sferen."
                )

        if turn_task_id:
            self._integration_hub().finish_task_entry(
                turn_task_id,
                status="failed" if core_error_detail else "completed",
                outcome=reply_text or "",
                fastpath_kind=fast_kind_used or (applied_changes[-1]["kind"] if applied_changes else ""),
            )

        return {
            "ok": True,
            "reply_text": reply_text,
            "applied_changes": applied_changes,
            "conjure_panel": conjure_panel,
            "conjure_preset": conjure_preset,
            "open_spatial_tab": locals().get("open_spatial_tab"),
            "navigate_url": locals().get("navigate_url"),
            "voice_enrolled": voice_res is not None,
            "speaker_match": speaker_match,
            "stage": self.living_stage_snapshot(base_origin=base_origin),
        }

    # ------------------------------------------------------------------
    # Personal 1-Scan Welcome Portal for Lola, Family & Guests (/welkom/{token})
    # ------------------------------------------------------------------

    def _member_welcomes_path(self) -> Path:
        return self.workspace / "member-welcomes.json"

    def create_member_welcome(
        self, payload: Mapping[str, Any], *, base_origin: str | None = None
    ) -> dict[str, Any]:
        primary_origin, all_origins = self._preferred_lan_origin(base_origin)
        raw_name = re.sub(r"\s+", " ", str(payload.get("member_name") or "Lola")).strip()[:64]
        if not raw_name:
            raise ApplianceSetupError("vul een naam in voor het welkomstkaartje")
        role = str(payload.get("role") or "gezin").strip().lower()
        if role not in {"gezin", "gast"}:
            raise ApplianceSetupError("rol moet 'gezin' of 'gast' zijn")
        personal_note = re.sub(r"\s+", " ", str(payload.get("personal_note") or "")).strip()[:200]

        if role == "gezin":
            state = self._load_state()
            owner_nm = str(state["profile"].get("owner_name") or "Jaap")
            fam = [str(x) for x in (state["profile"].get("family_members") or [])]
            if raw_name.lower() not in {x.lower() for x in fam} and raw_name.lower() != owner_nm.lower():
                fam.append(raw_name)
                state["profile"]["family_members"] = fam[:12]
                self._save_state(state)
            self._sync_household_head_settings()

        raw_token = "wlk_" + secrets.token_urlsafe(24)
        token_sha256 = hashlib.sha256(raw_token.encode("ascii")).hexdigest()
        welcome_id = "wlk_" + token_sha256[:10]
        now_iso = _utc_now_iso()
        expires_epoch = int(time.time()) + (7 * 86400 if role == "gezin" else 2 * 86400)

        store = _read_json_if_present(self._member_welcomes_path()) or {"records": []}
        records = [dict(r) for r in (store.get("records") or []) if isinstance(r, dict)]
        records.insert(
            0,
            {
                "welcome_id": welcome_id,
                "token_sha256": token_sha256,
                "member_name": raw_name,
                "role": role,
                "personal_note": personal_note,
                "status": "pending",
                "created_at": now_iso,
                "expires_epoch": expires_epoch,
                "completed_at": None,
            },
        )
        _write_json_private(self._member_welcomes_path(), {"records": records[:32]})

        url = f"{primary_origin}/welkom/{raw_token}"
        short_code = self._issue_short_pair_code(
            redirect_path=f"/welkom/{raw_token}",
            label=f"Welkom {raw_name}",
            issue_owner_session=False,
        )
        return {
            "ok": True,
            "welcome_id": welcome_id,
            "member_name": raw_name,
            "role": role,
            "url": url,
            "short_code": short_code,
            "short_pair_url": f"{primary_origin}/koppel",
            "alternate_urls": [f"{orig}/welkom/{raw_token}" for orig in all_origins],
            "qr_svg": render_qr_svg(url),
            "stage": self.living_stage_snapshot(base_origin=base_origin),
        }

    def _resolve_welcome_record(self, token: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        cand = (token or "").strip()
        if not re.fullmatch(r"wlk_[A-Za-z0-9_-]{24,48}", cand):
            raise ApplianceSetupError("ongeldige welkomstlink", status_code=404)
        cand_hash = hashlib.sha256(cand.encode("ascii")).hexdigest()
        store = _read_json_if_present(self._member_welcomes_path()) or {"records": []}
        records = [dict(r) for r in (store.get("records") or []) if isinstance(r, dict)]
        matched = next(
            (
                r
                for r in records
                if len(str(r.get("token_sha256") or "")) == 64
                and hmac.compare_digest(cand_hash, str(r["token_sha256"]))
            ),
            None,
        )
        if matched is None:
            raise ApplianceSetupError("deze welkomstlink is onbekend of ingetrokken", status_code=404)
        if int(matched.get("expires_epoch", 0)) <= int(time.time()):
            raise ApplianceSetupError("deze welkomstlink is verlopen; vraag een nieuwe QR-code", status_code=410)
        return matched, records

    def get_member_welcome(self, token: str) -> dict[str, Any]:
        rec, _ = self._resolve_welcome_record(token)
        state = self._load_state()
        char = self._load_character()
        eva_name = str(char.get("display_name") or "Eva")
        owner_name = str(state["profile"].get("owner_name") or "Jaap")
        member_name = str(rec["member_name"])
        role = str(rec["role"])

        if role == "gezin":
            greeting = (
                f"Hoi {member_name}! Wat leuk om je te ontmoeten — ik ben {eva_name}. "
                f"{owner_name} vertelde al dat we hier samen in huis wonen! "
                "Zeg gerust even gedag met je stem of laat weten wat jij fijn vindt (en wanneer ik je juist met rust moet laten)."
            )
            chips = [
                "Houd antwoorden lekker vlot en gezellig",
                "'s Ochtends vroeg liever nog even rust",
                "Help me graag met muziek, school of plannen",
                "Droge humor mag altijd!",
            ]
        else:
            greeting = (
                f"Hoi {member_name}! Welkom bij {owner_name} thuis. Ik ben {eva_name}, de digitale huisgenoot hier in huis. "
                "Vertel gerust waar ik je tijdens je bezoek mee kan helpen!"
            )
            chips = [
                "Gezellig kennis te maken!",
                "Leuke muziektips of weetjes voor aan tafel",
                "Houd het lekker luchtig en kort",
            ]

        return {
            "contract": "EvaMemberWelcome/v1",
            "welcome_id": rec["welcome_id"],
            "eva_name": eva_name,
            "owner_name": owner_name,
            "member_name": member_name,
            "role": role,
            "personal_note": rec.get("personal_note", ""),
            "greeting_text": greeting,
            "wish_chips": chips,
            "status": rec.get("status", "pending"),
        }

    def complete_member_welcome(
        self, token: str, payload: Mapping[str, Any], *, base_origin: str | None = None
    ) -> dict[str, Any]:
        rec, records = self._resolve_welcome_record(token)
        member_name = str(rec["member_name"])
        role: str = "gezin" if rec.get("role") == "gezin" else "gast"
        wishes = re.sub(r"\s+", " ", str(payload.get("wishes") or "")).strip()[:220]
        audio_pcm_b64 = str(payload.get("audio_pcm_b64") or "").strip()

        mp_dir = self._model_providers_dir()
        member_id = ""
        if os.name != "nt":
            from eva.application.household_head_settings import HouseholdHeadSettings

            hh = HouseholdHeadSettings(mp_dir)
            existing = next(
                (
                    m
                    for m in hh.status().get("members", [])
                    if isinstance(m, dict)
                    and str(m.get("display_name") or "").strip().lower() == member_name.lower()
                    and m.get("role") != "gezinshoofd"
                ),
                None,
            )
            note_val = wishes or str(rec.get("personal_note") or ("Kerngezin" if role == "gezin" else "Gast"))
            updated_hh = hh.update_member_or_invite(
                action="upsert_member",
                target=str(existing["member_id"]) if existing else "",
                role=role,  # type: ignore[arg-type]
                display_name=member_name,
                notes=note_val[:200],
            )
            matched_after = next(
                (
                    m
                    for m in updated_hh.get("members", [])
                    if isinstance(m, dict)
                    and str(m.get("display_name") or "").strip().lower() == member_name.lower()
                ),
                None,
            )
            if matched_after:
                member_id = str(matched_after["member_id"])
        else:
            self._sync_household_head_settings()
            hh_view = self._read_household_view()
            matched_after = next(
                (
                    m
                    for m in (hh_view.get("members") or [])
                    if isinstance(m, dict)
                    and str(m.get("display_name") or "").strip().lower() == member_name.lower()
                ),
                None,
            )
            member_id = str(matched_after["member_id"]) if matched_after else f"{role}-{member_name.lower()}"

        voice_enrolled = False
        if role == "gezin" and member_id and audio_pcm_b64:
            vp_res = self._enroll_member_pcm_if_valid(member_id=member_id, audio_pcm_b64=audio_pcm_b64)
            voice_enrolled = vp_res is not None

        if role == "gezin" and wishes:
            self._sync_household_head_settings(extra_rules=[f"Voorkeur van {member_name}: {wishes}"])

        pairing = self.create_device_pairing(
            {
                "mode": "pocket",
                "label": f"{member_name} (Eva Pocket)",
                "allow_private": role == "gezin",
                "allow_owner_voice": False,
            },
            base_origin=base_origin,
        )
        pocket_url = str(pairing["url"])
        parsed_pocket = urlsplit(pocket_url)
        pocket_path = parsed_pocket.path
        if parsed_pocket.query:
            pocket_path += f"?{parsed_pocket.query}"
        if parsed_pocket.fragment:
            pocket_path += f"#{parsed_pocket.fragment}"

        rec["status"] = "completed"
        rec["completed_at"] = _utc_now_iso()
        _write_json_private(self._member_welcomes_path(), {"records": records})

        eva_name = self._load_character().get("display_name", "Eva")
        voice_note = " Ik herken je stem voortaan meteen in huis!" if voice_enrolled else ""
        wish_note = f" En ik onthoud goed wat je zei: \"{wishes}\"." if wishes else ""
        reply_text = (
            f"Superleuk {member_name}!{voice_note}{wish_note} "
            f"Je eigen {eva_name} Pocket staat nu klaar — klik hieronder om haar op je telefoon te openen."
        )
        return {
            "ok": True,
            "member_name": member_name,
            "role": role,
            "voice_enrolled": voice_enrolled,
            "reply_text": reply_text,
            "pocket_url": pocket_url,
            "pocket_path": pocket_path,
        }

    def synthesize_living_speech(self, text: str) -> tuple[bytes, str] | None:
        """Synthesize natural spoken audio matched to the configured household language via Edge TTS or cloud TTS."""
        clean_text = re.sub(r"\s+", " ", (text or "").strip())[:1400]
        if not clean_text:
            return None
        lang_profile = resolve_language_profile(
            str(self._load_state().get("profile", {}).get("language") or "nl-NL")
        )

        # 1. Primary: Neural female voice matched to the configured household language (<1ms from LRU RAM cache!)
        neural = synthesize_neural_dutch_mp3(clean_text, language=lang_profile.code)
        if neural is not None:
            return neural

        # 2. Fallback: Direct OpenAI `gpt-4o-mini-tts` (`marin`) if an active api.openai.com key is stored
        try:
            api_key = self._find_realtime_api_key("openai") or ""
            if api_key:
                conn = http.client.HTTPSConnection("api.openai.com", timeout=10.0)
                try:
                    tts_body = json.dumps(
                        {
                            "model": "gpt-4o-mini-tts",
                            "voice": "marin",
                            "instructions": lang_profile.openai_tts_instruction,
                            "input": clean_text,
                            "response_format": "mp3",
                        }
                    ).encode("utf-8")
                    conn.request(
                        "POST",
                        "/v1/audio/speech",
                        body=tts_body,
                        headers={
                            "Authorization": f"Bearer {api_key}",
                            "Content-Type": "application/json",
                        },
                    )
                    resp = conn.getresponse()
                    audio_bytes = resp.read(4_194_304)
                    if resp.status == 200 and len(audio_bytes) > 256:
                        return audio_bytes, "audio/mpeg"
                finally:
                    conn.close()
        except Exception:
            pass

        return None

    # ------------------------------------------------------------------
    # Full-Duplex Realtime Live Voice (`gpt-realtime-2.1`, `gpt-realtime-2.1-mini`, `gemini-3.8-live`)
    # ------------------------------------------------------------------

    def _find_realtime_api_key(self, kind: str) -> str | None:
        hub = self._integration_hub()
        vault_meta = hub.vault.list_metadata()
        slot_candidates = (
            ("openai_realtime", "openai_api")
            if kind == "openai"
            else ("gemini_live", "gemini_cloud", "gemini")
        )
        for slot in slot_candidates:
            if slot in vault_meta:
                try:
                    _, secret = hub.vault.use_secret_for_approved_device(
                        device_id=slot,
                        is_device_approved=True,
                        callback=lambda u, s: (u, s),
                    )
                    if secret.strip():
                        return secret.strip()
                except Exception:
                    pass
        try:
            mp = ModelProviderSettings(self._model_providers_dir())
            data = mp.read()
            for cid, row in (data.get("connections") or {}).items():
                if not isinstance(row, dict) or not row.get("enabled"):
                    continue
                if kind == "openai" and row.get("kind") == "openai_compatible" and "api.openai.com" in str(row.get("endpoint") or ""):
                    _, key = mp.connection(cid)
                    if key and key != "eva-local-keyless-endpoint":
                        return key.strip()
                if kind == "gemini" and row.get("kind") == "gemini":
                    _, key = mp.connection(cid)
                    if key:
                        return key.strip()
        except Exception:
            pass
        return None

    def _realtime_voice_status(
        self, state: Mapping[str, Any], codex_status: Mapping[str, Any]
    ) -> dict[str, Any]:
        rt_cfg = state.get("realtime_voice") if isinstance(state.get("realtime_voice"), Mapping) else {}
        sel_model = str(rt_cfg.get("model") or "gpt-realtime-2.1")
        if sel_model not in VALID_REALTIME_MODELS:
            sel_model = "gpt-realtime-2.1"
        spec = VALID_REALTIME_MODELS[sel_model]
        sel_voice = str(rt_cfg.get("voice") or spec["default_voice"])
        if sel_voice not in spec["voices"]:
            sel_voice = str(spec["default_voice"])

        has_oai = bool(self._find_realtime_api_key("openai"))
        has_gem = bool(self._find_realtime_api_key("gemini"))
        codex_ok = bool(
            codex_status.get("logged_in")
            or (self.runtime_root / "model-lease" / "auth.json").is_file()
        )
        ready = (has_oai or codex_ok) if spec["provider"] == "openai_realtime" else has_gem
        return {
            "selected_model": sel_model,
            "selected_voice": sel_voice,
            "transport": spec["transport"],
            "ready": ready,
            "has_openai_key": has_oai,
            "has_gemini_key": has_gem,
            "codex_webrtc_ready": codex_ok,
            "wake_word": self._wake_daemon.status(),
            "models": list(REALTIME_MODEL_CATALOG),
        }

    def save_realtime_voice_preference(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        model = str(payload.get("model") or "gpt-realtime-2.1").strip()
        if model not in VALID_REALTIME_MODELS:
            raise ApplianceSetupError("onbekend realtime spraakmodel")
        spec = VALID_REALTIME_MODELS[model]
        voice = str(payload.get("voice") or spec["default_voice"]).strip()
        if voice not in spec["voices"]:
            voice = str(spec["default_voice"])

        api_key = str(payload.get("api_key") or "").strip()
        if api_key:
            slot_id = "gemini_live" if spec["provider"] == "gemini_live" else "openai_realtime"
            title = "Google Gemini 3.8 Live Sleutel" if slot_id == "gemini_live" else "OpenAI Realtime 2.1 Sleutel"
            base_url = "https://generativelanguage.googleapis.com" if slot_id == "gemini_live" else "https://api.openai.com"
            self._integration_hub().save_and_verify_service(
                service_id=slot_id,
                title=title,
                service_kind=slot_id,
                base_url=base_url,
                auth_mode="api_key",
                secret=api_key,
                run_probe=False,
            )

        state = self._load_state()
        state["realtime_voice"] = {"model": model, "voice": voice}
        self._save_state(state)
        return {
            "ok": True,
            "realtime_voice": self._realtime_voice_status(state, self._codex_auth_status()),
            "stage": self.living_stage_snapshot(),
        }

    def _fast_realtime_stage_snapshot(self, state: Mapping[str, Any]) -> dict[str, Any]:
        """Build `<3ms` local stage context for WebRTC startup without running slow LAN socket probes."""
        character = self._load_character()
        preset = get_character_preset(str(character.get("preset_id") or "warm_huisgenoot"))
        hh_view = self._read_household_view()
        all_rules = [str(r) for r in (hh_view.get("eva_profile", {}).get("household_rules") or [])]
        user_rules = [r for r in all_rules if not self._is_core_safety_rule(r)]
        sh_mod = state["modules"]["smart_home"]
        hub = self._integration_hub()
        cached_cams = self._ha_cam_cache[1]["cameras"] if self._ha_cam_cache is not None else []
        return {
            "eva": {
                "display_name": str(character.get("display_name") or "Eva"),
                "preset_id": str(character.get("preset_id") or "warm_huisgenoot"),
                "proactivity": str(character.get("proactivity") or preset.proactivity),
                "temperament": list(character.get("temperament") or preset.temperament),
                "voice_qualities": list(character.get("voice_qualities") or preset.voice_qualities),
                "humour": str(character.get("humour") or preset.humour),
                "personality_axes": dict(character.get("personality_axes") or {}),
                "persona_summary": str(
                    hh_view.get("eva_profile", {}).get("persona_summary")
                    or character.get("persona_summary")
                    or ""
                ),
                "tone_guidelines": str(
                    hh_view.get("eva_profile", {}).get("tone_guidelines")
                    or character.get("tone_guidelines")
                    or ""
                ),
                "example_responses": list(character.get("example_responses") or []),
            },
            "household": {
                "owner_name": str(state["profile"].get("owner_name") or "Jaap"),
                "language": resolve_language_profile(str(state["profile"].get("language") or "nl-NL")).code,
                "family_members": list(state["profile"].get("family_members") or []),
                "custom_rules": user_rules,
                "guest_mode_active": bool(state.get("guest_mode_active", False)),
            },
            "channels": {
                "smart_home": {
                    "enabled": bool(sh_mod.get("enabled")),
                    "url": str(sh_mod.get("url") or "http://homeassistant.local:8123"),
                    "secret_present": (self._secrets_dir() / "home-assistant-token").is_file(),
                    "lan_detected": {"reachable": False},
                }
            },
            "main_display": {
                "available_cameras": cached_cams,
            },
            "modules": {
                "items": [
                    {
                        "id": m.module_id,
                        "title": m.title,
                        "enabled": bool(state["modules"].get(m.module_id, {}).get("enabled", False)),
                    }
                    for m in MODULE_CATALOG
                ],
                "ha_voice": {
                    "enabled": bool(state["modules"]["voice"].get("enabled", False)),
                    "ha_auto_configured": bool(state["modules"]["voice"].get("ha_auto_configured", False)),
                },
            },
            "recent_camera_observations": (
                [] if state.get("guest_mode_active") else self._recent_camera_observations(limit=4)
            ),
            "integrations": {
                "services": hub.list_services(),
                "capabilities": hub.list_capabilities(),
                "knowledge_bank": hub.list_knowledge_bank_items(),
            },
            "recent_turns": (
                [] if state.get("guest_mode_active") else self._recent_voice_turns(max_rows=6, max_age_s=2700.0)
            ),
            "recent_work": [] if state.get("guest_mode_active") else self._recent_voice_work(max_items=2),
        }

    def _recent_voice_turns(self, *, max_rows: int, max_age_s: float) -> list[dict[str, str]]:
        """Return the last recent conversation turns (local JSON only) so new voice sessions keep continuity."""
        try:
            doc = _read_json_if_present(self._model_providers_dir() / "stage-recent-turns.json") or {}
            raw_rows = doc.get("turns")
            rows: list[Any] = raw_rows if isinstance(raw_rows, list) else []
            now_dt = datetime.now(UTC)
            out: list[dict[str, str]] = []
            for row in rows[-(max_rows * 3):]:
                if not isinstance(row, dict):
                    continue
                occ = str(row.get("occurred_at") or "").strip()
                try:
                    age_s = (now_dt - datetime.fromisoformat(occ.replace("Z", "+00:00"))).total_seconds()
                except ValueError:
                    continue
                if age_s > max_age_s:
                    continue
                user_txt = re.sub(r"\s+", " ", str(row.get("user_text") or "")).strip()
                eva_txt = re.sub(r"\s+", " ", str(row.get("eva_reply") or "")).strip()
                if user_txt or eva_txt:
                    out.append({"user": user_txt[:200], "eva": eva_txt[:240]})
            return out[-max_rows:]
        except Exception:
            return []

    def _recent_voice_work(self, *, max_items: int) -> list[dict[str, Any]]:
        """Return the most recent substantive tasks from the live task ledger (worker tasks first)."""
        try:
            items = self._integration_hub().get_task_ledger().get("items") or []
            picked: list[dict[str, Any]] = []
            for it in items:
                if not isinstance(it, Mapping):
                    continue
                n_steps = len(it.get("steps") or [])
                if n_steps == 0 and float(it.get("duration_s") or 0) < 1.0:
                    continue
                picked.append(
                    {
                        "status": str(it.get("status") or ""),
                        "prompt": str(it.get("prompt") or "")[:180],
                        "outcome": str(it.get("outcome") or "")[:300],
                        "steps": n_steps,
                        "worker": str(it.get("channel") or "") == "🛠️ Zelfstandig werk",
                    }
                )
            picked.sort(key=lambda w: 0 if w["worker"] else 1)
            return [{k: v for k, v in w.items() if k != "worker"} for w in picked[:max_items]]
        except Exception:
            return []

    def _record_active_voice_client(self, raw_client_id: Any) -> str:
        cid = re.sub(r"[^a-zA-Z0-9_.-]+", "", str(raw_client_id or "").strip())[:64]
        if cid:
            with self._lock:
                self._active_voice_client_id = cid
                self._active_voice_client_at = time.monotonic()
        return cid

    def _get_active_voice_client(self, *, max_age_s: float = 300.0) -> str:
        with self._lock:
            cid = str(getattr(self, "_active_voice_client_id", "") or "")
            at = float(getattr(self, "_active_voice_client_at", 0.0) or 0.0)
        if cid and (time.monotonic() - at) <= max_age_s:
            return cid
        return ""

    def start_realtime_webrtc_session(
        self, payload: Mapping[str, Any], *, base_origin: str | None = None,
        private_pocket_cookie: str | None = None,
    ) -> dict[str, Any]:
        _ = base_origin
        if bool(payload.get("for_live_call", True)):
            self._record_active_voice_client(payload.get("client_id"))
        offer_sdp = str(payload.get("offer_sdp") or "")
        state = self._load_state()
        rt_cfg = state.get("realtime_voice") if isinstance(state.get("realtime_voice"), Mapping) else {}
        req_model = str(payload.get("model") or rt_cfg.get("model") or "gpt-realtime-2.1")
        if req_model not in {"gpt-realtime-2.1", "gpt-realtime-2.1-mini"}:
            req_model = "gpt-realtime-2.1"
        req_voice = str(payload.get("voice") or rt_cfg.get("voice") or "marin")
        snap = self._fast_realtime_stage_snapshot(state)
        lease_path = self.runtime_root / "model-lease" / "auth.json"
        try:
            response = self._realtime_hub.negotiate_openai_or_codex_webrtc(
                offer_sdp=offer_sdp,
                model=req_model,
                voice=req_voice,
                stage_snapshot=snap,
                openai_api_key=self._find_realtime_api_key("openai"),
                codex_lease_path=lease_path,
                codex_fallback_auth_path=self.codex_auth_file,
            )
            if (self.private_pocket_handoff is not None and private_pocket_cookie
                    and response.get("backend") == "chatgpt_codex_webrtc"
                    and bool(payload.get("for_live_call", True))):
                if self.private_pocket_handoff.bind(str(response.get("session_id") or ""), private_pocket_cookie):
                    response["private_pocket"] = True
            return response
        except (ValueError, RuntimeError, TimeoutError) as exc:
            raise ApplianceSetupError(str(exc), status_code=502) from exc

    def stop_realtime_voice_session(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        sid = str(payload.get("session_id") or "").strip() or None
        if sid and self.private_pocket_handoff is not None:
            self.private_pocket_handoff.revoke(sid)
        return self._realtime_hub.stop_session(sid)

    def _append_stage_broadcast_event(
        self, event: Mapping[str, Any], *, live_followup: bool = False,
    ) -> dict[str, Any]:
        """Append a completion/action notification to the rolling 10-minute broadcast ring shared across tabs/phones."""
        now_ms = int(time.time() * 1000)
        ev_id = str(event.get("id") or f"ev_{now_ms}_{secrets.token_hex(4)}")
        entry: dict[str, Any] = {
            "id": ev_id,
            "created_ms": int(event.get("created_ms") or now_ms),
            "kind": str(event.get("kind") or "proactive"),
            "title": str(event.get("title") or ""),
            "text": str(event.get("text") or ""),
            "user_text": str(event.get("user_text") or ""),
            "outcome": str(event.get("outcome") or "succeeded"),
            "applied_changes": list(event.get("applied_changes") or []),
            "conjure_panel": event.get("conjure_panel"),
            "conjure_preset": event.get("conjure_preset"),
            "open_spatial_tab": event.get("open_spatial_tab"),
            "navigate_url": str(event.get("navigate_url") or "").strip()[:120] or None,
            "target_client_id": str(event.get("target_client_id") or "").strip()[:64],
            "live_followup": live_followup,
        }
        cutoff_ms = now_ms - 600_000
        with self._lock:
            existing_ids = {str(x.get("id")) for x in self._stage_broadcast_events}
            if ev_id not in existing_ids:
                self._stage_broadcast_events.append(entry)
            self._stage_broadcast_events = [
                x for x in self._stage_broadcast_events if int(x.get("created_ms") or 0) >= cutoff_ms
            ][-32:]
        return entry

    def _send_pocket_voice_to_core(self, ticket: str, text: str) -> str:
        # Dedicated internal destination; never forward a bearer through the
        # public Dashboard proxy or follow redirects.
        core = urlsplit(self.core_base_url)
        if (core.scheme != "http" or core.hostname not in {"127.0.0.1", "::1"}
                or core.username or core.password or core.path not in {"", "/"}):
            raise ValueError("Invalid local Pocket Core destination")
        conn = http.client.HTTPConnection(core.hostname, core.port or 80, timeout=100)
        try:
            conn.request("POST", "/internal/v1/pocket-voice/turn",
                body=json.dumps({"text": text}, ensure_ascii=False).encode("utf-8"),
                headers={"Content-Type": "application/json", "Authorization": "Bearer " + ticket})
            response = conn.getresponse()
            if response.status != 200:
                raise RuntimeError("Pocket voice result is not confirmed")
            result = json.loads(response.read(24577))
            reply = result.get("text") if isinstance(result, dict) else None
            if not isinstance(reply, str) or not reply:
                raise ValueError("Pocket voice reply unavailable")
            return reply
        finally:
            conn.close()

    def _execute_codex_voice_delegation(self, text: str) -> str:
        """Bridge Codex v3 WebRTC voice delegation into FastPath + Living Core with `<2.6s` async spoken ack."""
        clean = str(text or "").strip()
        if not clean:
            return "Sorry, ik verstond je net niet helemaal. Kun je dat nog eens zeggen?"
        call = current_codex_voice_call()
        if call is not None and self.private_pocket_handoff is not None:
            try:
                private_text = clean[:1800]
                with self.private_pocket_handoff.issue(call, private_text) as ticket:
                    if ticket is not None:
                        # Return over the same authenticated voice call, never the shared broadcast ring.
                        return self._send_pocket_voice_to_core(ticket, private_text)
            except (OSError, RuntimeError, ValueError):
                return "Ik kan niet bevestigen wat er met je privéopdracht is gebeurd."
        speaker_match = self._recent_live_speaker_match(max_age_s=28.0)
        origin_client_id = self._get_active_voice_client()
        ctx_rows = self._recent_voice_turns(max_rows=4, max_age_s=1200.0)
        ctx_owner = str((self._load_state().get("profile") or {}).get("owner_name") or "Eigenaar")
        recent_ctx = " | ".join(
            f"{ctx_owner}: {r['user'][:110]} / Eva: {r['eva'][:110]}" for r in ctx_rows
        )[-520:]
        print(
            f"Eva voice delegation ctx_turns={len(ctx_rows)} "
            f"speaker_status={(speaker_match or {}).get('status', 'none')}",
            flush=True,
        )
        no_reply = "Ik heb nog geen resultaat voor die opdracht."
        done_ev = threading.Event()
        result_box: list[dict[str, Any]] = []
        handed_off_async = False
        async_lock = threading.Lock()

        def _worker() -> None:
            self._active_foreground_work = (time.monotonic(), clean[:140])
            try:
                res = self.handle_living_turn(
                    {
                        "text": clean[:1800],
                        "channel": "🎙️ Live Gesprek",
                        "speaker_match": speaker_match,
                        "_voice_fast_only": True,
                        "_voice_recent_context": recent_ctx,
                    }
                )
            except Exception:
                res = {
                    "reply_text": "Sorry, er ging op de achtergrond even iets mis bij het uitvoeren.",
                    "ok": False,
                    "coalesced_duplicate": False,
                }
            finally:
                self._active_foreground_work = None

            reply_txt = (str(res.get("reply_text") or "").strip() or no_reply)
            with async_lock:
                result_box.append(res)
                is_async_followup = handed_off_async
                done_ev.set()

            if not res.get("coalesced_duplicate"):
                self.record_stage_recent_turn(
                    {
                        "channel": "Live Spraak-actie",
                        "user_text": clean[:1200],
                        "eva_reply": reply_txt[:900],
                    }
                )
                self._append_stage_broadcast_event(
                    {
                        "kind": "work_return" if is_async_followup else "voice_delegation",
                        "title": "Vervolg uit Live Gesprek" if is_async_followup else "Antwoord uit Live Gesprek",
                        "user_text": clean[:1200],
                        "text": reply_txt,
                        "outcome": ("unknown" if reply_txt == no_reply
                                    else "failed" if res.get("ok") is False else "succeeded"),
                        "applied_changes": res.get("applied_changes") or [],
                        "conjure_panel": res.get("conjure_panel"),
                        "conjure_preset": res.get("conjure_preset"),
                        "open_spatial_tab": res.get("open_spatial_tab"),
                        "navigate_url": res.get("navigate_url"),
                        "target_client_id": origin_client_id,
                    },
                    live_followup=is_async_followup,
                )

        threading.Thread(target=_worker, daemon=True, name="eva-voice-core-turn").start()
        fast_window_s = float(os.environ.get("EVA_VOICE_FAST_ACK_SECONDS", "2.6"))
        if done_ev.wait(timeout=max(0.4, fast_window_s)):
            res_done = result_box[0] if result_box else {}
            return (str(res_done.get("reply_text") or "").strip() or no_reply)

        with async_lock:
            if result_box:
                return (str(result_box[0].get("reply_text") or "").strip() or no_reply)
            handed_off_async = True

        return "Ik pak het meteen voor je op en laat het je zo horen zodra het klaar is!"

    def check_wake_audio(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """Verify a short local speech burst for 'Hey Eva' offline via local Silero + Whisper (`0` cloud tokens)."""
        pcm_b64 = str(payload.get("audio_pcm_b64") or "")
        lang_profile = resolve_language_profile(
            str(self._load_state().get("profile", {}).get("language") or "nl-NL")
        )
        res = self._wake_daemon.check_pcm16_b64(
            pcm_b64,
            language=lang_profile.short_code,
            initial_prompt=lang_profile.wake_prompt,
        )
        client_tag = re.sub(r"[^a-zA-Z0-9_.-]+", "", str(payload.get("client_id") or "anon"))[:32] or "anon"
        if not self.dry_run_apply:
            peak_val = 0
            try:
                from array import array as _arr

                raw = base64.b64decode(pcm_b64, validate=False)
                n_b = len(raw) - (len(raw) % 2)
                if n_b >= 2:
                    s = _arr("h")
                    s.frombytes(raw[:n_b])
                    if s:
                        peak_val = max(abs(min(s)), abs(max(s)))
            except Exception:
                peak_val = 0
            sr_val = int(payload.get("src_sample_rate") or 0)
            eng = str(res.get("engine") or "local")
            print(
                f"Eva wake-check engine={eng} client={client_tag} detected={bool(res.get('detected'))} "
                f"peak={peak_val} sr={sr_val} latency_ms={res.get('latency_ms', 0)} b64_len={len(pcm_b64)}",
                flush=True,
            )
        if res.get("detected"):
            self._record_active_voice_client(payload.get("client_id"))
            if not self.dry_run_apply:
                lease_p = self.runtime_root / "model-lease" / "auth.json"
                if lease_p.is_file() or self.codex_auth_file.is_file():
                    self._realtime_hub.warm_standby_async(
                        lease_p,
                        self.codex_auth_file,
                        target_count=1,
                    )
        return res

    def transcribe_speech_audio(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """Transcribe a short Dutch speech utterance offline via local Vosk NL (`0` cloud tokens)."""
        pcm_b64 = str(payload.get("audio_pcm_b64") or "")
        res = self._wake_daemon.transcribe_pcm16_b64(pcm_b64)
        if not self.dry_run_apply:
            peak_val = 0
            try:
                from array import array as _arr

                raw = base64.b64decode(pcm_b64, validate=False)
                n_b = len(raw) - (len(raw) % 2)
                if n_b >= 2:
                    s = _arr("h")
                    s.frombytes(raw[:n_b])
                    if s:
                        peak_val = max(abs(min(s)), abs(max(s)))
            except Exception:
                peak_val = 0
            print(
                f"Eva stt peak={peak_val} empty={not bool(res.get('transcript'))} "
                f"latency_ms={res.get('latency_ms', 0)} b64_len={len(pcm_b64)}",
                flush=True,
            )
        return res

    def execute_fast_action(
        self, payload: Mapping[str, Any], *, base_origin: str | None = None
    ) -> dict[str, Any]:
        """Execute a sub-second Home Assistant or saved Python capability tool call directly."""
        tool_name = str(payload.get("tool") or "")
        args_desc = json.dumps(payload.get("args") or {}, ensure_ascii=False)[:140]
        fast_tid = self._integration_hub().start_task_entry(
            prompt=f"{tool_name}({args_desc})",
            channel="🎙️ Live Gesprek",
        )
        out = self._fastpath.execute_fast_tool(payload)
        summary_reply = str(out.get("summary_nl") or out.get("reply_text") or out.get("detail") or "").strip()
        if fast_tid:
            self._integration_hub().finish_task_entry(
                fast_tid,
                status="completed" if out.get("ok") else "failed",
                outcome=summary_reply,
                fastpath_kind=tool_name or "snelpad",
            )
        if out.get("ok") and summary_reply:
            self.record_stage_recent_turn(
                {
                    "channel": "Live Spraak-actie",
                    "user_text": f"{tool_name}({args_desc})",
                    "eva_reply": summary_reply,
                }
            )
        if out.get("ok") and tool_name == "gebruik_eigen_vaardigheid_of_kluis":
            out["stage"] = self.living_stage_snapshot(base_origin=base_origin)
        return out

    def record_stage_recent_turn(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """Persist bounded recent Live Voice / FastPath exchanges so Living Core & Telegram keep continuity."""
        state = self._load_state()
        if bool(state.get("guest_mode_active", False)):
            return {"ok": True, "stored": False, "reason": "guest_mode_active"}
        user_txt = re.sub(r"\s+", " ", str(payload.get("user_text") or "")).strip()[:1200]
        eva_txt = re.sub(r"\s+", " ", str(payload.get("eva_reply") or "")).strip()[:900]
        channel = re.sub(r"\s+", " ", str(payload.get("channel") or "Live Spraak")).strip()[:40]
        if not user_txt and not eva_txt:
            return {"ok": True, "stored": False}
        now_dt = datetime.now(UTC)
        now_iso = _utc_now_iso()
        turns_path = self._model_providers_dir() / "stage-recent-turns.json"
        merged_existing = False
        with self._lock:
            existing = _read_json_if_present(turns_path) or {"contract": "EvaStageRecentTurns/v1", "turns": []}
            rows = list(existing.get("turns") or []) if isinstance(existing.get("turns"), list) else []
            if channel in {"Live Spraak", "Live Spraak-actie"} and rows:
                for prev in reversed(rows[-3:]):
                    if not isinstance(prev, dict):
                        continue
                    prev_ch = str(prev.get("channel") or "")
                    if prev_ch not in {"Live Spraak", "Live Spraak-actie"}:
                        continue
                    prev_occ = str(prev.get("occurred_at") or "").strip()
                    age_s = 999.0
                    if prev_occ:
                        try:
                            p_dt = datetime.fromisoformat(prev_occ.replace("Z", "+00:00"))
                            age_s = abs((now_dt - p_dt).total_seconds())
                        except Exception:
                            age_s = 999.0
                    if age_s > 35.0:
                        continue
                    prev_u = str(prev.get("user_text") or "")
                    if (user_txt and prev_u and self._utterances_overlap(prev_u, user_txt)) or (not user_txt and prev_ch == "Live Spraak-actie"):
                        if len(user_txt) > len(prev_u):
                            prev["user_text"] = user_txt
                        # Preserve factual `Live Spraak-actie` Core reply if Realtime voice appended extra fluff;
                        # only replace `eva_reply` if `channel == 'Live Spraak-actie'` or previous was empty.
                        if channel == "Live Spraak-actie" and eva_txt:
                            prev["channel"] = "Live Spraak-actie"
                            prev["eva_reply"] = eva_txt
                        elif not prev.get("eva_reply") and eva_txt:
                            prev["eva_reply"] = eva_txt
                        merged_existing = True
                        break
            new_turn_id = secrets.token_hex(8)
            if not merged_existing:
                rows.append(
                    {
                        "channel": channel,
                        "user_text": user_txt,
                        "eva_reply": eva_txt,
                        "occurred_at": now_iso,
                        "turn_id": new_turn_id,
                    }
                )
            _write_json_private(
                turns_path,
                {"contract": "EvaStageRecentTurns/v1", "turns": rows[-60:]},
            )
        if user_txt and not merged_existing:
            try:
                owner_nm = str(state["profile"].get("owner_name") or "Jaap")
                self._pulse_engine().record_turn(
                    principal_id="person:jaap",
                    user_text=user_txt,
                    display_name=owner_nm,
                )
            except Exception:
                pass
            if channel == "Live Spraak" and not self.dry_run_apply:
                self._schedule_voice_memory(
                    turn_id=new_turn_id,
                    speaker_match=self._client_speaker_match(
                        payload.get("client_id"), max_age_s=self.VOICE_MEMORY_SPEAKER_WINDOW_S
                    ),
                )
        return {"ok": True, "stored": True, "merged": merged_existing, "count": min(60, len(rows))}

    VOICE_MEMORY_DELAY_S = 40.0
    # Voiceprint result must come from the same live client (per-utterance checks on the stage page).
    VOICE_MEMORY_SPEAKER_WINDOW_S = 90.0
    # Stricter than routing: with a single enrolled voice the routing threshold is permissive.
    VOICE_MEMORY_MIN_SIMILARITY_PPM = 700_000

    def _schedule_voice_memory(self, *, turn_id: str, speaker_match: Mapping[str, Any] | None) -> None:
        """Queue a pure live-voice utterance for long-term memory once its partial transcripts are merged."""
        timer = threading.Timer(
            self.VOICE_MEMORY_DELAY_S,
            self._retain_voice_turn_now,
            kwargs={"turn_id": turn_id, "speaker_match": speaker_match},
        )
        timer.daemon = True
        timer.start()

    def _retain_voice_turn_now(self, *, turn_id: str, speaker_match: Mapping[str, Any] | None) -> str:
        """Send one verified-owner live-voice exchange to Core's normal journal + memory route."""
        turns_path = self._model_providers_dir() / "stage-recent-turns.json"

        def _set_flag(flag: str | None) -> None:
            with self._lock:
                doc_f = _read_json_if_present(turns_path) or {}
                raw_f = doc_f.get("turns")
                rows_f: list[Any] = raw_f if isinstance(raw_f, list) else []
                for r in rows_f:
                    if isinstance(r, dict) and r.get("turn_id") == turn_id:
                        r.pop("memory_pending", None)
                        if flag:
                            r[flag] = True
                _write_json_private(turns_path, {"contract": "EvaStageRecentTurns/v1", "turns": rows_f[-60:]})

        try:
            state = self._load_state()
            # Fail closed: only a positive voiceprint match that resolves to the owner is stored as owner memory.
            if not isinstance(speaker_match, Mapping) or speaker_match.get("status") != "household_voice_candidate":
                return "skipped_unverified"
            aud_mode, _ = self._resolve_living_turn_audience(
                speaker_match,
                guest_mode_active=bool(state.get("guest_mode_active", False)),
            )
            if aud_mode != "owner":
                return f"skipped_{aud_mode}"
            try:
                sim_ppm = int(speaker_match.get("similarity_ppm") or 0)
            except (TypeError, ValueError):
                sim_ppm = 0
            if sim_ppm < self.VOICE_MEMORY_MIN_SIMILARITY_PPM:
                return "skipped_low_confidence"
            with self._lock:
                doc = _read_json_if_present(turns_path) or {}
                raw_rows = doc.get("turns")
                rows: list[Any] = raw_rows if isinstance(raw_rows, list) else []
                row = next((r for r in rows if isinstance(r, dict) and r.get("turn_id") == turn_id), None)
                if row is None or row.get("memory_queued") or row.get("memory_pending"):
                    return "skipped_missing_or_done"
                if row.get("channel") != "Live Spraak":
                    return "skipped_core_turn"  # merged into a Core action turn, already retained there
                text = re.sub(r"\s+", " ", str(row.get("user_text") or "")).strip()
                reply = re.sub(r"\s+", " ", str(row.get("eva_reply") or "")).strip()
                if text.startswith("[") or len(text.split()) < 4:
                    return "skipped_trivial"
                row["memory_pending"] = True
                _write_json_private(turns_path, {"contract": "EvaStageRecentTurns/v1", "turns": rows[-60:]})
            status_code, _, raw = self.open_dashboard_stream(
                method="POST",
                path="/internal/v1/dashboard/conversation/remember-voice",
                query="",
                headers={"Content-Type": "application/json", "Origin": self.core_base_url},
                body=json.dumps({"text": text[:1200], "reply": reply[:1200]}, ensure_ascii=False).encode("utf-8"),
                owner_authenticated=True,
            )
            body = raw if isinstance(raw, bytes) else b"".join(raw)
            queued = False
            if status_code == 200:
                try:
                    queued = bool(json.loads(body.decode("utf-8")).get("queued"))
                except ValueError:
                    queued = False
            _set_flag("memory_queued" if queued else None)
            outcome = "queued" if queued else ("not_admitted" if status_code == 200 else f"http_{status_code}")
            print(f"Eva voice memory outcome={outcome} words={len(text.split())}", flush=True)
            return outcome
        except Exception as exc:
            try:
                _set_flag(None)
            except Exception:
                pass
            print(f"Eva voice memory failed: {type(exc).__name__}", flush=True)
            return "failed"
    async def bridge_gemini_live_websocket(
        self, websocket: Any, *, model: str, voice: str, base_origin: str | None = None
    ) -> None:
        state = self._load_state()
        rt_cfg = state.get("realtime_voice") if isinstance(state.get("realtime_voice"), Mapping) else {}
        eff_model = model or str(rt_cfg.get("model") or "gemini-3.8-live")
        if not eff_model.startswith("gemini"):
            eff_model = "gemini-3.8-live"
        eff_voice = voice or str(rt_cfg.get("voice") or "Aoede")
        snap = await asyncio.to_thread(self.living_stage_snapshot, base_origin=base_origin)
        gem_key = await asyncio.to_thread(self._find_realtime_api_key, "gemini")
        await run_gemini_live_bridge(
            browser_ws=websocket,
            gemini_api_key=gem_key or "",
            requested_model=eff_model,
            voice=eff_voice,
            stage_snapshot=snap,
            execute_core_turn=lambda txt: self.handle_living_turn(
                {
                    "text": txt,
                    "channel": "🎙️ Gemini Live",
                    "speaker_match": self._recent_live_speaker_match(max_age_s=28.0),
                },
                base_origin=base_origin,
            ),
            set_guest_mode_fn=lambda on: self.set_guest_mode(enabled=on),
            execute_vision_look=lambda cam, q: self.handle_vision_look({"camera_hint": cam, "prompt": q}),
            execute_fast_tool=lambda fn, a: self._fastpath.execute_fast_tool({"tool": fn, "args": a}),
        )

    # ------------------------------------------------------------------
    # Main Family Wall Display (`UC-Display-SE-21`), Local LAN HTTPS (:8766) & Camera Vision Bridge
    # ------------------------------------------------------------------

    def ensure_lan_tls_cert(self) -> tuple[Path, Path]:
        """Ensure a proper Root CA (`CA:TRUE`) + signed Leaf Server Cert (`CA:FALSE`) exist for LAN HTTPS (:8766)."""
        from datetime import timedelta
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import rsa
        from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

        ca_cert_path = self.workspace / "lan-ca-cert.pem"
        ca_key_path = self.workspace / "lan-ca-key.pem"
        cert_path = self.workspace / "lan-tls-cert.pem"
        key_path = self.workspace / "lan-tls-key.pem"
        meta_path = self.workspace / "lan-tls-meta.json"
        lan_ips = sorted(set(["127.0.0.1"] + _detect_lan_ipv4s()))

        if ca_cert_path.is_file() and ca_key_path.is_file() and cert_path.is_file() and key_path.is_file():
            meta = _read_json_if_present(meta_path) or {}
            if (
                meta.get("schema") == "ca_and_leaf_v2"
                and meta.get("ips") == lan_ips
                and int(meta.get("expires_epoch") or 0) > int(time.time()) + 86400 * 7
            ):
                return cert_path, key_path

        now_dt = datetime.now(UTC)
        if ca_cert_path.is_file() and ca_key_path.is_file():
            ca_cert = x509.load_pem_x509_certificate(ca_cert_path.read_bytes())
            loaded_ca_key = serialization.load_pem_private_key(ca_key_path.read_bytes(), password=None)
            assert isinstance(loaded_ca_key, rsa.RSAPrivateKey)
            ca_key = loaded_ca_key
        else:
            ca_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
            ca_subject = x509.Name(
                [
                    x509.NameAttribute(NameOID.ORGANIZATION_NAME, "Eva Local Authority"),
                    x509.NameAttribute(NameOID.COMMON_NAME, "Eva Local LAN Root CA"),
                ]
            )
            ca_cert = (
                x509.CertificateBuilder()
                .subject_name(ca_subject)
                .issuer_name(ca_subject)
                .public_key(ca_key.public_key())
                .serial_number(x509.random_serial_number())
                .not_valid_before(now_dt - timedelta(minutes=5))
                .not_valid_after(now_dt + timedelta(days=3650))
                .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
                .add_extension(
                    x509.KeyUsage(
                        digital_signature=True,
                        content_commitment=False,
                        key_encipherment=False,
                        data_encipherment=False,
                        key_agreement=False,
                        key_cert_sign=True,
                        crl_sign=True,
                        encipher_only=False,
                        decipher_only=False,
                    ),
                    critical=True,
                )
                .add_extension(x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()), critical=False)
                .sign(ca_key, hashes.SHA256())
            )
            atomic_write_private(
                ca_key_path,
                ca_key.private_bytes(
                    encoding=serialization.Encoding.PEM,
                    format=serialization.PrivateFormat.TraditionalOpenSSL,
                    encryption_algorithm=serialization.NoEncryption(),
                ),
            )
            atomic_write_private(ca_cert_path, ca_cert.public_bytes(serialization.Encoding.PEM))

        leaf_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        leaf_subject = x509.Name(
            [
                x509.NameAttribute(NameOID.ORGANIZATION_NAME, "Eva Local Server"),
                x509.NameAttribute(NameOID.COMMON_NAME, socket.gethostname() or "eva-local"),
            ]
        )
        san_entries: list[x509.GeneralName] = [
            x509.DNSName("localhost"),
            x509.DNSName(socket.gethostname() or "eva-local"),
        ]
        for raw_ip in lan_ips:
            try:
                san_entries.append(x509.IPAddress(ipaddress.ip_address(raw_ip)))
            except ValueError:
                continue

        exp_dt = now_dt + timedelta(days=825)
        leaf_cert = (
            x509.CertificateBuilder()
            .subject_name(leaf_subject)
            .issuer_name(ca_cert.subject)
            .public_key(leaf_key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now_dt - timedelta(minutes=5))
            .not_valid_after(exp_dt)
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(
                x509.KeyUsage(
                    digital_signature=True,
                    content_commitment=False,
                    key_encipherment=True,
                    data_encipherment=False,
                    key_agreement=False,
                    key_cert_sign=False,
                    crl_sign=False,
                    encipher_only=False,
                    decipher_only=False,
                ),
                critical=True,
            )
            .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
            .add_extension(x509.SubjectAlternativeName(san_entries), critical=False)
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(leaf_key.public_key()), critical=False)
            .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), critical=False)
            .sign(ca_key, hashes.SHA256())  # type: ignore[arg-type]
        )

        key_bytes = leaf_key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.TraditionalOpenSSL,
            encryption_algorithm=serialization.NoEncryption(),
        )
        cert_chain_bytes = leaf_cert.public_bytes(serialization.Encoding.PEM) + ca_cert.public_bytes(serialization.Encoding.PEM)
        atomic_write_private(key_path, key_bytes)
        atomic_write_private(cert_path, cert_chain_bytes)
        _write_json_private(
            meta_path,
            {"schema": "ca_and_leaf_v2", "ips": lan_ips, "expires_epoch": int(exp_dt.timestamp())},
        )
        return cert_path, key_path

    def get_lan_ca_cert_pem(self) -> str:
        self.ensure_lan_tls_cert()
        ca_cert_path = self.workspace / "lan-ca-cert.pem"
        return ca_cert_path.read_text(encoding="utf-8")

    def _discover_ha_cameras_and_displays(self) -> dict[str, Any]:
        now_m = time.monotonic()
        if self._ha_cam_cache is not None and (now_m - self._ha_cam_cache[0]) < 60.0:
            return self._ha_cam_cache[1]

        out: dict[str, Any] = {"cameras": [], "display_entities": []}
        state = self._load_state()
        ha_url = str(state["modules"]["smart_home"].get("url") or "").strip().rstrip("/")
        tok_path = self._secrets_dir() / "home-assistant-token"
        if ha_url and tok_path.is_file() and self._probe_ha_health_cached() == "ok":
            try:
                token = tok_path.read_text(encoding="utf-8").strip()
                st_cam, _, raw = ha_http_request(
                    ha_url, token, "GET", "/api/states", timeout=3.0, max_bytes=2 * 1024 * 1024
                )
                if st_cam == 200 and raw:
                    items = json.loads(raw.decode("utf-8", errors="replace"))
                    if isinstance(items, list):
                        for row in items:
                            if not isinstance(row, dict):
                                continue
                            eid = str(row.get("entity_id") or "")
                            st = str(row.get("state") or "")
                            attrs = row.get("attributes") if isinstance(row.get("attributes"), dict) else {}
                            fname = str(attrs.get("friendly_name") or eid)
                            if eid.startswith("camera.") and "valetudo" not in eid and "low_resolution" not in eid and st != "unavailable":
                                out["cameras"].append({"entity_id": eid, "label": fname, "state": st, "source": "ha"})
                            low_comb = f"{eid} {fname}".lower()
                            if (
                                eid.startswith(("notify.", "switch."))
                                and any(k in low_comb for k in ("unifi_display", "uc_display", "keuken_scherm", "connect_display", "display"))
                            ):
                                out["display_entities"].append({"entity_id": eid, "label": fname, "state": st})
            except Exception:
                pass

        # Also discover vaulted UniFi Protect cameras when not already exposed via Home Assistant
        if not self.dry_run_apply:
            try:
                hub = self._integration_hub()
                existing_labels = {str(c.get("label") or "").lower() for c in out["cameras"]}
                for svc in hub.list_services():
                    if svc.get("service_kind") == "unifi_protect" and svc.get("has_credential"):
                        sid = str(svc["service_id"])
                        prot_res = hub.execute_service(sid, "summary", {})
                        for pc in prot_res.get("cameras") or []:
                            if not isinstance(pc, dict) or not pc.get("id"):
                                continue
                            pname = str(pc.get("name") or pc["id"])
                            if pname.lower() in existing_labels:
                                continue
                            out["cameras"].append(
                                {
                                    "entity_id": f"protect:{sid}:{pc['id']}",
                                    "label": pname,
                                    "state": str(pc.get("state") or "CONNECTED"),
                                    "source": "unifi_protect",
                                }
                            )
            except Exception:
                pass

        self._ha_cam_cache = (now_m, out)
        return out

    def _camera_snapshot_buffer(self) -> Any:
        from eva.adapters.connectors.camera_snapshot_buffer import CameraSnapshotRingBuffer

        return CameraSnapshotRingBuffer(self._model_providers_dir() / "camera-snapshots")

    def _recent_camera_observations(self, *, limit: int = 6) -> list[dict[str, Any]]:
        try:
            return self._camera_snapshot_buffer().list_recent(limit=limit)
        except Exception:
            return []

    def _record_camera_observation(
        self,
        *,
        entity_id: str,
        camera_label: str,
        img_bytes: bytes,
        media_type: str,
        summary_nl: str,
    ) -> None:
        try:
            from eva.adapters.connectors.home_assistant_camera import CameraSnapshot

            safe_eid = entity_id if entity_id.startswith("camera.") else f"camera.{re.sub(r'[^a-z0-9_]+', '_', entity_id.lower()).strip('_') or 'stage'}"
            ct = media_type if media_type in ("image/jpeg", "image/png", "image/webp") else "image/jpeg"
            snap = CameraSnapshot(safe_eid, ct, img_bytes, datetime.now(UTC))
            self._camera_snapshot_buffer().record_snapshot(
                snap,
                area_id=camera_label,
                camera_label=camera_label,
                scene_description=summary_nl,
                source_kind="stage_vision_look",
            )
        except Exception:
            pass

    def _fetch_single_camera_bytes(
        self, chosen_id: str, state: Mapping[str, Any]
    ) -> tuple[bytes | None, str]:
        if chosen_id.startswith("protect:"):
            parts = chosen_id.split(":", 2)
            if len(parts) == 3:
                _, sid, cam_uuid = parts
                hub = self._integration_hub()
                cfg = hub._load_service_cfg(sid)
                if cfg:
                    user, secret = hub._get_credentials(sid)
                    hdrs = hub._unifi_headers(cfg, user, secret)
                    hdrs["Accept"] = "image/jpeg, */*"
                    base_url = str(cfg["base_url"]).rstrip("/")
                    verify_tls = bool(cfg.get("verify_tls", False))
                    for p in (
                        f"/proxy/protect/integration/v1/cameras/{cam_uuid}/snapshot",
                        f"/proxy/protect/api/cameras/{cam_uuid}/snapshot?force=true",
                    ):
                        try:
                            st, r_hdrs, raw = hub._http_request(base_url, "GET", p, headers=hdrs, verify_tls=verify_tls)
                            if st == 200 and len(raw) > 512:
                                ct = (r_hdrs.get("content-type") or "image/jpeg").split(";", 1)[0].strip()
                                return raw, ct or "image/jpeg"
                        except Exception:
                            continue
            return None, "image/jpeg"

        ha_url = str(state["modules"]["smart_home"].get("url") or "").strip().rstrip("/")
        tok_path = self._secrets_dir() / "home-assistant-token"
        if chosen_id and ha_url and tok_path.is_file():
            token = tok_path.read_text(encoding="utf-8").strip()
            st_px, hdrs_px, fetched = ha_http_request(
                ha_url,
                token,
                "GET",
                f"/api/camera_proxy/{chosen_id}",
                timeout=6.0,
                max_bytes=5 * 1024 * 1024,
                extra_headers={"Accept": "image/jpeg, */*"},
            )
            if st_px == 200 and len(fetched) > 512:
                ct = hdrs_px.get("content-type") or "image/jpeg"
                return fetched, (ct.split(";", 1)[0].strip() or "image/jpeg")
        return None, "image/jpeg"

    def _main_display_status(self, state: Mapping[str, Any], *, base_origin: str | None = None) -> dict[str, Any]:
        md = dict(state.get("main_display") or {})
        disc = self._discover_ha_cameras_and_displays()
        lan_ips = _detect_lan_ipv4s()
        https_port = int(md.get("https_port") or 8766)
        best_lan_ip = lan_ips[0] if lan_ips else "127.0.0.1"
        https_base = f"https://{best_lan_ip}:{https_port}"
        primary_http, _ = self._preferred_lan_origin(base_origin)

        cam_id = str(md.get("camera_entity_id") or "")
        if not cam_id and disc["cameras"]:
            # Prefer a kitchen/living/doorbell camera automatically when available
            preferred_cam = next(
                (
                    c["entity_id"]
                    for c in disc["cameras"]
                    if any(k in c["label"].lower() for k in ("keuken", "woonkamer", "doorbell", "deurbel"))
                ),
                disc["cameras"][0]["entity_id"],
            )
            cam_id = str(preferred_cam)

        return {
            "enabled": bool(md.get("enabled", True)),
            "label": str(md.get("label") or "Keuken Hoofdscherm (UC-Display-SE-21)"),
            "room": str(md.get("room") or "keuken"),
            "camera_entity_id": cam_id,
            "camera_snapshot_url": str(md.get("camera_snapshot_url") or ""),
            "wake_entity_id": str(md.get("wake_entity_id") or "notify.keuken_scherm"),
            "https_port": https_port,
            "https_origin": https_base,
            "kiosk_preview_url": f"{primary_http}/?kiosk=1",
            "available_cameras": disc["cameras"],
            "detected_displays": disc["display_entities"],
        }

    def save_main_display_config(
        self, payload: Mapping[str, Any], *, base_origin: str | None = None
    ) -> dict[str, Any]:
        state = self._load_state()
        md = dict(state.get("main_display") or {})
        if "label" in payload:
            md["label"] = re.sub(r"\s+", " ", str(payload.get("label") or "")).strip()[:80] or md.get("label", "Hoofdscherm")
        if "room" in payload:
            md["room"] = re.sub(r"[^a-z0-9_-]+", "_", str(payload.get("room") or "keuken").lower()).strip("_") or "keuken"
        if "camera_entity_id" in payload:
            md["camera_entity_id"] = str(payload.get("camera_entity_id") or "").strip()[:120]
        if "camera_snapshot_url" in payload:
            md["camera_snapshot_url"] = str(payload.get("camera_snapshot_url") or "").strip()[:300]
        if "wake_entity_id" in payload:
            md["wake_entity_id"] = str(payload.get("wake_entity_id") or "").strip()[:120]
        state["main_display"] = md
        self._save_state(state)

        alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
        code = "EVA-DISP-" + "".join(secrets.choice(alphabet) for _ in range(12))
        with self._lock:
            self._device_invites[code] = _ApplianceInvite(self._clock() + 86400.0)

        status = self._main_display_status(state, base_origin=base_origin)
        kiosk_https_url = f"{status['https_origin']}/pair?kiosk=1#{code}"
        short_code = self._issue_short_pair_code(
            redirect_path="/?kiosk=1",
            label=str(status.get("label") or "Hoofdscherm"),
            issue_owner_session=True,
            cookie_ttl_s=365 * 86400,
        )
        return {
            "ok": True,
            "pairing_code": code,
            "short_code": short_code,
            "short_pair_url": f"{status['https_origin']}/koppel",
            "kiosk_https_url": kiosk_https_url,
            "qr_svg": render_qr_svg(kiosk_https_url),
            "main_display": status,
            "stage": self.living_stage_snapshot(base_origin=base_origin),
        }

    def wake_main_display(self) -> dict[str, Any]:
        """Wake the UC-Display-SE-21 screen via Home Assistant Companion notify or ha-unifi-connect switch."""
        state = self._load_state()
        ha_url = str(state["modules"]["smart_home"].get("url") or "").strip().rstrip("/")
        tok_path = self._secrets_dir() / "home-assistant-token"
        if not ha_url or not tok_path.is_file():
            raise ApplianceSetupError("Home Assistant is nog niet gekoppeld om het scherm te wekken.")

        wake_id = str((state.get("main_display") or {}).get("wake_entity_id") or "notify.keuken_scherm").strip()
        targets = [wake_id] if wake_id else []
        if "notify.unifi_display_for_arm64" not in targets:
            targets.append("notify.unifi_display_for_arm64")

        token = tok_path.read_text(encoding="utf-8").strip()
        triggered: list[str] = []
        for target in targets:
            if target.startswith("switch."):
                svc_path = "/api/services/switch/turn_on"
                body_obj: dict[str, Any] = {"entity_id": target}
            else:
                svc_name = target.split(".", 1)[1] if "." in target else target
                svc_path = f"/api/services/notify/{svc_name}"
                body_obj = {"message": "command_screen_on"}
            st_wk, _, _ = ha_http_request(
                ha_url, token, "POST", svc_path, body=body_obj, timeout=4.0, max_bytes=16_384
            )
            if 200 <= st_wk < 300:
                triggered.append(target)

        return {
            "ok": bool(triggered),
            "triggered": triggered,
            "detail": (
                f"Wek-signaal verstuurd naar {', '.join(triggered)}!"
                if triggered
                else "Kon geen wek-signaal afleveren bij Home Assistant."
            ),
        }

    def handle_vision_look(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """Analyze a browser/USB camera JPEG, one network camera, 'andere' (other) cameras, or 'alle' cameras."""
        from concurrent.futures import ThreadPoolExecutor
        from types import SimpleNamespace
        from eva.adapters.model.holostage_vision import HoloStageVisionBridge, HoloStageVisionError

        state_guard = self._load_state()
        if bool(state_guard.get("guest_mode_active", False)):
            return {
                "ok": True,
                "camera_label": "Privéschild actief",
                "summary_nl": (
                    "De visite-modus (Privéschild) staat op dit moment aan, dus ik bekijk geen huiscamera's "
                    "totdat je het privéschild weer uitzet."
                ),
                "latency_ms": 1,
                "model": "privacy_shield",
            }

        raw_b64 = str(payload.get("image_jpeg_b64") or "").strip()
        cam_hint = str(payload.get("camera_hint") or "").strip().lower()
        prompt_q = str(payload.get("prompt") or "Beschrijf vlot en warm in het Nederlands wat of wie je ziet.").strip()[:280]

        lease_path = self.runtime_root / "model-lease" / "auth.json"
        if not lease_path.is_file() and self.codex_auth_file.is_file():
            lease_path = self.codex_auth_file

        def _analyze_bytes(frame_bytes: bytes, mime: str) -> Any:
            settings_ns = (
                SimpleNamespace(conversation_auth_file=str(lease_path))
                if lease_path.is_file()
                else None
            )
            bridge = HoloStageVisionBridge.from_runtime_settings(settings_ns)
            return bridge.analyze_frame(frame_bytes, media_type=mime, focus_hint=prompt_q)

        img_bytes: bytes | None = None
        media_type = "image/jpeg"
        cam_label = "Lokale camera"
        chosen_id = str(payload.get("camera_entity_id") or "").strip()

        if raw_b64:
            if "," in raw_b64 and raw_b64.startswith("data:"):
                raw_b64 = raw_b64.split(",", 1)[1]
            try:
                img_bytes = base64.b64decode(raw_b64, validate=False)
            except Exception as exc:
                raise ApplianceSetupError("Ongeldig camerabeeld ontvangen") from exc

        if not img_bytes:
            state = self._load_state()
            md_status = self._main_display_status(state)
            cams = list(md_status["available_cameras"])
            combined_q = f"{cam_hint} {prompt_q.lower()}"
            wants_other = bool(
                re.search(r"\b(?:andere|overige|rest|nog\s+meer)\b", cam_hint)
                or re.search(r"\b(?:andere\s+camera|overige\s+camera|rest\s+van\s+de\s+camera)\b", combined_q)
            )
            wants_all = bool(
                re.search(r"\b(?:alle|allemaal|overzicht|elke|rondje)\b", cam_hint)
                or re.search(r"\b(?:alle\s+camera|overzicht\s+van\s+(?:de\s+|alle\s+)?camera)\b", combined_q)
            )

            if (wants_other or wants_all) and cams:
                targets = list(cams)
                if wants_other:
                    if len(cams) == 1:
                        only_lbl = str(cams[0].get("label") or cams[0].get("entity_id"))
                        return {
                            "ok": True,
                            "camera_label": only_lbl,
                            "summary_nl": (
                                f"Ik zie op dit moment alleen camera '{only_lbl}' gekoppeld staan; "
                                "er zijn nog geen andere camera's zichtbaar in Home Assistant of UniFi Protect."
                            ),
                            "latency_ms": 1,
                            "model": "local",
                        }
                    recent_obs = self._recent_camera_observations(limit=3)
                    if recent_obs:
                        last_eid = str(recent_obs[0].get("camera_entity_id") or "")
                        last_lbl = str(recent_obs[0].get("camera_label") or "").lower()
                        filtered = [
                            c
                            for c in cams
                            if str(c.get("entity_id")) != last_eid
                            and str(c.get("label") or "").lower() != last_lbl
                        ]
                        if filtered:
                            targets = filtered
                targets = targets[:5]
                t_multi = time.monotonic()

                def _inspect_cam(c_item: dict[str, Any]) -> dict[str, Any] | None:
                    cid = str(c_item["entity_id"])
                    clbl = str(c_item.get("label") or cid)
                    b_raw, b_ct = self._fetch_single_camera_bytes(cid, state)
                    if not b_raw:
                        return None
                    rec = _analyze_bytes(b_raw, b_ct)
                    self._record_camera_observation(
                        entity_id=cid,
                        camera_label=clbl,
                        img_bytes=b_raw,
                        media_type=b_ct,
                        summary_nl=rec.summary_nl,
                    )
                    return {"entity_id": cid, "label": clbl, "summary_nl": rec.summary_nl, "model": rec.model}

                try:
                    with ThreadPoolExecutor(max_workers=min(4, max(1, len(targets)))) as pool:
                        results = [r for r in pool.map(_inspect_cam, targets) if r is not None]
                except HoloStageVisionError as exc:
                    raise ApplianceSetupError(str(exc), status_code=502) from exc

                if not results:
                    raise ApplianceSetupError("Kon geen actuele snapshots ophalen van de gekoppelde camera's.")
                combined_summary = " ".join(f"Op {r['label']}: {r['summary_nl']}" for r in results)
                label_hdr = "Overige camera's" if wants_other else f"Alle camera's ({len(results)})"
                return {
                    "ok": True,
                    "camera_label": f"{label_hdr}: {', '.join(r['label'] for r in results)}",
                    "summary_nl": combined_summary,
                    "observations": results,
                    "latency_ms": max(1, round((time.monotonic() - t_multi) * 1000)),
                    "model": results[0]["model"],
                }

            if not chosen_id and cam_hint and cams:
                aliases = {
                    "voordeur": ("doorbell", "deurbel", "voordeur", "entree"),
                    "deurbel": ("doorbell", "deurbel", "voordeur", "entree"),
                    "tuin": ("tuin", "achtertuin", "garden", "achter", "overkapping", "terras"),
                    "achter": ("achtertuin", "achter", "tuin", "overkapping"),
                    "oprit": ("oprit", "driveway", "garage", "voorzijde", "straat"),
                    "garage": ("garage", "oprit", "schuur", "berging"),
                    "schuur": ("schuur", "berging", "garage"),
                    "keuken": ("keuken", "kitchen"),
                    "woonkamer": ("woonkamer", "huiskamer", "living", "beneden"),
                    "kantoor": ("kantoor", "werkkamer"),
                    "lola": ("lola",),
                }
                terms: list[str] = [cam_hint]
                for key, vals in aliases.items():
                    if key in cam_hint:
                        terms.extend(vals)
                terms.extend(
                    w for w in re.split(r"\W+", cam_hint) if len(w) >= 3 and w not in {"camera", "beeld", "van", "bij"}
                )
                matched = next(
                    (
                        c
                        for c in cams
                        if any(t in f"{c['entity_id']} {c['label']}".lower() for t in dict.fromkeys(terms))
                    ),
                    None,
                )
                if matched:
                    chosen_id = str(matched["entity_id"])
                    cam_label = str(matched["label"])
                else:
                    avail_names = ", ".join(str(c.get("label") or c.get("entity_id")) for c in cams)
                    return {
                        "ok": True,
                        "camera_label": "Beschikbare camera's",
                        "summary_nl": (
                            f"Ik zie geen camera met de naam '{cam_hint}'. "
                            f"De gekoppelde camera's waar ik op kan kijken zijn: {avail_names}."
                        ),
                        "latency_ms": 1,
                        "model": "local",
                    }

            if not chosen_id:
                chosen_id = str(md_status["camera_entity_id"] or (cams[0]["entity_id"] if cams else ""))
                match_def = next((c for c in cams if c["entity_id"] == chosen_id), None)
                if match_def:
                    cam_label = str(match_def["label"])

            if chosen_id:
                fetched, fetched_ct = self._fetch_single_camera_bytes(chosen_id, state)
                if fetched:
                    img_bytes = fetched
                    media_type = fetched_ct
                    if cam_label == "Lokale camera":
                        cam_label = chosen_id

        if not img_bytes:
            raise ApplianceSetupError(
                "Geen camerabeeld beschikbaar. Kies bij 🖥️ Hoofdscherm een Home Assistant / UniFi Protect camera of geef cameratoestemming."
            )

        try:
            receipt = _analyze_bytes(img_bytes, media_type)
        except HoloStageVisionError as exc:
            raise ApplianceSetupError(str(exc), status_code=502) from exc

        self._record_camera_observation(
            entity_id=chosen_id or "camera.stage_lokaal",
            camera_label=cam_label,
            img_bytes=img_bytes,
            media_type=media_type,
            summary_nl=receipt.summary_nl,
        )

        return {
            "ok": True,
            "camera_label": cam_label,
            "summary_nl": receipt.summary_nl,
            "latency_ms": receipt.latency_ms,
            "model": receipt.model,
        }

    def stream_living_turn_ndjson(
        self, payload: Mapping[str, Any], *, base_origin: str | None = None
    ) -> Iterator[bytes]:
        """Stream NDJSON turn with automatic Dutch 'tussenzinnetje' after 1.1s if Core is busy with tools/recall."""
        from eva.application.holostage import SentenceBoundaryChunker
        from queue import Empty, SimpleQueue

        raw_text = str(payload.get("text") or payload.get("message") or "").strip()
        self._record_active_voice_client(payload.get("client_id"))
        stream_channel = str(payload.get("channel") or "💬 Gesprek")
        state = self._load_state()
        owner_nm = str(state["profile"].get("owner_name") or "Jaap")
        q: SimpleQueue[dict[str, Any] | None] = SimpleQueue()
        stream_task_id = (
            self._integration_hub().start_task_entry(prompt=raw_text, channel=stream_channel)
            if self._should_log_as_task(raw_text) and not bool(payload.get("preset_id"))
            else ""
        )

        def _worker() -> None:
            try:
                low = raw_text.lower()
                is_special = (
                    not raw_text
                    or bool(payload.get("preset_id"))
                    or raw_text.startswith("/")
                    or detect_living_intent(raw_text)["kind"] != "none"
                    or self._detect_module_or_hey_eva_intent(raw_text) is not None
                )
                if is_special or self.dry_run_apply:
                    out = self.handle_living_turn({**payload, "_skip_task_ledger": bool(stream_task_id)}, base_origin=base_origin)
                    if stream_task_id:
                        self._integration_hub().finish_task_entry(
                            stream_task_id,
                            status="completed",
                            outcome=str(out.get("reply_text") or ""),
                        )
                    if out.get("reply_text"):
                        q.put({"type": "speech_clause", "text": out["reply_text"]})
                    q.put({"type": "final", **out})
                    return

                fast_hit = self._fastpath.try_fast_conversational_turn(
                    raw_text,
                    owner_name=owner_nm,
                    guest_mode=bool(self._read_household_view().get("guest_mode_active", False)),
                )
                if fast_hit is not None and fast_hit.get("reply_text"):
                    reply_fast = str(fast_hit["reply_text"])
                    if stream_task_id:
                        self._integration_hub().finish_task_entry(
                            stream_task_id,
                            status="completed",
                            outcome=reply_fast,
                            fastpath_kind=str(fast_hit.get("fastpath_kind") or "snelpad"),
                        )
                    self.record_stage_recent_turn(
                        {
                            "channel": "3D-Podium",
                            "user_text": raw_text,
                            "eva_reply": reply_fast,
                        }
                    )
                    q.put({"type": "delta", "text": reply_fast})
                    q.put({"type": "speech_clause", "text": reply_fast})
                    q.put(
                        {
                            "type": "final",
                            "ok": True,
                            "reply_text": reply_fast,
                            "fastpath_kind": fast_hit.get("fastpath_kind"),
                            "latency_ms": fast_hit.get("latency_ms"),
                            "applied_changes": list(fast_hit.get("applied_changes") or []),
                            "conjure_panel": None,
                            "conjure_preset": None,
                            "open_spatial_tab": fast_hit.get("open_spatial_tab"),
                            "navigate_url": fast_hit.get("navigate_url"),
                            "close_live_session": bool(fast_hit.get("close_live_session")),
                            "stage": self.living_stage_snapshot(base_origin=base_origin),
                        }
                    )
                    return

                pend_before = self._integration_hub().get_pending_connection()
                prev_req_at = (pend_before or {}).get("requested_at")
                if stream_task_id:
                    self._integration_hub().update_task_activity(
                        stream_task_id,
                        "🧠 Eva denkt na en voert direct de benodigde actie uit…",
                    )

                raw_sp_stream = payload.get("speaker_match")
                sp_stream = (
                    dict(raw_sp_stream)
                    if isinstance(raw_sp_stream, Mapping)
                    else self._recent_live_speaker_match(max_age_s=28.0)
                )
                guest_shield_stream = bool(self._load_state().get("guest_mode_active", False))
                aud_mode_s, aud_mid_s = self._resolve_living_turn_audience(
                    sp_stream if isinstance(sp_stream, Mapping) else None,
                    guest_mode_active=guest_shield_stream,
                )
                stream_core_text = raw_text[:980]
                if (
                    aud_mode_s != "guest"
                    and isinstance(sp_stream, Mapping)
                    and sp_stream.get("status") == "household_voice_candidate"
                ):
                    sp_nm = re.sub(r"[^\w\s-]", "", str(sp_stream.get("display_name") or "")).strip()[:40]
                    sp_pct = int(sp_stream.get("similarity_pct") or 0)
                    if sp_nm:
                        stream_core_text = (
                            f"[Stemherkenning deze spreekbeurt: de huidige spreker is {sp_nm} ({sp_pct}% stemmatch)] "
                            f"{raw_text}"
                        )[:980]

                if aud_mode_s == "owner":
                    stream_path = "/internal/v1/dashboard/conversation/respond"
                    stream_body: dict[str, Any] = {"text": stream_core_text}
                else:
                    stream_path = "/internal/v1/dashboard/conversation/room-respond"
                    stream_body = {"text": stream_core_text, "audience_mode": aud_mode_s}
                    if aud_mid_s:
                        stream_body["member_id"] = aud_mid_s

                status_code, _, stream_or_bytes = self.open_dashboard_stream(
                    method="POST",
                    path=stream_path,
                    query="",
                    headers={
                        "Content-Type": "application/json",
                        "Accept": "application/x-ndjson",
                        "Origin": self.core_base_url,
                    },
                    body=json.dumps(stream_body, ensure_ascii=False).encode("utf-8"),
                    owner_authenticated=True,
                )
                if status_code != 200 or isinstance(stream_or_bytes, bytes):
                    out = self.handle_living_turn({**payload, "_skip_task_ledger": bool(stream_task_id)}, base_origin=base_origin)
                    if stream_task_id:
                        self._integration_hub().finish_task_entry(
                            stream_task_id,
                            status="completed",
                            outcome=str(out.get("reply_text") or ""),
                        )
                    if out.get("reply_text"):
                        q.put({"type": "speech_clause", "text": out["reply_text"]})
                    q.put({"type": "final", **out})
                    return

                chunker = SentenceBoundaryChunker(first_clause_min_words=4, steady_min_words=8)
                deltas: list[str] = []
                final_text = ""
                stream_err_code: str | None = None
                wrote_activity_shown = False
                for raw_line in stream_or_bytes:
                    line = raw_line.decode("utf-8", errors="replace").strip()
                    if not line:
                        continue
                    try:
                        ev = json.loads(line)
                    except ValueError:
                        continue
                    if ev.get("contract") == "EvaTextDelta/v1" and isinstance(ev.get("text"), str):
                        if not wrote_activity_shown and stream_task_id:
                            wrote_activity_shown = True
                            self._integration_hub().update_task_activity(
                                stream_task_id,
                                "✍️ Eva formuleert en schrijft haar antwoord…",
                            )
                        delta = ev["text"]
                        deltas.append(delta)
                        q.put({"type": "delta", "text": delta})
                        for clause in chunker.feed(delta):
                            if re.search(r"[A-Za-z0-9À-ÿ]", clause):
                                q.put({"type": "speech_clause", "text": clause})
                    elif ev.get("contract") == "EvaInternalGroundedReply/v1":
                        final_text = str(ev.get("text") or "").strip()
                    elif ev.get("contract") == "EvaTextStreamError/v1":
                        stream_err_code = str(ev.get("code") or "stream_error")

                for rem in chunker.flush():
                    if re.search(r"[A-Za-z0-9À-ÿ]", rem):
                        q.put({"type": "speech_clause", "text": rem})

                reply_text = final_text or "".join(deltas).strip()
                if not reply_text and stream_err_code:
                    reply_text = (
                        "Mijn taalmodel meldde tijdelijk een gebruikslimiet — probeer het over een paar tellen gerust opnieuw."
                        if stream_err_code == "provider_rate_limited"
                        else "Mijn antwoord werd halverwege onderbroken bij het ophalen van de gegevens — vraag het gerust nog een keer!"
                    )
                    q.put({"type": "speech_clause", "text": reply_text})
                conjure_panel: str | None = None
                conjure_preset: str | None = None
                pend_after = self._integration_hub().get_pending_connection()
                if pend_after and pend_after.get("requested_at") != prev_req_at:
                    conjure_panel = "integrations"
                    conjure_preset = str(pend_after.get("service_kind") or "auto")
                elif re.search(r"\b(?:koppel|koppelen|verbind|verbinden|aansluiten|instellen)\b", low):
                    sh_cfg = self._load_state()["modules"]["smart_home"]
                    ha_already = bool(sh_cfg.get("enabled") and (self._secrets_dir() / "home-assistant-token").is_file())
                    if ("home assistant" in low or "homeassistant" in low) and (not ha_already or "opnieuw" in low or "token" in low):
                        conjure_panel = "smart_home"
                        conjure_preset = "home_assistant"

                if stream_task_id:
                    self._integration_hub().finish_task_entry(
                        stream_task_id,
                        status="failed" if stream_err_code else "completed",
                        outcome=reply_text,
                    )

                q.put(
                    {
                        "type": "final",
                        "ok": True,
                        "reply_text": reply_text,
                        "applied_changes": [],
                        "conjure_panel": conjure_panel,
                        "conjure_preset": conjure_preset,
                        "stage": self.living_stage_snapshot(base_origin=base_origin),
                    }
                )
                if raw_text:
                    try:
                        self._pulse_engine().record_turn(
                            principal_id="person:jaap",
                            user_text=raw_text,
                            display_name=owner_nm,
                        )
                    except Exception:
                        pass
            except Exception as exc:
                if stream_task_id:
                    self._integration_hub().finish_task_entry(
                        stream_task_id,
                        status="failed",
                        outcome=str(exc),
                    )
                q.put({"type": "error", "detail": str(exc)})
            finally:
                q.put(None)

        threading.Thread(target=_worker, daemon=True, name="eva-living-turn-stream").start()
        filler_sent = False
        first_speech_seen = False
        low_for_filler = raw_text.lower()
        is_action_query = any(
            k in low_for_filler
            for k in (
                "kijk", "check", "zoek", "lamp", "weer", "camera", "bouw", "maak", "koppel",
                "verbind", "agenda", "mail", "unifi", "protect", "home assistant", "sensor", "stroom",
            )
        )
        is_social_ack = (
            not is_action_query
            and "?" not in raw_text
            and len(raw_text.split()) <= 8
            and bool(
                re.search(
                    r"\b(?:hoi|hallo|hey|goedemorgen|goedemiddag|goedenavond|welterusten|dankjewel|dank\s+je|bedankt|top|super|prima|ok[eé]|fijn|doei)\b",
                    low_for_filler,
                )
            )
        )
        filler_delay_s = 999.0 if is_social_ack else (1.25 if is_action_query else 3.40)
        t0 = time.monotonic()
        last_progress_emit = t0
        self._active_foreground_work = (t0, raw_text[:140])
        try:
            while True:
                try:
                    item = q.get(timeout=0.35)
                except Empty:
                    elapsed_now = time.monotonic() - t0
                    if not filler_sent and not first_speech_seen and raw_text and elapsed_now >= filler_delay_s:
                        filler_sent = True
                        last_progress_emit = time.monotonic()
                        filler_txt = pick_dutch_filler_phrase(raw_text, owner_nm)
                        yield (json.dumps({"type": "filler", "text": filler_txt}, ensure_ascii=False) + "\n").encode("utf-8")
                    elif not first_speech_seen and raw_text and (time.monotonic() - last_progress_emit) >= 6.0:
                        last_progress_emit = time.monotonic()
                        secs = int(round(elapsed_now))
                        latest_step_lbl = ""
                        try:
                            led = self._integration_hub().get_task_ledger()
                            act_item = next((x for x in (led.get("items") or []) if x.get("status") == "running"), None)
                            if act_item and act_item.get("steps"):
                                latest_step_lbl = str(act_item["steps"][-1].get("label") or "")
                        except Exception:
                            pass
                        prog_txt = (
                            f"🛠️ Eva ({secs}s) · {latest_step_lbl}"
                            if latest_step_lbl
                            else f"🛠️ Eva is je opdracht nu aan het uitvoeren ({secs}s)…"
                        )
                        yield (
                            json.dumps(
                                {
                                    "type": "progress",
                                    "elapsed_s": secs,
                                    "latest_step": latest_step_lbl,
                                    "text": prog_txt,
                                },
                                ensure_ascii=False,
                            )
                            + "\n"
                        ).encode("utf-8")
                    continue
                if item is None:
                    return
                if item.get("type") in {"speech_clause", "delta", "final"}:
                    first_speech_seen = True
                yield (json.dumps(item, ensure_ascii=False) + "\n").encode("utf-8")
        finally:
            self._active_foreground_work = None

    def poll_proactive_stage_messages(self, payload: Mapping[str, Any] | None = None) -> dict[str, Any]:
        """Drain proactive inbox into shared multi-device broadcast ring so open PC tabs never steal phone callbacks."""
        inbox = self.runtime_root / "work" / "model-providers" / "proactive-inbox.json"
        fresh_rows: list[dict[str, Any]] = []
        with self._lock:
            if inbox.is_file() and not inbox.is_symlink():
                try:
                    parsed = json.loads(inbox.read_text(encoding="utf-8"))
                    fresh_rows = (
                        [r for r in parsed if isinstance(r, dict) and str(r.get("text") or "").strip()]
                        if isinstance(parsed, list)
                        else []
                    )
                except (OSError, ValueError):
                    fresh_rows = []
                if fresh_rows:
                    try:
                        _write_text_private(inbox, "[]\n")
                    except OSError:
                        pass

        for r in fresh_rows[:10]:
            self._append_stage_broadcast_event(
                {
                    "id": str(r.get("id") or f"pro_{int(time.time() * 1000)}_{secrets.token_hex(3)}"),
                    "kind": "proactive",
                    "title": str(r.get("title") or "💡 Eva denkt met je mee"),
                    "text": str(r.get("text") or "").strip(),
                }
            )

        if isinstance(payload, Mapping) and isinstance(payload.get("broadcast_event"), Mapping):
            be = payload["broadcast_event"]
            if str(be.get("text") or "").strip():
                self._append_stage_broadcast_event(be)

        active_fg = getattr(self, "_active_foreground_work", None)
        latest_step_now = ""
        try:
            led_now = self._integration_hub().get_task_ledger()
            act_rec = next((x for x in (led_now.get("items") or []) if x.get("status") == "running"), None)
            if act_rec and act_rec.get("steps"):
                latest_step_now = str(act_rec["steps"][-1].get("label") or "")
        except Exception:
            pass
        active_work_info = (
            {
                "running": True,
                "elapsed_s": max(1, int(round(time.monotonic() - float(active_fg[0])))),
                "label": str(active_fg[1]),
                "latest_step": latest_step_now,
            }
            if isinstance(active_fg, tuple) and len(active_fg) == 2
            else {"running": False, "elapsed_s": 0, "label": "", "latest_step": ""}
        )
        active_voice_cid = self._get_active_voice_client()
        since_ms = int(payload.get("since_ms") or 0) if isinstance(payload, Mapping) else 0
        if since_ms > 0:
            now_ms = int(time.time() * 1000)
            cutoff_ms = now_ms - 600_000
            with self._lock:
                recent = [
                    dict(x)
                    for x in self._stage_broadcast_events
                    if int(x.get("created_ms") or 0) >= max(since_ms, cutoff_ms)
                ]
            return {
                "ok": True,
                "messages": recent[-16:],
                "active_work": active_work_info,
                "active_voice_client_id": active_voice_cid,
            }
        return {
            "ok": True,
            "messages": fresh_rows[:10],
            "active_work": active_work_info,
            "active_voice_client_id": active_voice_cid,
        }

    def toggle_stage_spatial_card_item(
        self, card_id: str, payload: Mapping[str, Any], *, base_origin: str | None = None
    ) -> dict[str, Any]:
        idx = int(payload.get("item_index", 0))
        res = self._integration_hub().toggle_spatial_card_item(card_id, idx)
        res["stage"] = self.living_stage_snapshot(base_origin=base_origin)
        return res

    def dismiss_stage_spatial_card(
        self, card_id: str, *, base_origin: str | None = None
    ) -> dict[str, Any]:
        res = self._integration_hub().dismiss_spatial_card(card_id)
        res["stage"] = self.living_stage_snapshot(base_origin=base_origin)
        return res

    def mutate_stage_family_board(
        self, payload: Mapping[str, Any], *, base_origin: str | None = None
    ) -> dict[str, Any]:
        res = self._integration_hub().mutate_family_board_ui(payload)
        res["stage"] = self.living_stage_snapshot(base_origin=base_origin)
        return res

    def _wall_dashboard_store(self) -> Any:
        from eva.operations.wall_dashboard import WallDashboardStore

        return WallDashboardStore(self._model_providers_dir() / "wall-dashboard-config.json")

    def wall_as_default_kiosk(self) -> bool:
        return bool(self._wall_dashboard_store().load().get("wall_as_default_kiosk", False))

    def wall_dashboard_snapshot(self) -> dict[str, Any]:
        from eva.operations.wall_dashboard import build_wall_dashboard_snapshot

        state = self._load_state()
        ha_url = str(state["modules"]["smart_home"].get("url") or "").strip().rstrip("/")
        tok_path = self._secrets_dir() / "home-assistant-token"
        ha_requester = None
        if ha_url and tok_path.is_file() and not self.dry_run_apply:
            token = tok_path.read_text(encoding="utf-8").strip()
            if token and self._probe_ha_health_cached() == "ok":
                def _ha_req(method: str, path: str, timeout: float) -> tuple[int, bytes]:
                    st_code, _, raw = ha_http_request(
                        ha_url, token, method, path, timeout=timeout, max_bytes=2 * 1024 * 1024
                    )
                    return st_code, raw

                ha_requester = _ha_req

        installation_name = str(state["profile"].get("installation_name") or "Eva thuis")
        snap = build_wall_dashboard_snapshot(
            store=self._wall_dashboard_store(),
            family_board=self._integration_hub().get_family_board(),
            ha_requester=ha_requester,
            installation_name=installation_name,
        )
        snap["server_boot_id"] = self._server_boot_id
        snap["language"] = resolve_language_profile(str(state["profile"].get("language") or "nl-NL")).code
        raw_rt_cfg = state.get("realtime_voice")
        rt_cfg: Mapping[str, Any] = raw_rt_cfg if isinstance(raw_rt_cfg, Mapping) else {}
        rt_model = str(rt_cfg.get("model") or "gpt-realtime-2.1")
        rt_spec = VALID_REALTIME_MODELS.get(rt_model) or VALID_REALTIME_MODELS["gpt-realtime-2.1"]
        snap["realtime_voice"] = {
            "model": rt_model if rt_model in VALID_REALTIME_MODELS else "gpt-realtime-2.1",
            "voice": str(rt_cfg.get("voice") or rt_spec["default_voice"]),
            "voices": list(rt_spec["voices"]),
        }
        hub = self._integration_hub()
        snap["live_tasks"] = hub.get_task_ledger()
        snap["automations"] = hub.list_scheduled_automations()
        return snap

    def update_wall_dashboard_config(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        saved = self._wall_dashboard_store().update_config(payload, updated_by="owner")
        return {"ok": True, "config": saved, "snapshot": self.wall_dashboard_snapshot()}

    def mutate_wall_dashboard_event(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        action = str(payload.get("action") or "add").strip().lower()
        store = self._wall_dashboard_store()
        try:
            if action == "remove":
                res = store.remove_event(
                    str(payload.get("id") or payload.get("title") or ""),
                    updated_by="owner",
                )
            else:
                res = store.add_event(payload, updated_by="owner")
        except ValueError as exc:
            raise ApplianceSetupError(str(exc), status_code=400) from exc
        res["snapshot"] = self.wall_dashboard_snapshot()
        return res

    def toggle_wall_ha_entity(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        entity_id = str(payload.get("entity_id") or "").strip().lower()
        if not re.match(r"^(light|switch|scene)\.[a-z0-9_]+$", entity_id):
            raise ApplianceSetupError("Alleen light.*, switch.* of scene.* zijn toegestaan op het wandscherm.", status_code=400)
        state = self._load_state()
        ha_url = str(state["modules"]["smart_home"].get("url") or "").strip().rstrip("/")
        tok_path = self._secrets_dir() / "home-assistant-token"
        if not ha_url or not tok_path.is_file():
            raise ApplianceSetupError("Home Assistant is nog niet gekoppeld.", status_code=400)
        domain = entity_id.split(".", 1)[0]
        service_name = "turn_on" if domain == "scene" else "toggle"
        token = tok_path.read_text(encoding="utf-8").strip()
        st_code, _, _ = ha_http_request(
            ha_url,
            token,
            "POST",
            f"/api/services/{domain}/{service_name}",
            body={"entity_id": entity_id},
            timeout=3.5,
        )
        if st_code not in {200, 201}:
            raise ApplianceSetupError(f"Home Assistant reageerde met status {st_code}.", status_code=502)
        return {"ok": True, "entity_id": entity_id, "snapshot": self.wall_dashboard_snapshot()}

    def decide_stage_jarvis_action(
        self, action_id: str, payload: Mapping[str, Any], *, base_origin: str | None = None
    ) -> dict[str, Any]:
        decision_raw = str(payload.get("decision") or "confirm").strip().lower()
        decision = "confirm" if decision_raw == "confirm" else "dismiss"
        updated = self._pulse_engine().decide_jarvis_staged_action(action_id, decision=decision)
        return {
            "ok": True,
            "action_id": updated.action_id,
            "status": updated.status,
            "title_nl": updated.title_nl,
            "stage": self.living_stage_snapshot(base_origin=base_origin),
        }

    @staticmethod
    def _should_log_as_task(raw_text: str) -> bool:
        clean = (raw_text or "").strip()
        if not clean or clean.startswith("/"):
            return False
        words = clean.split()
        if len(words) <= 4 and "?" not in clean:
            low = clean.lower().rstrip("!.,")
            if re.fullmatch(
                r"(?:hoi|hallo|hey|goedemorgen|goedemiddag|goedenavond|welterusten|slaap\s+lekker|doei(?:\s+doei)?|doeg|tot\s+(?:zo|straks|ziens)|dankjewel|dank\s+je|bedankt|top|super|prima|ok[eé])(?:\s+eva)?",
                low,
            ):
                return False
        return True

    def _fetch_delegated_worker_tasks_cached(self) -> list[dict[str, Any]]:
        now_m = time.monotonic()
        cached = getattr(self, "_worker_runs_cache", None)
        if cached is not None:
            ttl = 0.8 if any(x.get("status") == "running" for x in cached[1]) else 4.0
            if (now_m - cached[0]) < ttl:
                return list(cached[1])
        dsn_file = self._secrets_dir() / "database-dsn"
        if self.dry_run_apply or not dsn_file.is_file():
            return []
        out: list[dict[str, Any]] = []
        try:
            dsn = dsn_file.read_text(encoding="utf-8").strip()
            engine = getattr(self, "_worker_db_engine", None)
            if engine is None or getattr(self, "_worker_db_dsn", "") != dsn:
                if engine is not None:
                    try:
                        engine.dispose()
                    except Exception:
                        pass
                engine = sa.create_engine(
                    sqlalchemy_postgres_dsn(dsn),
                    pool_pre_ping=True,
                    connect_args={"connect_timeout": 2},
                )
                self._worker_db_engine = engine
                self._worker_db_dsn = dsn
            ev_rows: list[Any] = []
            with engine.connect() as conn:
                rows = conn.execute(
                    sa.text(
                        "SELECT work_id, title, summary, state, result_payload, usage_payload, error_code, "
                        "created_at, call_started_at, completed_at, updated_at "
                        "FROM eva_core.delegated_work_runs "
                        "ORDER BY updated_at DESC LIMIT 8"
                    )
                ).mappings().all()
                if rows:
                    c_times = [r["created_at"] for r in rows if hasattr(r.get("created_at"), "astimezone")]
                    if c_times:
                        ev_rows_desc = conn.execute(
                            sa.text(
                                "SELECT event_type, thread_id, operation_id, payload, occurred_at "
                                "FROM eva_core.operational_events "
                                "WHERE occurred_at >= :min_t "
                                "AND (event_type LIKE 'CONVERSATION_MODEL_%' OR event_type LIKE '%WORK%' OR event_type LIKE '%ACTION%') "
                                "ORDER BY occurred_at DESC LIMIT 240"
                            ),
                            {"min_t": min(c_times)},
                        ).mappings().all()
                        ev_rows = list(reversed(ev_rows_desc))
            now_dt = datetime.now(UTC)
            for r in rows:
                work_id_str = str(r.get("work_id") or "")
                st_raw = str(r.get("state") or "")
                # CRITICAL: PostgreSQL `delegated_work_runs.state` uses `'admitted'` & `'call_started'` for running work,
                # and `'succeeded'` & `'verified'` for completed work!
                is_run = st_raw in {"admitted", "call_started", "queued", "claimed", "running"}
                is_ok = st_raw in {"succeeded", "verified", "completed", "delivered"}
                status = "running" if is_run else ("completed" if is_ok else "failed")
                c_at = r.get("created_at")
                s_at = r.get("call_started_at") or c_at
                fin_at = r.get("completed_at")
                started_iso = s_at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ") if hasattr(s_at, "astimezone") else _utc_now_iso()
                elapsed_s = 0.0
                if hasattr(s_at, "astimezone"):
                    end_ref = fin_at if hasattr(fin_at, "astimezone") else now_dt
                    elapsed_s = round(max(1.0, (end_ref - s_at).total_seconds()), 1)
                res_p = r.get("result_payload")
                outcome_txt = ""
                if isinstance(res_p, Mapping):
                    outcome_txt = str(res_p.get("summary") or res_p.get("output") or "").strip()[:360]
                if not outcome_txt and r.get("error_code"):
                    outcome_txt = f"Worker-status: {st_raw} ({r['error_code']})"
                elif not outcome_txt and is_run:
                    outcome_txt = (
                        "Wachtrij geaccepteerd — achtergrond-worker pakt taak op…"
                        if st_raw == "admitted"
                        else f"Achtergrond-worker voert stappen uit ({int(round(elapsed_s))}s bezig, limiet 20 min)…"
                    )
                usage_p = r.get("usage_payload")
                tool_calls_cnt = int(usage_p.get("tool_calls") or 0) if isinstance(usage_p, Mapping) else 0
                model_att_cnt = (
                    int((usage_p.get("completed_model_responses") or usage_p.get("model_attempts")) or 0)
                    if isinstance(usage_p, Mapping)
                    else 0
                )

                steps_list: list[dict[str, Any]] = [
                    {
                        "step_id": "wk_admit",
                        "at": c_at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ") if hasattr(c_at, "astimezone") else started_iso,
                        "tool": "delegated_work",
                        "state": "running" if st_raw == "admitted" else "done",
                        "label": "📥 Opdracht aangenomen in achtergrond-worker",
                        "ok": True,
                        "elapsed_ms": 0,
                        "detail": str(r.get("summary") or "")[:110],
                    }
                ]
                cur_activity = (
                    "📥 Taak klaargezet voor achtergrond-worker…"
                    if st_raw == "admitted"
                    else ("🧠 Diepe kern denkt na en voert tools uit…" if is_run else "")
                )
                if hasattr(s_at, "astimezone"):
                    end_win = fin_at if hasattr(fin_at, "astimezone") else now_dt
                    step_no = 0
                    for ev in ev_rows:
                        occ = ev.get("occurred_at")
                        if not hasattr(occ, "astimezone") or occ < c_at or occ > end_win:
                            continue
                        et = str(ev.get("event_type") or "")
                        pl = ev.get("payload") if isinstance(ev.get("payload"), Mapping) else {}
                        pdata = pl.get("data") if isinstance(pl.get("data"), Mapping) else {}
                        if et.startswith("CONVERSATION_MODEL_"):
                            ev_conv = str(pdata.get("conversation_id") or "")
                            ev_msg = str(pdata.get("message_id") or "")
                            if not ev_conv.startswith(("background-accounting:", "initiative-task:")):
                                continue
                            if work_id_str and (work_id_str not in ev_conv and work_id_str not in ev_msg):
                                continue
                        if et == "CONVERSATION_MODEL_ADMITTED":
                            step_no += 1
                            steps_list.append(
                                {
                                    "step_id": f"wk_mdl_{step_no}",
                                    "at": occ.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                                    "tool": "model_step",
                                    "state": "running" if is_run else "done",
                                    "label": f"🧠 Denk- & planstap {step_no} gestart",
                                    "ok": True,
                                    "elapsed_ms": 0,
                                    "detail": "",
                                }
                            )
                            if is_run:
                                cur_activity = f"🧠 Denk- & planstap {step_no} wordt nu uitgevoerd…"
                        elif et == "CONVERSATION_MODEL_RECORDED":
                            u_ev = pdata.get("usage") if isinstance(pdata.get("usage"), Mapping) else {}
                            tc_ev = int(u_ev.get("tool_calls") or 0)
                            if steps_list and str(steps_list[-1].get("step_id", "")).startswith("wk_mdl_"):
                                steps_list[-1]["state"] = "done"
                                steps_list[-1]["label"] = f"✓ Denkstap {step_no or 1} voltooid"
                                steps_list[-1]["detail"] = f"{tc_ev} tool-actie(s)" if tc_ev else "analyse gereed"
                            if is_run:
                                cur_activity = "🛠️ Tools uitvoeren / volgende stap voorbereiden…"
                if not is_run and (tool_calls_cnt or model_att_cnt) and len(steps_list) == 1:
                    steps_list.append(
                        {
                            "step_id": "wk_done_sum",
                            "at": fin_at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ") if hasattr(fin_at, "astimezone") else started_iso,
                            "tool": "delegated_work",
                            "state": "done" if status == "completed" else "failed",
                            "label": f"{'✓' if status == 'completed' else '⚠️'} Uitgevoerd ({model_att_cnt} denkstappen, {tool_calls_cnt} tool-aanroepen)",
                            "ok": status == "completed",
                            "elapsed_ms": int(elapsed_s * 1000),
                            "detail": "",
                        }
                    )

                title_txt = str(r.get("title") or r.get("summary") or r.get("work_id") or "Achtergrondtaak").strip()
                s_epoch_ms = int(s_at.timestamp() * 1000) if hasattr(s_at, "timestamp") else int(time.time() * 1000)
                f_epoch_ms = int(fin_at.timestamp() * 1000) if hasattr(fin_at, "timestamp") else int(now_dt.timestamp() * 1000)
                out.append(
                    {
                        "task_id": str(r.get("work_id") or ""),
                        "prompt": title_txt[:260],
                        "channel": "⚙️ Achtergrond-Worker",
                        "status": status,
                        "current_activity": cur_activity,
                        "started_at": started_iso,
                        "started_epoch_ms": s_epoch_ms,
                        "_end_epoch_ms": f_epoch_ms,
                        "updated_at": r["updated_at"].astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ") if hasattr(r.get("updated_at"), "astimezone") else started_iso,
                        "completed_at": fin_at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ") if hasattr(fin_at, "astimezone") else None,
                        "duration_s": elapsed_s if not is_run else None,
                        "elapsed_s": int(round(elapsed_s)) if is_run else elapsed_s,
                        "steps": steps_list[-10:],
                        "outcome": outcome_txt,
                    }
                )
        except Exception:
            pass
        self._worker_runs_cache = (now_m, out)
        return out

    def _tasks_stage_summary(self, *, guest_mode: bool = False) -> dict[str, Any]:
        if guest_mode:
            return {"active_count": 0, "items": []}
        led = self._integration_hub().get_task_ledger()
        led_items = [dict(x) for x in (led.get("items") or [])]
        worker_items = [dict(x) for x in self._fetch_delegated_worker_tasks_cached()]

        # Merge standalone `tsk_bg_...` MCP Gateway tool steps into the matching active/recent worker card
        # so the user sees EVERY exact Python/shell/Atelier/AIDE² tool call live inside the worker task!
        consumed_bg_ids: set[str] = set()
        for wk in worker_items:
            w_start = int(wk.get("started_epoch_ms") or 0) - 2000
            w_end = int(wk.get("_end_epoch_ms") or int(time.time() * 1000)) + 2000
            merged_steps = list(wk.get("steps") or [])
            for li in led_items:
                ltid = str(li.get("task_id") or "")
                if not ltid.startswith("tsk_bg_"):
                    continue
                l_start = int(li.get("started_epoch_ms") or 0)
                if w_start <= l_start <= w_end:
                    consumed_bg_ids.add(ltid)
                    for st in (li.get("steps") or []):
                        merged_steps.append(st)
                    if wk.get("status") == "running" and li.get("current_activity"):
                        wk["current_activity"] = li["current_activity"]
            merged_steps.sort(key=lambda s: str(s.get("at") or ""))
            wk["steps"] = merged_steps[-10:]

        filtered_led = [x for x in led_items if str(x.get("task_id") or "") not in consumed_bg_ids]
        combined = filtered_led + worker_items
        combined.sort(
            key=lambda x: (
                0 if x.get("status") == "running" else 1,
                -int(x.get("started_epoch_ms") or 0),
            )
        )
        seen_ids: set[str] = set()
        deduped: list[dict[str, Any]] = []
        active_cnt = 0
        for item in combined:
            tid = str(item.get("task_id") or "")
            if not tid or tid in seen_ids:
                continue
            seen_ids.add(tid)
            if item.get("status") == "running":
                active_cnt += 1
            deduped.append(item)
        return {
            "active_count": active_cnt,
            "items": deduped[:18],
        }

    def clear_stage_tasks(self, *, base_origin: str | None = None) -> dict[str, Any]:
        res = self._integration_hub().clear_finished_tasks()
        res["stage"] = self.living_stage_snapshot(base_origin=base_origin)
        return res

    def _autonomy_stage_summary(self, *, guest_mode: bool = False) -> dict[str, Any]:
        if guest_mode:
            return {
                "running": False,
                "last_auto_cycle_at": "",
                "missions": [],
                "thoughts": [],
                "creations": [],
                "all_creations": [],
                "browser": {
                    "active": False,
                    "url": "",
                    "title": "",
                    "updated_at": "",
                    "has_screenshot": False,
                },
            }
        hub = self._integration_hub()
        auto_st = hub.get_autonomous_state()
        return {
            "running": bool(self._auto_cycle_running),
            "last_auto_cycle_at": str(auto_st.get("last_auto_cycle_at") or ""),
            "missions": list(auto_st.get("missions") or []),
            "thoughts": list(auto_st.get("thoughts") or []),
            "creations": hub.list_creations(include_hidden=False),
            "all_creations": hub.list_creations(include_hidden=True),
            "browser": hub.get_live_browser_state(),
            "aide2": hub.aide2.summary(),
        }

    def serve_creation_artifact(self, slug: str) -> tuple[bytes, str, str]:
        state = self._load_state()
        if bool(state.get("guest_mode_active", False)):
            raise ApplianceSetupError("Privéschild actief: Atelier-creaties zijn tijdelijk afgeschermd.", status_code=403)
        res = self._integration_hub().get_creation_artifact(slug)
        if res is None:
            raise ApplianceSetupError("Creatie niet gevonden in Eva's Atelier", status_code=404)
        return res

    def dismiss_stage_creation(
        self, slug: str, *, base_origin: str | None = None
    ) -> dict[str, Any]:
        res = self._integration_hub().dismiss_creation(slug)
        res["stage"] = self.living_stage_snapshot(base_origin=base_origin)
        return res

    def read_stage_browser_screenshot(self) -> bytes:
        state = self._load_state()
        if bool(state.get("guest_mode_active", False)):
            raise ApplianceSetupError("Privéschild actief", status_code=403)
        shot_file = self._integration_hub().browser_shot_file
        if not shot_file.is_file() or shot_file.is_symlink():
            raise ApplianceSetupError("Nog geen live browser-screenshot beschikbaar", status_code=404)
        return shot_file.read_bytes()

    def deliver_proactive_telegram_to_owner(
        self,
        text: str,
        *,
        source: str = "autonomous_mind",
        now_local: datetime | None = None,
        cooldown_seconds: int | None = None,
    ) -> dict[str, Any]:
        """Deliver a bounded, quiet-hours-aware proactive Telegram update to the owner (#5)."""
        import hashlib
        from zoneinfo import ZoneInfo

        clean = re.sub(r"\s+", " ", (text or "").strip())
        if not clean:
            return {"sent": False, "reason": "empty"}

        state = self._load_state()
        if bool(state.get("guest_mode_active", False)):
            return {"sent": False, "reason": "guest_mode"}

        if not bool(state.get("modules", {}).get("telegram", {}).get("enabled", False)):
            return {"sent": False, "reason": "telegram_disabled"}

        tok_path = self._secrets_dir() / "telegram-bot-token"
        if not tok_path.is_file():
            return {"sent": False, "reason": "no_bot_token"}
        bot_token = tok_path.read_text(encoding="utf-8").strip()
        if not bot_token:
            return {"sent": False, "reason": "empty_bot_token"}

        contacts = self._load_telegram_contacts(state["ids"])
        owner_contact = next(
            (c for c in contacts if str(c.get("role") or "") == "owner" and c.get("telegram_user_id")),
            None,
        )
        if owner_contact is None:
            return {"sent": False, "reason": "no_owner_contact"}
        owner_uid = int(owner_contact["telegram_user_id"])

        local_dt = now_local or datetime.now(ZoneInfo("Europe/Amsterdam"))
        minute_of_day = local_dt.hour * 60 + local_dt.minute
        # Respect household quiet hours (22:30 - 07:30) unless urgent
        if source != "urgent_incident" and (minute_of_day >= 22 * 60 + 30 or minute_of_day < 7 * 60 + 30):
            return {"sent": False, "reason": "quiet_hours"}

        # Do not duplicate onto Telegram while the owner is actively speaking on the web/UniFi screen
        if source != "urgent_incident" and self._get_active_voice_client(max_age_s=180.0):
            return {"sent": False, "reason": "active_voice_screen"}

        default_cd = int(os.environ.get("EVA_PROACTIVE_TELEGRAM_COOLDOWN_S", "1800"))
        effective_cd = cooldown_seconds if cooldown_seconds is not None else (60 if source == "work_return" else default_cd)
        msg_hash = hashlib.sha256(clean.casefold().encode("utf-8")).hexdigest()[:24]
        state_file = self.runtime_root / "work" / "model-providers" / "proactive-telegram-state.json"
        now_epoch = int(local_dt.timestamp())

        with self._lock:
            prev: dict[str, Any] = {}
            if state_file.is_file() and not state_file.is_symlink():
                try:
                    loaded = json.loads(state_file.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict):
                        prev = loaded
                except (OSError, ValueError):
                    prev = {}
            recent_hashes = [str(h) for h in (prev.get("recent_hashes") or []) if isinstance(h, str)]
            last_sent = int(prev.get("last_sent_epoch") or 0)
            if msg_hash in recent_hashes:
                return {"sent": False, "reason": "duplicate"}
            if effective_cd > 0 and last_sent > 0 and (now_epoch - last_sent) < effective_cd:
                return {"sent": False, "reason": "cooldown"}

        if self.dry_run_apply:
            return {"sent": False, "reason": "dry_run"}

        prefix = "✅ Afgerond: " if source == "work_return" else "💡 "
        body_txt = f"{prefix}{clean}"[:1200]
        try:
            ok_tg = self._telegram_api_post(
                bot_token,
                "sendMessage",
                {"chat_id": owner_uid, "text": body_txt},
                timeout=5.0,
            )
        except Exception:
            return {"sent": False, "reason": "telegram_error"}

        if not ok_tg:
            return {"sent": False, "reason": "telegram_rejected"}

        with self._lock:
            updated_hashes = (recent_hashes + [msg_hash])[-12:]
            _write_text_private(
                state_file,
                json.dumps(
                    {
                        "last_sent_epoch": now_epoch,
                        "last_source": source,
                        "recent_hashes": updated_hashes,
                    },
                    ensure_ascii=False,
                    indent=2,
                )
                + "\n",
            )
        return {"sent": True, "chat_id": owner_uid, "source": source}

    def _queue_proactive_stage_message(self, text: str, *, source: str = "autonomous_mind") -> None:
        clean = (text or "").strip()
        if not clean:
            return
        inbox = self.runtime_root / "work" / "model-providers" / "proactive-inbox.json"
        with self._lock:
            rows: list[dict[str, Any]] = []
            if inbox.is_file() and not inbox.is_symlink():
                try:
                    parsed = json.loads(inbox.read_text(encoding="utf-8"))
                    if isinstance(parsed, list):
                        rows = [r for r in parsed if isinstance(r, dict) and str(r.get("text") or "").strip()]
                except (OSError, ValueError):
                    rows = []
            rows.append(
                {
                    "id": "auto_" + secrets.token_hex(4),
                    "text": clean[:650],
                    "source": source,
                    "created_at": _utc_now_iso(),
                }
            )
            _write_text_private(inbox, json.dumps(rows[-10:], ensure_ascii=False) + "\n")
        import logging as _logging

        try:
            tg_res = self.deliver_proactive_telegram_to_owner(clean, source=source)
            if isinstance(tg_res, dict) and not tg_res.get("sent"):
                _logging.getLogger(__name__).info(
                    "Proactive Telegram skipped (%s): %s", source, tg_res.get("reason")
                )
        except Exception as exc:
            _logging.getLogger(__name__).warning(
                "Proactive Telegram delivery error (%s): %s", source, exc
            )
        try:
            self.deliver_proactive_web_push(clean, source=source)
        except Exception:
            pass

    def _web_push_manager(self) -> Any:
        if self._web_push_mgr is None:
            from eva.operations.web_push import WebPushManager

            self._web_push_mgr = WebPushManager(
                workspace_dir=self.workspace,
                secrets_dir=self._secrets_dir(),
                dry_run=self.dry_run_apply,
            )
        return self._web_push_mgr

    def web_push_status(self) -> dict[str, Any]:
        return self._web_push_manager().public_status()

    def subscribe_web_push(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        try:
            return self._web_push_manager().subscribe(payload)
        except ValueError as exc:
            raise ApplianceSetupError(str(exc), status_code=400) from exc

    def unsubscribe_web_push(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        return self._web_push_manager().unsubscribe(payload)

    def send_test_web_push(self, payload: Mapping[str, Any] | None = None) -> dict[str, Any]:
        char_cfg = self._load_character()
        eva_name = str(char_cfg.get("display_name") or "Eva").strip() or "Eva"
        custom_body = str((payload or {}).get("body") or "").strip()
        body = custom_body or f"Hoi! Pushmeldingen van {eva_name} Pocket staan actief op dit apparaat."
        return self._web_push_manager().send_notification(
            title=f"{eva_name} Pocket",
            body=body,
            url="/?pocket=1",
            tag="eva-pocket-test",
        )

    def deliver_proactive_web_push(
        self,
        text: str,
        *,
        source: str = "autonomous_mind",
        now_local: datetime | None = None,
    ) -> dict[str, Any]:
        """Deliver a proactive notification via Eva Pocket Web Push respecting guest mode and quiet hours."""
        from zoneinfo import ZoneInfo

        clean = (text or "").strip()
        if not clean:
            return {"sent": 0, "reason": "empty"}
        state = self._load_state()
        if state.get("guest_mode_active") or (state.get("living") or {}).get("guest_mode"):
            return {"sent": 0, "reason": "guest_mode"}
        local_dt = now_local or datetime.now(ZoneInfo("Europe/Amsterdam"))
        hm = (local_dt.hour, local_dt.minute)
        if hm >= (22, 30) or hm < (7, 30):
            return {"sent": 0, "reason": "quiet_hours"}
        char_cfg = self._load_character()
        eva_name = str(char_cfg.get("display_name") or "Eva").strip() or "Eva"
        return self._web_push_manager().send_notification(
            title=eva_name,
            body=clean[:400],
            url="/?pocket=1",
            tag=f"eva-{source[:24]}",
        )

    def run_autonomous_mind_cycle(
        self,
        payload: Mapping[str, Any] | None = None,
        *,
        focus_hint: str = "",
        force: bool = False,
        async_trigger: bool = False,
        base_origin: str | None = None,
    ) -> dict[str, Any]:
        """Wake Eva's executive mind to independently research, browse, build in her Atelier, and log her real thoughts."""
        from zoneinfo import ZoneInfo

        if isinstance(payload, Mapping):
            focus_hint = str(payload.get("focus_hint") or focus_hint).strip()
            if "force" in payload:
                force = bool(payload.get("force"))
            if "async" in payload:
                async_trigger = bool(payload.get("async"))

        state = self._load_state()
        if bool(state.get("guest_mode_active", False)):
            return {
                "ok": False,
                "skipped": "guest_mode",
                "detail": "Privéschild staat aan; autonome cyclus overgeslagen.",
                "stage": self.living_stage_snapshot(base_origin=base_origin),
            }

        if async_trigger:
            if self._auto_cycle_running:
                return {
                    "ok": True,
                    "started": False,
                    "already_running": True,
                    "detail": "Eva is op dit moment al zelfstandig aan het onderzoeken en bouwen!",
                    "stage": self.living_stage_snapshot(base_origin=base_origin),
                }
            self._auto_cycle_running = True
            threading.Thread(
                target=self._execute_autonomous_mind_cycle_sync,
                kwargs={"focus_hint": focus_hint, "force": True},
                daemon=True,
                name="eva-autonomous-pulse-once",
            ).start()
            return {
                "ok": True,
                "started": True,
                "detail": "Eva denkt nu zelf na, opent haar browser en bouwt een live creatie in het Atelier…",
                "stage": self.living_stage_snapshot(base_origin=base_origin),
            }

        res = self._execute_autonomous_mind_cycle_sync(focus_hint=focus_hint, force=force)
        res["stage"] = self.living_stage_snapshot(base_origin=base_origin)
        return res

    def _execute_autonomous_mind_cycle_sync(
        self, *, focus_hint: str = "", force: bool = False
    ) -> dict[str, Any]:
        from zoneinfo import ZoneInfo

        if not self._auto_mind_lock.acquire(blocking=False):
            return {"ok": True, "already_running": True, "detail": "Autonome cyclus draait al."}
        self._auto_cycle_running = True
        try:
            state = self._load_state()
            hub = self._integration_hub()
            auto_st = hub.get_autonomous_state()
            if not force and auto_st.get("last_auto_cycle_at"):
                try:
                    prev_dt = datetime.fromisoformat(str(auto_st["last_auto_cycle_at"]).replace("Z", "+00:00"))
                    if (datetime.now(UTC) - prev_dt).total_seconds() < 14_400:
                        return {"ok": True, "skipped": "recent_cycle", "detail": "Recent al autonoom gedraaid."}
                except ValueError:
                    pass

            # First run active AIDE² self-diagnostics & automatic self-healing
            diag = hub.aide2.diagnose_and_self_heal(auto_repair=True)
            open_inc = diag.get("open_incidents") or []
            active_missions = [
                m
                for m in (auto_st.get("missions") or [])
                if isinstance(m, dict)
                and str(m.get("status") or "actief").lower() not in {"afgerond", "completed", "done", "gesloten"}
            ]
            if not force and not focus_hint and not open_inc and not active_missions:
                hub.record_autonomous_thought(
                    titel="Stille gezondheidscheck",
                    tekst="Geen open systeemincidenten of openstaande autonome missies; geen onnodige achtergrond-tokenronde gestart.",
                )
                return {
                    "ok": True,
                    "skipped": "nothing_open",
                    "detail": "Geen open incidenten of missies — rustige controle zonder LLM-tokens.",
                }
            inc_hint = (
                f" Open fout(en): {open_inc[0].get('source')} (id={open_inc[0].get('incident_id')}) -> {str(open_inc[0].get('error_text') or '')[:90]}."
                if open_inc
                else ""
            )

            now_nl = datetime.now(ZoneInfo("Europe/Amsterdam")).strftime("%Y-%m-%d %H:%M")
            owner_nm = str(state["profile"].get("owner_name") or "Jaap").strip() or "Jaap"
            fam_list = [str(x).strip() for x in (state["profile"].get("family_members") or ["Lola"]) if str(x).strip()]
            hh_names = f"{owner_nm} & {', '.join(fam_list)}" if fam_list else owner_nm
            existing_slugs = ", ".join(c.get("slug", "") for c in hub.list_creations()[:4]) or "nog geen"
            existing_caps = ", ".join(c.get("capability_id", "") for c in hub.list_capabilities()[:4]) or "nog geen"
            hint_part = f" Richting: {focus_hint[:140]}." if focus_hint else ""
            prompt = (
                f"[AIDE² AUTONOME ZELF-EVOLUTIE & ONDERNEMING {now_nl} · {hh_names}]{hint_part}{inc_hint} "
                f"Skills: {existing_caps}. Creaties: {existing_slugs}. "
                "Handel direct zelfstandig zonder vragen te stellen: "
                "1) Gebruik `aide2_zelfontwikkeling_en_herstel` om een daadwerkelijk openstaand incident te verhelpen (of sluit achterhaalde eenmalige fouten met `sluit_incident`), of bouw/verbeter bij een expliciete missie gericht een echte vaardigheid zonder oude voorbeeldfuncties te herhalen. "
                "2) Bouw of verbeter zo passend een interactieve webapp in `maak_en_publiceer_creatie` of gebruik `bestuur_echte_browser`. "
                "3) Log je inzicht in `beheer_autonome_missies` en vat in 2 warme zinnen samen wat je zelf hebt hersteld of verbeterd."
            )[:960]

            auto_task_id = hub.start_task_entry(
                prompt=f"Autonome AIDE² & Atelier cyclus{': ' + focus_hint[:80] if focus_hint else ''}",
                channel="⚡ Autonoom",
            )
            try:
                turn_res = self.test_live_contact({"text": prompt})
                reply_text = str(turn_res.get("reply_text") or "").strip()
                hub.finish_task_entry(auto_task_id, status="completed", outcome=reply_text)
            except Exception as exc_auto:
                hub.finish_task_entry(auto_task_id, status="failed", outcome=str(exc_auto))
                raise
            latest_creations = hub.list_creations()
            newest_slug = str(latest_creations[0].get("slug") or "") if latest_creations else ""
            hub.record_autonomous_cycle_completion(
                fallback_thought=reply_text,
                latest_creation_slug=newest_slug,
            )
            if reply_text:
                self._queue_proactive_stage_message(reply_text, source="autonomous_mind")
                self.record_stage_recent_turn(
                    {
                        "channel": "Autonome-Puls",
                        "user_text": f"[Eigen initiatief{': ' + focus_hint[:80] if focus_hint else ''}]",
                        "eva_reply": reply_text,
                    }
                )
            return {
                "ok": True,
                "reply_text": reply_text,
                "latest_creation_slug": newest_slug,
                "latency_ms": turn_res.get("latency_ms", 0),
            }
        finally:
            self._auto_cycle_running = False
            self._auto_mind_lock.release()

    def _autonomous_mind_daemon_loop(self) -> None:
        """Background heartbeat: runs due daily automations every 60s (0 LLM tokens) and wakes Eva during daytime."""
        from zoneinfo import ZoneInfo

        time.sleep(28.0)
        while True:
            try:
                state = self._load_state()
                tz_name = str(state.get("profile", {}).get("time_zone") or "Europe/Amsterdam")
                # 1. Deterministic scheduled daily/interval automations (0 LLM tokens, live-logged to task-ledger)
                self._integration_hub().run_due_scheduled_automations(tz_name=tz_name)
                # 2. Periodic daytime free-will heartbeat
                now_nl = datetime.now(ZoneInfo(tz_name))
                if 7 <= now_nl.hour <= 22:
                    char = self._load_character()
                    if (
                        not bool(state.get("guest_mode_active", False))
                        and char.get("proactivity", "balanced") != "quiet"
                        and self._runtime_health().get("core_ready")
                    ):
                        auto_st = self._integration_hub().get_autonomous_state()
                        should_wake = not bool(auto_st.get("last_auto_cycle_at"))
                        if not should_wake:
                            try:
                                prev_dt = datetime.fromisoformat(
                                    str(auto_st["last_auto_cycle_at"]).replace("Z", "+00:00")
                                )
                                should_wake = (datetime.now(UTC) - prev_dt).total_seconds() >= 14_400
                            except ValueError:
                                should_wake = True
                        if should_wake:
                            self._execute_autonomous_mind_cycle_sync(force=False)
            except Exception:
                pass
            time.sleep(60.0)


__all__ = [
    "ApplianceSetupError",
    "ApplianceSetupService",
    "HINDSIGHT_IMAGES_BY_ARCH",
    "POSTGRES_IMAGE",
    "is_local_network_client",
]
