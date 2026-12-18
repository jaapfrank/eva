"""Recover verified TLS routes under the registry lock, never from model-supplied goals."""

from __future__ import annotations

import json
import stat

from eva.operations.mcp_plugins.common import SERVICE_ID_RE, atomic_write_private_blob
from eva.operations.mcp_plugins.login_proof import _digest, _metadata, service_version

_ERRORS = (KeyError, TypeError, ValueError, OSError, RecursionError, OverflowError)
_FIELDS = {"service_id", "title", "service_kind", "auth_mode", "base_url", "header_name",
           "verify_tls", "verified", "updated_at", "smtp_url"}


def _binding(sid, record, entries):
    # A timestamp is insufficient when a password is rotated within the same second.
    slot = entries[sid]
    if (not SERVICE_ID_RE.fullmatch(sid) or record["service_id"] != sid
            or not isinstance(slot, dict) or slot.get("credential_kind") != record["auth_mode"]
            or slot.get("require_tls") is not True or not slot.get("ciphertext_b64")
            or record.get("verified") is not True):
        raise ValueError
    route = {key: value for key, value in record.items() if key in _FIELDS}
    # Reuse the normal TLS & service allowlist. Never restore a work approval,
    # message summary or additional outbound SMTP destination.
    route.update(smtp_url="", last_summary="")
    return {"route": route, "digest": _digest([service_version(route), slot])}


def _read(path):
    backup = path.with_name("vault-verified-routes.json")
    if backup.exists() or backup.is_symlink():
        mode = backup.lstat().st_mode
        if not stat.S_ISREG(mode) or mode & 0o077:
            raise ValueError
    saved = _metadata(backup, optional=True) or {}
    vault = _metadata(path.with_name("credential-vault.enc.json"))
    if not vault or vault.get("contract") != "EvaPreLlmVault/v1" or not isinstance(vault.get("entries"), dict):
        raise ValueError
    return backup, saved, vault["entries"]


def recover(path, services):
    """Only insert absent bindings. A live or deliberately changed entry always wins."""
    try:
        _, saved, entries = _read(path)
        pending = _metadata(path.with_name("pending-connection.json"), optional=True) or {}
    except _ERRORS:
        return
    for sid, item in saved.items():
        if sid in services or sid == pending.get("service_id"):
            continue
        try:
            if _binding(sid, item["route"], entries) == item:
                services[sid] = item["route"]
        except _ERRORS:
            continue


def checkpoint(path, before, services):
    """An unavailable recovery file must never break an existing working connection."""
    try:
        backup, saved, entries = _read(path)
        keep = {sid: value for sid, value in saved.items()
                if sid in entries and (sid in services or sid not in before)}
        for sid, record in services.items():
            try:
                entry = _binding(sid, record, entries)
                # Never rebind an old route to credentials changed outside this save.
                if before.get(sid) != record or sid not in saved:
                    keep[sid] = entry
            except _ERRORS:
                keep.pop(sid, None)
        if keep != saved:
            atomic_write_private_blob(backup, json.dumps(keep, sort_keys=True, allow_nan=False).encode())
    except _ERRORS:
        return
