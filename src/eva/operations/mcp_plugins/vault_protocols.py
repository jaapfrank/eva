"""UniFi Network/Protect, CalDAV/ICS, IMAP/SMTP, REST API & loopback module drivers."""

from __future__ import annotations

import base64
from datetime import UTC, datetime, timedelta
import email
import http.client
import imaplib
import json
import os
from pathlib import Path
import re
import ssl
from typing import Any
from urllib.parse import quote, unquote, urljoin, urlsplit
from uuid import uuid4


from eva.operations.mcp_plugins.vault_imap import (
    _IMAP_MAX_BODY_CHARACTERS,
    _IMAP_MAX_MATCHES,
    _IMAP_MAX_MESSAGE_BYTES,
    _imap_search,
    _imap_search_terms,
    _mail_body_from_prefix,
    _mail_fetch_literal,
    _mail_header,
    _mail_uid,
)

def _sent_mailbox(client: imaplib.IMAP4_SSL) -> str:
    """Use only the server's unique SPECIAL-USE flag, never a translated guess."""
    status, rows = client.list()
    matches = []
    for row in rows or ():
        if not isinstance(row, bytes):
            continue
        parts = re.fullmatch(
            rb'\(([^()]*)\) (?:NIL|"(?:[^"\\\r\n]|\\.)*") ("(?:[^"\\\r\n]|\\["\\])*"|[^\s(){}"\\]+)',
            row, re.IGNORECASE,
        )
        if parts and b"\\sent" in parts[1].lower().split() and b"\\noselect" not in parts[1].lower().split():
            if not all(32 <= c < 127 for c in parts[2]):
                raise ValueError("Ongeldige map voor verzonden e-mail.")
            matches.append(parts[2].decode("ascii"))
    if status != "OK" or len(matches) != 1:
        raise ValueError("Geen unieke map met verzonden e-mail gevonden.")
    return matches[0]


