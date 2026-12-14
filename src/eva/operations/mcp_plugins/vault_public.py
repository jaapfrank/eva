"""Owner-authorized public JSON reads with a fixed, credential-free endpoint."""
from __future__ import annotations

import http.client
import ipaddress
import json
import re
import socket
import ssl
from urllib.parse import urlencode, urlsplit

from eva.application.outcome_learning import negative_fields
from eva.operations.mcp_plugins.common import read_private_json, utc_now_iso, write_private_json


_PRIVATE = re.compile(
    r"password|passwd|secret|token|key|auth|signature|session|cookie|bearer|credential|"
    r"address|phone|email|username|userid|chatid|latitude|longitude|(?:^|_)(?:pin|lat|lon|lng|sig|pwd|url|uri|redirect|callback|webhook|user)(?:_|$)", re.I)
_FIELDS = re.compile(r"[A-Za-z][A-Za-z0-9_-]{0,39}")
_HOST = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,24}")
_MODE = "public_get"


def _endpoint(url):
    if not isinstance(url, str) or not re.fullmatch(r"https://[a-zA-Z0-9./:_-]{4,250}", url):
        raise ValueError
    parsed = urlsplit(url)
    host = parsed.hostname or ""
    if (not _HOST.fullmatch(host) or parsed.netloc.lower() not in {host, host + ":443"}
            or host.endswith((".localhost", ".local", ".internal", ".lan", ".home.arpa"))):
        raise ValueError
    path = parsed.path or "/"
    if "//" in path or any(part in {".", ".."} or len(part) > 32 or _PRIVATE.search(part)
                           or re.search(r"[0-9]{7}|[0-9a-fA-F]{16}", part)
                           for part in path.split("/")):
        raise ValueError
    return host, path


def _fields(names):
    return (isinstance(names, list) and len(names) <= 12
            and all(isinstance(k, str) and _FIELDS.fullmatch(k) and not _PRIVATE.search(k) for k in names)
            and len(set(names)) == len(names))


def _query(query):
    if not isinstance(query, dict) or not _fields(list(query)):
        raise ValueError
    for value in query.values():
        if isinstance(value, str) and re.fullmatch(r"[a-zA-Z][a-zA-Z0-9 _-]{0,23}", value) and not _PRIVATE.search(value) and not re.search(r"[0-9]{7}|[0-9a-fA-F]{16}", value):
            continue
        if not re.fullmatch(r"-?\d{1,5}(?:\.\d{1,4})?", str(value), re.ASCII):
            raise ValueError
    return sorted(query)


def _public_address(host):
    addresses = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP)
    if not addresses:
        raise ValueError
    for family, _, _, _, addr in addresses:
        ip = ipaddress.ip_address(addr[0])
        if (family not in {socket.AF_INET, socket.AF_INET6} or not ip.is_global
                or ip.is_multicast or ip.is_reserved or str(ip) == "168.63.129.16"
                or isinstance(ip, ipaddress.IPv6Address) and (
                    ip not in ipaddress.ip_network("2000::/3") or ip.sixtofour or ip.teredo)):
            raise ValueError
    return addresses[0][0], addresses[0][4]


class _PublicConnection(http.client.HTTPSConnection):
    def connect(self):
        # Connect to the checked sockaddr. Only SNI and certificate verification
        # use the hostname, so there is no second DNS lookup or proxy.
        family, address = _public_address(self.host)
        with socket.socket(family, socket.SOCK_STREAM) as raw:
            raw.settimeout(5)
            raw.connect(address)
            self.sock = ssl.create_default_context().wrap_socket(raw, server_hostname=self.host)


def _object(pairs):
    if len(dict(pairs)) != len(pairs) or any(_PRIVATE.search(k) for k, _ in pairs):
        raise ValueError
    return dict(pairs)


def _read(host, path, query, expected):
    connection = _PublicConnection(host, 443, timeout=5)
    try:
        connection.request("GET", path + ("?" + urlencode(query) if query else ""),
                           headers={"Accept": "application/json", "Connection": "close"})
        response = connection.getresponse()
        if response.status in (401, 403):
            raise PermissionError
        media = (response.getheader("Content-Type") or "").split(";")[0].strip().lower()
        if (response.status != 200 or not (media == "application/json" or media.endswith("+json"))
                or response.getheader("Content-Encoding") not in (None, "identity")):
            raise ValueError
        raw = response.read(32769)
        if len(raw) > 32768 or response.length not in (None, 0):
            raise ValueError
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=_object)
        if (not isinstance(data, dict) or negative_fields(data) or data.get("error") or data.get("errors")
                or data.get("ok", True) is not True or data.get("success", True) is not True
                or str(data.get("status", "")).lower() in {"error", "failed", "failure", "unauthorized"}
                or any(data.get(k) in (None, "", [], {}) for k in expected)):
            raise ValueError
        selected = {k: data[k] for k in expected}
        if len(json.dumps(selected, allow_nan=False)) > 24000:
            raise ValueError
        return selected
    finally:
        connection.close()


