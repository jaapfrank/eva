"""Early, bounded reads from the owner’s existing vault bindings."""

from typing import Any

from eva.operations.mcp_plugins.common import SERVICE_ID_RE
from eva.operations.mcp_plugins.vault_connection import registry
from eva.operations.mcp_plugins.vault_services import VaultServicesMixin


def read_personal_source(hub: VaultServicesMixin, args: dict[str, Any]) -> dict[str, Any]:
    """Resolve a bounded read inside the existing owner-only gateway."""
    kind, sid, limit = args.get("kind"), args.get("service_id", ""), args.get("limit")
    folder = "sent" if kind == "latest_sent_email" else "inbox" if kind == "latest_received_email" else None
    if ((folder is None and kind not in ("email", "calendar")) or not isinstance(sid, str)
            or (folder is not None and limit != 1)
            or (sid and SERVICE_ID_RE.fullmatch(sid) is None)
            or type(limit) is not int or not 1 <= limit <= 8
            or not set(args) <= {"kind", "service_id", "limit"}):
        return {"ok": False, "status": "invalid_source_request"}
    try:
        with registry(hub) as registered:
            rows = dict(registered)
            credentials = hub.vault.list_metadata()
    except (OSError, TypeError, ValueError):
        return {"ok": False, "status": "source_unavailable"}
    if not isinstance(rows, dict):
        return {"ok": False, "status": "source_unavailable"}
    candidates = {
        source_id: config for source_id, config in rows.items()
        if isinstance(source_id, str) and SERVICE_ID_RE.fullmatch(source_id)
        and isinstance(config, dict) and config.get("service_kind") == ("email" if folder else kind)
        and (source_id in credentials or (kind == "calendar" and config.get("auth_mode") == "ics_url"))
        and (not sid or source_id == sid)
    }
    if len(candidates) > 1:
        return {"ok": False, "status": "choose_source", "choices": [
            {"service_id": key, "title": str(candidates[key].get("title") or key)[:80]}
            for key in sorted(candidates)[:8]
        ]}
    if not candidates:
        return {"ok": False, "status": "source_not_configured"}
    chosen, cfg = next(iter(candidates.items()))
    try:
        if folder:
            result = hub._exec_email(chosen, cfg, "read_latest", {"folder": folder})
            if result.get("folder") != folder or not (result.get("empty") or result.get("body_text")):
                return {"ok": False, "status": "source_unavailable"}
        elif kind == "email":
            result = hub._exec_email(chosen, cfg, "inbox_summary", {"limit": limit})
        else:
            result = hub._exec_calendar(chosen, cfg, "upcoming", {"days": 14})
            if isinstance(result.get("events"), list):
                events = result["events"]
                result.update(events=events[:limit], truncated=len(events) > limit)
    except Exception:
        return {"ok": False, "status": "source_unavailable"}
    if result.get("ok") is not True:
        return {"ok": False, "status": "source_unavailable"}
    return {**result, "service_id": chosen, "source_kind": kind}
