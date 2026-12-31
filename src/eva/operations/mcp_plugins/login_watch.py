"""Read one login-bound source. The scheduler checks the owner's LoginProof before and after."""

from __future__ import annotations

import imaplib
import json
import os
import re
import ssl
import stat
from concurrent.futures import Future
from contextlib import contextmanager
from pathlib import Path
from threading import BoundedSemaphore, Thread
from urllib.parse import urlsplit

from eva.application.task_runtime import engine
from eva.application.home_proprioception import PreLlmCredentialVault
from eva.application.outcome_learning import negative_fields
from eva.contracts.canonical_json import canonical_sha256
from eva.operations.mcp_plugins import UniversalIntegrationHub
from eva.operations.mcp_plugins.common import canonical_safe_value
from eva.operations.mcp_plugins.login_proof import _AUTH, _check_pin, _digest, _metadata, _unique, service_version
from eva.operations.mcp_plugins.vault_imap import _IMAP_MAX_MATCHES, _imap_search, _mail_uid

_SLOTS = BoundedSemaphore(2)
_TIMEOUT = 6.0
_ROOTS = {
    "rest_api": ("data",),
    "calendar": ("events",),
    "email": ("recent_messages", "unread_count"),
    "unifi_network": ("items", "count"),
    "unifi_protect": ("cameras",),
}

_LIMITS = {"recent_messages": _IMAP_MAX_MATCHES, "events": 30, "items": 40, "cameras": 32}
_FIELDS = {
    "recent_messages": {"uid", "uidvalidity"},
    "events": {"uid", "summary", "location", "start", "start_iso", "end_iso", "date",
               "start_time", "end_time", "all_day"},
}


def validate_selection(kind: str, auth_mode: str, pointer: str) -> None:
    """Reject impossible watch requests at scheduling time, without reading any files."""
    if (not isinstance(kind, str) or kind not in _ROOTS or not isinstance(auth_mode, str)
            or auth_mode not in _AUTH[kind] or (kind.startswith("unifi_") and auth_mode != "api_key")
            or not isinstance(pointer, str) or len(pointer) > 256):
        raise ValueError("Unsupported login watch")
    fields = _ROOTS[kind]
    field, *path = engine().verification_tokens(pointer or "/" + fields[0])
    if field not in fields or any(t.isdigit() and not t.isascii() for t in path):
        raise ValueError("Unsupported login field")
    if not path or field == "data":
        return
    if (field not in _LIMITS or not re.fullmatch(r"0|[1-9][0-9]*", path[0])
            or int(path[0]) >= _LIMITS[field]):
        raise ValueError("Unsupported login index")
    if field in _FIELDS and len(path) > 1 and (len(path) != 2 or path[1] not in _FIELDS[field]):
        raise ValueError("Unsupported login item")