def _permitted(hub):
    try:
        hub.public_authorize(phase="execute", operation_kind="invoke")
    except Exception:
        return False
    mandate = read_private_json(hub.runtime_root / "private" / "mcp-owner-mandate.json", {})
    return (mandate.get("contract") == "OwnerConnectorMandate/v1"
            and mandate.get("enabled") is True and mandate.get("public_https") is True)


def public_service(hub, sid, operation, params):
    failure = {"ok": False, "status": "invalid_public_connection"}
    if not _permitted(hub):
        return {**failure, "status": "public_access_denied"}
    if operation == "list_public" and not params:
        # Keep discovery local. Do not migrate unrelated entries or open the vault.
        registered = read_private_json(hub.services_file, {}).get("services", {})
        items = []
        for key, cfg in registered.items():
            if not isinstance(cfg, dict) or cfg.get("auth_mode") != _MODE:
                continue
            try:
                _endpoint(cfg.get("base_url"))
            except ValueError:
                continue
            if (re.fullmatch(r"public_[a-z][a-z0-9_-]{1,54}", key) and cfg.get("expect_keys")
                    and _fields(cfg["expect_keys"]) and _fields(cfg.get("public_query_keys"))):
                items.append({"service_id": key, "verified": cfg.get("verified") is True,
                              "base_url": cfg["base_url"], "public_query_keys": cfg["public_query_keys"],
                              "expect_keys": cfg["expect_keys"]})
        return {"ok": True, "services": items[:32]} if _permitted(hub) else failure
    if not re.fullmatch(r"public_[a-z][a-z0-9_-]{1,54}", sid):
        return failure
    try:
        query = params.get("query", {})
        query_keys = _query(query)
        previous = hub._load_service_cfg(sid)
        pending = read_private_json(hub.pending_file, {})
        if (sid in hub.vault.list_metadata() or pending.get("service_id") == sid
                or previous is not None and previous.get("auth_mode") != _MODE):
            return {**failure, "status": "service_id_in_use"}
        if operation == "connect_public" and set(params) <= {"url", "query", "expect_keys"}:
            url, expected = params["url"], params["expect_keys"]
        elif operation == "request" and previous and set(params) <= {"query"}:
            url, expected = previous["base_url"], previous["expect_keys"]
        else:
            return failure
        host, path = _endpoint(url)
        if not expected or not _fields(expected):
            return failure
        binding = {"base_url": f"https://{host}{path}", "public_query_keys": query_keys, "expect_keys": expected}
        if previous and any(previous.get(k) != v for k, v in binding.items()):
            return {**failure, "status": "public_binding_changed"}
        data = _read(host, path, query, expected)
        with hub._lock:
            services = read_private_json(hub.services_file, {"services": {}})["services"]
            if (not _permitted(hub) or services.get(sid) != previous or sid in hub.vault.list_metadata()
                    or read_private_json(hub.pending_file, {}).get("service_id") == sid
                    or previous is None and sum(c.get("auth_mode") == _MODE for c in services.values()) >= 32):
                return failure
            if previous is None:
                services[sid] = {**binding, "service_id": sid, "title": sid, "service_kind": "rest_api",
                                 "auth_mode": _MODE, "verify_tls": True, "verified": True, "updated_at": utc_now_iso()}
                write_private_json(hub.services_file, {"services": services})
        return {"ok": True, "service_id": sid, "status": "verified", "http_status": 200,
                "data": data, "public_query_keys": query_keys, "expect_keys": expected}
    except PermissionError:
        return {**failure, "status": "needs_credentials",
                "message_nl": "Toegang geweigerd. Gebruik bij vereiste toegang het beveiligde koppelvak."}
    except (OSError, ValueError, TypeError, KeyError, RecursionError, http.client.HTTPException):
        return {**failure, "message_nl": "Geen geldige openbare JSON met de opgegeven velden ontvangen."}
