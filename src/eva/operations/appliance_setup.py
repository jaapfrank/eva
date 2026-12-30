"""Host-side orchestration for Eva's 1-click character, module, and appliance wizard."""

from __future__ import annotations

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
import subprocess
import sys
import threading
import time
from typing import Any, Callable, Generator, Iterator, Literal, Mapping
from urllib.parse import urlsplit
from uuid import uuid4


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
from eva.application.task_runtime import engine as _appliance_engine
from eva.application.appliance_setup import (
    CHARACTER_PRESETS,
    DASHBOARD_DOCUMENT_PATHS,
    HARDWARE_TIERS,
    MODULE_CATALOG,
    HardwareTier,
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
from eva.contracts.runtime_budget import RuntimeResourceBudget
from eva.operations.identity_pack_lifecycle import IdentityPackLifecycleError, bootstrap_identity_authority
from eva.operations.appliance_core_reply import PROVIDER_RATE_LIMITED, read_core_reply, spoken_result, unconfirmed_reply_message
from eva.application.character_style import PRIVATE_FILE, STYLE_FILE, humour_axis, public_axes
from eva.operations.character_examples import GROUNDING_RULE, build_example_responses, refresh_stale_tone
from eva.operations.appliance_family_calendar_setup import home_assistant_connection_inputs, update_family_calendar_env
from eva.operations.appliance_database_layout import database_layout
from eva.operations.appliance_memory import hindsight_allocator_env, postgres_cache_mb
from eva.operations.appliance_fastpath import ApplianceFastPathEngine, LocalDutchWakeWordDaemon
from eva.operations.voice_speaker_routing import (
    begin_speaker_probe, bind_live_call_client, clear_live_speaker_match, finish_speaker_probe, prepare_shared_voice_core_turn,
    record_live_speaker_match, recent_live_speaker_match, live_codex_reply, start_async_speaker_probe,
)
from eva.adapters.connectors.home_assistant_family_calendar import FAMILY_CALENDAR_ENV, configured_family_calendar_entity
from eva.adapters.connectors.home_assistant_rooms import ha_http_request, ha_ws_url
from eva.operations.appliance_mcp_gateway import UniversalIntegrationHub, build_appliance_gateway_catalog, detect_local_unifi_console, ensure_gateway_runtime_files
from eva.operations.appliance_foreground_work import ApplianceForegroundWork
from eva.operations.appliance_stage_connections import has_linked_services
from eva.operations.appliance_pocket_voice import PocketVoiceHandoff
from eva.data_paths import configured_data_dir, wizard_codex_auth_file
from eva.operations.appliance_realtime_voice import (
    current_codex_voice_call,
    REALTIME_MODEL_CATALOG,
    SUPPORTED_LANGUAGES_PUBLIC,
    RealtimeVoiceHub,
    VALID_REALTIME_MODELS,
    resolve_language_profile,
    synthesize_neural_dutch_mp3,
)
from eva.operations.installer_identity_lifecycle import InstallerIdentityLifecycle
from eva.operations.installer_identity_storage import (
    atomic_write_private,
    read_private_artifact,
)
from eva.operations.installer_safety import require_owner_only_directory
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
        "ab6613a96956bc6af104a80a1ae15c6dbaa1ec32619aa194d9b3270a908798ee"
    ),
    "arm64": (
        "ghcr.io/vectorize-io/hindsight@sha256:"
        "173c2d5c0960995231f722bcb93ac66a73b22ddf3fd97ba797538e49b9f022c4"
    ),
}

_MAX_PAIRING_ATTEMPTS = 5
_PAIRING_WINDOW_SECONDS = 60.0
_SESSION_TTL_SECONDS = 12 * 3600
_LIVE_CORE_REPLY_SECONDS = 50.0
_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_URL_RE = re.compile(r"https://[A-Za-z0-9._~:/?#\[\]@!$&'()*+,;=%-]+")
_DEVICE_CODE_RE = re.compile(r"\b[A-Z0-9]{4,5}-[A-Z0-9]{4,5}\b")
_ALL_OPTIONAL_PROVIDER_IDS = ("telegram", "home_assistant", "agentmail")


class _PendingVoiceMatch(dict[str, Any]):
    """Only the live ordering gate may publish this result. Never retain the PCM."""
    __slots__ = ("_fusion",)

    def __init__(self, fusion, pcm):
        super().__init__(fusion.speaker.match_pcm(pcm))
        self._fusion = fusion
        self["similarity_pct"] = max(0, min(100, round(int(self.get("similarity_ppm", 0)) / 10_000)))

    def commit_presence(self) -> None:
        self._fusion.apply_voice_match(self)


