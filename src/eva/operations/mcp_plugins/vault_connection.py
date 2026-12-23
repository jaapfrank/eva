"""Atomic connection card issuance and credential-bound service verification."""

from __future__ import annotations

import json
import secrets
from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime
from types import SimpleNamespace
from urllib.parse import urlsplit

from eva.operations.mcp_plugins import vault_recovery
from eva.operations.mcp_plugins.common import (
    atomic_write_private_blob,
    private_file_lock,
    read_private_json,
    utc_now_iso,
    write_private_json,
)
from eva.operations.mcp_plugins.login_proof import (
    _digest,
    _metadata,
    active_request,
    authorize_save,
    credential_version,
    service_version,
)
from eva.operations.mcp_plugins.vault_protocols import VaultProtocolsMixin


def transaction(hub):
    return private_file_lock(hub.pending_file.with_name("connection-transaction"))


@contextmanager
def registry(hub):
    # Writers, including public connections, share the same lock. Never let
    # a late ordinary read restore a proof discarded by a newer save.
    with hub._lock, private_file_lock(hub.services_file):
        data = _metadata(hub.services_file, optional=True)
        if data is None:
            data = {"services": {}}
        services = data.get("services")
        if not isinstance(services, dict):
            raise TypeError("Het dienstenregister is onleesbaar.")
        previous = deepcopy(services)
        vault_recovery.recover(hub.services_file, services)
        yield services
        if previous != services:
            raw = json.dumps(data, ensure_ascii=False, sort_keys=True, allow_nan=False).encode()
            atomic_write_private_blob(hub.services_file, raw)
        vault_recovery.checkpoint(hub.services_file, previous, services)


def publish(hub, req, args):
    sid = req["service_id"]
    with transaction(hub):
        now = utc_now_iso()
        epoch = int(datetime.fromisoformat(now).timestamp())
        req.update(request_id=secrets.token_hex(16), requested_at=now, expires_epoch=epoch + 600)
        pending = read_private_json(hub.pending_file, {})
        goals = read_private_json(hub.connection_goals_file, {}).get("goals", {})
        # Only a follow-up step of the *same* HA configuration flow can
        # continue a button/2FA form. A fresh login always starts clean.
        same_flow = (
            req["service_kind"] == "ha_config_flow"
            and req.get("ha_flow_id")
            and req["ha_flow_id"] == pending.get("ha_flow_id")
            and pending.get("service_id") == sid
            and pending.get("expires_epoch", 0) > epoch
        )
        previous = goals.get(sid, {}) if same_flow else {}
        goal = str(
            args.get("doel_na_koppeling")
            or args.get("reason_nl")
            or args.get("why_nl")
            or args.get("goal_nl")
            or ""
        ).strip()[:360]
        goals[sid] = {
            "service_id": sid,
            "service_kind": req["service_kind"],
            "title": req["title"],
            "default_url": req["default_url"],
            "request_id": req["request_id"],
            "request_sha256": _digest(req),
            "goal_nl": goal
            or str(previous.get("goal_nl") or f"{req['title']} — {req['instructions_nl']}")[:420],
            "has_explicit_goal": bool(goal or previous.get("has_explicit_goal")),
            "status": "waiting_credentials",
            "requested_at": now,
            "updated_at": now,
        }
        card = dict(req)
        if same_flow and pending.get("fill_token_sha256"):
            card.update(
                fill_token_sha256=pending["fill_token_sha256"], fill_attempts=pending.get("fill_attempts", 0)
            )
        write_private_json(hub.connection_goals_file, {"goals": goals})
        write_private_json(hub.pending_file, card)
    return {
        "ok": True,
        "status": "connection_card_opened_on_stage",
        "note_nl": "Het beveiligde koppelvak staat nu op je actieve scherm open.",
        "request": req,
    }


def _confirmed(hub, record, probe):
    if probe.get("ok") is not True:
        return False
    kind = record["service_kind"]
    if kind == "email":
        return isinstance(probe.get("recent_messages"), list) and type(probe.get("unread_count")) is int
    if kind == "calendar":
        return isinstance(probe.get("events"), list)
    if kind in {"unifi_network", "unifi_protect"}:
        return isinstance(probe.get("items" if kind == "unifi_network" else "cameras"), list)
    data = probe.get("data")
    status = probe.get("http_status")
    if type(status) is not int or not 200 <= status < 300 or not isinstance(data, (dict, list)):
        return False
    if isinstance(data, dict) and (
        "raw_text" in data
        or data.get("error")
        or data.get("errors")
        or data.get("isError")
        or data.get("ok", True) is not True
        or data.get("success", True) is not True
        or str(data.get("status", "")).lower() in {"error", "failed", "unauthorized", "forbidden", "401", "403"}
    ):
        return False
    # A public HTTP 200 would accept any credential. Compare with the
    # identical GET, omitting all authentication and following no redirects.
    anonymous, _, _ = hub._http_request(
        record["base_url"], "GET", record["base_url"], headers={"Accept": "application/json"}, verify_tls=True
    )
    return anonymous in {401, 403}


_OPERATIONS = {
    "unifi_network": "summary",
    "unifi_protect": "summary",
    "calendar": "upcoming",
    "email": "inbox_summary",
    "smb": "list",
    "ssh": "exec",
    "rest_api": "request",
}


