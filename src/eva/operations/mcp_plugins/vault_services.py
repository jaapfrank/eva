"""Vault service registry, connection cards and service execution."""

from __future__ import annotations

from collections.abc import Collection
import http.client
from pathlib import Path
import ssl
import threading
import time
from typing import Any
from urllib.parse import urljoin, urlsplit

from eva.operations.mcp_plugins.common import (
    SERVICE_ID_RE, detect_local_unifi_console, read_private_json, slugify_id, utc_now_iso, write_private_json,
)
from eva.operations.mcp_plugins.vault_public import public_service


class VaultServicesMixin:
    runtime_root: Path
    vault: Any
    services_file: Path
    pending_file: Path
    connection_goals_file: Path
    _lock: threading.Lock
    _exec_unifi_network: Any
    _exec_unifi_protect: Any
    _exec_calendar: Any
    _exec_email: Any
    _exec_rest_api: Any
    _call_loopback_module_action: Any
    _exec_home_assistant_direct: Any
    _exec_smb_service: Any
    _exec_ssh_service: Any

    def _sanitize_services_unlocked(self, services: dict[str, Any], *, preferred_sid: str = "",
                                    vault_keys: Collection[str] | None = None) -> tuple[dict[str, Any], bool]:
        changed = False
        cleaned: dict[str, dict[str, Any]] = {}
        for sid, cfg in services.items():
            if not isinstance(cfg, dict):
                changed = True
                continue
            item = dict(cfg)
            raw_u = str(item.get("base_url") or "").strip()
            low_u, cur_k = raw_u.lower(), str(item.get("service_kind") or "rest_api")
            if cur_k == "rest_api" and (low_u.startswith(("smb://", "cifs://")) or raw_u.startswith("\\\\")):
                item["service_kind"] = "smb"
                item["base_url"] = ("smb://" + raw_u.lstrip("\\").replace("\\", "/")) if raw_u.startswith("\\\\") else raw_u
                changed = True
            elif cur_k == "rest_api" and low_u.startswith(("ssh://", "sftp://")):
                item["service_kind"] = "ssh"
                changed = True
            cleaned[sid] = item
        by_ep: dict[tuple[str, str], list[str]] = {}
        for sid, item in cleaned.items():
            u_norm = str(item.get("base_url") or "").strip().lower().rstrip("/")
            if u_norm and item.get("auth_mode") != "public_get":
                by_ep.setdefault((str(item.get("service_kind") or ""), u_norm), []).append(sid)
        if vault_keys is None:
            try:
                vault_keys = set(self.vault.list_metadata())
            except Exception:
                vault_keys = set()
        for sids in by_ep.values():
            if len(sids) > 1:
                keeper = next((s for s in sids if s == preferred_sid), next((s for s in sids if cleaned[s].get("verified")), next((s for s in sids if s in vault_keys), sids[-1])))
                for s in sids:
                    if s != keeper and not cleaned[s].get("verified"):
                        cleaned.pop(s, None)
                        changed = True
        return cleaned, changed

    def list_services(self) -> list[dict[str, Any]]:
        with self._lock:
            raw = read_private_json(self.services_file, {"services": {}})
            vmeta = self.vault.list_metadata()
            services, migrated = self._sanitize_services_unlocked(
                dict(raw.get("services") or {}), vault_keys=vmeta.keys(),
            )
            if migrated:
                write_private_json(self.services_file, {"services": services})
        return [
            {
                "service_id": sid, "title": str(cfg.get("title") or sid), "service_kind": str(cfg.get("service_kind") or "rest_api"),
                "base_url": str(cfg.get("base_url") or ""), "auth_mode": str(cfg.get("auth_mode") or "api_key"),
                "smtp_url": str(cfg.get("smtp_url") or ""), "header_name": str(cfg.get("header_name") or ""),
                "verify_tls": bool(cfg.get("verify_tls", False)),
                "has_credential": bool(vmeta.get(sid)) or cfg.get("auth_mode") == "ics_url",
                "has_username": bool(vmeta.get(sid) and vmeta[sid].get("has_username")),
                "verified": bool(cfg.get("verified", False)), "last_summary": str(cfg.get("last_summary") or ""),
                "updated_at": str(cfg.get("updated_at") or ""),
                **({k: cfg.get(k, []) for k in ("public_query_keys", "expect_keys")}
                   if cfg.get("auth_mode") == "public_get" else {}),
            }
            for sid, cfg in sorted(services.items()) if isinstance(cfg, dict)
        ]

    def get_pending_connection(self) -> dict[str, Any] | None:
        data = read_private_json(self.pending_file, {})
        if not data or not data.get("service_id"):
            return None
        if not isinstance(data.get("expires_epoch"), int) or data["expires_epoch"] <= int(time.time()):
            self.clear_pending_connection()
            return None
        return {k: v for k, v in data.items() if k not in {"fill_token_sha256", "fill_attempts"}}

    def clear_pending_connection(self, service_id: str | None = None) -> None:
        if self.pending_file.is_file() and (not service_id or read_private_json(self.pending_file, {}).get("service_id") == service_id):
            self.pending_file.unlink(missing_ok=True)

    def consume_completed_connection_goal(self, service_id: str) -> str:
        sid = slugify_id(service_id)
        with self._lock:
            goals_map = dict(read_private_json(self.connection_goals_file, {"goals": {}}).get("goals") or {})
            rec = goals_map.get(sid)
            if not isinstance(rec, dict) or rec.get("status") != "waiting_credentials":
                return ""
            explicit = bool(rec.get("has_explicit_goal", False))
            goal_nl = str(rec.get("goal_nl") or "").strip() if explicit else ""
            rec["status"] = "completed"
            rec["updated_at"] = utc_now_iso()
            write_private_json(self.connection_goals_file, {"goals": goals_map})
        return goal_nl

    def list_connection_goals(self) -> list[dict[str, Any]]:
        goals = read_private_json(self.connection_goals_file, {"goals": {}}).get("goals") or {}
        out = [dict(v) for v in goals.values() if isinstance(v, dict) and v.get("service_id")]
        out.sort(key=lambda x: str(x.get("updated_at") or x.get("requested_at") or ""), reverse=True)
        return out[:16]

    def record_connection_request(self, args: dict[str, Any]) -> dict[str, Any]:
        sid = slugify_id(str(args.get("service_id") or "service"))
        kind = str(args.get("service_kind") or "rest_api")
        default_url = str(args.get("default_url") or "").strip()
        if default_url.lower().startswith(("smb://", "cifs://")) or default_url.startswith("\\\\"):
            kind = "smb"
        elif default_url.lower().startswith(("ssh://", "sftp://")):
            kind = "ssh"
        if not default_url and kind in {"unifi_network", "unifi_protect"}:
            default_url = detect_local_unifi_console()["url"]
        now_iso = utc_now_iso()
        prev_pend = read_private_json(self.pending_file, {})
        now_ep = int(time.time())
        req: dict[str, Any] = {
            "contract": "EvaPendingConnectionRequest/v1", "service_id": sid, "title": str(args.get("title") or sid)[:80],
            "service_kind": kind, "default_url": default_url[:260], "auth_mode": str(args.get("auth_mode") or "api_key"),
            "instructions_nl": str(args.get("instructions_nl") or "")[:400], "requested_at": now_iso, "expires_epoch": now_ep + 600,
        }
        if kind == "ha_config_flow":
            req.update({
                "ha_flow_id": str(args.get("ha_flow_id") or "")[:96], "ha_handler": str(args.get("ha_handler") or "")[:48],
                "button_only": bool(args.get("button_only", False)), "button_label_nl": str(args.get("button_label_nl") or "")[:96],
                "flow_fields": list(args.get("flow_fields") or [])[:14],
            })
        if isinstance(prev_pend, dict) and prev_pend.get("service_id") == sid and int(prev_pend.get("expires_epoch") or 0) > now_ep and prev_pend.get("fill_token_sha256"):
            req["fill_token_sha256"], req["fill_attempts"] = prev_pend["fill_token_sha256"], int(prev_pend.get("fill_attempts") or 0)
        write_private_json(self.pending_file, req)
        pub_req = {k: v for k, v in req.items() if k not in {"fill_token_sha256", "fill_attempts"}}
        with self._lock:
            goals_map = dict(read_private_json(self.connection_goals_file, {"goals": {}}).get("goals") or {})
            raw_pg = goals_map.get(sid)
            prev_g: dict[str, Any] = dict(raw_pg) if isinstance(raw_pg, dict) else {}
            goal_txt = str(args.get("doel_na_koppeling") or args.get("reason_nl") or args.get("why_nl") or args.get("goal_nl") or "").strip()[:360]
            has_exp = bool(goal_txt) or bool(prev_g.get("has_explicit_goal", False))
            goals_map[sid] = {
                "service_id": sid, "service_kind": kind, "title": req["title"], "default_url": req["default_url"],
                "goal_nl": goal_txt or str(prev_g.get("goal_nl") or f"{req['title']} — {req['instructions_nl']}")[:420],
                "has_explicit_goal": has_exp, "status": "waiting_credentials",
                "requested_at": str(prev_g.get("requested_at") or now_iso), "updated_at": now_iso,
            }
            write_private_json(self.connection_goals_file, {"goals": goals_map})
        return {"ok": True, "status": "connection_card_opened_on_stage", "note_nl": "Het beveiligde koppelvak staat nu op je actieve scherm open.", "request": pub_req}

    def save_and_verify_service(self, *, service_id: str, title: str, service_kind: str, base_url: str, auth_mode: str = "api_key", username: str = "", secret: str = "", smtp_url: str = "", header_name: str = "", verify_tls: bool = False, run_probe: bool = True) -> dict[str, Any]:
        sid = slugify_id(service_id)
        if not SERVICE_ID_RE.fullmatch(sid):
            raise ValueError("Ongeldig dienst-ID")
        clean_url = base_url.strip() or ("vault://local" if service_kind == "vault_only" else "")
        if not clean_url:
            raise ValueError("Vul het adres of de server-URL in")
        low_url = clean_url.lower()
        if low_url.startswith(("smb://", "cifs://")) or clean_url.startswith("\\\\") or service_kind == "samba":
            service_kind, clean_url = "smb", (("smb://" + clean_url.lstrip("\\").replace("\\", "/")) if clean_url.startswith("\\\\") else clean_url)
        elif low_url.startswith(("ssh://", "sftp://")) or service_kind == "sftp":
            service_kind = "ssh"
        if service_kind not in {"unifi_network", "unifi_protect", "calendar", "email", "smb", "ssh", "rest_api", "openai_realtime", "gemini_live", "vault_only"}:
            raise ValueError("Onbekend diensttype")
        if service_kind == "rest_api" and not low_url.startswith(("http://", "https://")):
            raise ValueError("Gebruik voor `rest_api` een `http://` of `https://` adres")
        if secret.strip():
            self.vault.store_secret(device_id=sid, secret_value=secret.strip(), credential_kind=auth_mode, username=username.strip(), require_tls=low_url.startswith(("https://", "imaps://")))
        elif auth_mode != "ics_url" and sid not in self.vault.list_metadata():
            raise ValueError("Vul de API-sleutel of het wachtwoord in")
        with self._lock:
            services = dict(read_private_json(self.services_file, {"services": {}}).get("services") or {})
            raw_ps = services.get(sid)
            prev: dict[str, Any] = dict(raw_ps) if isinstance(raw_ps, dict) else {}
            services[sid] = {
                "service_id": sid, "title": (title.strip() or prev.get("title") or sid)[:80], "service_kind": service_kind,
                "base_url": clean_url[:260], "auth_mode": auth_mode, "smtp_url": (smtp_url.strip() or prev.get("smtp_url") or "")[:260],
                "header_name": (header_name.strip() or prev.get("header_name") or "")[:64], "verify_tls": bool(verify_tls),
                "verified": bool(prev.get("verified", service_kind == "vault_only")), "last_summary": str(prev.get("last_summary") or ""), "updated_at": utc_now_iso(),
            }
            services, _ = self._sanitize_services_unlocked(services, preferred_sid=sid)
            write_private_json(self.services_file, {"services": services})
        summary_nl, probe_data = f"{title or sid} opgeslagen in versleutelde kluis.", {}
        if run_probe and service_kind not in {"openai_realtime", "gemini_live", "vault_only"}:
            op_map = {"unifi_network": "summary", "unifi_protect": "summary", "calendar": "upcoming", "email": "inbox_summary", "smb": "list", "ssh": "exec", "rest_api": "request"}
            p_args = {"method": "GET", "path": "/"} if service_kind == "rest_api" else ({"command": "uname -a"} if service_kind == "ssh" else {})
            res = self.execute_service(sid, op_map[service_kind], p_args)
            if not res.get("ok", False):
                raise ValueError(str(res.get("message_nl") or "Verbindingstest mislukt"))
            summary_nl, probe_data = str(res.get("summary_nl") or summary_nl), res
        self.clear_pending_connection(sid)
        return {"ok": True, "service_id": sid, "summary_nl": summary_nl, "probe": probe_data}

    def remove_service(self, service_id: str) -> dict[str, Any]:
        sid = slugify_id(service_id)
        self.vault.delete_secret(sid)
        with self._lock:
            services = dict(read_private_json(self.services_file, {"services": {}}).get("services") or {})
            services.pop(sid, None)
            write_private_json(self.services_file, {"services": services})
        self.clear_pending_connection(sid)
        return {"ok": True, "removed": sid}

    def _get_credentials(self, service_id: str) -> tuple[str, str]:
        return self.vault.use_secret_for_approved_device(device_id=service_id, is_device_approved=True, callback=lambda u, s: (u, s))

    def _load_service_cfg(self, service_id: str) -> dict[str, Any] | None:
        cfg = (read_private_json(self.services_file, {"services": {}}).get("services") or {}).get(service_id)
        return dict(cfg) if isinstance(cfg, dict) else None

    @staticmethod
    def _ssl_context(verify_tls: bool) -> ssl.SSLContext:
        ctx = ssl.create_default_context()
        if not verify_tls:
            ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE
        return ctx

    def _http_request(self, base_url: str, method: str, path: str, *, headers: dict[str, str] | None = None, body_bytes: bytes | None = None, verify_tls: bool = False, timeout: float = 8.0) -> tuple[int, dict[str, str], bytes]:
        target = path if path.startswith(("http://", "https://")) else urljoin(base_url.rstrip("/") + "/", path.lstrip("/"))
        parsed = urlsplit(target)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise ValueError("Ongeldig HTTP/HTTPS-doeladres")
        kw: dict[str, Any] = {"timeout": timeout, **({"context": self._ssl_context(verify_tls)} if parsed.scheme == "https" else {})}
        conn = (http.client.HTTPSConnection if parsed.scheme == "https" else http.client.HTTPConnection)(parsed.hostname, port=parsed.port, **kw)
        try:
            req_path = f"{parsed.path or '/'}?{parsed.query}" if parsed.query else (parsed.path or "/")
            conn.request(method.upper(), req_path, body=body_bytes, headers={"User-Agent": "Eva2-Universal-Connector/1.0", "Connection": "close", **(headers or {})})
            resp = conn.getresponse()
            return resp.status, {k.lower(): v for k, v in resp.getheaders()}, resp.read(5 * 1024 * 1024)
        finally:
            conn.close()

    def execute_service(self, service_id: str, operation: str, params: dict[str, Any]) -> dict[str, Any]:
        sid, op_low = slugify_id(service_id), str(operation or "").strip().lower()
        if (op_low in {"connect_public", "list_public", "repair_public"}
                or sid.startswith("public_") and (self._load_service_cfg(sid) or {}).get("auth_mode") == "public_get"):
            return public_service(self, service_id, op_low, params)
        if op_low in {"ha_discover", "discover_flows", "ontdek_apparaten", "ha_pair", "ha_flow_step", "koppel_apparaat", "pair_device"}:
            from eva.operations.ha_headless_pairing import HeadlessHaPairingService

            svc_ha = HeadlessHaPairingService(self.runtime_root, hub=self)
            if op_low in {"ha_discover", "discover_flows", "ontdek_apparaten"}:
                return svc_ha.discover_flows()
            raw_ui = params.get("user_input")
            return svc_ha.start_or_advance_pairing(
                str(params.get("target") or params.get("handler") or params.get("device") or ""),
                flow_id=str(params.get("flow_id") or ""),
                user_input=dict(raw_ui) if isinstance(raw_ui, dict) else None,
                goal_nl=str(params.get("goal_nl") or params.get("doel_na_koppeling") or ""),
            )
        if sid in {"eva_modules", "modules", "ha_hey_eva", "hey_eva", "spraak_module", "eva_appliance"}:
            eff = "connect_ha_hey_eva" if sid in {"ha_hey_eva", "hey_eva", "spraak_module"} and operation in {"summary", "connect", "link", ""} else operation
            return self._call_loopback_module_action(eff, params)
        if sid in {"home_assistant", "slim_huis", "ha"} and self._load_service_cfg(sid) is None:
            return self._exec_home_assistant_direct(operation, params)
        cfg = self._load_service_cfg(sid)
        if cfg is None:
            return {"ok": False, "status": "needs_credentials", "service_id": sid, "message_nl": f"Dienst '{sid}' ontbreekt in de kluis; roep `request_owner_connection` aan."}
        kind = str(cfg.get("service_kind") or "rest_api")
        if kind == "vault_only":
            has_cred = sid in self.vault.list_metadata()
            return {"ok": has_cred, "service_id": sid, "service_kind": "vault_only", "summary_nl": f"Kluisgeheim '{sid}' is veilig versleuteld beschikbaar voor Python-vaardigheden (`service_id='{sid}'`)."}
        try:
            dispatch = {"unifi_network": self._exec_unifi_network, "unifi_protect": self._exec_unifi_protect, "calendar": self._exec_calendar, "email": self._exec_email, "smb": self._exec_smb_service, "samba": self._exec_smb_service, "ssh": self._exec_ssh_service, "sftp": self._exec_ssh_service}
            res = dispatch[kind](sid, cfg, operation, params) if kind in dispatch else self._exec_rest_api(sid, cfg, params)
        except Exception as exc:
            return {"ok": False, "status": "error", "service_id": sid, "message_nl": f"Actie '{operation}' op '{sid}' mislukt: {exc}"}
        if isinstance(res, dict) and res.get("ok") is True:
            with self._lock:
                svcs = dict(read_private_json(self.services_file, {"services": {}}).get("services") or {})
                if sid in svcs and isinstance(svcs[sid], dict):
                    svcs[sid].update({"verified": True, "last_summary": str(res.get("summary_nl") or f"{kind} geslaagd")[:200], "updated_at": utc_now_iso()})
                    write_private_json(self.services_file, {"services": svcs})
        return res
