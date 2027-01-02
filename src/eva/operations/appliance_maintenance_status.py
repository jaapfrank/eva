"""Bounded host-local probe of authoritative Core task activity."""

from datetime import datetime
import hashlib
import hmac
from http.client import HTTPConnection, HTTPException
import json
from pathlib import Path
import time
from urllib.parse import urlsplit

from eva.contracts.appliance_maintenance_status import (
    CORE_MAINTENANCE_STATUS_METHOD,
    CORE_MAINTENANCE_STATUS_PATH,
)
from eva.contracts.dashboard_access_token import validate_dashboard_access_token


def core_maintenance_active(core_base_url: str, token_path: Path) -> bool:
    """An unavailable Core must not prevent use of the existing recovery path."""
    result = local_work_read(core_base_url, token_path, CORE_MAINTENANCE_STATUS_METHOD,
                             CORE_MAINTENANCE_STATUS_PATH, limit=64)
    return isinstance(result, dict) and set(result) == {"active"} and result["active"] is True


def local_work_read(core_base_url: str, token_path: Path, method: str, path: str,
                    *, payload: dict | None = None, limit: int) -> dict | None:
    """Share the host-only work proof and bounded response between read-only probes."""
    try:
        core = urlsplit(core_base_url)
        if (
            core.scheme != "http"
            or core.hostname not in {"127.0.0.1", "::1"}
            or core.username is not None
            or core.password is not None
            or core.path not in {"", "/"}
            or core.query
            or core.fragment
        ):
            return None
        with token_path.open("rb") as token_file:
            raw_token = token_file.read(1026)
        if len(raw_token) == 1026:
            return None
        token = validate_dashboard_access_token(raw_token.decode("utf-8").strip())
        proof = hmac.new(
            token.encode("utf-8"),
            f"eva-local-work-route-v1\n{method}\n{path}".encode(),
            hashlib.sha256,
        ).hexdigest()
        conn = HTTPConnection(core.hostname, port=core.port or 80, timeout=1.5)
        try:
            conn.request(
                method, path, body=json.dumps(payload).encode() if payload is not None else None,
                headers={"Authorization": f"Bearer {token}", "X-Eva-Local-Work-Proof": proof,
                         "Content-Type": "application/json"},
            )
            response = conn.getresponse()
            if response.status != 200:
                return None
            body = response.read(limit + 1)
            if len(body) > limit:
                return None
            result = json.loads(body)
            return result if isinstance(result, dict) else None
        finally:
            conn.close()
    except TimeoutError:
        if path == "/internal/v1/dashboard/work/spoken":
            try:
                print("eva_spoken_work status=timeout", flush=True)
            except (OSError, ValueError):
                pass
        return None
    except (HTTPException, OSError, ValueError):
        return None


def legacy_maintenance_active(tl_path: Path) -> bool:
    """Preserve existing bounded deferral for transitional Stage tasks."""
    try:
        if not tl_path.is_file() or tl_path.is_symlink():
            return False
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
                return True
    except Exception:
        pass
    return False