class VaultProtocolsMixin:
    runtime_root: Path
    vault: Any
    _get_credentials: Any
    _http_request: Any

    def _unifi_headers(self, cfg: dict[str, Any], user: str, secret: str) -> dict[str, str]:
        if str(cfg.get("auth_mode") or "api_key") == "api_key" or not user:
            return {"X-API-KEY": secret, "Accept": "application/json"}
        body = json.dumps({"username": user, "password": secret, "rememberMe": False}).encode("utf-8")
        for lp in ("/api/auth/login", "/api/login"):
            st, hdrs, _ = self._http_request(str(cfg["base_url"]).rstrip("/"), "POST", lp, headers={"Content-Type": "application/json", "Accept": "application/json"}, body_bytes=body, verify_tls=bool(cfg.get("verify_tls", False)))
            if st in {200, 204}:
                cookie = hdrs.get("set-cookie", "").split(";", 1)[0]
                csrf = hdrs.get("x-csrf-token") or hdrs.get("x-updated-csrf-token")
                return {"Accept": "application/json", **({"Cookie": cookie} if cookie else {}), **({"X-CSRF-Token": csrf} if csrf else {})}
        raise ValueError("Inloggen op UniFi Console geweigerd")

    def _exec_unifi_network(self, sid: str, cfg: dict[str, Any], op: str, params: dict[str, Any]) -> dict[str, Any]:
        hdrs = self._unifi_headers(cfg, *self._get_credentials(sid))
        base_url, vtls = str(cfg["base_url"]).rstrip("/"), bool(cfg.get("verify_tls", False))
        if op == "request":
            body = params.get("body")
            b_raw = json.dumps(body).encode("utf-8") if body is not None else None
            st, _, raw = self._http_request(base_url, str(params.get("method") or "GET"), str(params.get("path") or "/proxy/network/api/s/default/stat/health"), headers={**hdrs, **({"Content-Type": "application/json"} if b_raw else {})}, body_bytes=b_raw, verify_tls=vtls)
            return {"ok": st < 400, "http_status": st, "data": json.loads(raw.decode("utf-8", errors="replace")) if raw else {}}
        ep = "sta" if op == "clients" else ("device" if op == "devices" else "health")
        for p in (f"/proxy/network/api/s/default/stat/{ep}", f"/api/s/default/stat/{ep}"):
            st, _, raw = self._http_request(base_url, "GET", p, headers=hdrs, verify_tls=vtls)
            if st == 200 and raw:
                rows = (json.loads(raw.decode("utf-8", errors="replace")) or {}).get("data") or []
                return {"ok": True, "count": len(rows), "items": rows[:40], "summary_nl": f"UniFi Netwerk ({op}): {len(rows)} items."}
        raise ValueError(f"UniFi Network gaf geen geldige respons op {base_url}")

    def _exec_unifi_protect(self, sid: str, cfg: dict[str, Any], op: str, params: dict[str, Any]) -> dict[str, Any]:
        hdrs = self._unifi_headers(cfg, *self._get_credentials(sid))
        base_url, vtls = str(cfg["base_url"]).rstrip("/"), bool(cfg.get("verify_tls", False))
        path = str(params.get("path") or "/proxy/protect/integration/v1/cameras") if op == "request" else ("/proxy/protect/api/events?limit=15&orderDirection=DESC" if op == "events" else "/proxy/protect/integration/v1/cameras")
        st, _, raw = self._http_request(base_url, str(params.get("method") or "GET") if op == "request" else "GET", path, headers=hdrs, verify_tls=vtls)
        if st != 200 and op != "request":
            st, _, raw = self._http_request(base_url, "GET", "/proxy/protect/api/bootstrap", headers=hdrs, verify_tls=vtls)
        if st >= 400:
            raise ValueError(f"UniFi Protect HTTP {st}")
        parsed = json.loads(raw.decode("utf-8", errors="replace")) if raw else {}
        cams = parsed.get("cameras") if isinstance(parsed, dict) else (parsed if isinstance(parsed, list) else [])
        return {"ok": True, "cameras": (cams or [])[:32], "data": parsed if op in {"request", "events"} else {}, "summary_nl": f"UniFi Protect verbonden op {base_url}."}

    def _exec_calendar(self, sid: str, cfg: dict[str, Any], op: str, params: dict[str, Any]) -> dict[str, Any]:
        base_url = str(cfg["base_url"]).strip()
        base_url = ("https://" + base_url[9:]) if base_url.startswith("webcal://") else base_url
        auth_mode, vtls, hdrs = str(cfg.get("auth_mode") or "basic_auth"), bool(cfg.get("verify_tls", True)), {}
        if auth_mode != "ics_url" and sid in self.vault.list_metadata():
            u, s = self._get_credentials(sid)
            hdrs["Authorization"] = f"Bearer {s}" if (auth_mode == "bearer_token" or not u) else f"Basic {base64.b64encode(f'{u}:{s}'.encode()).decode('ascii')}"
        if op == "create_event":
            if auth_mode == "ics_url":
                return {"ok": False, "message_nl": "Alleen-lezen ICS-link ondersteunt geen schrijfacties; gebruik CalDAV."}
            uid, stamp = f"eva-{uuid4()}@local", datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
            s_iso = re.sub(r"[-:]", "", str(params.get("start_iso") or "")).split(".")[0]
            e_iso = re.sub(r"[-:]", "", str(params.get("end_iso") or s_iso)).split(".")[0] or s_iso
            summary = re.sub(r"[\r\n]+", " ", str(params.get("summary") or "Afspraak")).strip()[:140]
            loc = re.sub(r"[\r\n]+", " ", str(params.get("location") or "")).strip()[:160]
            loc_line = f"LOCATION:{loc}\r\n" if loc else ""
            ics = f"BEGIN:VCALENDAR\r\nVERSION:2.0\r\nBEGIN:VEVENT\r\nUID:{uid}\r\nDTSTAMP:{stamp}\r\nDTSTART:{s_iso}\r\nDTEND:{e_iso}\r\nSUMMARY:{summary}\r\n{loc_line}END:VEVENT\r\nEND:VCALENDAR\r\n".encode("utf-8")
            put_u = base_url.rstrip("/") + f"/{quote(uid)}.ics"
            st, _, _ = self._http_request(put_u, "PUT", put_u, headers={**hdrs, "Content-Type": "text/calendar; charset=utf-8"}, body_bytes=ics, verify_tls=vtls)
            if st not in {200, 201, 204}:
                raise ValueError(f"CalDAV HTTP {st}")
            return {"ok": True, "uid": uid, "summary_nl": f"Afspraak '{summary}' toegevoegd."}
        days = 1 if op == "today" else int(params.get("days") or 14)
        from eva.operations.mcp_plugins.vault_calendar_read import read_vault_calendar

        return read_vault_calendar(self._http_request, url=base_url, ics_feed=auth_mode == "ics_url",
                                   headers=hdrs, verify_tls=vtls, now=datetime.now(UTC), days=max(1, min(days, 90)))

    def _exec_email(self, sid: str, cfg: dict[str, Any], op: str, params: dict[str, Any]) -> dict[str, Any]:
        if op == "send_email":
            return {"ok": False, "status": "approval_required",
                    "message_nl": "Gebruik prepare_eva_email en bevestig het concept in de Eva-cockpit. Persoonlijke SMTP verzendt hier nooit."}
        latest = op == "read_latest"
        if latest and (set(params) != {"folder"} or params["folder"] not in ("sent", "inbox")):
            raise ValueError("Kies expliciet de map sent of inbox.")
        if not latest and "folder" in params:
            raise ValueError("Gebruik read_latest om een map te kiezen.")
        if op not in {"inbox_summary", "search", "read_message", "read_latest"}:
            raise ValueError("Onbekende e-mailactie; gebruik inbox_summary, search of read_message.")
        criteria = _imap_search_terms(params.get("query")) if op == "search" else ()
        limit = params.get("limit", _IMAP_MAX_MATCHES) if op in {"inbox_summary", "search"} else _IMAP_MAX_MATCHES
        if type(limit) is not int or not 1 <= limit <= _IMAP_MAX_MATCHES:
            raise ValueError(f"Vraag 1 tot en met {_IMAP_MAX_MATCHES} berichten op.")
        uid, expected_validity = "", ""
        if op == "read_message":
            if set(params) != {"uid", "uidvalidity"}:
                raise ValueError("Gebruik de exacte uid en uidvalidity uit inbox_summary of search.")
            uid = _mail_uid(params["uid"])
            expected_validity = _mail_uid(params["uidvalidity"])
        user, secret = self._get_credentials(sid)
        p_imap = urlsplit(cfg["base_url"] if "://" in str(cfg["base_url"]) else f"imaps://{cfg['base_url']}")
        host, port = p_imap.hostname or "", p_imap.port or 993
        tls = {"ssl_context": ssl.create_default_context()} if cfg.get("verify_tls") is True else {}
        with imaplib.IMAP4_SSL(host, port, timeout=9.0, **tls) as cl:
            cl.login(user, secret)
            folder = _sent_mailbox(cl) if latest and params["folder"] == "sent" else "INBOX"
            status, _ = cl.select(folder, readonly=True)
            if status != "OK":
                raise ValueError("Het gekozen postvak kan niet worden geopend.")
            _, validity_rows = cl.response("UIDVALIDITY")
            validity = _mail_uid(validity_rows[0] if validity_rows else None)
            if latest:
                # Bind the newest UID and its body to this one read-only selection.
                ids = _imap_search(cl, "ALL")
                if not ids:
                    return {"ok": True, "folder": params["folder"], "empty": True}
                uid = max(ids, key=int)
            if latest or op == "read_message":
                if not latest and validity != expected_validity:
                    raise ValueError("Het postvak is gewijzigd; zoek dit bericht eerst opnieuw op.")
                status, rows = cl.uid("fetch", uid, f"(UID RFC822.SIZE BODY.PEEK[]<0.{_IMAP_MAX_MESSAGE_BYTES}>)")
                if status != "OK":
                    raise ValueError("Het bericht kon niet worden opgehaald.")
                metadata, raw = _mail_fetch_literal(rows, uid)
                size = re.search(rb"\bRFC822\.SIZE ([0-9]+)\b", metadata, re.IGNORECASE)
                if size is None or not raw or len(raw) > _IMAP_MAX_MESSAGE_BYTES or len(raw) > int(size[1]):
                    raise ValueError("De mailbox gaf geen geldige berichttekst terug.")
                message, body = _mail_body_from_prefix(raw)
                body_limit = 12_000 if latest else _IMAP_MAX_BODY_CHARACTERS
                return {
                    "ok": True,
                    **({} if latest else {"uid": uid, "uidvalidity": validity}),
                    **({"folder": params["folder"], "to": _mail_header(message.get("To"), 160),
                        "date": _mail_header(message.get("Date"), 80)} if latest else {}),
                    "from": _mail_header(message.get("From"), 120),
                    "subject": _mail_header(message.get("Subject"), 160),
                    "body_text": body[:body_limit],
                    "body_truncated": len(raw) < int(size[1]) or len(body) > body_limit,
                    "summary_nl": "Berichttekst opgehaald.",
                }

            unseen = _imap_search(cl, "UNSEEN")
            uids = (_imap_search(cl, *criteria) if op == "search"
                    else _imap_search(cl, "ALL"))
            msgs: list[dict[str, Any]] = []
            unread = set(unseen)
            recent_uids = list(reversed(uids[-limit:]))
            if recent_uids:
                status, rows = cl.uid("fetch", ",".join(recent_uids), "(UID BODY.PEEK[HEADER.FIELDS (FROM SUBJECT DATE)])")
                if status != "OK":
                    raise ValueError("De berichtkoppen konden niet worden opgehaald.")
                # Server response order need not match the requested UID order.
                for msg_uid in recent_uids:
                    _, raw = _mail_fetch_literal(rows, msg_uid)
                    message = email.message_from_bytes(raw)
                    msgs.append({"uid": msg_uid, "uidvalidity": validity, "unread": msg_uid in unread,
                                 "from": _mail_header(message.get("From"), 120),
                                 "subject": _mail_header(message.get("Subject"), 160)})
            result = {"ok": True, "unread_count": len(unseen), "recent_messages": msgs,
                      "summary_nl": f"E-mail ({len(unseen)} ongelezen)."}
            if op == "search":
                result["matches_truncated"] = len(uids) > limit
            return result

    def _exec_rest_api(self, sid: str, cfg: dict[str, Any], params: dict[str, Any], *,
                       credentials: tuple[str, str] | None = None) -> dict[str, Any]:
        base_url, auth_mode, vtls = str(cfg["base_url"]).rstrip("/"), str(cfg.get("auth_mode") or "api_key"), bool(cfg.get("verify_tls", False))
        method, path = str(params.get("method") or "GET").upper(), str(params.get("path") or "/")
        # A login card names the complete protected GET, including its path.
        # Both "/" and the documented endpoint path mean that exact reading.
        if (method == "GET" and cfg.get("login_proof") and
                path.rstrip("/") in {"", urlsplit(base_url).path}):
            path = str(cfg["base_url"])
        target = path if path.startswith(("http://", "https://")) else urljoin(base_url + "/", path.lstrip("/"))
        base, requested = urlsplit(base_url), urlsplit(target)
        if (auth_mode == "public_get" or requested.scheme != base.scheme or requested.netloc != base.netloc
                or requested.username is not None or not (requested.path + "/").startswith(base.path + "/")
                or ".." in unquote(requested.path).split("/") or "\\" in unquote(requested.path)):
            raise PermissionError("Pad buiten goedgekeurd basisadres")
        hdrs: dict[str, str] = {"Accept": "application/json"}
        if credentials is not None or sid in self.vault.list_metadata():
            u, s = credentials if credentials is not None else self._get_credentials(sid)
            ch = str(cfg.get("header_name") or "").strip()
            hdrs[ch or ("X-API-Key" if auth_mode == "api_key" else "Authorization")] = s if (ch or auth_mode == "api_key") else (f"Basic {base64.b64encode(f'{u}:{s}'.encode()).decode('ascii')}" if auth_mode == "basic_auth" and u else f"Bearer {s}")
        b_raw = json.dumps(params["body"]).encode("utf-8") if params.get("body") is not None else None
        st, _, raw = self._http_request(base_url, method, path, headers={**hdrs, **({"Content-Type": "application/json"} if b_raw else {})}, body_bytes=b_raw, verify_tls=vtls)
        txt = raw.decode("utf-8", errors="replace")[:32_000]
        try:
            data: Any = json.loads(txt) if txt else {}
        except ValueError:
            data = {"raw_text": txt[:8000]}
        return {"ok": st < 400, "http_status": st, "data": data, "summary_nl": f"Verbonden met {cfg.get('title') or sid} (HTTP {st})."}

    def _call_loopback_module_action(self, operation: str, params: dict[str, Any]) -> dict[str, Any]:
        gw_tok = self.runtime_root / "secrets" / "mcp-gateway-token"
        if not gw_tok.is_file():
            return {"ok": False, "message_nl": "Interne module-autorisatie nog niet klaar."}
        parsed = urlsplit(os.environ.get("EVA_APPLIANCE_WIZARD_URL", "http://127.0.0.1:8765").rstrip("/"))
        conn = http.client.HTTPConnection(parsed.hostname or "127.0.0.1", parsed.port or 8765, timeout=25.0)
        try:
            conn.request("POST", "/internal/v1/appliance/loopback/module-action", body=json.dumps({"operation": operation, **params}).encode("utf-8"), headers={"Authorization": f"Bearer {gw_tok.read_text(encoding='utf-8').strip()}", "Content-Type": "application/json"})
            resp = conn.getresponse()
            data = json.loads(resp.read(262_144).decode("utf-8", errors="replace") or "{}")
            return data if isinstance(data, dict) else {"ok": resp.status < 400}
        except Exception as exc:
            return {"ok": False, "message_nl": f"Module-actie '{operation}' mislukt: {exc}"}
        finally:
            conn.close()