class _Candidate(VaultProtocolsMixin):
    """Use the existing wire drivers on this one submission, before committing any credential."""

    def __init__(self, hub, record, username, secret):
        sid = record["service_id"]
        origin = urlsplit(record["base_url"]).netloc
        self.vault = SimpleNamespace(list_metadata=lambda: {sid: True})

        def credentials(service_id):
            if service_id != sid:
                raise ValueError
            return username, secret

        def request(url, method, path, **options):
            target = urlsplit(url)
            if target.netloc != origin or target.scheme != "https" or options.get("verify_tls") is not True:
                raise ValueError
            if path != record["base_url"] and path != url and (urlsplit(path).netloc or urlsplit(path).scheme):
                raise ValueError
            status, headers, raw = hub._http_request(url, method, path, **options)
            if 300 <= status < 400:
                raise ValueError
            if (
                record["service_kind"] in {"unifi_network", "unifi_protect"}
                and status == 200
                and method == "GET"
            ):
                blob = json.loads(raw)
                key = "data" if record["service_kind"] == "unifi_network" else "cameras"
                if not (
                    isinstance(blob, list)
                    and key == "cameras"
                    or isinstance(blob, dict)
                    and isinstance(blob.get(key), list)
                    and not blob.get("error")
                ):
                    raise ValueError
            return status, headers, raw

        self._get_credentials = credentials
        self._http_request = request

    def probe(self, record):
        kind, sid = record["service_kind"], record["service_id"]
        operation = _OPERATIONS[kind]
        if kind == "rest_api":
            return self._exec_rest_api(sid, record, {"method": "GET", "path": record["base_url"]})
        drivers = {
            "email": self._exec_email,
            "calendar": self._exec_calendar,
            "unifi_network": self._exec_unifi_network,
            "unifi_protect": self._exec_unifi_protect,
        }
        return drivers[kind](sid, record, operation, {})


def _existing_slot(hub, sid):
    index = _metadata(hub.vault.vault_file, optional=True)
    if index is None:
        return None
    if index.get("contract") != "EvaPreLlmVault/v1" or not isinstance(index.get("entries"), dict):
        raise ValueError("De kluisindex is onleesbaar.")
    sealed = index["entries"].get(sid)
    return _digest(sealed) if sealed is not None else None


def save(hub, record, *, username, secret, run_probe, request_id):
    sid = record["service_id"]
    result = {}
    with private_file_lock(hub.services_file.with_name(f"login-{sid}")):
        pin = None
        old_slot = None
        if request_id is not None:
            if (
                not secret
                or run_probe is not True
                or len(username) > 128
                or len(secret) > 4096
                or any(ch in secret or ch in username for ch in ("\r", "\n", "\x00"))
            ):
                raise ValueError("Controleer de inloggegevens en voer de verbindingstest uit.")
            with transaction(hub):
                pin = authorize_save(hub.services_file, request_id, record, bool(username))
                old_slot = _existing_slot(hub, sid)
            # Never hold the card lock during network I/O. A new card supersedes
            # this attempt even when the network response arrives afterwards.
            try:
                result = _Candidate(hub, record, username, secret).probe(record)
                confirmed = _confirmed(hub, record, result)
            except Exception:  # noqa: BLE001 - drivers may include sensitive upstream details
                confirmed = False
            if not confirmed:
                raise ValueError("De dienst heeft de aanmelding niet bevestigd.")

        with transaction(hub):
            pending = read_private_json(hub.pending_file, {})
            with registry(hub) as services:
                previous = services.get(sid) or {}
                if pin:
                    active_request(hub.services_file, pin)
                    if old_slot != _existing_slot(hub, sid) or previous.get("auth_mode") == "public_get":
                        raise ValueError("De dienst is tijdens het aanmelden gewijzigd.")
                else:
                    for key in ("header_name", "smtp_url"):
                        record[key] = record[key] or previous.get(key) or ""
                record["title"] = record["title"] or previous.get("title") or sid
                if secret:
                    hub.vault.store_secret(
                        device_id=sid,
                        secret_value=secret,
                        credential_kind=record["auth_mode"],
                        username=username,
                        require_tls=record["base_url"].lower().startswith(("https://", "imaps://")),
                    )
                elif record["auth_mode"] != "ics_url" and sid not in hub.vault.list_metadata():
                    raise ValueError("Vul de API-sleutel of het wachtwoord in")
                stamp = utc_now_iso()
                record["updated_at"] = stamp
                if pin:
                    credential = credential_version(hub.services_file, pin, record, stamp)
                    if credential == old_slot:
                        raise ValueError("Nieuwe kluisversie ontbreekt.")
                    record["verified"] = True
                    record["login_proof"] = {
                        **pin,
                        "verified_at": stamp,
                        "credential_sha256": credential,
                        "service_sha256": service_version(record),
                    }
                services[sid] = record
                cleaned, _ = hub._sanitize_services_unlocked(services, preferred_sid=sid)
                services.clear()
                services.update(cleaned)

            if pin:
                hub.pending_file.unlink(missing_ok=True)

        if not pin:
            if run_probe and record["service_kind"] not in {"openai_realtime", "gemini_live", "vault_only"}:
                kind = record["service_kind"]
                result = hub._probe_service(sid, kind, _OPERATIONS[kind])
            with transaction(hub):
                if pending.get("service_id") == sid and read_private_json(hub.pending_file, {}) == pending:
                    hub.pending_file.unlink(missing_ok=True)

    summary = str(result.get("summary_nl") or f"{record['title']} opgeslagen in versleutelde kluis.")
    return {"ok": True, "service_id": sid, "summary_nl": summary, "probe": result}