class ApplianceSetupError(RuntimeError):
    """Domain/operational error presented safely to the wizard UI."""

    def __init__(self, message: str, *, status_code: int = 400, error_code: str | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.error_code = error_code


def _payload_sha256(value: Mapping[str, Any]) -> str:
    return canonical_sha256(dict(value))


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
    return _appliance_engine().client_permitted(remote_host, False)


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


def _host_capacity() -> tuple[int, float]:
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
    return cpu_count, ram_gib


def _detect_host_hardware() -> dict[str, Any]:
    cpu_count, ram_gib = _host_capacity()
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
_SESSION_FORMS = _PAIRED_OWNER_FORMS | {"main_display"}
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


def _stream_lines(resp: http.client.HTTPResponse, conn: http.client.HTTPConnection) -> Iterator[bytes]:
    """Relay bounded stream chunks and release the connection on close or failure."""
    try:
        while line := resp.readline(65_536):
            yield line
    finally:
        conn.close()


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
        self.codex_auth_file = codex_auth_file or wizard_codex_auth_file(self.runtime_root)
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
        from eva.operations.stage_turns import StageTurns
        self._stage_turns = StageTurns()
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
        # The display has its own wake word. Only dedicated speech hosts opt in to a warm worker.
        self._wake_daemon = LocalDutchWakeWordDaemon(
            self.runtime_root, auto_warm=not dry_run_apply and os.environ.get("EVA_WARM_LOCAL_STT") == "1",
        )
        self._fastpath = ApplianceFastPathEngine(
            runtime_root=self.runtime_root,
            ha_config_loader=lambda: dict(self._load_state()["modules"]["smart_home"]),
        )
        self._ha_cam_cache: tuple[float, dict[str, Any]] | None = None
        self._auto_mind_lock = threading.Lock()
        self._auto_cycle_running = False
        self._foreground_work = ApplianceForegroundWork()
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
            # Background automations, briefings & health checks now run in unified EvaHeartbeat (#101).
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
        if self.dry_run_apply or configured_data_dir() is not None or os.name == "nt" or not (self.runtime_root / "runtime.env").is_file():
            return
        try:
            try:
                self._sync_household_head_settings()
            except Exception:
                pass
            # Boot may heal services already installed. Only an explicit updater
            # may admit or activate a different source version.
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
        self._sessions, self._session_wall_expiries, self._paired_devices = (
            _appliance_engine().restore_sessions(
                _read_json_if_present(self._sessions_path()), int(time.time()), self._clock(),
                _SESSION_FORMS, _ApplianceDevice,
            )
        )

    def _persist_sessions_unlocked(self) -> None:
        active, devices, snapshot = _appliance_engine().persist_sessions(
            self._session_wall_expiries, self._paired_devices, int(time.time()),
        )
        _write_json_private(self._sessions_path(), snapshot)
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
            valid, refresh = _appliance_engine().renew_session(
                self._sessions, self._session_wall_expiries, self._paired_devices,
                tok_sha, now, now_wall, _SESSION_TTL_SECONDS,
            )
            if refresh:
                threading.Thread(
                    target=self._persist_sessions_safe_bg,
                    name="eva-session-flush",
                    daemon=True,
                ).start()
            return valid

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
        if not _appliance_engine().client_permitted(remote_host, True):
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

    def _default_state(self, stored: dict[str, Any] | None = None) -> dict[str, Any]:
        # Loading settings must never enumerate network adapters or probe disk usage.
        hardware = (stored or {}).get("hardware")
        if isinstance(hardware, dict) and "tier" in hardware:
            tier = hardware["tier"]
        else:
            cpu_count, ram_gib = _host_capacity()
            tier = recommend_hardware_tier(ram_gib, cpu_count)
        env = _parse_env_file(self.runtime_root / "runtime.env")
        calendar = configured_family_calendar_entity(env.get(FAMILY_CALENDAR_ENV, "")) or ""
        return _appliance_engine().setup_state(env, tier, calendar, stored)

    def _load_state(self) -> dict[str, Any]:
        return self._default_state(_read_json_if_present(self._state_path()))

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
        return _appliance_engine().setup_axes(preset_id, proactivity)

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
        return _appliance_engine().setup_style(
            dict(display_name=display_name, owner_name=owner_name, family_members=family_members,
                 preset_id=preset_id, proactivity=proactivity, temperament=temperament,
                 voice_qualities=voice_qualities, humour=humour, persona_note=persona_note,
                 axes=dict(axes) if isinstance(axes, Mapping) else None),
            GROUNDING_RULE, build_example_responses,
        )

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
            "contract": "EvaCharacterLive/v1", "updated_at": _utc_now_iso(),
            "display_name": str(character.get("display_name") or "Eva"), "preset_id": preset_id,
            "proactivity": rich["personality_axes"]["proactivity"],
            "temperament": temperament,
            "voice_qualities": voice_qualities,
            "humour": humour,
            **rich,
        }
        try:
            directory = self._model_providers_dir()
            _write_json_private(directory / PRIVATE_FILE, live_doc)
            _write_json_private(directory / STYLE_FILE, public_axes(live_doc))
        except (OSError, RuntimeError, ValueError) as exc:
            raise ApplianceSetupError("Eva’s karakter kon niet voor alle gesprekken worden bijgewerkt.") from exc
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
        except (OSError, http.client.HTTPException):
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
        installed = (self.runtime_root / "runtime.env").is_file()
        secrets_dir = self.runtime_root / "secrets"
        token_present = (secrets_dir / "dashboard-token").is_file()
        dash_ready = (hz_status == 200 and token_present) or self._http_get_json(f"{self.dashboard_proxy_url}/internal/v1/dashboard/status")[0] == 200
        tg_ready = (
            (secrets_dir / "telegram-bot-token").is_file()
            and (secrets_dir / "telegram-principal-bindings.json").is_file()
        )
        out_rt = _appliance_engine().setup_health(
            installed, hz_status == 200, rz_status == 200, rz_body,
            hs_status == 200, hs_body, dash_ready, tg_ready,
        )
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
        _, connections = _appliance_engine().stage_providers(provider_settings, bool(codex_status.get("logged_in")), False)

        native = _appliance_engine()
        modules_view = native.setup_catalog(state["modules"], MODULE_CATALOG, "wizard", {
            "telegram": (secrets_dir / "telegram-bot-token").is_file(),
            "smart_home": (secrets_dir / "home-assistant-token").is_file(),
            "mail": (secrets_dir / "eva-agentmail-api-key").is_file(),
        })["items"]

        return {
            "contract": "EvaApplianceSnapshot/v1",
            "runtime": runtime,
            "hardware": native.setup_hardware(
                state, hardware, HARDWARE_TIERS.values(), postgres_cache_mb, self.runtime_root
            ),
            "profile": state["profile"],
            "character": {
                **character,
                "presets": native.setup_presets(CHARACTER_PRESETS, False),
                "preview": render_character_preview(
                    display_name=character["display_name"],
                    owner_name=state["profile"].get("owner_name", "Jaap"),
                    preset_id=character.get("preset_id", "warm_huisgenoot"),
                    proactivity=character.get("proactivity", "balanced"),
                    temperament=character.get("temperament", ()),
                    humour=character.get("humour", ""),
                ),
            },
            "model": native.setup_model(state, codex_status, connections, MODEL_PROVIDER_PRESETS),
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
        self._sync_character_language(lang_profile.code, force=True)
        self._sync_household_head_settings()
        self._refresh_core_identity_async()
        return {
            "ok": True, "language": lang_profile.code, "short_code": lang_profile.short_code, "label": lang_profile.label,
            "native_name": lang_profile.native_name, "tts_voice": lang_profile.tts_voice,
            "primer_assistant": lang_profile.primer_assistant_tpl.format(owner=state["profile"].get("owner_name") or "daar"),
            "supported_languages": list(SUPPORTED_LANGUAGES_PUBLIC),
        }

    def _sync_character_language(self, language: str, *, force: bool = False) -> None:
        character = self._load_character()
        if force or character.get("language") != language:
            character["language"] = language
            character.pop("pack_version", None)
            character.pop("can_rollback", None)
            _write_json_private(self._character_path(), character)

    def save_profile_and_hardware(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        state = self._load_state()
        _appliance_engine().setup_profile(state, dict(payload), resolve_language_profile, HARDWARE_TIERS)
        self._save_state(state)
        self._sync_character_language(state["profile"]["language"])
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
                env_vals["EVA_CONVERSATION_TIMEZONE"] = env_vals["TZ"]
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
        profile = self._load_state()["profile"]
        return render_character_preview(**_appliance_engine().setup_preview(dict(payload), profile))

    def save_character(self, payload: Mapping[str, Any], *, reset_tone_override: bool = True) -> dict[str, Any]:
        preset_id = str(payload.get("preset_id", "warm_huisgenoot")).strip()
        preset = get_character_preset(preset_id) if preset_id != "custom" else CHARACTER_PRESETS[0]
        settings = _appliance_engine().setup_character(
            dict(payload), preset, preset_id, self._load_state()["profile"]["language"]
        )
        norm_axes = settings["personality_axes"]
        raw_axes = payload.get("personality_axes")
        soul_fields = {key: settings[key] for key in
                       ("display_name", "pronouns", "language", "humour", "temperament", "voice_qualities")}
        soul_override = payload.get("soul_markdown")
        template = load_current_identity_pack()
        try:
            if isinstance(soul_override, str) and soul_override.strip():
                markdown = soul_override.strip() + "\n"
            else:
                markdown = build_character_soul_markdown(**soul_fields, base_pack=template)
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
                            display_name=settings["display_name"],
                            pronouns=settings["pronouns"],
                            language=settings["language"],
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
        pack = lifecycle.current_identity()
        if not (isinstance(raw_axes, Mapping) and raw_axes.get("humour_style")) and pack.humour != preset.humour:
            norm_axes["humour_style"] = humour_axis(pack.humour, norm_axes["humour_style"])
        saved_char = {
            "contract": "EvaCharacterSettings/v1", "preset_id": preset_id,
            "display_name": pack.display_name, "pronouns": list(pack.pronouns),
            "language": pack.language, "temperament": list(pack.temperament),
            "humour": pack.humour,
            "voice_qualities": list(pack.voice_style.qualities),
            "proactivity": settings["proactivity"],
            "personality_axes": norm_axes,
            "persona_note": settings["persona_note"],
            "custom_rules": settings["custom_rules"],
        }
        _write_json_private(self._character_path(), saved_char)
        self._sync_household_head_settings(reset_tone_override=reset_tone_override)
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
        endpoint = str(payload.get("endpoint", "")).strip()
        parsed_ep = urlsplit(endpoint.rstrip("/"))
        ep_host = (parsed_ep.hostname or "").lower()
        if ep_host == "host.docker.internal":
            try:
                socket.gethostbyname("host.docker.internal")
            except OSError:
                endpoint = endpoint.replace("host.docker.internal", "127.0.0.1", 1)
                ep_host = "127.0.0.1"
        config = _appliance_engine().setup_api(dict(payload), endpoint, ep_host)
        settings = ModelProviderSettings(_ensure_private_dir(self.runtime_root / "work" / "model-providers"))
        try:
            conn_id = settings.configure(**config)
        except ValueError as exc:
            raise ApplianceSetupError(str(exc)) from exc

        if payload.get("skip_probe"):
            ready, detail = True, "Opgeslagen zonder live test"
        else:
            ready, detail = self._probe_api_model(kind=config["kind"], endpoint=endpoint, api_key=config["api_key"])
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
        state = self._load_state()
        _appliance_engine().setup_budget(state, dict(payload))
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
            from eva.contracts.living_cortex import subscription_fallback_allowed
            sub_path = mp_dir / "subscription-llm-state.json"
            existing = _read_json_if_present(sub_path) or {}
            selected_provider = str(existing.get("selected_provider") or "openai_codex")
            if selected_provider not in {"gemini_argon", "claude_subscription", "openai_codex"}:
                selected_provider = "openai_codex"
            if mode == "codex":
                selected_provider = "openai_codex"
            sub_payload = {"selected_provider": selected_provider,
                "auto_fallback": subscription_fallback_allowed(existing),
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
        path, token, owner = _appliance_engine().setup_module(
            module_id, mod, dict(payload), HomeAssistantInstallerReadOnlyProbe
        )
        if token:
            _write_text_private(self._secrets_dir() / path, token + "\n")
        if owner:
            self._write_telegram_bindings(owner, state["ids"])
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
        return _appliance_engine().setup_contacts(existing["bindings"], resolved_ids, _utc_now_iso())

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
        _write_json_private(bindings_file, _appliance_engine().setup_bindings(contacts))
        pairing_secret = secrets_dir / "telegram-pairing-secret"
        if not pairing_secret.is_file():
            _write_text_private(pairing_secret, secrets.token_urlsafe(48) + "\n")
        _ = ids

    def _write_telegram_bindings(self, owner_user_id: str, ids: Mapping[str, str]) -> None:
        uid_int = int(owner_user_id)
        state = self._load_state()
        owner_label = state["profile"].get("owner_name", "Eigenaar")
        contacts, _ = _appliance_engine().setup_link(
            self._load_telegram_contacts(ids), ids, uid_int, owner_label, "owner", "", "", _utc_now_iso()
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

        role, person_name = _appliance_engine().setup_magic_start(state, dict(payload), bot_username)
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
                offset, candidate = _appliance_engine().setup_magic_update(
                    updates.get("result") or [], session, offset
                )
                if candidate is not None:
                    # A replacement link can be issued during a long poll. Do not bind a stale session.
                    with self._lock:
                        if (session is not self._telegram_magic or session.stop_flag
                                or self._clock() >= session.expires_at):
                            return
                        uid = candidate["uid"]
                        linked = self._complete_telegram_magic_link(**candidate)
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
        contacts, entry = _appliance_engine().setup_link(
            self._load_telegram_contacts(ids), ids, uid, person_name, role, tg_username,
            "" if role == "owner" else str(uuid4()), _utc_now_iso(),
        )
        if role == "owner":
            state["modules"]["telegram"]["owner_user_id"] = str(uid)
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
            paths = {name: secrets_dir / name for name in (
                "telegram-bot-token", "telegram-principal-bindings.json", "telegram-pairing-secret"
            )}
            _appliance_engine().setup_telegram(env_vals, paths, contacts, True)
            env_vals["EVA_LIVING_CORE_URL"] = self.core_base_url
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
            return _appliance_engine().setup_magic_status(self._telegram_magic, self._clock(), contacts, tg_active)

    def remove_telegram_contact(self, telegram_user_id: int) -> dict[str, Any]:
        state = self._load_state()
        contacts, _ = _appliance_engine().setup_link(
            self._load_telegram_contacts(state["ids"]), state["ids"], int(telegram_user_id), "", "remove", "", "", ""
        )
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

    def _compose_yaml(self, state: Mapping[str, Any], arch: str) -> str:
        layout = database_layout(self.runtime_root, POSTGRES_IMAGE)
        tier_profile = HARDWARE_TIERS[state["hardware"]["tier"]]
        hindsight_image = HINDSIGHT_IMAGES_BY_ARCH.get(arch, HINDSIGHT_IMAGES_BY_ARCH["amd64"])
        return "\n".join(
            (
                "services:",
                "  postgres:",
                f"    image: {layout.image}",
                "    container_name: eva2-local-postgres",
                "    restart: unless-stopped",
                f'    command: ["postgres", "-c", "shared_buffers={postgres_cache_mb(self.runtime_root, tier_profile.postgres_shared_buffers_mb)}MB", "-c", "plan_cache_mode=force_custom_plan"]',
                "    ports:",
                '      - "127.0.0.1:5432:5432"',
                "    environment:",
                "      POSTGRES_DB: eva2",
                "      POSTGRES_USER: postgres",
                "      POSTGRES_PASSWORD_FILE: /run/secrets/postgres_password",
                "    volumes:",
                f"      - {self.runtime_root}/pg-secret/postgres-password:/run/secrets/postgres_password:ro",
                f"      - {layout.server_mount}",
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
                *layout.memory_start,
                "    ports:",
                '      - "127.0.0.1:44672:8888"',
                "    environment:",
                f'      TZ: "{state["profile"].get("time_zone", "Europe/Amsterdam")}"',
                *hindsight_allocator_env(self.runtime_root),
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
                f"      - {layout.memory_mount}",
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
                *layout.volumes,
                "",
            )
        )

    def _build_identity_description(self, state: Mapping[str, Any], character: Mapping[str, Any]) -> str:
        preset = CHARACTER_PRESETS[0]
        for item in CHARACTER_PRESETS:
            if item.preset_id == character.get("preset_id"):
                preset = item
                break
        owner = state["profile"].get("owner_name", "het gezinshoofd")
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
        native = _appliance_engine()
        native.setup_environment(env_vals, state, self.runtime_root, {
            "DATABASE_DSN_FILE": dsn_file, "DASHBOARD_ACCESS_TOKEN_FILE": tok_file,
            "HINDSIGHT_URL": self.hindsight_url, "LIVING_CORE_URL": self.core_base_url,
            "IDENTITY_NAME": character["display_name"],
            "IDENTITY_DESCRIPTION": self._build_identity_description(state, character),
        })
        mods = state["modules"]
        contacts = self._load_telegram_contacts(ids)
        files = {name: secrets_dir / name for name in (
            "telegram-bot-token", "telegram-principal-bindings.json", "telegram-pairing-secret",
            "home-assistant-token", "eva-agentmail-api-key",
        ) if (secrets_dir / name).is_file()}
        ha_active = native.setup_providers(env_vals, state, files, contacts, FAMILY_CALENDAR_ENV)
        if ha_active:
            sh_mod = mods["smart_home"]
            update_family_calendar_env(env_vals, sh_mod)
            previous_voice = _read_json_if_present(self._ha_voice_policy_path())
            previous_devices = {"ids": ids, "modules": {"voice": dict(mods["voice"])}}
            if sh_mod.get("allow_effects"):
                token = files["home-assistant-token"].read_text(encoding="utf-8").strip()
                inventory = (native.setup_ha_inventory(None) if self.dry_run_apply
                             else self._discover_ha_entities(str(sh_mod["url"]), token))
                env_vals["EVA_HOME_ASSISTANT_EFFECT_ALLOWLIST"] = ",".join(inventory["allowlist"])

        voice_mod = mods["voice"]
        if voice_mod.get("enabled"):
            satellites_for_apply: list[dict[str, str]] | None = None
            if not self.dry_run_apply and ha_active and not voice_mod.get("devices"):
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

        if ha_active:
            added = list(hv_info["devices"].values()) if voice_mod.get("enabled") else []
            env_vals["EVA_HOME_ASSISTANT_EFFECT_PRINCIPAL_SHA256_ALLOWLIST"] = native.setup_principals(
                previous_devices, contacts, self._read_household_view().get("members") or [],
                previous_voice, added, hashlib.sha256,
            )

        # Provision Universal MCP Gateway, Pre-LLM Vault tools, and Procedure References
        gw_env = ensure_gateway_runtime_files(
            runtime_root=self.runtime_root,
            tenant_id=ids["tenant_id"],
            installation_id=ids["installation_id"],
            owner_principal_id=ids["principal_id"],
        )
        env_vals.update(gw_env)

        # Activate background Research & Digital Worker when Codex model lease is active AND digital_work module is enabled
        lease_file = self.runtime_root / "model-lease" / "auth.json"
        delegated_ready = bool(
            not self.dry_run_apply
            and mods["digital_work"].get("enabled", True)
            and state["model"].get("mode", "codex") == "codex"
            and (lease_file.is_file() or self._codex_auth_status().get("logged_in"))
        )
        work_config = None
        if delegated_ready and voice_mod.get("enabled") and lease_file.is_file():
            work_config = self._provision_household_work_files(state, lease_file=lease_file)
        native.setup_workers(env_vals, lease_file if delegated_ready else None, work_config)

        _write_env_file(env_path, env_vals)

        hw = _detect_host_hardware()
        compose_path = self.runtime_root / "docker-compose.appliance.yml"
        _write_text_private(compose_path, self._compose_yaml(state, hw["architecture"]))

        steps: list[dict[str, str]] = [
            {"step": "config", "status": "ok", "detail": "Profiel, karakter, limieten en runtime.env geschreven"}
        ]

        restart_requested = False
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
            from eva.operations.appliance_database_install import (
                ApplianceDatabaseInstallError, ensure_host_owner, install_host_database,
            )

            try:
                install_host_database(dsn, alembic_ini=self.repo_root / "deploy" / "alembic.ini")
                created = ensure_host_owner(
                    dsn, ids=ids, access_token=dashboard_token, owner_label=state["profile"]["owner_name"],
                )
            except ApplianceDatabaseInstallError as error:
                raise ApplianceSetupError(str(error), status_code=503) from None
            steps.append({"step": "database", "status": "ok", "detail": "Database schema gecontroleerd"})
            steps.append({
                "step": "authority", "status": "ok",
                "detail": "Eigenaar-autoriteit geïnitialiseerd" if created else "Bestaande eigenaar-autoriteit behouden",
            })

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
            restart_requested = restart_res.returncode == 0
            if restart_requested:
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

            self._rt_health_cache = None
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
            "restart_requested": restart_requested,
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

        return _appliance_engine().setup_origins(hostname, lan_ips, scheme, req_host, port)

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
                form = (str(rec["label"]), mode) if isinstance(mode, str) and mode in _SESSION_FORMS else None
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
        native = _appliance_engine()
        config = native.setup_card(dict(payload), _PAIRED_OWNER_FORMS)
        mode, label = config["form_factor"], config["label"]

        def links(path: str, short_code: str) -> dict[str, Any]:
            return {
                **native.setup_pair_links(primary_origin, all_origins, path, short_code, render_qr_svg),
                "mode": mode, "label": label, "device_grants": self._device_grants_list(),
            }

        if mode in _PAIRED_OWNER_FORMS:
            alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
            prefix = "EVA-PKT-" if mode == "owner_pocket" else "EVA-DEV-"
            code = prefix + "".join(secrets.choice(alphabet) for _ in range(10))
            with self._lock:
                self._device_invites[code] = _ApplianceInvite(self._clock() + 900.0, (label, mode))
            suffix = f"/pair?pocket=1#{code}" if mode == "owner_pocket" else f"/pair#{code}"
            short_code = self._issue_short_pair_code(
                redirect_path="/?pocket=1" if mode == "owner_pocket" else "/",
                label=label,
                issue_owner_session=True,
                owner_form=mode,
                cookie_ttl_s=30 * 86400,
            )
            return {**links(suffix, short_code), "expires_in_minutes": 15}

        mp_dir = _ensure_private_dir(self.runtime_root / "work" / "model-providers")
        if os.name != "nt":
            from eva.application.holostage import HoloStageManager

            mgr = HoloStageManager(mp_dir)
            issued = mgr.issue_device_token(**config)
            pair_path = str(issued["pair_path"])
            grant_info = dict(issued["grant"])
        else:
            raw_token = "stg_" + secrets.token_urlsafe(32)
            token_sha = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
            grant_id = "stg_" + token_sha[:12]
            now_iso = _utc_now_iso()
            grant_info = {
                "grant_id": grant_id,
                **config,
                "allow_private_cards_when_alone": config["allow_private_cards_when_alone"] and mode != "tv_cast",
                "allow_owner_voice": config["allow_owner_voice"] and mode == "pocket",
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

        short_code = self._issue_short_pair_code(redirect_path=pair_path, label=label, issue_owner_session=False)
        return {**links(pair_path, short_code), "grant": grant_info}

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

    def _stream_core_reply(self, path: str, body: dict[str, Any], *, ascii_only: bool):
        return self.open_dashboard_stream(
            method="POST", path=path, query="", owner_authenticated=True,
            headers={"Content-Type": "application/json", "Accept": "application/x-ndjson", "Origin": self.core_base_url},
            body=json.dumps(body, ensure_ascii=ascii_only).encode("utf-8"),
        )

    def test_live_contact(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """Send an immediate real greeting turn to Eva Living Core and return reply + latency."""
        text = str(payload.get("text", "")).strip()
        if not text:
            eva_name = self._load_character().get("display_name", "Eva")
            text = f"Hoi {eva_name}! Stel jezelf in twee korte zinnen voor en noem voor wie je hier in huis klaarstaat."
        if len(text.encode("utf-8")) > 4096:
            raise ApplianceSetupError("Dit bericht is te lang. Ik heb niets verstuurd.")

        t0 = time.monotonic()
        status_code, _, stream_or_bytes = self._stream_core_reply('/internal/v1/dashboard/conversation/respond', {'text': text}, ascii_only=True)
        try:
            result = read_core_reply(status_code, stream_or_bytes, replace_invalid_utf8=False)
            if status_code != 200:
                raise ApplianceSetupError(
                    f"Eva kon het bericht nog niet beantwoorden (HTTP {status_code}). "
                    "Controleer of stap 3 (AI-Brein) en stap 5 (Opslaan & Activeren) zijn uitgevoerd.",
                    status_code=502,
                )
            if result.failed:
                code = result.error_code or "model_unavailable"
                raise ApplianceSetupError(
                    f"Eva is bereikbaar, maar het AI-model gaf een fout ({code}). Controleer stap 3 (AI-Brein).",
                    status_code=502,
                    error_code=PROVIDER_RATE_LIMITED if code == PROVIDER_RATE_LIMITED else None,
                )
            if result.text:
                return {"ok": True, "prompt": text, "reply_text": result.text,
                        "provider": result.provider, "latency_ms": max(1, round((time.monotonic() - t0) * 1000))}
        except (OSError, http.client.HTTPException):
            pass
        raise ApplianceSetupError(
            "Geen bevestigd antwoord ontvangen van Eva; controleer of het AI-model actief is.",
            status_code=502,
        )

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
                return resp.status, resp_headers, _stream_lines(resp, conn)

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
        return _appliance_engine().setup_base_rules(owner_name, family_members)

    @staticmethod
    def _is_core_safety_rule(rule: str) -> bool:
        return _appliance_engine().setup_core_rule(rule)

    def _integration_hub(self) -> UniversalIntegrationHub:
        cached = getattr(self, "_cached_integration_hub", None)
        if cached is None:
            cached = UniversalIntegrationHub(self.runtime_root)
            self._cached_integration_hub = cached
        return cached

    def _organism_stage_summary(self, board: Mapping[str, Any]) -> dict[str, Any]:
        """Keep legacy nullable keys for older screens. Only offer a real board check."""
        groceries = board.get("groceries") or []
        actions = []
        if groceries:
            revision = hashlib.sha256(json.dumps(groceries, sort_keys=True).encode()).hexdigest()[:20]
            action_id = f"board-{revision}"
            if getattr(self, "_reviewed_board", None) != action_id:
                actions.append({"action_id": action_id, "title_nl": "Controleer de boodschappenlijst",
                                "summary_nl": "Tel hoeveel boodschappen nog openstaan.",
                                "why_now_nl": "Er staan boodschappen op het gezinsbord."})
        return {"mood": None, "drives": {"energy_pct": None}, "jarvis_actions": actions}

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
        rows = None
        try:
            status, _, raw = ha_http_request(url, token, "GET", "/api/states", timeout=4.5, max_bytes=4_194_304)
            if status == 200 and raw:
                rows = json.loads(raw.decode("utf-8", errors="replace"))
        except Exception:
            pass
        return _appliance_engine().setup_ha_inventory(rows)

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
            "Handel zelfstandig: voer duidelijke opdrachten direct uit zonder overbodige tegenvraag. "
            "Alleen bij een open ontwerp- of bouwwens (zoals een nieuw dashboard) mag je eerst 1-2 korte vragen stellen als het doel nog openstaat."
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
        family = [
            str(m).strip()
            for m in (state["profile"].get("family_members") or [])
            if str(m).strip()
        ]
        native = _appliance_engine()

        def projection(snapshot: dict[str, Any], *, portable: bool) -> dict[str, Any]:
            return native.setup_house_profile(
                character, live_char, owner_name, family, snapshot, self._self_awareness_rules(state),
                extra_rules or [], tone_override or "", reset_tone_override, portable, refresh_stale_tone,
            )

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

            return hh.update_eva_profile(**projection(hh.status(), portable=False))

        # Windows hosts cannot use fcntl. Keep the same bounded rules and voice overrides.
        hh_file = mp_dir / "household-head-state.json"
        raw = native.setup_portable_members(
            _read_json_if_present(hh_file), owner_name, family, _utc_now_iso(), secrets.token_hex
        )
        raw["eva_profile"] = projection(raw, portable=True)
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
        path = self._living_undo_path()
        ledger = _read_json_if_present(path) or {}
        saved = _appliance_engine().setup_undo(
            state, char, hh_view, change_id, _utc_now_iso(), str(label), ledger.get("entries") or []
        )
        _write_json_private(path, saved)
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
            {**char, "custom_rules": "\n".join(char_custom)}, reset_tone_override=False,
        )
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

    def living_stage_snapshot(self, *, base_origin: str | None = None, _turn_context: Literal["", "speaker", "reply"] = "") -> dict[str, Any]:
        state = self._load_state()
        native = _appliance_engine()
        mp_dir = self._model_providers_dir()
        hh_view = self._read_household_view() if _turn_context != "reply" else {}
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
            if _turn_context != "reply":
                enrolled_ids = {str(p["member_id"]) for p in (mgr.biometrics.speaker.status_summary().get("members") or [])
                                if isinstance(p, dict) and p.get("enrolled") and p.get("member_id")}
            if not _turn_context:
                devices = [dict(d) for d in (mgr.proprioception.status().get("devices") or []) if isinstance(d, dict)]
        elif _turn_context != "reply":
            vp = _read_json_if_present(mp_dir / "biometric-voiceprints.json") or {}
            enrolled_ids = set((vp.get("profiles") or {}).keys())

        household = native.setup_household(
            state, hh_view, _turn_context, enrolled_ids, shield_active, shield_reason,
            resolve_language_profile, SUPPORTED_LANGUAGES_PUBLIC,
        )
        if _turn_context == "speaker":
            return {"household": household}
        character = self._load_character()
        codex_status = self._codex_auth_status()
        provider_data = ModelProviderSettings(mp_dir).read()
        ai_ready, connections = _appliance_engine().stage_providers(
            provider_data, bool(codex_status.get("logged_in")), _turn_context == "reply",
        )
        runtime_health = self._runtime_health()
        if _turn_context == "reply":
            return {"household": household, "eva": {"display_name": character.get("display_name", "Eva")},
                    "ai_ready": ai_ready, "core_ready": bool(runtime_health.get("core_ready", False))}

        primary_origin, all_origins = self._preferred_lan_origin(base_origin)
        welcomes_raw = _read_json_if_present(self._member_welcomes_path()) or {"records": []}
        welcome_summaries = _appliance_engine().stage_welcomes(welcomes_raw.get("records") or [], int(time.time()))

        hw_info = _detect_host_hardware()
        tg_poll = self.poll_telegram_magic_link()

        from eva.operations.wall_dashboard_boards import get_stage_now_playing_cached

        is_guest_stage = bool(state.get("guest_mode_active", False) or shield_active)
        board = (
            {"contract": "EvaFamilyBoard/v1", "groceries": [], "focus_items": [],
             "pinned_note": {"text": "", "for_whom": "Gezin", "updated_at": ""}}
            if is_guest_stage else self._integration_hub().get_family_board()
        )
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
            "now_playing": get_stage_now_playing_cached(self.runtime_root, guest_mode=is_guest_stage),
            "hardware": native.setup_hardware(state, hw_info, HARDWARE_TIERS.values(), None, None),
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
                    "family_calendar_entity": state["modules"]["smart_home"].get("family_calendar_entity", ""),
                },
            },
            "organism": self._organism_stage_summary(board),
            "autonomy": self._autonomy_stage_summary(guest_mode=is_guest_stage),
            "tasks": self._tasks_stage_summary(guest_mode=is_guest_stage),
            "spatial_cards": [] if is_guest_stage else self._integration_hub().list_spatial_cards(),
            "family_board": board,
            "integrations": {
                "services": [] if is_guest_stage else self._integration_hub().list_services(),
                "capabilities": [] if is_guest_stage else self._integration_hub().list_capabilities(),
                "knowledge_bank": [] if is_guest_stage else self._integration_hub().list_knowledge_bank_items(),
                "pending_request": None if is_guest_stage else self._integration_hub().get_pending_connection(),
                "unifi_detected": {} if is_guest_stage else self._probe_local_unifi_cached(),
            },
            "realtime_voice": self._realtime_voice_status(state, codex_status),
            "main_display": self._main_display_status(state, base_origin=base_origin),
            "modules": self.build_modules_catalog_snapshot(state, base_origin=base_origin),
            "eva": native.setup_eva(character, hh_view, CHARACTER_PRESETS, None),
            "household": household,
            "discovered_devices": devices[:24], "member_welcomes": welcome_summaries, "device_grants": self._device_grants_list(),
            "model": native.setup_model(state, codex_status, connections, MODEL_PROVIDER_PRESETS),
        }

    def _resolve_living_turn_audience(
        self,
        speaker_match: Mapping[str, Any] | None,
        *,
        guest_mode_active: bool,
        shared_wall: bool = False,
    ) -> tuple[str, str | None]:
        """Resolve `('guest' | 'household_member' | 'owner', member_id)` for Stage / `/wand` turns."""
        if guest_mode_active:
            return "guest", None
        if shared_wall and (not isinstance(speaker_match, Mapping) or str(speaker_match.get("status") or "").strip() != "household_voice_candidate"):
            vp_path = self._model_providers_dir() / "biometric-voiceprints.json"
            try:
                if vp_path.is_file() and (json.loads(vp_path.read_text(encoding="utf-8")).get("profiles") or {}):
                    return "guest", None
            except (OSError, ValueError):
                return "guest", None
        evidence = dict(speaker_match) if isinstance(speaker_match, Mapping) else {}
        members = ()
        if str(evidence.get("status") or "").strip() == "household_voice_candidate":
            members = self._read_household_view().get("members") or ()
        return _appliance_engine().setup_audience(evidence, members)

    def _try_core_conversation_turn(
        self,
        prompt_text: str,
        *,
        audience_mode: str = "owner",
        member_id: str | None = None,
    ) -> tuple[str | None, str | None]:
        try:
            clean_txt = prompt_text.strip()
            if len(clean_txt.encode("utf-8")) > 4096:
                return "Dit bericht is te lang. Ik heb niets verstuurd.", "message_too_long"
            if not clean_txt:
                return None, None
            if audience_mode == "owner":
                res = self.test_live_contact({"text": clean_txt})
                reply = str(res.get("reply_text") or "").strip()
                return (spoken_result(reply, res.get("provider")) if reply else None), None
            req_body: dict[str, Any] = {
                "text": clean_txt,
                "audience_mode": audience_mode,
            }
            if member_id:
                req_body["member_id"] = member_id
            status_code, _, stream_or_bytes = self._stream_core_reply('/internal/v1/dashboard/conversation/room-respond', req_body, ascii_only=False)
            # This room path historically accepts buffered Core responses as well.
            result = read_core_reply(status_code, stream_or_bytes, allow_buffered=True)
            if status_code != 200:
                return None, f"HTTP {status_code}"
            if result.failed:
                return None, str(result.error_code or "model_unavailable")
            return (spoken_result(result.text, result.provider), None) if result.text else (None, "no_confirmed_reply")
        except ApplianceSetupError as exc:
            return None, exc.error_code or str(exc)
        except Exception as exc:
            return None, str(exc)

    def _observe_speaker_pcm_if_valid(self, audio_pcm_b64: str) -> dict[str, Any] | None:
        try:
            pcm = base64.b64decode((audio_pcm_b64 or "").strip(), validate=True)
            if not 6400 <= len(pcm) <= 320_000 or len(pcm) % 2:
                return None
            if os.name == "nt":
                return {"status": "unconfigured", "similarity_pct": 0}
            from eva.application.holostage import HoloStageManager
            return _PendingVoiceMatch(HoloStageManager(self._model_providers_dir()).biometrics, pcm)
        except Exception:
            return None

    def enroll_living_voice(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """Explicitly enroll 16 kHz mono s16le PCM voiceprint for an active household member."""
        audio_pcm_b64 = str(payload.get("audio_pcm_b64") or "").strip()
        if not audio_pcm_b64:
            raise ApplianceSetupError("geen spraakopname ontvangen")
        hh_view = self._read_household_view()
        req_member_id = str(payload.get("member_id") or "").strip()
        if not req_member_id:
            owner_m = next((m for m in (hh_view.get("members") or []) if isinstance(m, dict) and m.get("role") == "gezinshoofd"), {"member_id": "owner-jaap"})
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
        return recent_live_speaker_match(self, max_age_s)

    def check_living_voice(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """Test live speaker recognition against enrolled household voiceprints without mutating profiles."""
        if not (audio_pcm_b64 := str(payload.get("audio_pcm_b64") or "").strip()):
            raise ApplianceSetupError("geen spraakopname ontvangen")
        event, started_at = begin_speaker_probe(self)
        try:
            match = self._observe_speaker_pcm_if_valid(audio_pcm_b64)
            if match is None:
                raise ApplianceSetupError("stemopname was te kort voor herkenning (spreek ~0,5–2 sec)")
            accepted = record_live_speaker_match(self, match, started_at=started_at, client_id=payload.get("client_id"), speaker_turn=payload.get("speaker_turn"))
        finally:
            finish_speaker_probe(self, event)
        monitor = payload.get("monitor_only") is True
        if not accepted and match.get("status") in {"household_voice_candidate", "unknown_voice"}:
            match = {"status": "superseded" if monitor else "unknown_voice"}
        if monitor:
            from eva.operations.voice_speaker_routing import wall_monitor_result
            return wall_monitor_result(self, match, bool(payload.get("speaker_turn")))
        return {"ok": True, "match": dict(match), "stage": self.living_stage_snapshot()}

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
        """Save the Home Assistant connection, including an explicit shared calendar choice."""
        try:
            url, token, eff_token, allow_effects, skip_probe, calendar = home_assistant_connection_inputs(
                payload, self._secrets_dir() / "home-assistant-token", dry_run=self.dry_run_apply)
        except ValueError as exc:
            raise ApplianceSetupError(str(exc)) from exc

        self.save_module("smart_home", {"enabled": True, "url": url, "token": token, "allow_effects": allow_effects})
        if not skip_probe:
            self.test_module("smart_home", {})
        if calendar is not None:
            state = self._load_state()
            state["modules"]["smart_home"]["family_calendar_entity"] = calendar
            self._save_state(state)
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
        return _appliance_engine().setup_module_intent(raw_text or "")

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

        if raw_items:
            return _appliance_engine().setup_satellites(raw_items, False, hashlib.md5)
        try:
            code, _, raw = ha_http_request(
                eff_url, eff_tok, "GET", "/api/states", timeout=3.5, max_bytes=2 * 1024 * 1024
            )
            if code == 200 and raw:
                return _appliance_engine().setup_satellites(
                    json.loads(raw.decode("utf-8", errors="replace")), True, hashlib.md5
                )
        except Exception:
            pass
        return []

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

        pol_path = self._ha_voice_policy_path()
        prev_pol = _read_json_if_present(pol_path) if pol_path.is_file() else None
        fallback = f"eva-hv:{state['ids']['installation_id']}"
        placeholder = hashlib.sha256(fallback.encode("utf-8")).hexdigest()[:32]
        now = datetime.now(UTC)

        def at(**offset: int) -> str:
            return (now + timedelta(**offset)).strftime("%Y-%m-%dT%H:%M:%SZ")

        policy_doc, changed = _appliance_engine().setup_voice_policy(
            state, [dict(item) for item in satellites or ()], prev_pol, enabled, identity_sha,
            token_sha, placeholder, at(), at(minutes=-10), at(days=365), at(days=30)
        )
        if changed:
            _write_json_private(pol_path, policy_doc)

        research_synced = self._sync_household_research_policy_with_voice(policy_doc, state)
        return {
            "policy_path": pol_path,
            "token_path": tok_path,
            "token": token,
            "devices": policy_doc["devices"],
            "policy_changed": changed,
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
                hr_pol = _appliance_engine().setup_research_policy(
                    voice_pol, "", _payload_sha256(voice_pol), "", "", hr_pol
                )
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
            from eva.bootstrap.delegated_work_provider import MODEL_NAME, MODEL_ENDPOINT, RESEARCH_EFFORT
            model = PydanticConversationModel(
                auth_file=lease_file,
                model=MODEL_NAME, endpoint=MODEL_ENDPOINT, reasoning_effort=RESEARCH_EFFORT,
                timeout_seconds=60,
                research_timeout_seconds=60,
                research_maximum_tool_calls=3,
                resource_budget=budget,
            )
            provider_cfg_sha = model.research_configuration_sha256()
            hr_path = self.runtime_root / "private" / "household-research-policy.json"
            hr_doc = _appliance_engine().setup_research_policy(
                voice_pol, str(ids["installation_id"]), _payload_sha256(voice_pol),
                provider_cfg_sha, _payload_sha256(budget.to_payload()), None,
            )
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
        from websockets.sync.client import connect as ws_connect

        try:
            ws_url = ha_ws_url(ha_url)
            with ws_connect(ws_url, open_timeout=2.5, close_timeout=2.0, max_size=2 * 1024 * 1024) as ws:
                def _ws_recv_json() -> dict[str, Any]:
                    raw_msg = ws.recv(timeout=2.5)
                    text = raw_msg.decode("utf-8", errors="replace") if isinstance(raw_msg, (bytes, bytearray)) else str(raw_msg)
                    obj = json.loads(text)
                    return obj if isinstance(obj, dict) else {}

                def _ws_send_json(obj: dict[str, Any]) -> None:
                    ws.send(json.dumps(obj))

                _ = _ws_recv_json()
                _ws_send_json({"type": "auth", "access_token": ha_token})
                if _ws_recv_json().get("type") != "auth_ok":
                    return out

                _ws_send_json({"id": 1, "type": "assist_pipeline/pipeline/list"})
                pl_msg = _ws_recv_json()
                commands = _appliance_engine().setup_pipeline(
                    states_list, pl_msg.get("result"), conv_entity_id, lang_short, old_entry_ids
                )
                updated_any = False
                target_pl_id, target_pl_name = "", "Eva2"
                msg_id = 2
                for command in commands:
                    creating = "pipeline_id" not in command
                    if creating and updated_any:
                        break
                    _ws_send_json(command)
                    msg_id = command["id"] + 1
                    reply = _ws_recv_json()
                    if not reply.get("success"):
                        continue
                    updated_any = True
                    target_pl_name = command["name"]
                    if creating:
                        result = reply.get("result")
                        target_pl_id = str(result.get("id") or "") if isinstance(result, dict) else ""
                    else:
                        target_pl_id = str(command["pipeline_id"])
                    for key in ("stt_engine", "tts_engine", "wake_word_entity"):
                        out[key] = command[key]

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

        st_states, states_list = _req("GET", "/api/states")
        usable_states = states_list if st_states == 200 and isinstance(states_list, list) else []
        conv_entity_id = _appliance_engine().setup_conversation(usable_states)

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
        target = str(pl_info.get("pipeline_name") or "Eva2") if isinstance(pl_info, dict) else "Eva2"
        for path, body in _appliance_engine().setup_pipeline_actions(usable_states, target, satellite_ids):
            _req("POST", path, body)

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
        ha_ready = bool(mods.get("smart_home", {}).get("enabled") and ha_tok_ok)
        ha_health = self._probe_ha_health_cached() if ha_ready else "unconfigured"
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
        ha_url = str(mods.get("smart_home", {}).get("url") or "")
        url = str((mods.get("voice") or {}).get("eva_voice_url") or "") or self._best_eva_lan_url_for_ha(
            ha_url, base_origin=base_origin
        )
        port = int(getattr(self, "wyoming_stt_port", 0) or os.environ.get("EVA_WYOMING_STT_PORT", "10310"))
        return _appliance_engine().setup_catalog(mods, MODULE_CATALOG, "stage", {
            "ha_health": ha_health, "ha_ready": ha_ready, "mail": mail_ok, "telegram": tg_ok,
            "policy": pol_doc, "token_present": self._ha_voice_token_path().is_file(),
            "eva_voice_url": url, "wyoming_stt_port": port,
            "wyoming_endpoint": f"{urlsplit(url).hostname or '127.0.0.1'}:{port}",
        })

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
            result = _appliance_engine().setup_voice_receipt(
                state["modules"]["voice"], eva_voice_url, ha_url, was_voice_off, ha_health, [], None, ""
            )
            result["stage"] = self.living_stage_snapshot(base_origin=base_origin)
            return result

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
        result = _appliance_engine().setup_voice_receipt(
            state["modules"]["voice"], eva_voice_url, ha_url, was_voice_off,
            ha_health, satellites, ha_cfg_res, _utc_now_iso(),
        )
        self._save_state(state)
        self._sync_household_head_settings()
        result["voice_token"] = "" if result["ha_auto_configured"] else str(hv_info["token"])
        result["stage"] = self.living_stage_snapshot(base_origin=base_origin)
        return result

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
            return _appliance_engine().setup_update_status("dev0000", "dev0000", True, "", "", _utc_now_iso(), True)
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
        count, log = "", ""
        if cur_sha and rem_sha and cur_sha != rem_sha:
            rc, count = _git(["rev-list", "--count", "HEAD..origin/main"], timeout_s=3.0)
            if rc:
                count = ""
            if count.isdigit() and int(count):
                _, log = _git(["log", "--oneline", "-n", "6", "HEAD..origin/main"], timeout_s=3.0)
        return _appliance_engine().setup_update_status(
            cur_sha, rem_sha, fetch_rc == 0, count, log, _utc_now_iso(), False
        )

    def _active_work_summary_for_update(self) -> str | None:
        if self._foreground_work.age(recent_only=True) is not None:
            return "een actieve gespreksbeurt"
        from eva.operations.appliance_maintenance_status import core_maintenance_active, legacy_maintenance_active
        active = (core_maintenance_active(self.core_base_url, self._secrets_dir() / "dashboard-token")
                  or legacy_maintenance_active(self._model_providers_dir() / "task-ledger.json"))
        return "een lopende opdracht" if active else None

    def apply_appliance_update(self, *, force: bool = False) -> dict[str, Any]:
        """Pull fast-forward updates from `origin/main`, gracefully drain active work, and restart services cleanly."""
        outcome = _appliance_engine().setup_maintenance
        if self.dry_run_apply:
            return outcome(True, True, None, False, [], "dev0000", "dev0001")
        if not force:
            self._foreground_work.wait(6.0)
            active = self._active_work_summary_for_update()
            if active is not None:
                return outcome(True, False, active, False, [], "", "")
        from eva.operations.appliance_update_git import ApplianceSourceUpdateError, update_checkout

        try:
            prev_sha, new_sha = update_checkout(
                self._effective_git_repo_dir(), Path("/usr/local/bin/update-eva"), require_managed=True,
            )
        except ApplianceSourceUpdateError as exc:
            raise ApplianceSetupError(str(exc), status_code=409) from exc

        # The managed updater owns the Core/Worker restart, sealed catalog and
        # configuration. Only the Wizard's delayed self-restart is left here.
        restarting = self._schedule_wizard_self_restart()

        return outcome(True, False, None, restarting, [], prev_sha, new_sha)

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
        outcome = _appliance_engine().setup_maintenance
        if not force:
            self._foreground_work.wait(4.0)
            active = self._active_work_summary_for_update()
            if active is not None:
                return outcome(False, False, active, False, [], "", "")
        if self.dry_run_apply:
            return outcome(False, True, None, False, [], "", "")
        self._ensure_runtime_contracts_synced()
        units, restarting = self._restart_eva_systemd_services(include_wizard=True)
        return outcome(False, False, None, restarting, units, "", "")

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

        state = self._load_state()
        action, args = _appliance_engine().setup_action(dict(payload), state)
        if action == "status":
            snap = self.build_modules_catalog_snapshot(state)
            return {
                "ok": True, "modules": snap["items"], "ha_voice": snap["ha_voice"],
                "summary_nl": "Actueel overzicht van Eva's 6 modules en Home Assistant Hey Eva koppeling.",
            }
        if action in {"voice", "toggle"}:
            if action == "voice":
                res = self.connect_ha_hey_eva(args)
            else:
                res = self.toggle_stage_module(args.pop("module_id"), args)
            self._schedule_deferred_apply(2.2)
            res.pop("stage", None)
            res.pop("voice_token", None)
            res["summary_nl"] = res.get("detail", "")
            return res
        if action == "reload":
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
        value = args.pop("value")
        if action == "setting_voice":
            self.save_realtime_voice_preference({"voice": value, "model": args.pop("model")})
        elif action == "setting_character":
            char = self._load_character()
            self.save_character({"preset_id": value, "display_name": char.get("display_name", "Eva"),
                                 "custom_rules": char.get("custom_rules", "")})
        elif action == "setting_rule":
            self._sync_household_head_settings(extra_rules=[value])
        return args

    def record_wyoming_speaker_binding(
        self, transcript: str, speaker_match: Mapping[str, Any] | None
    ) -> None:
        """Publish a single-use result, including a failed biometric check."""
        normalized = self._normalize_utterance_for_dedup(transcript)
        if not normalized:
            return
        key = hashlib.sha256(normalized.encode("utf-8")).digest()
        match = {"status": "unknown_voice"}
        if (isinstance(speaker_match, Mapping) and speaker_match.get("status") == "household_voice_candidate"
                and speaker_match.get("matched") is not False):
            match = dict(speaker_match)
        with self._lock:
            now = time.monotonic()
            pending = []
            for old_key, stamp, old_match in getattr(self, "_wyoming_speaker_bindings", ()):
                if not 0 <= now - stamp < 10:
                    continue
                # HA returns only text. Two identical outstanding transcripts
                # cannot be correlated reliably, even if they arrive in order.
                if old_key == key:
                    old_match = match = {"status": "unknown_voice"}
                pending.append((old_key, stamp, old_match))
            pending.append((key, now, match))
            self._wyoming_speaker_bindings = pending[-12:]

    def _consume_wyoming_speaker_binding(self, text: str) -> dict[str, Any] | None:
        """Consume a fresh (<10s) Voice PE speaker binding matching the full transcript."""
        key = hashlib.sha256(self._normalize_utterance_for_dedup(text).encode("utf-8")).digest()
        with self._lock:
            now = time.monotonic()
            pending = getattr(self, "_wyoming_speaker_bindings", [])
            pending[:] = [row for row in pending if 0 <= now - row[1] < 10]
            for i, row in enumerate(pending):
                if row[0] == key:
                    return dict(pending.pop(i)[2])
            return None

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
                return resp.status, resp_headers, _stream_lines(resp, conn)

            raw_out = resp.read(262_144)
            conn.close()
            return resp.status, resp_headers, raw_out
        except (OSError, ssl.SSLError, http.client.HTTPException) as exc:
            conn.close()
            raise ApplianceSetupError(
                "Eva's spraakkern is nog even bezig met herstarten", status_code=503
            ) from exc

    def _auto_resume_goal_nl(self, service_id: str, goal_nl: str) -> str:
        if not goal_nl or self.dry_run_apply:
            return ""
        reply, _err = self._try_core_conversation_turn(
            f"[Systeembevestiging: dienst '{service_id}' is zojuist veilig gekoppeld in de Kluis.] Rond nu het wachtende doel af: {goal_nl}"
        )
        return str(reply or "").strip()

    def import_password_vault(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        from eva.operations.ha_headless_pairing import is_headless_ha_blocked
        from eva.operations.vault_password_importer import execute_vault_import

        if bool(self._load_state().get("guest_mode_active", False)) or is_headless_ha_blocked(self.runtime_root):
            raise ApplianceSetupError("Kluis-import is vergrendeld tijdens gast-/visitemodus.", status_code=403)
        try:
            res = execute_vault_import(
                self._integration_hub(),
                raw_content=str(payload.get("content") or ""),
                filename=str(payload.get("filename") or ""),
                mode=str(payload.get("mode") or "preview"),
                selected_ids=list(payload.get("selected_ids") or []) if isinstance(payload.get("selected_ids"), list) else (),
                filter_query=str(payload.get("filter_query") or ""),
                import_all=bool(payload.get("import_all", False)),
            )
        except PermissionError as exc:
            raise ApplianceSetupError(str(exc), status_code=403) from exc
        except ValueError as exc:
            raise ApplianceSetupError(str(exc), status_code=400) from exc
        if res.get("mode") == "import":
            self._sync_household_head_settings()
        return res

    def connect_universal_service(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """Store credentials in AES-256-GCM PreLlmCredentialVault or advance a headless HA Config Flow."""
        from eva.operations.ha_headless_pairing import HeadlessHaPairingService, is_headless_ha_blocked

        if bool(self._load_state().get("guest_mode_active", False)) or is_headless_ha_blocked(self.runtime_root):
            raise ApplianceSetupError("Koppelen is vergrendeld tijdens gast-/visitemodus.", status_code=403)
        hub, service_kind = self._integration_hub(), str(payload.get("service_kind") or "rest_api")
        if service_kind == "ha_config_flow":
            raw_fi = payload.get("flow_input")
            try:
                res_ha = HeadlessHaPairingService(self.runtime_root, hub=hub).start_or_advance_pairing(
                    flow_id=str(payload.get("ha_flow_id") or ""),
                    user_input=dict(raw_fi) if isinstance(raw_fi, Mapping) else {},
                )
            except (PermissionError, ValueError) as exc:
                raise ApplianceSetupError(str(exc), status_code=400) from exc
            st_ha = str(res_ha.get("status") or "")
            if st_ha in {"paired", "already_configured"}:
                sid_ha = str(payload.get("service_id") or f"ha_flow_{res_ha.get('handler') or 'device'}")
                rg = str(res_ha.get("resumed_goal_nl") or "")
                rr = self._auto_resume_goal_nl(sid_ha, rg) if (rg and payload.get("auto_resume_turn")) else ""
                return {"ok": True, "status": st_ha, "service_id": sid_ha, "detail": str(res_ha.get("summary_nl") or ""), "resumed_goal_nl": rg, "resumed_reply": rr, "stage": self.living_stage_snapshot()}
            if st_ha in {"awaiting_physical_button", "awaiting_screen_input"}:
                return {"ok": True, "status": st_ha, "service_id": str(payload.get("service_id") or "ha_flow"), "detail": str(res_ha.get("summary_nl") or ""), "pending_request": res_ha.get("pending_request"), "stage": self.living_stage_snapshot()}
            raise ApplianceSetupError(str(res_ha.get("summary_nl") or "Koppelen mislukt"))

        base_url, auth_mode = str(payload.get("base_url") or ""), str(payload.get("auth_mode") or "api_key")
        username, secret, verify_tls = str(payload.get("username") or ""), str(payload.get("secret") or ""), bool(payload.get("verify_tls", False))
        run_probe = not (self.dry_run_apply or bool(payload.get("skip_probe", False)))
        try:
            from eva.operations.login_form import login_request
            request_id = login_request(hub, payload)
            res = hub.save_and_verify_service(
                service_id=str(payload.get("service_id") or ""), title=str(payload.get("title") or ""), service_kind=service_kind,
                base_url=base_url, auth_mode=auth_mode, username=username, secret=secret,
                smtp_url=str(payload.get("smtp_url") or ""), header_name=str(payload.get("header_name") or ""), verify_tls=verify_tls or bool(request_id), run_probe=run_probe, request_id=None if self.dry_run_apply else request_id,
            )
        except (ValueError, PermissionError, RuntimeError) as exc:
            raise ApplianceSetupError(str(exc)) from exc
        detail = str(res["summary_nl"])
        if not request_id and bool(payload.get("also_connect_unifi_pair", False)) and service_kind in {"unifi_network", "unifi_protect"}:
            sib_k, sib_t = ("unifi_protect", "UniFi Protect Camera's & Deurbel") if service_kind == "unifi_network" else ("unifi_network", "UniFi Netwerk & Wi-Fi")
            try:
                sib_res = hub.save_and_verify_service(service_id=sib_k, title=sib_t, service_kind=sib_k, base_url=base_url, auth_mode=auth_mode, username=username, secret=secret, verify_tls=verify_tls, run_probe=run_probe)
                detail = f"{detail} Ook direct geactiveerd: {sib_res['summary_nl']}"
            except Exception:
                pass
        resumed_goal = hub.consume_completed_connection_goal(res["service_id"], request_id=request_id)
        self._sync_household_head_settings()
        resumed_reply = self._auto_resume_goal_nl(res["service_id"], resumed_goal) if (resumed_goal and payload.get("auto_resume_turn")) else ""
        return {"ok": True, "status": "connected", "service_id": res["service_id"], "detail": detail, "resumed_goal_nl": resumed_goal, "resumed_reply": resumed_reply, "stage": self.living_stage_snapshot()}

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
        head = (text or "").split("\n[Eerder in dit lopende spraakgesprek:", 1)[0]
        return " ".join(head.casefold().split()).strip(" .!?")

    def _stage_guest(self, payload: Mapping[str, Any]) -> bool:
        """Check the audience before sharing cached replies, shortcuts or preference handlers."""
        from eva.bootstrap.calm_escalation_runtime import is_guest_mode_active

        channel = str(payload.get("channel") or "").casefold()
        hint = payload.get("speaker_match")
        if "wand" in channel and isinstance(hint, Mapping) and hint.get("status") == "household_voice_candidate":
            observed = self._recent_live_speaker_match(max_age_s=28.0)
            if not observed or observed.get("status") != hint["status"] or observed.get("member_id") != hint.get("member_id"):
                hint = None  # An unverified wall hint cannot override an enrolled voiceprint.
        if not isinstance(hint, Mapping):
            hint = (self._recent_live_speaker_match(max_age_s=28.0)
                    if any(k in channel for k in ("live", "spraak", "voice")) and "wand" not in channel else None)
        shield = bool(self._load_state().get("guest_mode_active")) or is_guest_mode_active(
            self._model_providers_dir(), self.runtime_root)
        return self._resolve_living_turn_audience(
            hint, guest_mode_active=shield, shared_wall="wand" in channel,
        )[0] == "guest"

    def _guest_stage_reply(self, payload: Mapping[str, Any], text: str) -> dict[str, Any]:
        from eva.application.living_onboarding import _GUEST_OFF_RE

        # Only the paired, typed private dashboard may lift the manual shield.
        result: dict[str, Any] = {"ok": True, "applied_changes": [], "voice_enrolled": False,
                                  "speaker_match": None, "conjure_panel": None, "stage": None}
        if (self._load_state().get("guest_mode_active") and not payload.get("audio_pcm_b64")
                and not payload.get("speaker_match") and not payload.get("_voice_fast_only")
                and payload.get("channel") in (None, "", "💬 Gesprek", "💬 3D Podium")
                and _GUEST_OFF_RE.fullmatch(re.sub(r"^eva[, ]+", "", text.rstrip(".!"), flags=re.IGNORECASE))):
            change = self.set_guest_mode(enabled=False)
            result.update(stage=change["stage"], reply_text="De gastmodus is uit.", applied_changes=[{
                "change_id": change["change_id"], "kind": "guest_mode", "title": "Gastmodus uit",
                "summary": "Privémodus hersteld", "undoable": True}])
            return result
        from eva.operations.spoken_numbers import dashboard_number
        reply = None
        if not text or text.startswith("/") or payload.get("preset_id"):
            reply = "Instellingen kun je op je eigen gekoppelde scherm aanpassen."
        elif answer := dashboard_number(text):
            return {**result, "reply_text": answer, "fastpath_kind": "local_number"}
        elif self._runtime_health().get("core_ready"):
            reply, _ = self._try_core_conversation_turn(
                text.split("\n[Eerder in dit lopende spraakgesprek:", 1)[0], audience_mode="guest")
        return {**result, "reply_text": reply or "Ik kan nu even geen antwoord geven."}

    def handle_living_turn(
        self, payload: Mapping[str, Any], *, base_origin: str | None = None,
    ) -> dict[str, Any]:
        """Process a natural spoken or typed living turn with in-flight & live-voice deduplication."""
        raw_text = str(payload.get("text") or payload.get("message") or "").strip()
        if len(raw_text) > 2400:
            raise ApplianceSetupError("bericht mag maximaal 2400 tekens bevatten")
        if self._stage_guest(payload):
            return self._guest_stage_reply(payload, raw_text)
        from eva.operations.stage_turns import dispatch_once
        return dispatch_once(self, payload, raw_text, base_origin)

    def _handle_living_turn_inner(
        self, payload: Mapping[str, Any], *, base_origin: str | None = None,
    ) -> dict[str, Any]:
        """Process a natural spoken or typed living turn, apply immediate reversible preferences, and reply."""
        raw_text = str(payload.get("text") or payload.get("message") or "").strip()
        self._record_active_voice_client(payload.get("client_id"))
        clicked_preset = str(payload.get("preset_id") or "").strip()
        audio_pcm_b64 = str(payload.get("audio_pcm_b64") or "").strip()
        complete_awakening = bool(payload.get("complete_awakening", False))
        explicit_enroll = bool(payload.get("enroll_voice", False))
        turn_channel = str(payload.get("channel") or "💬 Gesprek")

        if not raw_text and not clicked_preset and not complete_awakening:
            raise ApplianceSetupError("zeg of typ iets tegen Eva, of kies een karakterbol")

        model_selects_home_action = bool(payload.get("_voice_fast_only", False))
        if audio_pcm_b64 and raw_text.startswith("/"):
            return self._guest_stage_reply(payload, raw_text)
        # A foreground utterance is not evidence of work. Actual tool steps and
        # admitted work own their records, even when this turn fails or disconnects.
        # Vault commands never reach the model.
        if raw_text and re.match(r"^/(?:kluis|wachtwoord)(?:\s|$)", raw_text.strip(), flags=re.IGNORECASE):
            parts_kl = raw_text.strip().split(maxsplit=2)
            if len(parts_kl) < 3:
                return {"ok": True, "reply_text": (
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

        if (raw_text and len(raw_text.split("\n[Eerder in dit lopende spraakgesprek:", 1)[0]) <= 280
                and not (audio_pcm_b64 or explicit_enroll or clicked_preset or complete_awakening)
                and not state.get("guest_mode_active") and not raw_text.startswith("/")):
            passed_spk = payload.get("speaker_match") if isinstance(payload.get("speaker_match"), Mapping) else None
            name = (passed_spk.get("display_name") if passed_spk
                    and passed_spk.get("status") == "household_voice_candidate" else None)
            fast_early = self._fastpath.try_fast_conversational_turn(
                raw_text, owner_name=str(name or state["profile"].get("owner_name") or "Jaap"),
                speaker_member_id=str((passed_spk or {}).get("member_id") or ""),
                guest_mode=False,
                allow_home_assistant=not model_selects_home_action,
            )
            if fast_early is not None and fast_early.get("reply_text"):
                self.record_stage_activity()
                out_early = _appliance_engine().setup_short_reply(fast_early, passed_spk, False, None, None)
                if not model_selects_home_action:
                    out_early["stage"] = self.living_stage_snapshot(base_origin=base_origin)
                return out_early

        pre_snap = self.living_stage_snapshot(base_origin=base_origin, _turn_context="speaker" if model_selects_home_action else "")
        owner_member = next((m for m in pre_snap["household"].get("members", [])
                             if isinstance(m, dict) and m.get("role") == "gezinshoofd"), {})
        owner_id = str(owner_member.get("member_id") or "owner-jaap")
        owner_already_enrolled = bool(owner_member.get("voice_enrolled"))
        awk_preview = parse_awakening_utterance(raw_text, current_owner=state["profile"].get("owner_name", "Jaap"),
                                                current_eva_name=char.get("display_name", "Eva"))

        voice_res: dict[str, Any] | None = None
        speaker_match: dict[str, Any] | None = None
        if audio_pcm_b64:
            if explicit_enroll or (not owner_already_enrolled and awk_preview.get("owner_name")):
                voice_res = self._enroll_member_pcm_if_valid(
                    member_id=owner_id,
                    audio_pcm_b64=audio_pcm_b64,
                )
            else:
                started = time.monotonic()
                obs_sp = self._observe_speaker_pcm_if_valid(audio_pcm_b64)
                if isinstance(obs_sp, dict) and obs_sp.get("status") in {"household_voice_candidate", "unknown_voice"}:
                    accepted = record_live_speaker_match(self, obs_sp, started_at=started)
                    speaker_match = dict(obs_sp) if accepted else {"status": "unknown_voice"}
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

        if self._resolve_living_turn_audience(speaker_match,
                guest_mode_active=bool(pre_snap["household"].get("guest_mode_active")),
                shared_wall="wand" in turn_channel.lower())[0] == "guest":
            return self._guest_stage_reply({**payload, "speaker_match": speaker_match}, raw_text)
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
                    "kalm_zorgvuldig": (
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
                            **({} if awk["preset_hint"] else char),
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

            if intent["kind"] in {"guest_mode_on", "guest_mode_off"}:
                gm = self.set_guest_mode(enabled=intent["kind"] == "guest_mode_on")
                applied_changes.append({"change_id": gm["change_id"], "kind": "guest_mode",
                                        "title": intent["title"], "summary": intent["summary"], "undoable": True})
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
                    {**char, "custom_rules": "\n".join(existing_custom[:20])}, reset_tone_override=False,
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
                new_preset = intent.get("preset_hint")
                if new_preset and new_preset != char.get("preset_id"):
                    self.save_character({
                        "preset_id": new_preset,
                        "display_name": char.get("display_name", "Eva"),
                        "custom_rules": char.get("custom_rules", ""),
                        "persona_note": char.get("persona_note", ""),
                    })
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

            if conjure_panel is None:
                panel, preset, request = _appliance_engine().setup_panel(raw_text)
                if panel == "smart_home":
                    linked = state["modules"]["smart_home"].get("enabled") and (
                        self._secrets_dir() / "home-assistant-token"
                    ).is_file()
                    if not linked:
                        self._integration_hub().clear_pending_connection()
                        conjure_panel, conjure_preset = panel, preset
                elif request:
                    hub = self._integration_hub()
                    if not has_linked_services(hub.list_services(), *request["required"], include_ids=request["include_ids"]):
                        card = request["card"]
                        if not card["default_url"]:
                            card["default_url"] = self._probe_local_unifi_cached()["url"]
                        hub.record_connection_request(card)
                        conjure_panel, conjure_preset = panel, preset
                elif panel:
                    conjure_panel = panel

        # 3. Track awakening progress & auto-activate runtime when AI is ready and unprovisioned
        state = self._load_state()
        state["awakening_turns"] = int(state.get("awakening_turns", 0)) + 1
        if complete_awakening or state["awakening_turns"] >= 1:
            state["awakening_completed"] = True
        self._save_state(state)

        reply_view: Literal["", "reply"] = "reply" if model_selects_home_action else ""
        snap_now = self.living_stage_snapshot(base_origin=base_origin, _turn_context=reply_view)
        if (
            snap_now["ai_ready"]
            and not snap_now["core_ready"]
            and not self.dry_run_apply
        ):
            if not (self.runtime_root / "runtime.env").is_file():
                try:
                    self.apply_installation()
                    snap_now = self.living_stage_snapshot(base_origin=base_origin, _turn_context=reply_view)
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
                    snap_now = self.living_stage_snapshot(base_origin=base_origin, _turn_context=reply_view)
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
        shared_wall_turn = "wand" in turn_channel.lower()
        unknown_voice = (isinstance(speaker_match, dict) and speaker_match.get("status") == "unknown_voice") or (shared_wall_turn and self._resolve_living_turn_audience(speaker_match, guest_mode_active=False, shared_wall=True)[0] == "guest")
        eva_nm = snap_now["eva"]["display_name"]
        fam_members = snap_now["household"]["family_members"]
        reply_text: str | None = locals().get("self_activated_reply")
        pure_local_preference = bool(reply_text) or (
            conjure_panel is None and _appliance_engine().setup_local_change(applied_changes, raw_text)
        )

        fast_hit = None
        if raw_text and not pure_local_preference and conjure_panel is None and not unknown_voice:
            prev_fp_req = (self._integration_hub().get_pending_connection() or {}).get("requested_at")
            fast_hit = self._fastpath.try_fast_conversational_turn(
                raw_text, owner_name=speaker_nm,
                speaker_member_id=str((speaker_match or {}).get("member_id") or ""),
                guest_mode=bool(snap_now["household"].get("guest_mode_active", False)), allow_home_assistant=not model_selects_home_action,
            )
            if fast_hit is not None and fast_hit.get("reply_text"):
                reply_text = str(fast_hit["reply_text"])
                open_spatial_tab, navigate_url = fast_hit.get("open_spatial_tab"), fast_hit.get("navigate_url")
                if isinstance(fast_hit.get("applied_changes"), list):
                    applied_changes.extend(fast_hit["applied_changes"])
                pend_fp_after = self._integration_hub().get_pending_connection()
                if pend_fp_after and pend_fp_after.get("requested_at") != prev_fp_req:
                    conjure_panel, conjure_preset = "integrations", str(pend_fp_after.get("service_kind") or "auto")
                if not bool(snap_now["household"].get("guest_mode_active", False)):
                    self.record_stage_activity()
                snap_now = self.living_stage_snapshot(base_origin=base_origin, _turn_context=reply_view)

        core_error_detail: str | None = None
        if not reply_text and raw_text and snap_now["core_ready"] and not pure_local_preference:
            pend_before = self._integration_hub().get_pending_connection()
            prev_req_at = (pend_before or {}).get("requested_at")
            guest_shield_now = bool(snap_now["household"].get("guest_mode_active", False))
            aud_mode, aud_member_id = self._resolve_living_turn_audience(
                speaker_match if isinstance(speaker_match, Mapping) else None,
                guest_mode_active=guest_shield_now,
                shared_wall=("wand" in turn_channel.lower()),
            )
            _, turn_body = _appliance_engine().setup_turn(raw_text, aud_mode, aud_member_id, speaker_match, False)
            core_prompt = turn_body["text"]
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
            reply_text = _appliance_engine().setup_local_reply(
                core_error_detail or "", applied_changes, bool(snap_now["household"]["guest_mode_active"]),
                conjure_panel or "", owner_nm, eva_nm, fam_members, bool(voice_res),
            )

        return {
            "ok": True,
            "reply_text": reply_text,
            "applied_changes": applied_changes,
            "conjure_panel": conjure_panel,
            "conjure_preset": conjure_preset,
            **({"verified": fast_hit["verified"]} if fast_hit and "verified" in fast_hit else {}),
            "open_spatial_tab": locals().get("open_spatial_tab"),
            "navigate_url": locals().get("navigate_url"),
            "voice_enrolled": voice_res is not None,
            "speaker_match": speaker_match,
            **({} if model_selects_home_action else {"stage": self.living_stage_snapshot(base_origin=base_origin)}),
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
        native = _appliance_engine()
        raw_token = "wlk_" + secrets.token_urlsafe(24)
        token_hash = hashlib.sha256(raw_token.encode("ascii")).hexdigest()
        record = native.setup_welcome(dict(payload), token_hash, _utc_now_iso(), int(time.time()))
        name = record["member_name"]
        if record["role"] == "gezin":
            state = self._load_state()
            if native.setup_member(state["profile"], name):
                self._save_state(state)
            self._sync_household_head_settings()

        path = self._member_welcomes_path()
        store = _read_json_if_present(path) or {}
        rows = [r for r in store.get("records") or [] if isinstance(r, dict)]
        _write_json_private(path, {"records": [record, *rows[:31]]})
        suffix = f"/welkom/{raw_token}"
        code = self._issue_short_pair_code(redirect_path=suffix, label=f"Welkom {name}", issue_owner_session=False)
        return {
            **native.setup_pair_links(primary_origin, all_origins, suffix, code, render_qr_svg),
            "welcome_id": record["welcome_id"], "member_name": name, "role": record["role"],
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
        return _appliance_engine().setup_greeting(rec, self._load_state()["profile"], self._load_character())

    def complete_member_welcome(
        self, token: str, payload: Mapping[str, Any], *, base_origin: str | None = None
    ) -> dict[str, Any]:
        rec, records = self._resolve_welcome_record(token)
        member_name = str(rec["member_name"])
        role: str = "gezin" if rec.get("role") == "gezin" else "gast"
        wishes = re.sub(r"\s+", " ", str(payload.get("wishes") or "")).strip()[:220]
        audio_pcm_b64 = str(payload.get("audio_pcm_b64") or "").strip()

        mp_dir = self._model_providers_dir()
        native = _appliance_engine()
        if os.name != "nt":
            from eva.application.household_head_settings import HouseholdHeadSettings

            hh = HouseholdHeadSettings(mp_dir)
            target = native.setup_member_target(hh.status(), member_name, True)
            note_val = wishes or str(rec.get("personal_note") or ("Kerngezin" if role == "gezin" else "Gast"))
            updated_hh = hh.update_member_or_invite(
                action="upsert_member",
                target=target,
                role=role,  # type: ignore[arg-type]
                display_name=member_name,
                notes=note_val[:200],
            )
        else:
            self._sync_household_head_settings()
            updated_hh = self._read_household_view()
        member_id = native.setup_member_target(updated_hh, member_name, False)
        if os.name == "nt" and not member_id:
            member_id = f"{role}-{member_name.lower()}"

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
        rec["status"] = "completed"
        rec["completed_at"] = _utc_now_iso()
        _write_json_private(self._member_welcomes_path(), {"records": records})
        return native.setup_welcome_reply(
            urlsplit(str(pairing["url"])), member_name, role, voice_enrolled,
            self._load_character().get("display_name", "Eva"), wishes,
        )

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
    # Full-Duplex Realtime Live Voice (`gpt-realtime-2.1`, `gpt-realtime-2.1-mini`, `gemini-live-1`)
    # ------------------------------------------------------------------

    def _find_realtime_api_key(self, kind: str) -> str | None:
        from eva.operations.voice_core_session import audio_key
        return audio_key(self, kind)

    def _realtime_voice_status(
        self, state: Mapping[str, Any], codex_status: Mapping[str, Any]
    ) -> dict[str, Any]:
        from eva.operations.voice_core_session import live_choice
        choice = live_choice(state)
        sel_model, sel_voice = choice["model"], choice["voice"]
        spec = VALID_REALTIME_MODELS[sel_model]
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
        state = self._load_state()
        config, service = _appliance_engine().setup_realtime(
            dict(payload), state.get("realtime_voice"), VALID_REALTIME_MODELS
        )
        if service:
            self._integration_hub().save_and_verify_service(**service)
        state["realtime_voice"] = config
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
        native = _appliance_engine()
        sh_mod = state["modules"]["smart_home"]
        hub = self._integration_hub()
        cached_cams = self._ha_cam_cache[1]["cameras"] if self._ha_cam_cache is not None else []
        return {
            "eva": native.setup_eva(character, hh_view, CHARACTER_PRESETS, preset),
            "household": native.setup_household(
                state, hh_view, "realtime", None, False, "", resolve_language_profile, SUPPORTED_LANGUAGES_PUBLIC
            ),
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
            "modules": native.setup_catalog(state["modules"], MODULE_CATALOG, "realtime", {}),
            "recent_camera_observations": [] if state.get("guest_mode_active") else self._recent_camera_observations(limit=4),
            "integrations": {
                "services": hub.list_services(),
                "capabilities": hub.list_capabilities(),
                "knowledge_bank": hub.list_knowledge_bank_items(),
            },
            # Only Core reads conversation text under the admitted turn.
            "recent_turns": [],
            "recent_work": [] if state.get("guest_mode_active") else self._recent_voice_work(max_items=2),
        }

    def _recent_voice_work(self, *, max_items: int) -> list[dict[str, Any]]:
        """Return recent status-only tasks for a shared voice view."""
        try:
            items = self._integration_hub().get_task_ledger(stage_only=True).get("items") or []
            return _appliance_engine().setup_recent_work(items, max_items)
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
        from eva.operations.voice_core_session import negotiate_voice
        try:
            live, response = negotiate_voice(self, payload)
            if (live and self.private_pocket_handoff is not None and private_pocket_cookie
                    and response.get("backend") == "chatgpt_codex_webrtc"
                    and self.private_pocket_handoff.bind(str(response.get("session_id") or ""), private_pocket_cookie)):
                response["private_pocket"] = True
            if live:
                bind_live_call_client(self, session_id=str(response.get("session_id") or "") or None, client_id=payload.get("client_id"))
            return response
        except ApplianceSetupError:
            raise
        except (ValueError, RuntimeError, TimeoutError) as exc:
            raise ApplianceSetupError(str(exc), status_code=502) from exc

    def stop_realtime_voice_session(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        sid = str(payload.get("session_id") or "").strip() or None
        if not sid or not sid.startswith("rt_read_"):
            clear_live_speaker_match(self, session_id=sid)
        if sid and self.private_pocket_handoff is not None:
            self.private_pocket_handoff.revoke(sid)
        return self._realtime_hub.stop_session(sid)

    def _append_stage_broadcast_event(
        self, event: Mapping[str, Any], *, live_followup: bool = False,
    ) -> dict[str, Any]:
        """Append a completion/action notification to the rolling 10-minute broadcast ring shared across tabs/phones."""
        now_ms = int(time.time() * 1000)
        ev_id = str(event.get("id") or f"ev_{now_ms}_{secrets.token_hex(4)}")
        with self._lock:
            entry, self._stage_broadcast_events = _appliance_engine().setup_broadcast(
                self._stage_broadcast_events, dict(event), ev_id, now_ms, live_followup
            )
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
        """Return the Core answer on the same live call; a wait does not admit a task."""
        clean = str(text or "").strip()
        if not clean:
            return "Sorry, ik verstond je net niet helemaal. Kun je dat nog eens zeggen?"
        call = current_codex_voice_call()
        if call is not None:
            return live_codex_reply(self, call, clean, prepare_shared_voice_core_turn, timeout=_LIVE_CORE_REPLY_SECONDS)
        # Separate local Stage path. A live Codex result never enters its broadcast ring.
        if len(clean) > 2400 or len(clean.encode("utf-8")) > 4096:
            return "Dat was te lang om door te geven. Ik heb niets verstuurd. Kun je het korter zeggen?"
        origin_client_id = self._get_active_voice_client()
        no_reply, done_ev = "Ik heb nog geen resultaat voor die opdracht.", threading.Event()
        result_box: list[dict[str, Any]] = []
        late, async_lock = False, threading.Lock()

        def _worker() -> None:
            handle = self._foreground_work.begin()
            try:
                res = self.handle_living_turn({
                    "text": clean, "channel": "🎙️ Live Gesprek", "_voice_fast_only": True, "client_id": origin_client_id,
                    "speaker_match": self._recent_live_speaker_match(max_age_s=28.0),
                })
            except Exception:
                res = {
                    "reply_text": "Sorry, er ging op de achtergrond even iets mis bij het uitvoeren.",
                    "ok": False,
                    "coalesced_duplicate": False,
                }
            finally:
                self._foreground_work.finish(handle)

            reply_txt = (str(res.get("reply_text") or "").strip() or no_reply)
            with async_lock:
                result_box.append(res)
                is_async_followup = late
                done_ev.set()
            if not res.get("coalesced_duplicate"):
                self.record_stage_activity()
                self._append_stage_broadcast_event(
                    {
                        "kind": "work_return" if is_async_followup else "voice_delegation",
                        "title": "Vervolg uit Live Gesprek" if is_async_followup else "Antwoord uit Live Gesprek",
                        "user_text": clean[:1200],
                        "text": reply_txt,
                        "outcome": ("unknown" if reply_txt == no_reply or res.get("verified") is False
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
        budget = max(0.4, float(os.environ.get("EVA_VOICE_FAST_ACK_SECONDS", "4.5")))
        done_ev.wait(timeout=budget)
        with async_lock:
            if result_box:
                return (str(result_box[0].get("reply_text") or "").strip() or no_reply)
            late = True
        return "Ik wacht nog op antwoord en laat het je zo horen als het binnenkomt."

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
            prefix=payload.get("prefix") is True,
        )
        client_tag = re.sub(r"[^a-zA-Z0-9_.-]+", "", str(payload.get("client_id") or "anon"))[:32] or "anon"
        if not self.dry_run_apply:
            try:
                from eva.operations.native_rust_bridge import peak_s16le
                peak_val = peak_s16le(base64.b64decode(pcm_b64, validate=False))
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
            self.start_wake_handoff(pcm_b64, client_id=payload.get("client_id"))
        return res

    def start_wake_handoff(self, pcm_b64: str, *, client_id: Any) -> dict[str, bool]:
        self._record_active_voice_client(client_id)
        if not self.dry_run_apply:
            start_async_speaker_probe(self, pcm_b64, client_id=client_id)
            lease = self.runtime_root / "model-lease" / "auth.json"
            if lease.is_file() or self.codex_auth_file.is_file():
                self._realtime_hub.warm_standby_async(lease, self.codex_auth_file, target_count=1)
        return {"ok": True}

    def transcribe_speech_audio(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """Transcribe a short Dutch speech utterance offline via local Vosk NL (`0` cloud tokens)."""
        pcm_b64 = str(payload.get("audio_pcm_b64") or "")
        res = self._wake_daemon.transcribe_pcm16_b64(pcm_b64)
        if not self.dry_run_apply:
            if res.get("transcript"):
                start_async_speaker_probe(self, pcm_b64, client_id=payload.get("client_id"))
            try:
                from eva.operations.native_rust_bridge import peak_s16le
                peak_val = peak_s16le(base64.b64decode(pcm_b64, validate=False))
            except Exception:
                peak_val = 0
            print(
                f"Eva stt peak={peak_val} empty={not bool(res.get('transcript'))} "
                f"latency_ms={res.get('latency_ms', 0)} b64_len={len(pcm_b64)}",
                flush=True,
            )
        return res

    def _confirmed_fast_result(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        try:
            out = self._fastpath.execute_fast_tool(payload)
        except Exception:
            out = {"ok": False, "fout_nl": "Het resultaat is niet bevestigd. Ik heb dit niet opnieuw uitgevoerd."}
        if out.get("verified") is False:
            out = dict(out, ok=False)
        return out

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
        out = self._confirmed_fast_result(payload)
        summary_reply = str(out.get("fout_nl") or out.get("summary_nl") or out.get("reply_text") or out.get("detail") or "").strip()
        if fast_tid:
            self._integration_hub().finish_task_entry(
                fast_tid,
                status="completed" if out.get("ok") else "failed",
                outcome=summary_reply,
                fastpath_kind=tool_name or "snelpad",
            )
        if out.get("ok") and summary_reply:
            self.record_stage_activity()
        if out.get("ok") and tool_name == "gebruik_eigen_vaardigheid_of_kluis":
            out["stage"] = self.living_stage_snapshot(base_origin=base_origin)
        return out

    def record_stage_activity(self) -> dict[str, Any]:
        """Keep the idle-time signal without persisting an unbound transcript."""
        with self._lock:
            if self._load_state().get("guest_mode_active", False):
                return {"ok": True, "stored": False, "reason": "guest_mode_active"}
            _write_text_private(self._model_providers_dir() / "stage-last-active.txt", _utc_now_iso() + "\n")
        return {"ok": True, "stored": False, "reason": "activity_only"}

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
                    _appliance_engine().setup_camera_discovery(out, items, "")
            except Exception:
                pass

        # Also discover vaulted UniFi Protect cameras when not already exposed via Home Assistant
        if not self.dry_run_apply:
            try:
                hub = self._integration_hub()
                for svc in hub.list_services():
                    if svc.get("service_kind") == "unifi_protect" and svc.get("has_credential"):
                        sid = str(svc["service_id"])
                        summary = hub.execute_service(sid, "summary", {})
                        _appliance_engine().setup_camera_discovery(out, summary.get("cameras") or [], sid)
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
        primary_http, _ = self._preferred_lan_origin(base_origin)
        return _appliance_engine().setup_screen(md, disc, lan_ips[0] if lan_ips else "127.0.0.1", primary_http)

    def save_main_display_config(
        self, payload: Mapping[str, Any], *, base_origin: str | None = None
    ) -> dict[str, Any]:
        state = self._load_state()
        md = dict(state.get("main_display") or {})
        _appliance_engine().setup_display(md, dict(payload))
        state["main_display"] = md
        self._save_state(state)
        alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
        code = "EVA-DISP-" + "".join(secrets.choice(alphabet) for _ in range(12))
        with self._lock:
            label = str(md.get("label") or "Hoofdscherm")[:80]
            self._device_invites[code] = _ApplianceInvite(self._clock() + 86400.0, (label, "main_display"))
        status = self._main_display_status(state, base_origin=base_origin)
        kiosk_https_url = f"{status['https_origin']}/pair?kiosk=1#{code}"
        short_code = self._issue_short_pair_code(
            redirect_path="/?kiosk=1",
            label=label, owner_form="main_display",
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
            native = _appliance_engine()
            mode = native.setup_camera_mode(cam_hint, prompt_q)
            recent = (self._recent_camera_observations(limit=3)
                      if mode == "other" and len(md_status["available_cameras"]) > 1 else [])
            plan = native.setup_camera_plan(md_status, mode, cam_hint, chosen_id, recent[0] if recent else {})
            if "response" in plan:
                return plan["response"]
            if targets := plan.get("targets"):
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

                return native.setup_overview(results, mode == "other", round((time.monotonic() - t_multi) * 1000))

            chosen_id, cam_label = plan["entity_id"], plan["label"]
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
    ) -> Generator[bytes, None, None]:
        """Stream an acknowledged reply before any optional screen refresh."""
        from eva.application.holostage import SentenceBoundaryChunker
        from queue import Empty, SimpleQueue

        raw_text = str(payload.get("text") or payload.get("message") or "").strip()
        defer_stage = payload.get("defer_stage_snapshot") is True
        guest = self._stage_guest(payload)
        if not guest:
            self._record_active_voice_client(payload.get("client_id"))
        owner_nm = "" if guest else str(self._load_state()["profile"].get("owner_name") or "Jaap")
        q: SimpleQueue[dict[str, Any] | None] = SimpleQueue()

        def _stream_result(payload: Mapping[str, Any]) -> dict[str, Any]:
            low = raw_text.lower()
            raw_sp_stream = payload.get("speaker_match")
            sp_stream = dict(raw_sp_stream) if isinstance(raw_sp_stream, Mapping) else None
            speaker_nm_s = (
                str(sp_stream["display_name"])
                if isinstance(sp_stream, Mapping) and sp_stream.get("status") == "household_voice_candidate" and sp_stream.get("display_name")
                else owner_nm
            )
            pend_before = self._integration_hub().get_pending_connection()
            prev_req_at = (pend_before or {}).get("requested_at")

            fast_hit = self._fastpath.try_fast_conversational_turn(
                raw_text, owner_name=speaker_nm_s,
                speaker_member_id=str((sp_stream or {}).get("member_id") or ""),
                guest_mode=bool(self._read_household_view().get("guest_mode_active", False)),
            )
            if fast_hit is not None and fast_hit.get("reply_text"):
                result = _appliance_engine().setup_short_reply(
                    fast_hit, None, True, self._integration_hub().get_pending_connection(), prev_req_at
                )
                self.record_stage_activity()
                result["stage"] = (None if defer_stage or "wand" in str(payload.get("channel")).lower()
                                   else self.living_stage_snapshot(base_origin=base_origin))
                return result

            guest_shield_stream = bool(self._load_state().get("guest_mode_active", False))
            aud_mode_s, aud_mid_s = self._resolve_living_turn_audience(
                sp_stream if isinstance(sp_stream, Mapping) else None,
                guest_mode_active=guest_shield_stream,
                shared_wall=("wand" in str(payload.get("channel") or "").lower()),
            )
            stream_path, stream_body = _appliance_engine().setup_turn(
                raw_text, aud_mode_s, aud_mid_s, sp_stream, True
            )
            status_code, _, stream_or_bytes = self._stream_core_reply(stream_path, stream_body, ascii_only=False)
            reply_text = ""
            stream_err_code: object = None
            if status_code == 200 and not isinstance(stream_or_bytes, bytes):
                try:
                    result = read_core_reply(status_code, stream_or_bytes)
                    reply_text = result.text
                    stream_err_code = result.error_code
                except (OSError, http.client.HTTPException):
                    pass

            if not reply_text:
                reply = unconfirmed_reply_message(stream_err_code, confirm_no_retry=True)
                return {"ok": False, "reply_text": reply, "applied_changes": []}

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

            self.record_stage_activity()
            return {
                "ok": True, "reply_text": reply_text, "applied_changes": [],
                "conjure_panel": conjure_panel, "conjure_preset": conjure_preset,
                "stage": None if defer_stage or "wand" in str(payload.get("channel")).lower() else self.living_stage_snapshot(base_origin=base_origin),
            }


        def _worker() -> None:
            handle = self._foreground_work.begin()
            try:
                if len(raw_text) > 2400:
                    raise ApplianceSetupError("bericht mag maximaal 2400 tekens bevatten")
                if len(raw_text.encode("utf-8")) > 4096:
                    raise ApplianceSetupError("Dit bericht is te lang. Ik heb niets verstuurd.")
                if guest:
                    out = self._guest_stage_reply(payload, raw_text)
                    q.put({"type": "speech_clause", "text": out["reply_text"]})
                    q.put({"type": "final", **out})
                    return
                is_special = (
                    not raw_text
                    or bool(payload.get("preset_id") or payload.get("audio_pcm_b64"))
                    or raw_text.startswith("/")
                    or detect_living_intent(raw_text)["kind"] != "none"
                    or self._detect_module_or_hey_eva_intent(raw_text) is not None
                )
                if is_special or self.dry_run_apply:
                    out = self.handle_living_turn(payload, base_origin=base_origin)
                    if out.get("reply_text"):
                        q.put({"type": "speech_clause", "text": out["reply_text"]})
                    q.put({"type": "final", **out})
                    return

                from eva.operations.stage_turns import dispatch_once
                out = dispatch_once(self, payload, raw_text, base_origin, _stream_result)
                reply_text = str(out.get("reply_text") or "")
                if out.get("ok") and reply_text:
                    q.put({"type": "delta", "text": reply_text})
                    chunker = SentenceBoundaryChunker(first_clause_min_words=4, steady_min_words=8)
                    for clause in chunker.feed(reply_text) + chunker.flush():
                        if re.search(r"[A-Za-z0-9À-ÿ]", clause):
                            q.put({"type": "speech_clause", "text": clause})
                elif reply_text:
                    q.put({"type": "speech_clause", "text": reply_text})
                q.put({"type": "final", **out})
            except Exception as exc:
                q.put({"type": "error", "detail": str(exc)})
            finally:
                self._foreground_work.finish(handle)
                q.put(None)

        threading.Thread(target=_worker, daemon=True, name="eva-living-turn-stream").start()
        filler_sent = False
        first_speech_seen = False
        t0 = time.monotonic()
        last_progress_emit = t0
        while True:
            try:
                item = q.get(timeout=0.35)
            except Empty:
                if guest or payload.get("audio_pcm_b64"):
                    continue  # No owner fillers or task progress for unverified speakers.
                elapsed_now = time.monotonic() - t0
                if not filler_sent and not first_speech_seen and raw_text and elapsed_now >= 1.5:
                    filler_sent = True
                    last_progress_emit = time.monotonic()
                    filler_txt = "Eva denkt even na…"
                    yield (json.dumps({"type": "filler", "text": filler_txt}, ensure_ascii=False) + "\n").encode("utf-8")
                elif not first_speech_seen and raw_text and (time.monotonic() - last_progress_emit) >= 6.0:
                    last_progress_emit = time.monotonic()
                    secs = int(round(elapsed_now))
                    # A different running task can never attest progress on this turn.
                    yield (json.dumps({"type": "progress", "elapsed_s": secs, "latest_step": "",
                                      "text": f"Nog geen antwoord na {secs} seconden."},
                                     ensure_ascii=False) + "\n").encode("utf-8")
                continue
            if item is None:
                return
            if item.get("type") in {"speech_clause", "delta", "final"}:
                first_speech_seen = True
            yield (json.dumps(item, ensure_ascii=False) + "\n").encode("utf-8")

    def poll_proactive_stage_messages(self, payload: Mapping[str, Any] | None = None) -> dict[str, Any]:
        """Read the server-originated live ring without accepting client publications."""
        active_age = self._foreground_work.age()
        native = _appliance_engine()
        items = []
        if active_age is not None:
            try:
                items = self._integration_hub().get_task_ledger(stage_only=True).get("items") or []
            except Exception:
                pass
        active_work_info = native.setup_work(active_age, items)
        active_voice_cid = self._get_active_voice_client()
        since_ms = int(payload.get("since_ms") or 0) if isinstance(payload, Mapping) else 0
        if since_ms > 0:
            from eva.operations.doorbell_tts_ring import read_wall_proactive_alerts

            from eva.operations.voice_core_session import live_choice
            state = self._load_state()
            choice = live_choice(state)
            live = {"live_model": choice["model"], "live_voice": choice["voice"]}
            if state.get("guest_mode_active") or state.get("privacy_shield_active"):
                return {"ok": True, "messages": [], "guest_mode": True, **live}
            cutoff_ms = max(since_ms, int(time.time() * 1000) - 600_000)
            with self._lock:
                ring = list(self._stage_broadcast_events)
            from eva.bootstrap.calm_escalation_runtime import is_guest_mode_active
            guest_stage = is_guest_mode_active(self._model_providers_dir(), self.runtime_root)
            alerts = read_wall_proactive_alerts(self._model_providers_dir(), since_ms=cutoff_ms, guest_mode=guest_stage)
            recent = native.setup_messages(ring, alerts, cutoff_ms)
            return {"ok": True, "messages": recent, "active_work": active_work_info,
                    "active_voice_client_id": active_voice_cid, "guest_mode": False, **live}
        return {"ok": True, "messages": [], "active_work": active_work_info, "active_voice_client_id": active_voice_cid}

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

    def _wall_dashboard_store(self, board_slug: str | None = None) -> Any:
        from eva.operations.wall_dashboard_boards import WallBoardsRegistry

        return WallBoardsRegistry(self._model_providers_dir()).store_for_slug(board_slug)[1]

    def wall_as_default_kiosk(self) -> bool:
        return bool(self._wall_dashboard_store().load().get("wall_as_default_kiosk", False))

    def wall_dashboard_snapshot(self, *, board_slug: str | None = None, calendar_from: str | None = None) -> dict[str, Any]:
        from eva.operations.wall_dashboard import build_wall_dashboard_snapshot, wall_guest
        from eva.operations.wall_light_rooms import room_registry
        from eva.operations.wall_dashboard_boards import WallBoardsRegistry

        reg = WallBoardsRegistry(self._model_providers_dir())
        eff_slug, store, boards_list, loaded_config = reg.snapshot_context(board_slug)
        state = self._load_state()
        ha_url = str(state["modules"]["smart_home"].get("url") or "").strip().rstrip("/")
        tok_path = self._secrets_dir() / "home-assistant-token"
        guest_on = wall_guest(self, state)
        ha_cfg = state["modules"]["smart_home"]
        ha_requester = lighting = None
        if ha_url and tok_path.is_file() and not self.dry_run_apply:
            token = tok_path.read_text(encoding="utf-8").strip()
            if token and self._probe_ha_health_cached() == "ok":
                def _ha_req(method: str, path: str, timeout: float) -> tuple[int, bytes]:
                    st_c, _, raw_b = ha_http_request(ha_url, token, method, path, timeout=timeout, max_bytes=2 * 1024 * 1024)
                    return st_c, raw_b

                ha_requester = _ha_req
                if not guest_on and ha_cfg.get("enabled") is True:
                    lighting = lambda: room_registry(ha_url, token)

        installation_name = str(state["profile"].get("installation_name") or "Eva thuis")
        snap = build_wall_dashboard_snapshot(calendar_from=calendar_from, lighting_registry=lighting, allow_effects=ha_cfg.get("allow_effects") is True, store=store, loaded_config=loaded_config, family_board=self._integration_hub().get_family_board(), ha_requester=ha_requester, installation_name=installation_name, family_calendar_entity=state["modules"]["smart_home"].get("family_calendar_entity") or "")
        snap["guest_mode"], snap["active_board"] = guest_on, eff_slug
        snap["boards"] = boards_list
        snap["server_boot_id"] = self._server_boot_id
        snap["language"] = resolve_language_profile(str(state["profile"].get("language") or "nl-NL")).code
        from eva.operations.voice_core_session import live_choice
        snap["realtime_voice"] = live_choice(state)
        from eva.operations.doorbell_tts_ring import read_wall_proactive_alerts

        hub = self._integration_hub()
        if guest_on:
            snap["events"], snap["family_board"], snap["automations"], snap["pending_connection"] = [], {}, [], None
            if isinstance(snap.get("home_assistant"), dict):
                snap["home_assistant"]["presence"], snap["home_assistant"]["calendars"] = [], []
        else:
            snap["automations"] = hub.list_scheduled_automations()
            snap["pending_connection"] = hub.get_pending_connection()
        # A paired wall is not the authenticated owner cockpit, even with privacy shield off.
        snap["live_tasks"] = hub.get_task_ledger(stage_only=True)
        snap["proactive_alerts"] = read_wall_proactive_alerts(self._model_providers_dir(), since_ms=int(time.time() * 1000) - 90_000, guest_mode=guest_on)
        return snap

    def update_wall_dashboard_config(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        bslug = str(payload.get("board") or "").strip() or None
        saved = self._wall_dashboard_store(bslug).update_config(payload, updated_by="owner")
        return {"ok": True, "config": saved, "snapshot": self.wall_dashboard_snapshot(board_slug=bslug)}

    def mutate_wall_dashboard_event(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        action = str(payload.get("action") or "add").strip().lower()
        bslug = str(payload.get("board") or "").strip() or None
        store = self._wall_dashboard_store(bslug)
        try:
            res = store.remove_event(str(payload.get("id") or payload.get("title") or ""), updated_by="owner") if action == "remove" else store.add_event(payload, updated_by="owner")
        except ValueError as exc:
            raise ApplianceSetupError(str(exc), status_code=400) from exc
        res["snapshot"] = self.wall_dashboard_snapshot(board_slug=bslug)
        return res

    def toggle_wall_ha_entity(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        from eva.operations.wall_dashboard import change_wall_control

        return change_wall_control(self, payload, ha_http_request, ApplianceSetupError)

    def decide_stage_jarvis_action(
        self, action_id: str, payload: Mapping[str, Any], *, base_origin: str | None = None
    ) -> dict[str, Any]:
        decision = str(payload.get("decision") or "").strip().lower()
        if decision not in {"confirm", "dismiss"}:
            raise ApplianceSetupError("Kies bevestigen of sluiten.")
        with self._lock:
            if self._stage_guest({}):
                raise ApplianceSetupError("Het gezinsbord is afgeschermd.", status_code=403)
            board = self._integration_hub().get_family_board()
            actions = self._organism_stage_summary(board)["jarvis_actions"]
            if not actions or actions[0]["action_id"] != action_id:
                raise ApplianceSetupError("De lijst is veranderd. Open het gezinsbord opnieuw.", status_code=409)
            result = {"open_count": sum(not x.get("done") for x in board["groceries"])} if decision == "confirm" else {}
            self._reviewed_board = action_id
        return {"ok": True, "action_id": action_id, "title_nl": actions[0]["title_nl"],
                "status": "confirmed" if result else "dismissed", **result,
                "stage": self.living_stage_snapshot(base_origin=base_origin)}

    def _tasks_stage_summary(self, *, guest_mode: bool = False) -> dict[str, Any]:
        if guest_mode:
            return {"active_count": 0, "items": []}
        # Private delegated-work runs and their events belong to Core's
        # owner-scoped work view, not a paired household panel or its cache.
        led = self._integration_hub().get_task_ledger(stage_only=True)
        return _appliance_engine().stage_tasks(led.get("items") or [])

    def clear_stage_tasks(self, *, base_origin: str | None = None) -> dict[str, Any]:
        res = self._integration_hub().clear_finished_tasks(stage_only=True)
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
            "thoughts": [{"recorded": True} for _ in auto_st.get("thoughts") or []],
            "creations": hub.list_creations(include_hidden=False),
            "all_creations": hub.list_creations(include_hidden=True),
            "browser": hub.get_live_browser_state(),
            "aide2": hub.aide2.summary(),
        }

    def serve_creation_artifact(self, slug: str, *, inject_live_token: bool = True) -> tuple[bytes, str, str]:
        state = self._load_state()
        if bool(state.get("guest_mode_active", False)):
            raise ApplianceSetupError("Privéschild actief: Atelier-creaties zijn tijdelijk afgeschermd.", status_code=403)
        res = self._integration_hub().get_creation_artifact(slug)
        if res is None:
            raise ApplianceSetupError("Creatie niet gevonden in Eva's Atelier", status_code=404)
        raw_b, mtype, fname = res
        if inject_live_token and mtype.startswith("text/html") and b"__EVA_LIVE_DATA_URL__" not in raw_b:
            from eva.operations.wall_dashboard_boards import make_live_data_token

            tok = make_live_data_token(self._model_providers_dir())
            inj = f'<script>window.__EVA_LIVE_DATA_URL__="/internal/v1/appliance/wall-dashboard/live-data?token={tok}";</script>'.encode("utf-8")
            raw_b = re.sub(rb"(?i)</head>", lambda m: inj + m.group(0), raw_b, count=1) if re.search(rb"(?i)</head>", raw_b) else (inj + raw_b)
        return raw_b, mtype, fname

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

    def _deliver_legacy_proactive_private(self, text: str, *, source: str) -> None:
        """Keep the legacy direct owner route without shared-screen or push fan-out."""
        clean = (text or "").strip()
        if not clean:
            return
        import logging as _logging

        try:
            result = self.deliver_proactive_telegram_to_owner(clean, source=source)
            if not result.get("sent"):
                _logging.getLogger(__name__).info("Proactive owner delivery skipped: %s", result.get("reason"))
        except Exception as exc:
            _logging.getLogger(__name__).warning("Proactive owner delivery failed: %s", type(exc).__name__)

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
            fam_list = [str(x).strip() for x in (state["profile"].get("family_members") or []) if str(x).strip()]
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
                self._deliver_legacy_proactive_private(reply_text, source="autonomous_mind")
                self.record_stage_activity()
            return {
                "ok": True,
                "reply_text": reply_text,
                "latest_creation_slug": newest_slug,
                "latency_ms": turn_res.get("latency_ms", 0),
            }
        finally:
            self._auto_cycle_running = False
            self._auto_mind_lock.release()


__all__ = [
    "ApplianceSetupError",
    "ApplianceSetupService",
    "HINDSIGHT_IMAGES_BY_ARCH",
    "POSTGRES_IMAGE",
    "is_local_network_client",
]
