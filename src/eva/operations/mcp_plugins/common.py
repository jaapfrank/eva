"""Shared private-file helpers, canonical sanitizers, and runtime bootstrap for Eva's FastMCP gateway."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import UTC, datetime
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import socket
import ssl
import tempfile
import threading
from typing import Any, Iterator

_fcntl: Any
try:
    import fcntl as _fcntl
except ImportError:  # pragma: no cover - Windows
    _fcntl = None

_msvcrt: Any
try:
    import msvcrt as _msvcrt
except ImportError:  # pragma: no cover - POSIX
    _msvcrt = None

from eva.contracts.canonical_json import canonical_json_bytes
from eva.operations.installer_identity_storage import atomic_write_private

_THREAD_LOCKS_GUARD = threading.Lock()
_THREAD_LOCKS: dict[str, threading.RLock] = {}

SERVICE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{2,63}$")
CAPABILITY_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{2,63}$")


def utc_now_iso() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def canonical_safe_value(val: Any) -> Any:
    """Convert floats to exact ints or decimal strings so canonical_sha256 accepts every output."""
    if isinstance(val, bool) or val is None or isinstance(val, (int, str)):
        return val
    if isinstance(val, float):
        if not (val == val and val not in (float("inf"), float("-inf"))):
            return "0"
        if val.is_integer() and -9_007_199_254_740_991 <= int(val) <= 9_007_199_254_740_991:
            return int(val)
        return format(round(val, 6), "g")
    if isinstance(val, dict):
        return {str(k): canonical_safe_value(v) for k, v in val.items()}
    if isinstance(val, (list, tuple)):
        return [canonical_safe_value(x) for x in val]
    return str(val)


def slugify_id(raw: str, *, fallback: str = "service_custom") -> str:
    cleaned = re.sub(r"[^a-z0-9_-]+", "_", (raw or "").strip().lower()).strip("_-")
    if len(cleaned) < 3:
        cleaned = f"{cleaned}_{fallback}" if cleaned else fallback
    return cleaned[:63]


def ensure_private_dir(path: Path) -> Path:
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        if path.stat().st_mode & 0o077:
            os.chmod(path, 0o700)
    except OSError:
        pass
    return path


def _thread_lock_for(path: Path) -> threading.RLock:
    key = str(path.resolve())
    with _THREAD_LOCKS_GUARD:
        lock = _THREAD_LOCKS.get(key)
        if lock is None:
            if len(_THREAD_LOCKS) > 256:
                _THREAD_LOCKS.clear()
            lock = threading.RLock()
            _THREAD_LOCKS[key] = lock
        return lock


@contextmanager
def private_file_lock(path: Path) -> Iterator[None]:
    """Cross-thread and cross-process advisory file lock (`fcntl.flock` on POSIX, `msvcrt` on Windows)."""
    tlock = _thread_lock_for(path)
    with tlock:
        parent = ensure_private_dir(path.parent)
        lock_path = parent / f".{path.name}.lock"
        fd: int | None = None
        try:
            flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
            fd = os.open(lock_path, flags, 0o600)
            if _fcntl is not None:
                _fcntl.flock(fd, _fcntl.LOCK_EX)
            elif _msvcrt is not None:  # pragma: no cover - Windows
                os.lseek(fd, 0, os.SEEK_SET)
                _msvcrt.locking(fd, _msvcrt.LK_LOCK, 1)
        except OSError:
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
                fd = None
        try:
            yield
        finally:
            if fd is not None:
                try:
                    if _fcntl is not None:
                        _fcntl.flock(fd, _fcntl.LOCK_UN)
                    elif _msvcrt is not None:  # pragma: no cover - Windows
                        os.lseek(fd, 0, os.SEEK_SET)
                        _msvcrt.locking(fd, _msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
                finally:
                    try:
                        os.close(fd)
                    except OSError:
                        pass


def read_private_json(path: Path, default: dict[str, Any]) -> dict[str, Any]:
    with private_file_lock(path):
        if not path.is_file() or path.is_symlink():
            return dict(default)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else dict(default)
        except (OSError, ValueError):
            return dict(default)


def _inherit_existing_owner(tmp_path: Path, target: Path, parent: Path) -> None:
    """When root rewrites a service-owned file, keep the service user as owner (never lock Core out)."""
    geteuid = getattr(os, "geteuid", None)
    if geteuid is None or geteuid() != 0:
        return
    try:
        ref = target.stat() if target.exists() else parent.stat()
        os.chown(tmp_path, ref.st_uid, ref.st_gid)
    except OSError:
        pass


def atomic_write_private_blob(path: Path, raw: bytes) -> None:
    """Atomically write an owner-only (`0600`) file without the 64 KiB identity-pack cap."""
    if path.is_symlink():
        raise PermissionError(f"Refusing to write symlink: {path}")
    parent = ensure_private_dir(path.parent)
    fd, tmp_str = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(parent))
    tmp_path = Path(tmp_str)
    try:
        try:
            os.chmod(tmp_path, 0o600)
        except OSError:
            pass
        _inherit_existing_owner(tmp_path, path, parent)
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


def write_private_json(path: Path, payload: dict[str, Any]) -> None:
    encoded = (
        json.dumps(payload, indent=2, ensure_ascii=False, sort_keys=True, allow_nan=False) + "\n"
    ).encode("utf-8")
    with private_file_lock(path):
        atomic_write_private_blob(path, encoded)


def detect_local_unifi_console() -> dict[str, Any]:
    """Check whether the local network gateway hosts a UniFi OS Console on 443."""
    candidates: list[str] = []
    try:
        with Path("/proc/net/route").open("r", encoding="utf-8") as fh:
            for ln in fh.read().splitlines()[1:]:
                cols = ln.split()
                if len(cols) >= 3 and cols[1] == "00000000" and len(cols[2]) == 8:
                    gw_bytes = bytes.fromhex(cols[2])
                    gw_ip = ".".join(str(b) for b in reversed(gw_bytes))
                    if gw_ip not in candidates and not gw_ip.startswith("127."):
                        candidates.append(gw_ip)
    except OSError:
        pass
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    for ip in candidates[:3]:
        try:
            with socket.create_connection((ip, 443), timeout=0.65) as tcp:
                with ctx.wrap_socket(tcp, server_hostname=ip) as tls_sock:
                    tls_sock.sendall(
                        f"GET / HTTP/1.1\r\nHost: {ip}\r\nConnection: close\r\n\r\n".encode("ascii")
                    )
                    head = tls_sock.recv(2048).decode("latin1", errors="ignore").lower()
                    if any(k in head for k in ("unifi", "ubiquiti", "x-csrf-token", "/login")):
                        return {"reachable": True, "ip": ip, "url": f"https://{ip}"}
        except OSError:
            continue
    return {"reachable": False, "ip": "", "url": ""}


def ensure_gateway_runtime_files(
    *,
    runtime_root: Path,
    tenant_id: str,
    installation_id: str,
    owner_principal_id: str,
    gateway_url: str = "http://127.0.0.1:44712",
    catalog_builder: Any = None,
) -> dict[str, str]:
    """Provision idempotent private tokens, owner mandate, and sealed v4 catalog for Eva's MCP stack."""
    from eva.operations.mcp_plugins.catalog import build_appliance_gateway_catalog

    secrets_dir = ensure_private_dir(runtime_root / "secrets")
    priv_dir = ensure_private_dir(runtime_root / "private")
    for fname in ("mcp-gateway-token", "mcp-registration-token"):
        tok_f = secrets_dir / fname
        if not tok_f.is_file():
            atomic_write_private(tok_f, (secrets.token_urlsafe(36) + "\n").encode("utf-8"))

    mandate_file = priv_dir / "mcp-owner-mandate.json"
    existing_mandate = read_private_json(mandate_file, {})
    if (
        existing_mandate.get("contract") == "OwnerConnectorMandate/v1"
        and existing_mandate.get("tenant_id") == tenant_id
        and existing_mandate.get("installation_id") == installation_id
        and existing_mandate.get("owner_principal_id") == owner_principal_id
    ):
        mandate_payload = {**existing_mandate, "enabled": True}
    else:
        mandate_payload = {
            "authorization_source": "appliance_owner_setup",
            "contract": "OwnerConnectorMandate/v1",
            "enabled": True,
            "installation_id": installation_id,
            "issued_at": utc_now_iso(),
            "local_networks": ["10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"],
            "mandate_id": f"mandate:{installation_id}:owner",
            "owner_principal_id": owner_principal_id,
            "public_https": True,
            "tenant_id": tenant_id,
        }
    atomic_write_private(mandate_file, canonical_json_bytes(mandate_payload))

    catalog_file = priv_dir / "mcp-gateway-catalog.json"
    build_fn = catalog_builder or build_appliance_gateway_catalog
    atomic_write_private(catalog_file, canonical_json_bytes(build_fn()))

    init_mandate_file = priv_dir / "initiative-mandate.json"
    existing_init = read_private_json(init_mandate_file, {})
    if (
        existing_init.get("contract") == "EvaCostlessInitiativeMandate/v1"
        and existing_init.get("tenant_scope") == tenant_id
        and existing_init.get("installation_scope") == installation_id
        and existing_init.get("owner_principal_id") == owner_principal_id
    ):
        init_payload = {**existing_init, "enabled": True}
    else:
        init_payload = {
            "authorization_source": "appliance_owner_setup",
            "capabilities": [],
            "contract": "EvaCostlessInitiativeMandate/v1",
            "enabled": True,
            "installation_scope": installation_id,
            "mandate_id": f"initiative-mandate:{installation_id}:owner",
            "owner_principal_id": owner_principal_id,
            "private_contact": {
                "channel": "telegram",
                "enabled": True,
                "owner_principal_id": owner_principal_id,
            },
            "tenant_scope": tenant_id,
        }
    atomic_write_private(init_mandate_file, canonical_json_bytes(init_payload))

    principal_sha = hashlib.sha256(owner_principal_id.encode("utf-8")).hexdigest()
    return {
        "EVA_MCP_GATEWAY_URL": gateway_url,
        "EVA_MCP_GATEWAY_TOKEN_FILE": str(secrets_dir / "mcp-gateway-token"),
        "EVA_MCP_REGISTRATION_TOKEN_FILE": str(secrets_dir / "mcp-registration-token"),
        "EVA_MCP_GATEWAY_CATALOG_FILE": str(catalog_file),
        "EVA_MCP_GATEWAY_ALLOW_PLAIN_HTTP": "true",
        "EVA_MCP_GATEWAY_PRINCIPAL_SHA256_ALLOWLIST": principal_sha,
        "EVA_MCP_AUTONOMY_MANDATE_FILE": str(mandate_file),
        "EVA_INITIATIVE_MANDATE_FILE": str(init_mandate_file),
        "EVA_MCP_REGISTRATION_VISIBILITY": "private",
        "EVA_MCP_REGISTRATION_EXCLUSIVE_OWNER_GATEWAY": "true",
        "EVA_PROCEDURE_REFERENCES_ENABLED": "true",
    }