class _ExistingVault(PreLlmCredentialVault):
    """Reuse the vault's authenticated decryption without creating, fixing or migrating files."""

    def __init__(self, directory, sid, expected):
        super().__init__(directory)
        self.sid = sid
        self.expected = expected

    def list_metadata(self):
        # The generic REST/calendar drivers also accept anonymous reads. A
        # missing/rotated credential must never downgrade an authenticated watch.
        entries = super().list_metadata()
        if self.sid not in entries:
            raise ValueError
        return entries

    @contextmanager
    def _locked(self):
        import fcntl

        fd = os.open(self.lock_file, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise ValueError
            fcntl.flock(stream, fcntl.LOCK_SH | fcntl.LOCK_NB)
            yield

    def _read_unlocked(self):
        data = _metadata(self.vault_file)
        if data is None or data["contract"] != "EvaPreLlmVault/v1":
            raise ValueError
        entry = data["entries"][self.sid]
        if _digest(entry) != self.expected:
            raise ValueError
        return {"entries": {self.sid: entry}}

    def _load_or_create_master_key(self):
        fd = os.open(self.key_file, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            mode = os.fstat(stream.fileno()).st_mode
            if not stat.S_ISREG(mode) or mode & 0o077:
                raise ValueError
            key = stream.read(33)
        if len(key) != 32:
            raise ValueError
        return key


def _failed(data):
    return isinstance(data, dict) and (
        negative_fields(data) or "raw_text" in data or data.get("complete") is False
        or any(data.get(k) for k in ("error", "errors", "truncated", "partial", "has_more", "nextCursor"))
        or str(data.get("status", "")).lower() in {"unauthorized", "forbidden", "partial", "truncated", "401", "403"}
    )


def _invalid_constant(_):
    raise ValueError


class _Reader(UniversalIntegrationHub):
    def __init__(self, directory, sid, cfg):
        # The full hub constructor creates unrelated writable resources.
        self.vault = _ExistingVault(directory, sid, cfg["login_proof"]["credential_sha256"])
        self.kind = cfg["service_kind"]

    def _http_request(self, base_url, method, path, **kwargs):
        if method != "GET" and not (self.kind == "calendar" and method == "REPORT"):
            raise ValueError
        kwargs.update(verify_tls=True, timeout=4.0)
        response = super()._http_request(base_url, method, path, **kwargs)
        status, _, raw = response
        if self.kind == "calendar":
            return response  # The calendar reader checks 200/207 and ICS/DAV structure.
        if status != 200 or not raw or len(raw) >= 5 * 1024 * 1024:
            raise ValueError
        if self.kind == "rest_api" and len(raw) > 32_000:
            raise ValueError
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique, parse_constant=_invalid_constant)
        if _failed(data):
            raise ValueError
        if self.kind == "unifi_network":
            if not isinstance(data.get("data"), list) or data.get("meta", {}).get("rc", "ok") != "ok":
                raise ValueError
        elif self.kind == "unifi_protect":
            cameras = data.get("cameras") if isinstance(data, dict) else data
            if not isinstance(cameras, list) or len(cameras) > 32:
                raise ValueError
        return response

    def _inbox(self, sid, url, field):
        # Only UIDs, no message bodies or even headers. Explicitly verify the
        # server certificate, which IMAP4_SSL's default context does not require.
        user, secret = self._get_credentials(sid)
        with imaplib.IMAP4_SSL(url.hostname, url.port or 993, timeout=4.0,
                               ssl_context=ssl.create_default_context()) as client:
            client.login(user, secret)
            if client.select("INBOX", readonly=True)[0] != "OK":
                raise ValueError
            if field == "unread_count":
                return {field: len(_imap_search(client, "UNSEEN"))}
            _, validity = client.response("UIDVALIDITY")
            version = _mail_uid(validity[0])
            latest = sorted(_imap_search(client, "ALL"), key=int, reverse=True)[:_IMAP_MAX_MATCHES]
            return {field: [{"uid": uid, "uidvalidity": version} for uid in latest]}

    def read(self, sid, cfg, field):
        mode = cfg["auth_mode"]
        if self.kind == "email":
            return self._inbox(sid, urlsplit(cfg["base_url"]), field)
        if self.kind == "rest_api" and mode in {"basic_auth", "api_key", "bearer_token"}:
            header = cfg.get("header_name")
            if header and (not re.fullmatch(r"[a-zA-Z0-9_-]+", header)
                           or header.lower() in {"host", "connection", "content-length", "transfer-encoding"}):
                raise ValueError
            result = self._exec_rest_api(sid, cfg, {"method": "GET", "path": "/"})
            if (result["http_status"] != 200 or not isinstance(result["data"], (dict, list))
                    or _failed(result["data"])):
                raise ValueError
        elif self.kind == "calendar" and mode in {"basic_auth", "bearer_token"}:
            result = self._exec_calendar(sid, cfg, "upcoming", {"days": 14})
        elif self.kind == "unifi_network" and mode == "api_key":
            result = self._exec_unifi_network(sid, cfg, "summary", {})
            if field == "items" and result["count"] != len(result["items"]):
                raise ValueError
        elif self.kind == "unifi_protect" and mode == "api_key":
            result = self._exec_unifi_protect(sid, cfg, "summary", {})
        else:
            raise ValueError
        if result.get("ok") is not True or _failed(result):
            raise ValueError
        return {field: result[field]}


class LoginWatch:
    """Fixed reads only. Empty pointers select the first documented field for the service kind."""

    def __init__(self, services_file: Path):
        self.services = Path(services_file)

    def _record(self, sid, pin):
        pending = _metadata(self.services.parent / "pending-connection.json", optional=True)
        if pending and str(pending.get("service_id", sid)).lower() == sid:
            raise ValueError
        cfg = (_metadata(self.services) or {})["services"][sid]
        if (cfg["service_id"] != sid or cfg.get("verified") is not True
                or any(cfg["login_proof"][k] != v for k, v in pin.items())
                or service_version(cfg) != cfg["login_proof"]["service_sha256"]):
            raise ValueError
        # Normal concurrent reads may update these bookkeeping fields.
        return {key: value for key, value in cfg.items() if key not in {"last_summary", "updated_at"}}

    def _sample(self, sid, pointer, pin):
        _check_pin(pin)
        if pin["service_id"] != sid:
            raise ValueError
        cfg = self._record(sid, pin)
        kind = cfg["service_kind"]
        validate_selection(kind, cfg["auth_mode"], pointer)
        selector = pointer or "/" + _ROOTS[kind][0]
        field = engine().verification_tokens(selector)[0]
        data = _Reader(self.services.parent, sid, cfg).read(sid, cfg, field)
        if self._record(sid, pin) != cfg:
            raise ValueError
        json.dumps(data, allow_nan=False)
        value = engine().verification_value(canonical_safe_value(data), selector)
        if value is None:
            raise ValueError
        return canonical_sha256(value)

    def observe(self, service_id: str, pointer: str, *, pin: dict) -> str:
        # Keep a stuck network/resolver from blocking other scheduled work.
        result: Future[str | None] = Future()

        def run():
            try:
                result.set_result(self._sample(service_id, pointer, pin))
            except Exception:  # noqa: BLE001 - never expose driver or credential details
                result.set_result(None)
            finally:
                _SLOTS.release()

        if _SLOTS.acquire(blocking=False):
            try:
                Thread(target=run, daemon=True, name="eva-login-watch").start()
            except RuntimeError:
                _SLOTS.release()
            else:
                try:
                    digest = result.result(_TIMEOUT)
                except TimeoutError:
                    digest = None
                if digest is not None:
                    return digest
        raise ValueError("Login watch unavailable")
