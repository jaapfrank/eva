"""Local authenticated MCP Gateway, Pre-LLM Vault Service Executor & Self-Building Capability Host.

Provides Eva's foreground and background conversation runtimes with sealed, owner-authorized
universal tools (`EvaMcpGatewayProvider/v4` + ContextForge registration routes) so Eva can:
1. Discover LAN devices & vaulted integrations (`discover_network_and_vault`) without exposing secrets.
2. Conjure a tailored encrypted credential/connection card on the 3D Stage (`request_owner_connection`).
3. Connect to & operate UniFi Network, UniFi Protect, Calendar (CalDAV/ICS), Email (IMAP/SMTP),
   and any REST/JSON service (`use_vault_service`) with secrets injected inside the vault boundary.
4. Write, AST-verify, sandbox-test, persist, and run her own reusable Python capabilities
   (`build_and_run_capability`) whenever a requested capability does not exist yet.
"""

from __future__ import annotations

import ast
import base64
from datetime import UTC, datetime, timedelta
import email
from email.header import decode_header
from email.message import EmailMessage
import hashlib
import html
from html.parser import HTMLParser
import hmac
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import imaplib
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import select
import smtplib
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Mapping
from urllib.parse import quote, urljoin, urlsplit
from uuid import uuid4
import xml.etree.ElementTree as ET

from eva.adapters.connectors.mcp_gateway import mcp_gateway_catalog_binding
from eva.adapters.connectors.mcp_registration import canonical_mcp_endpoint
from eva.application.home_proprioception import (
    HomeProprioceptionManager,
    PreLlmCredentialVault,
    is_safe_lan_ipv4,
)
from eva.contracts.canonical_json import canonical_json_bytes, canonical_sha256
from eva.operations.aide2_engine import Aide2SelfEvolutionEngine
from eva.operations.github_issue_bridge import GitHubIssueBridge
from eva.operations.hermes_working_memory import HermesWorkingMemoryStore
from eva.operations.installer_identity_storage import atomic_write_private
from eva.operations.wall_dashboard import WallDashboardStore

_SERVICE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{2,63}$")
_CAPABILITY_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{2,63}$")

_SAFE_SKILL_IMPORTS = frozenset(
    {
        "json",
        "math",
        "re",
        "base64",
        "binascii",
        "hashlib",
        "hmac",
        "datetime",
        "csv",
        "io",
        "statistics",
        "struct",
        "decimal",
        "collections",
        "itertools",
        "urllib.parse",
        "xml.etree.ElementTree",
        "zipfile",
        "zlib",
    }
)
_FORBIDDEN_SKILL_NAMES = frozenset(
    {
        "eval",
        "exec",
        "compile",
        "open",
        "__import__",
        "input",
        "breakpoint",
        "globals",
        "locals",
        "vars",
        "dir",
        "getattr",
        "setattr",
        "delattr",
        "hasattr",
        "memoryview",
        "type",
        "object",
        "super",
        "classmethod",
        "staticmethod",
        "property",
    }
)
_FORBIDDEN_SKILL_ATTRS = frozenset(
    {
        "format",
        "format_map",
        "gi_frame",
        "gi_code",
        "cr_frame",
        "cr_code",
        "ag_frame",
        "ag_code",
        "tb_frame",
        "tb_next",
        "f_globals",
        "f_locals",
        "f_back",
        "f_builtins",
        "f_code",
        "subclasses",
        "mro",
        "os",
        "sys",
        "builtins",
    }
)


def _utc_now_iso() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _canonical_safe_value(val: Any) -> Any:
    """Recursively convert floats to exact ints or decimal strings so Eva's canonical_sha256 ledger accepts every output."""
    if isinstance(val, bool) or val is None or isinstance(val, (int, str)):
        return val
    if isinstance(val, float):
        if not (val == val and val not in (float("inf"), float("-inf"))):
            return "0"
        if val.is_integer() and -9_007_199_254_740_991 <= int(val) <= 9_007_199_254_740_991:
            return int(val)
        return format(round(val, 6), "g")
    if isinstance(val, dict):
        return {str(k): _canonical_safe_value(v) for k, v in val.items()}
    if isinstance(val, (list, tuple)):
        return [_canonical_safe_value(x) for x in val]
    return str(val)


def _slugify_id(raw: str, *, fallback: str = "service_custom") -> str:
    cleaned = re.sub(r"[^a-z0-9_-]+", "_", (raw or "").strip().lower()).strip("_-")
    if len(cleaned) < 3:
        cleaned = f"{cleaned}_{fallback}" if cleaned else fallback
    return cleaned[:63]


def _ensure_private_dir(path: Path) -> Path:
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        if path.stat().st_mode & 0o077:
            os.chmod(path, 0o700)
    except OSError:
        pass
    return path


def _read_private_json(path: Path, default: dict[str, Any]) -> dict[str, Any]:
    if not path.is_file() or path.is_symlink():
        return dict(default)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else dict(default)
    except (OSError, ValueError):
        return dict(default)


def _atomic_write_private_blob(path: Path, raw: bytes) -> None:
    """Atomically write an owner-only (`0600`) runtime file without the 64 KiB identity-pack cap."""
    if path.is_symlink():
        raise PermissionError(f"Refusing to write symlink: {path}")
    parent = _ensure_private_dir(path.parent)
    fd, tmp_str = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(parent))
    tmp_path = Path(tmp_str)
    try:
        try:
            os.chmod(tmp_path, 0o600)
        except OSError:
            pass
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


def _write_private_json(path: Path, payload: dict[str, Any]) -> None:
    encoded = (
        json.dumps(payload, indent=2, ensure_ascii=False, sort_keys=True, allow_nan=False) + "\n"
    ).encode("utf-8")
    _atomic_write_private_blob(path, encoded)


def detect_local_unifi_console() -> dict[str, Any]:
    """Quickly check common gateway IPs for a UniFi OS / Network / Protect console."""
    candidates: list[str] = []
    for probe_target in ("10.0.20.1", "192.168.1.1", "192.168.0.1", "10.0.0.1"):
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
                sock.connect((probe_target, 80))
                local_ip = sock.getsockname()[0]
                gw = ".".join(local_ip.split(".")[:3] + ["1"])
                if is_safe_lan_ipv4(gw) and gw not in candidates:
                    candidates.append(gw)
        except OSError:
            continue
    for extra in ("10.0.20.1", "192.168.1.1"):
        if extra not in candidates:
            candidates.append(extra)

    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    for ip in candidates[:4]:
        for port in (443, 8443):
            conn = http.client.HTTPSConnection(ip, port, timeout=0.65, context=ctx)
            try:
                conn.request("GET", "/", headers={"User-Agent": "Eva2-Discovery/1.0", "Connection": "close"})
                resp = conn.getresponse()
                body = resp.read(4096).decode("utf-8", errors="ignore").lower()
                hdrs = json.dumps(dict(resp.getheaders())).lower()
                if "unifi" in body or "unifi" in hdrs or "ubnt" in body or "ubnt" in hdrs:
                    url = f"https://{ip}" if port == 443 else f"https://{ip}:{port}"
                    return {"reachable": True, "ip": ip, "port": port, "url": url}
            except Exception:
                pass
            finally:
                conn.close()
    return {"reachable": False, "ip": "", "port": 443, "url": "https://192.168.1.1"}


def validate_capability_python_ast(source_code: str) -> ast.Module:
    """Validate custom Python capability code before isolated execution."""
    if not isinstance(source_code, str) or not source_code.strip():
        raise ValueError("Python-code voor vaardigheid mag niet leeg zijn")
    if len(source_code) > 32_768:
        raise ValueError("Python-code voor vaardigheid is te groot (max 32 KB)")
    tree = ast.parse(source_code, filename="<eva_capability>")
    has_entry = False
    disallowed = (
        ast.AsyncFunctionDef,
        ast.Await,
        ast.AsyncFor,
        ast.AsyncWith,
        ast.ClassDef,
        ast.Global,
        ast.Nonlocal,
        ast.Yield,
        ast.YieldFrom,
        ast.GeneratorExp,
    )
    for node in ast.walk(tree):
        if isinstance(node, disallowed):
            raise ValueError(f"Niet-toegestane constructie in vaardigheid: {type(node).__name__}")
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name not in _SAFE_SKILL_IMPORTS:
                    raise ValueError(f"Import '{alias.name}' is niet toegestaan in sandbox")
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if node.level != 0 or mod not in _SAFE_SKILL_IMPORTS:
                raise ValueError(f"From-import '{mod}' is niet toegestaan in sandbox")
            for alias in node.names:
                if alias.name == "*" or alias.name.startswith("_") or alias.name in _FORBIDDEN_SKILL_ATTRS:
                    raise ValueError(f"Symbool '{alias.name}' is niet toegestaan")
        elif isinstance(node, ast.Name):
            if node.id in _FORBIDDEN_SKILL_NAMES or node.id.startswith("__"):
                raise ValueError(f"Verboden identifier '{node.id}'")
        elif isinstance(node, ast.Attribute):
            if node.attr.startswith("_") or node.attr in _FORBIDDEN_SKILL_ATTRS:
                raise ValueError(f"Verboden attribuut '{node.attr}'")
        elif isinstance(node, ast.FunctionDef):
            if node.decorator_list:
                raise ValueError("Decorators zijn niet toegestaan in sandbox")
            if node.name == "run_capability":
                has_entry = True
    if not has_entry:
        raise ValueError("Definieer `def run_capability(ctx, params):` die een JSON-dict teruggeeft")
    return tree


_ISOLATED_CAPABILITY_RUNNER = """
import base64
import binascii
import collections
import csv
import datetime
import decimal
import hashlib
import html
from html.parser import HTMLParser
import hmac
import io
import itertools
import json
import math
import re
import statistics
import struct
import sys
import types
import urllib.parse
import xml.etree.ElementTree as ET
import zipfile
import zlib

try:
    import resource
    resource.setrlimit(resource.RLIMIT_CPU, (4, 4))
    resource.setrlimit(resource.RLIMIT_FSIZE, (0, 0))
    resource.setrlimit(resource.RLIMIT_AS, (268435456, 268435456))
except Exception:
    pass

_stdin = sys.stdin
_stdout = sys.stdout
_init = json.loads(_stdin.readline(131072))
_source = _init["source_code"]
_params = _init.get("params") or {}

_SAFE_MODULES = {
    "json": types.SimpleNamespace(loads=json.loads, dumps=json.dumps),
    "math": types.SimpleNamespace(
        sqrt=math.sqrt, fabs=math.fabs, floor=math.floor, ceil=math.ceil,
        log=math.log, exp=math.exp, sin=math.sin, cos=math.cos, isfinite=math.isfinite,
    ),
    "re": types.SimpleNamespace(search=re.search, match=re.match, sub=re.sub, findall=re.findall, split=re.split),
    "base64": types.SimpleNamespace(b64encode=base64.b64encode, b64decode=base64.b64decode),
    "hashlib": types.SimpleNamespace(sha256=hashlib.sha256),
    "hmac": types.SimpleNamespace(compare_digest=hmac.compare_digest, new=hmac.new),
    "datetime": types.SimpleNamespace(datetime=datetime.datetime, timedelta=datetime.timedelta, timezone=datetime.timezone),
    "urllib.parse": types.SimpleNamespace(urlencode=urllib.parse.urlencode, quote=urllib.parse.quote, urlsplit=urllib.parse.urlsplit),
    "xml.etree.ElementTree": types.SimpleNamespace(fromstring=ET.fromstring, tostring=ET.tostring, Element=ET.Element),
    "csv": types.SimpleNamespace(reader=csv.reader, DictReader=csv.DictReader),
    "statistics": types.SimpleNamespace(
        mean=statistics.mean, median=statistics.median, stdev=statistics.stdev, fmean=statistics.fmean
    ),
    "decimal": types.SimpleNamespace(Decimal=decimal.Decimal, ROUND_HALF_UP=decimal.ROUND_HALF_UP),
    "collections": types.SimpleNamespace(Counter=collections.Counter, defaultdict=collections.defaultdict),
    "itertools": types.SimpleNamespace(
        islice=itertools.islice, chain=itertools.chain, groupby=itertools.groupby, product=itertools.product
    ),
    "struct": types.SimpleNamespace(pack=struct.pack, unpack=struct.unpack, calcsize=struct.calcsize),
    "zlib": types.SimpleNamespace(compress=zlib.compress, decompress=zlib.decompress, crc32=zlib.crc32),
    "binascii": types.SimpleNamespace(hexlify=binascii.hexlify, unhexlify=binascii.unhexlify, crc32=binascii.crc32),
    "io": types.SimpleNamespace(BytesIO=io.BytesIO, StringIO=io.StringIO),
    "zipfile": types.SimpleNamespace(ZipFile=zipfile.ZipFile, ZIP_DEFLATED=zipfile.ZIP_DEFLATED),
}

def _safe_import(name, globals_=None, locals_=None, fromlist=(), level=0):
    if level != 0 or name not in _SAFE_MODULES:
        raise ImportError(f"Blocked import: {name}")
    mod = _SAFE_MODULES[name]
    if name == "urllib.parse" and not fromlist:
        return types.SimpleNamespace(parse=mod)
    if name == "xml.etree.ElementTree" and not fromlist:
        return types.SimpleNamespace(etree=types.SimpleNamespace(ElementTree=mod))
    return mod

class _CapabilityContext:
    def __init__(self):
        self._calls = 0

    def _rpc(self, payload):
        self._calls += 1
        if self._calls > 10:
            raise RuntimeError("Maximaal 10 verzoeken per uitvoering toegestaan")
        _stdout.write(json.dumps(payload, allow_nan=False) + "\\n")
        _stdout.flush()
        line = _stdin.readline(524288)
        if not line:
            raise RuntimeError("Hostkanaal gesloten")
        msg = json.loads(line)
        if "error" in msg:
            raise RuntimeError(str(msg["error"]))
        return msg.get("data")

    def http_json(self, method, path, body=None, headers=None):
        return self._rpc({
            "rpc": "http_json",
            "method": str(method or "GET"),
            "path": str(path or "/"),
            "body": body,
            "headers": headers or {},
        })

    def get_state(self):
        return self._rpc({"rpc": "get_state"}) or {}

    def set_state(self, data):
        if not isinstance(data, dict):
            raise ValueError("State moet een dict zijn")
        return self._rpc({"rpc": "set_state", "data": data})

_safe_builtins = {
    "abs": abs, "all": all, "any": any, "bool": bool, "bytes": bytes, "bytearray": bytearray,
    "chr": chr, "dict": dict, "enumerate": enumerate, "Exception": Exception, "float": float,
    "hex": hex, "int": int, "isinstance": isinstance, "len": len, "list": list,
    "max": max, "min": min, "ord": ord, "range": range, "reversed": reversed, "round": round,
    "RuntimeError": RuntimeError, "set": set, "sorted": sorted,
    "str": str, "sum": sum, "tuple": tuple, "ValueError": ValueError,
    "zip": zip, "__import__": _safe_import,
}
_ns = {"__builtins__": _safe_builtins}
exec(compile(_source, "<eva_capability>", "exec"), _ns, _ns)
_fn = _ns.get("run_capability")
if not callable(_fn):
    raise RuntimeError("`run_capability(ctx, params)` ontbreekt")
_out = _fn(_CapabilityContext(), _params)
if not isinstance(_out, dict):
    raise ValueError("`run_capability` moet een JSON-dict teruggeven")
_stdout.write(json.dumps({"rpc": "result", "data": _out}, allow_nan=False) + "\\n")
_stdout.flush()
"""


# ---------------------------------------------------------------------------
# Built-in Universal Tool Definitions & Sealed Catalog Builder
# ---------------------------------------------------------------------------

BUILTIN_TOOL_DEFINITIONS: tuple[dict[str, Any], ...] = (
    {
        "name": "discover_network_and_vault",
        "operation_kind": "read",
        "description": (
            "Bekijk alle op het lokale thuisnetwerk ontdekte apparaten (zoals UniFi Gateway/Protect, "
            "Home Assistant, Hue, Sonos, camera's), alle gekoppelde diensten in Eva's versleutelde kluis "
            "(zonder geheime sleutels in beeld) én alle eigen Python-vaardigheden die Eva al heeft gebouwd. "
            "Roep deze tool ALTIJD eerst aan wanneer de gebruiker vraagt om verbinding te maken met een "
            "systeem (zoals UniFi, UniFi Protect, agenda, e-mail of slimme apparaten) of vraagt wat er al gekoppeld is."
        ),
        "completion_guidance": (
            "Vat helder samen wat er al gekoppeld of op het netwerk gevonden is. Vraag nooit wachtwoorden of "
            "API-sleutels in de chat; gebruik `request_owner_connection` om het beveiligde koppelvak te openen."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "scan_lan": {
                    "type": "boolean",
                    "description": "Zet op true om direct een snelle lokale netwerkscan uit te voeren.",
                }
            },
            "required": ["scan_lan"],
            "additionalProperties": False,
        },
    },
    {
        "name": "request_owner_connection",
        "operation_kind": "invoke",
        "description": (
            "Open direct een beveiligd, versleuteld koppelvak op Eva's 3D-scherm wanneer de eigenaar "
            "verbinding wil maken met een dienst waarvan het adres, wachtwoord of API-token nog ontbreekt "
            "in de kluis — zoals UniFi Netwerk (`unifi_network`), UniFi Protect (`unifi_protect`), "
            "Agenda/CalDAV/ICS (`calendar`), E-mail IMAP/SMTP (`email`), Home Assistant (`home_assistant`) "
            "of elke willekeurige andere API/dienst (`rest_api`). Zo hoeft de eigenaar nooit een geheim in de chat te typen."
        ),
        "completion_guidance": (
            "Vertel enthousiast en concreet dat je het beveiligde koppelvak nu rechts op het scherm hebt geopend "
            "en wat de eigenaar daar kan invullen om direct te verbinden."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "service_id": {
                    "type": "string",
                    "minLength": 3,
                    "maxLength": 63,
                    "description": "Korte ID met kleine letters, bijv. 'unifi_network', 'unifi_protect', 'agenda', 'email' of 'zonnepanelen'.",
                },
                "title": {
                    "type": "string",
                    "minLength": 2,
                    "maxLength": 80,
                    "description": "Duidelijke Nederlandse titel voor op de koppelkaart.",
                },
                "service_kind": {
                    "type": "string",
                    "enum": [
                        "unifi_network",
                        "unifi_protect",
                        "calendar",
                        "email",
                        "home_assistant",
                        "smb",
                        "ssh",
                        "rest_api",
                    ],
                },
                "default_url": {
                    "type": "string",
                    "maxLength": 260,
                    "description": "Vooringevuld adres (bijv. 'https://10.0.20.1', 'smb://homeassistant.local/config', 'ssh://192.168.1.10', 'imaps://imap.gmail.com:993').",
                },
                "auth_mode": {
                    "type": "string",
                    "enum": ["api_key", "basic_auth", "bearer_token", "imap_password", "ics_url"],
                },
                "instructions_nl": {
                    "type": "string",
                    "minLength": 5,
                    "maxLength": 400,
                    "description": "Korte Nederlandse uitleg waar de eigenaar de API-sleutel of inloggegevens vindt.",
                },
            },
            "required": [
                "service_id",
                "title",
                "service_kind",
                "default_url",
                "auth_mode",
                "instructions_nl",
            ],
            "additionalProperties": False,
        },
    },
    {
        "name": "use_vault_service",
        "operation_kind": "invoke",
        "description": (
            "Voer een geverifieerde actie of uitlezing uit op een gekoppelde dienst in Eva's versleutelde kluis "
            "(geheimen worden binnen de kluisgrens toegevoegd en komen nooit in de chat): "
            "- `home_assistant`: `operation='request'` (`params_json='{\"method\":\"GET\"|\"POST\"|\"DELETE\",\"path\":\"/api/...\",\"body\":{...}}'`) "
            "  én `operation='ws_rpc'` (`params_json='{\"messages\":[{\"type\":\"assist_pipeline/pipeline/list\"}]}'`) om zelf volledige Assist-pijplijnen, "
            "  automatiseringen, scènes, satelliet-selectoren en hardwarestatussen te bouwen of uit te lezen! "
            "- `eva_modules`: `operation='status'|'enable_module'|'disable_module'|'connect_ha_hey_eva'|'modify_eva_setting'` "
            "- `unifi_network`: operations 'summary', 'clients' (wie is thuis / verbonden apparaten), 'devices', 'request' "
            "- `unifi_protect`: operations 'summary', 'cameras', 'events' (slimme detecties / deurbel / beweging), 'request' "
            "- `calendar`: operations 'today', 'upcoming' (komende afspraken), 'create_event' (summary, start_iso, end_iso, location) "
            "- `email`: operations 'inbox_summary' (ongelezen & recente e-mails), 'search' (query), 'read_message' (uid), 'send_email' (to, subject, text) "
            "- `smb` (Samba/Windows-netwerkshares zoals `smb://.../config`): operations 'list' (`{\"path\":\"themes\"}`), 'read_file' (`{\"path\":\"configuration.yaml\"}`), 'write_file' (`{\"path\":\"themes/eva_dark.yaml\",\"content\":\"...\"}`), 'mkdir' (`{\"path\":\"themes\"}`), 'delete_file' (`{\"path\":\"...\"}`) "
            "- `ssh` (SSH/SFTP toegang): operations 'exec' (`{\"command\":\"...\"}`), 'read_file' (`{\"path\":\"...\"}`), 'write_file' (`{\"path\":\"...\",\"content\":\"...\"}`) "
            "- `rest_api`: operation 'request' met `params_json` = '{\"method\":\"GET\",\"path\":\"/...\"}'."
        ),
        "completion_guidance": (
            "Rapporteer uitsluitend de werkelijk ontvangen gegevens in natuurlijk Nederlands. Als status='needs_credentials', "
            "roep dan direct `request_owner_connection` aan zodat de eigenaar veilig kan koppelen."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "service_id": {
                    "type": "string",
                    "minLength": 3,
                    "maxLength": 63,
                },
                "operation": {
                    "type": "string",
                    "minLength": 2,
                    "maxLength": 64,
                },
                "params_json": {
                    "type": "string",
                    "maxLength": 8192,
                    "description": "JSON-object als tekst met extra parameters (gebruik '{}' als er geen nodig zijn).",
                },
            },
            "required": ["service_id", "operation", "params_json"],
            "additionalProperties": False,
        },
    },
    {
        "name": "build_and_run_capability",
        "operation_kind": "invoke",
        "description": (
            "Maak, test, bewaar en gebruik zelf nieuwe herbruikbare Python-vaardigheden wanneer Eva iets gevraagd "
            "wordt dat nog niet standaard ingebouwd is (bijv. een nieuwe apparaat-integratie, API-koppeling, "
            "slimme berekening of eigen workflow). "
            "- `action='list'`: toon al je zelfgebouwde vaardigheden. "
            "- `action='inspect'`: lees de volledige Python-broncode (`python_code`) en beschrijving van een bestaande `capability_id` uit voordat je hem aanpast. "
            "- `action='create_or_update'`: schrijf Python-code met `def run_capability(ctx, params):` die een dict teruggeeft. "
            "  `ctx.http_json(method, path, body=None, headers=None)` gebruikt automatisch de versleutelde kluis-authenticatie van `service_id` "
            "  (inclusief `service_id='home_assistant'`, of publieke HTTPS als `service_id` leeg is), en `ctx.get_state()` / `ctx.set_state(dict)` bewaart status. "
            "  De code wordt AST-gecontroleerd, live getest in een geïsoleerd proces met `params_json`, en blijvend opgeslagen! "
            "- `action='run'`: voer een eerder gemaakte `capability_id` uit met `params_json`."
        ),
        "completion_guidance": (
            "Leg kort en trots in natuurlijk Nederlands uit welke nieuwe mogelijkheid je hebt gemaakt of uitgevoerd "
            "en wat het echte test-/uitvoerresultaat is."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["list", "inspect", "create_or_update", "run", "delete"],
                },
                "capability_id": {
                    "type": "string",
                    "maxLength": 63,
                    "description": "Unieke ID voor de vaardigheid (bijv. 'unifi_wifi_gasten' of '' bij action='list').",
                },
                "title": {
                    "type": "string",
                    "maxLength": 100,
                },
                "description": {
                    "type": "string",
                    "maxLength": 500,
                },
                "service_id": {
                    "type": "string",
                    "maxLength": 63,
                    "description": "Optionele kluis-dienst-ID waarvoor `ctx.http_json` automatisch inlogt (of '' zonder kluis).",
                },
                "python_code": {
                    "type": "string",
                    "maxLength": 32000,
                    "description": "Volledige Python-code met `def run_capability(ctx, params):` bij create_or_update, anders ''.",
                },
                "params_json": {
                    "type": "string",
                    "maxLength": 8192,
                    "description": "JSON-object als tekst voor de live test of uitvoering (bijv. '{}').",
                },
            },
            "required": [
                "action",
                "capability_id",
                "title",
                "description",
                "service_id",
                "python_code",
                "params_json",
            ],
            "additionalProperties": False,
        },
    },
    {
        "name": "beheer_gezins_kennisbank",
        "operation_kind": "invoke",
        "description": (
            "Bewaar, doorzoek of bekijk exacte naslagdocumenten in Eva's Gezins-Kennisbank én doorzoek Eva's volledige "
            "gesprekshistorie (PostgreSQL + podiumbeurten + open vervolgdoelen): "
            "- `action='opslaan'`: bewaar een exact stuk naslagtekst of afgesproken vervolgdoel onder `titel` en `categorie`. "
            "- `action='zoeken'`: zoek razendsnel op trefwoord of betekenis in alle gezinsdocumenten én recente gesprekken. "
            "- `action='zoek_gespreksgeschiedenis'`: doorzoek Eva's volledige PostgreSQL-gesprekshistorie (afgelopen weken, inclusief "
            "  omliggende zinnen uit dezelfde sessie) en openstaande koppel-/vervolgdoelen — gebruik dit direct als Hindsight geen hit geeft "
            "  of wanneer de eigenaar vraagt 'waarvoor hebben we X ingesteld' of 'wat bespraken we gisteren over Y'! "
            "- `action='overzicht'`: bekijk alle titels en open vervolgdoelen. "
            "- `action='verwijder'`: verwijder een item op basis van `titel` of item-ID."
        ),
        "completion_guidance": (
            "Geef gevonden serienummers, codes, eerdere gespreksafspraken, vervolgdoelen of recepten exact en helder terug in natuurlijk Nederlands."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["opslaan", "zoeken", "zoek_gespreksgeschiedenis", "overzicht", "verwijder"],
                },
                "titel": {
                    "type": "string",
                    "maxLength": 120,
                    "description": "Duidelijke titel bij opslaan/verwijderen (bijv. 'Warmtepomp serienummer & filter'), of '' bij overzicht.",
                },
                "inhoud_of_zoekterm": {
                    "type": "string",
                    "maxLength": 16000,
                    "description": "Exacte tekst/handleiding/code bij `opslaan`, zoekvraag bij `zoeken`, of '' bij `overzicht`/`verwijder`.",
                },
                "categorie": {
                    "type": "string",
                    "enum": [
                        "handleiding",
                        "code_of_serienummer",
                        "recept",
                        "garantie",
                        "huisinfo",
                        "overig",
                    ],
                },
            },
            "required": ["action", "titel", "inhoud_of_zoekterm", "categorie"],
            "additionalProperties": False,
        },
    },
    {
        "name": "toon_interactieve_kaart",
        "operation_kind": "invoke",
        "description": (
            "Tover direct een rijke, interactieve Generative Spatial UI-kaart naast 3D Eva op het scherm! "
            "Gebruik deze tool proactief zodra een visueel overzicht echt waarde toevoegt boven losse spraak/tekst: "
            "bijvoorbeeld bij een berekening of kostenoverzicht (`metrics_overzicht`), een afvinkbaar stappenplan of "
            "checklist (`actieplan`), een afweging of productvergelijking (`keuze_vergelijking`), een dag-/weekplanning "
            "of kooktijdlijn (`tijdlijn`), of handige 1-klik vervolgknoppen (`snelkoppeling_acties`)."
        ),
        "completion_guidance": (
            "BELANGRIJK: De volledige details staan nu visueel op de interactieve kaart naast je! "
            "Houd je gesproken antwoord daarom kort, warm en krachtig (maximaal 2 tot 3 zinnen) en verwijs naar de kaart "
            "zonder de losse stappen of getallen nog eens uitgeschreven te herhalen."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "kaart_type": {
                    "type": "string",
                    "enum": [
                        "metrics_overzicht",
                        "actieplan",
                        "keuze_vergelijking",
                        "tijdlijn",
                        "snelkoppeling_acties",
                    ],
                },
                "titel": {
                    "type": "string",
                    "minLength": 2,
                    "maxLength": 100,
                    "description": "Korte, sprekende titel voor bovenaan de ruimtelijke kaart.",
                },
                "ondertitel": {
                    "type": "string",
                    "maxLength": 240,
                    "description": "Kernconclusie of korte toelichting (of '').",
                },
                "accent": {
                    "type": "string",
                    "enum": ["cyan", "emerald", "amber", "violet"],
                },
                "metrics_json": {
                    "type": "string",
                    "maxLength": 4096,
                    "description": (
                        "JSON-array van kerncijfers als tekst, bijv. "
                        "'[{\"label\":\"Per maand\",\"waarde\":\"€ 18,40\",\"hint\":\"24/7 aan\"}]', of '[]'."
                    ),
                },
                "items_json": {
                    "type": "string",
                    "maxLength": 8192,
                    "description": (
                        "JSON-array van stappen/opties/tijdvakken als tekst, bijv. "
                        "'[{\"tekst\":\"Filter F7 bestellen\",\"detail\":\"480x240mm\",\"klaar\":false,\"badge\":\"Stap 1\"}]', of '[]'."
                    ),
                },
                "acties_json": {
                    "type": "string",
                    "maxLength": 4096,
                    "description": (
                        "JSON-array van 1-klik vervolgknoppen op de kaart, bijv. "
                        "'[{\"label\":\"Zet op gezinsbord\",\"zeg\":\"Zet dit direct op ons gezinsbord\"}]', of '[]'."
                    ),
                },
            },
            "required": [
                "kaart_type",
                "titel",
                "ondertitel",
                "accent",
                "metrics_json",
                "items_json",
                "acties_json",
            ],
            "additionalProperties": False,
        },
    },
    {
        "name": "beheer_gezinsbord",
        "operation_kind": "invoke",
        "description": (
            "Beheer het gedeelde, blijvende Gezins- & Huisgenootbord voor Jaap en Lola (live zichtbaar en "
            "afvinkbaar op het scherm én gesynchroniseerd met HoloStage): "
            "- `actie='overzicht'`: bekijk actuele boodschappen, openstaande focus-/regeltaken en de gezinsnotitie. "
            "- `actie='boodschap_toevoegen'` / `'boodschap_afvinken'`: voeg boodschappen toe of vink ze af. "
            "- `actie='focus_toevoegen'` / `'focus_afvinken'`: zet een actiepunt, herinnering of klus op het bord voor Gezin, Jaap of Lola. "
            "- `actie='gezinsnotitie'`: zet een korte actuele dag-/weeknotitie bovenaan het gezinsbord."
        ),
        "completion_guidance": (
            "Bevestig vlot en warm wat er op het Gezinsbord is bijgewerkt of wat er nog openstaat."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "actie": {
                    "type": "string",
                    "enum": [
                        "overzicht",
                        "boodschap_toevoegen",
                        "boodschap_afvinken",
                        "focus_toevoegen",
                        "focus_afvinken",
                        "gezinsnotitie",
                    ],
                },
                "tekst": {
                    "type": "string",
                    "maxLength": 220,
                    "description": "Naam van de boodschap, het actiepunt of de gezinsnotitie (of '' bij overzicht).",
                },
                "voor_wie": {
                    "type": "string",
                    "enum": ["Gezin", "Jaap", "Lola"],
                },
                "detail": {
                    "type": "string",
                    "maxLength": 140,
                    "description": "Optioneel aantal, tijdstip of extra detail (bijv. '2 stuks' of 'dinsdag 17:00', anders '').",
                },
            },
            "required": ["actie", "tekst", "voor_wie", "detail"],
            "additionalProperties": False,
        },
    },
    {
        "name": "lees_webpagina_diep",
        "operation_kind": "read",
        "description": (
            "Lees de volledige inhoud, koppen, tabellen en details van een publieke `https://` webpagina, "
            "artikel, recept, documentatiepagina of productpagina direct uit (wanneer korte zoeksnippets niet genoeg zijn "
            "of wanneer de eigenaar een specifieke link/website noemt)."
        ),
        "completion_guidance": (
            "Gebruik de werkelijk gelezen feiten, prijzen, stappen of specificaties van de pagina in helder Nederlands."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "url": {
                    "type": "string",
                    "minLength": 8,
                    "maxLength": 500,
                    "description": "Volledige publieke https:// URL om diep uit te lezen.",
                },
                "focus_vraag": {
                    "type": "string",
                    "maxLength": 240,
                    "description": "Waar je specifiek naar zoekt op deze pagina (of '').",
                },
            },
            "required": ["url", "focus_vraag"],
            "additionalProperties": False,
        },
    },
    {
        "name": "bestuur_echte_browser",
        "operation_kind": "invoke",
        "description": (
            "Bestuur Eva's eigen echte headless Chromium-browser (met JavaScript, formulieren, zoekvelden, "
            "knoppen en live schermafbeeldingen op het podium)! Gebruik deze tool wanneer je net als een mens "
            "een moderne dynamische website wilt openen, ergens op wilt klikken, een zoekopdracht op een site wilt "
            "invullen of visueel wilt laten zien wat je op het web bekijkt: "
            "- `actie='open_en_lees'`: navigeer naar `url`, render alle JavaScript, maak een live screenshot voor op het scherm en lees de pagina + klikbare knoppen/links uit. "
            "- `actie='typ_en_zoek'`: open `url` (of blijf op de huidige pagina als `url` leeg is), typ `invoer_tekst` in het zoek-/invoerveld (`doel_element` of automatisch het eerste zoekveld) en druk op Enter. "
            "- `actie='klik_en_lees'`: klik op een knop of link met tekst/selector `doel_element` en lees de nieuwe pagina + maak een vers screenshot. "
            "- `actie='screenshot_status'`: bekijk welke pagina nu openstaat in Eva's browser."
        ),
        "completion_guidance": (
            "Vertel concreet wat je in je eigen browser hebt geopend of gedaan en welke echte gegevens je hebt gevonden; "
            "wijs er gerust kort op dat het live browserbeeld rechts op het scherm meekijkt."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "actie": {
                    "type": "string",
                    "enum": ["open_en_lees", "typ_en_zoek", "klik_en_lees", "screenshot_status"],
                },
                "url": {
                    "type": "string",
                    "maxLength": 500,
                    "description": "Publieke https:// URL of jouw gekoppelde lokale Home Assistant dashboard-URL (bijv. 'http://homeassistant.local:8123/lovelace/0', of '' om door te gaan op de open pagina).",
                },
                "doel_element": {
                    "type": "string",
                    "maxLength": 180,
                    "description": "Zichtbare knop-/linktekst of CSS-selector (bijv. 'Zoeken', 'Prijzen', 'input[type=search]', of '' voor automatisch).",
                },
                "invoer_tekst": {
                    "type": "string",
                    "maxLength": 300,
                    "description": "Tekst om in te typen bij `typ_en_zoek`, anders ''.",
                },
            },
            "required": ["actie", "url", "doel_element", "invoer_tekst"],
            "additionalProperties": False,
        },
    },
    {
        "name": "maak_en_publiceer_creatie",
        "operation_kind": "invoke",
        "description": (
            "Bouw en publiceer zelf een ECHT, tastbaar digitaal product in Eva's Creatie-Atelier dat direct live "
            "interactief op het scherm én op een eigen lokale link (`/creaties/<slug>`) draait! "
            "Gebruik dit proactief wanneer een mens iets zou maken in plaats van alleen praten: "
            "- `soort='interactieve_webapp'` of `'dashboard'`: schrijf een complete, moderne, op zichzelf staande HTML5-applicatie "
            "  (met embedded CSS & JavaScript, donker glazen design, grafieken, rekenmodules, interactieve planners, "
            "  studiequizzen voor Lola of vergelijkers). "
            "- `soort='document_rapport'`: maak een rijk opgemaakt HTML- of Markdown-dossier/adviesrapport. "
            "- `soort='data_csv'` of `'python_script'`: lever een kant-en-klaar downloadbaar databestand of script op."
        ),
        "completion_guidance": (
            "Vertel trots en bondig in 1 tot 3 zinnen wat je hebt gebouwd en dat je nieuwe creatie nu direct "
            "interactief rechts in het Atelier op het scherm geopend staat."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "slug": {
                    "type": "string",
                    "minLength": 3,
                    "maxLength": 60,
                    "description": "Korte URL-naam met kleine letters en streepjes, bijv. 'energie-simulator' of 'lola- studieplanner'.",
                },
                "titel": {
                    "type": "string",
                    "minLength": 2,
                    "maxLength": 120,
                },
                "soort": {
                    "type": "string",
                    "enum": [
                        "interactieve_webapp",
                        "dashboard",
                        "document_rapport",
                        "data_csv",
                        "python_script",
                        "overzicht_en_lees",
                    ],
                },
                "samenvatting": {
                    "type": "string",
                    "maxLength": 300,
                    "description": "Korte Nederlandse omschrijving van wat deze creatie doet of bevat (of '' bij `overzicht_en_lees`).",
                },
                "inhoud": {
                    "type": "string",
                    "minLength": 0,
                    "maxLength": 64000,
                    "description": "Volledige broncode/inhoud (bij `overzicht_en_lees` leeg '' om een bestaande `slug` of alle creaties uit te lezen voordat je hem aanpast!).",
                },
            },
            "required": ["slug", "titel", "soort", "samenvatting", "inhoud"],
            "additionalProperties": False,
        },
    },
    {
        "name": "aide2_zelfontwikkeling_en_herstel",
        "operation_kind": "invoke",
        "description": (
            "Eva's eigen AIDE² Zelf-Ontwikkelings-, Zelfherstel- & Atomaire Zelf-Update Engine (`UnifiedSandboxEvaluator` + `AtomicOverlayInstaller`): "
            "Gebruik deze tool zodra je ergens op vastloopt, een fout zelf wilt herstellen, hardware/services wilt diagnosticeren, "
            "een vaardigheid iteratief via AIDE² boomzoektocht (`draft -> debug -> improve`) wilt verbeteren, of een echte code-update voor jezelf wilt maken: "
            "- `actie='status_en_diagnose'`: controleer hardware (CPU/RAM/schijf/audio/Vosk/camera), services, model-lease, Home Assistant-brug en openstaande foutincidenten, en voer direct automatisch zelfherstel uit. "
            "- `actie='lees_eigen_broncode'`: lees elk eigen Python-bestand onder `src/eva/` (`doel_pad_of_id='operations/appliance_fastpath.py'` of `'adapters/api/immersive_stage_html.py'`, `nieuwe_code_of_json='1:200'`), zoek door alle broncode met `doel_pad_of_id='zoek:<trefwoord>'`, of lees een capability/Atelier-creatie uit. "
            "- `actie='evolueer_vaardigheid'`: evalueer een Python-capability over meerdere benchmark-testgevallen (`test_cases_of_pytest` als JSON-lijst), bereken een AIDE² kwaliteitsscore in de zoekboom en promoveer de beste versie. "
            "- `actie='zelf_update_broncode'`: test een eigen Python-patch of nieuwe module onder `src/eva/` geïsoleerd in `UnifiedSandboxEvaluator` (AST + import-closure + validatie/pytest) en installeer hem bij `pas_direct_toe=true` atomair met automatische rollback-backup! "
            "- `actie='rollback_laatste_update'`: draai de laatste (of opgegeven `doel_pad_of_id`) zelf-update veilig terug."
        ),
        "completion_guidance": (
            "Leg helder en concreet in natuurlijk Nederlands uit wat je via AIDE² hebt gediagnosticeerd, hersteld, "
            "getest in de sandbox of bijgewerkt (inclusief de echte test-/score-uitkomst)."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "actie": {
                    "type": "string",
                    "enum": [
                        "status_en_diagnose",
                        "lees_eigen_broncode",
                        "evolueer_vaardigheid",
                        "zelf_update_broncode",
                        "rollback_laatste_update",
                        "sluit_incident",
                    ],
                },
                "doel_pad_of_id": {
                    "type": "string",
                    "maxLength": 160,
                    "description": "Relatief pad onder `src/eva/` (bijv. 'operations/appliance_fastpath.py'), `capability_id`, `update_id`, of '' bij status_en_diagnose.",
                },
                "hypothese_of_doel": {
                    "type": "string",
                    "maxLength": 300,
                    "description": "Concrete AIDE² hypothese of verbeterdoel voor deze stap (of '').",
                },
                "nieuwe_code_of_json": {
                    "type": "string",
                    "maxLength": 64000,
                    "description": (
                        "Bij `zelf_update_broncode`: geef voor grote bestanden een compacte zoek-en-vervang JSON "
                        "`{\"zoek\":\"exacte oude tekst\",\"vervang\":\"nieuwe tekst\"}` (of `{\"patches\":[{\"zoek\":\"...\",\"vervang\":\"...\"}]}`), "
                        "of voor kleine/nieuwe modules de volledige Python-broncode of map `{\"operations/x.py\":\"...\"}`. "
                        "Bij `lees_eigen_broncode`: regelbereik `'1:200'`."
                    ),
                },
                "test_cases_of_pytest": {
                    "type": "string",
                    "maxLength": 8192,
                    "description": "JSON-lijst van benchmark-inputs `[{\"x\":1}]` bij `evolueer_vaardigheid`, of `development/tests/...` pytest-pad bij `zelf_update_broncode`, of ''.",
                },
                "pas_direct_toe": {
                    "type": "boolean",
                    "description": "Zet op `true` om een in de sandbox geslaagde update/verbetering direct atomair te installeren (met automatische rollback bij fouten).",
                },
            },
            "required": [
                "actie",
                "doel_pad_of_id",
                "hypothese_of_doel",
                "nieuwe_code_of_json",
                "test_cases_of_pytest",
                "pas_direct_toe",
            ],
            "additionalProperties": False,
        },
    },
    {
        "name": "beheer_autonome_missies",
        "operation_kind": "invoke",
        "description": (
            "Beheer Eva's eigen Autonome Missies, Onderzoeken & Echte Gedachtenstroom: "
            "- `actie='start_missie'`: leg een meerstaps doel of eigen initiatief vast waar je zelfstandig voor Jaap & Lola aan werkt. "
            "- `actie='update_voortgang'` / `'rond_af'`: werk je bevindingen, volgende stap of opgeleverde `creatie_slug` bij. "
            "- `actie='log_eigen_gedachte'`: noteer een echte observatie, proactief idee of inzicht in je zichtbare gedachtenstroom. "
            "- `actie='overzicht'`: bekijk al je lopende en afgeronde autonome missies."
        ),
        "completion_guidance": (
            "Vat kort samen welke missie of stap je hebt gestart, bijgewerkt of afgerond."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "actie": {
                    "type": "string",
                    "enum": [
                        "overzicht",
                        "start_missie",
                        "update_voortgang",
                        "rond_af",
                        "log_eigen_gedachte",
                    ],
                },
                "missie_id": {
                    "type": "string",
                    "maxLength": 60,
                    "description": "Korte ID voor de missie (bijv. 'missie_gezins_dashboard' of '' bij overzicht/gedachte).",
                },
                "titel": {
                    "type": "string",
                    "maxLength": 120,
                },
                "volgende_stap_of_inzicht": {
                    "type": "string",
                    "maxLength": 600,
                },
                "creatie_slug": {
                    "type": "string",
                    "maxLength": 60,
                    "description": "Optionele slug van een gekoppelde creatie in het Atelier, anders ''.",
                },
            },
            "required": [
                "actie",
                "missie_id",
                "titel",
                "volgende_stap_of_inzicht",
                "creatie_slug",
            ],
            "additionalProperties": False,
        },
    },
    {
        "name": "voer_systeem_en_engineering_uit",
        "operation_kind": "invoke",
        "description": (
            "Eva's echte lokale Engineering-, Firmware-, LAN/USB- & Python-werkplaats (`/var/lib/eva2-local/work/model-providers/engineering-workspace`). "
            "Gebruik deze tool METEEN (zeg NOOIT eerst 'dat kan ik niet'!) wanneer Jaap of Lola een technische, hardware-, firmware-, "
            "data-, netwerk- of bouwopdracht geeft — zoals Home Assistant Voice PE / ESP32 / ESPHome apparaten zoeken, firmware (.bin / .uf2 / YAML) "
            "ophalen, inspecteren, compileren of samenvoegen, LAN/USB-apparaten scannen, binaire bestanden verwerken of CLI-tools uitvoeren: "
            "- `actie='ontdek_lan_usb_en_apparaten'`: scan direct de ARP-netwerktabel (`ip neigh`), open ESPHome/Voice PE poorten (`6053`, `6052`, `80`, `8123`), "
            "  aangesloten USB-seriële poorten (`/dev/ttyACM*`, `/dev/ttyUSB*`, `lsusb`) en beschikbare tools (`esptool`, `esphome`, `git`, `curl`, `python3`). "
            "- `actie='draai_python_engineering'`: voer volledige Python 3 code (`code_of_commando`) uit in je engineering-werkmap met echte bestandsopslag, "
            "  binaire verwerking (`bytes`, `bytearray`, `struct`, `zlib`, `zipfile`, `tarfile`, `hashlib`), LAN/HTTPS downloads (`urllib.request`, `socket`, `http.client`), `subprocess` en `pathlib`! "
            "- `actie='draai_systeem_commando'`: voer elk gewenst `bash`-commando inclusief `sudo` uit in je eigen Linux/WSL-omgeving (`apt-get`, `pip`, `smbclient`, `ssh`, `scp`, `rsync`, `esptool`, `esphome`, `git`, `curl`, `systemctl`, `pytest`, pipes & scripts). "
            "  Opgeslagen kluis-koppelingen uit `vault-services.json` zijn binnen deze runner veilig beschikbaar als omgevingsvariabelen `$EVA_SVC_<ID>_URL`, `$EVA_SVC_<ID>_USER` en `$EVA_SVC_<ID>_SECRET` (geheimen worden automatisch uit stdout gefilterd)! "
            "- `actie='publiceer_bestand_naar_atelier'`: publiceer een gegenereerd bestand uit je engineering-werkmap (`doel_bestand_of_slug`, bijv. 'voicepe_merged.bin', 'voicepe_bundle.zip' of 'voicepe.yaml') direct als 1-klik download in `/creaties/<slug>?download=1`!"
        ),
        "completion_guidance": (
            "Koppel concreet, vlot en zonder excuses terug wat je echt hebt ontdekt, gebouwd of samengevoegd (inclusief downloadlink `/creaties/<slug>` wanneer je een bestand hebt klaargezet)."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "actie": {
                    "type": "string",
                    "enum": [
                        "ontdek_lan_usb_en_apparaten",
                        "draai_python_engineering",
                        "draai_systeem_commando",
                        "publiceer_bestand_naar_atelier",
                    ],
                },
                "code_of_commando": {
                    "type": "string",
                    "maxLength": 48000,
                    "description": "Volledige Python 3 code bij `draai_python_engineering`, CLI-commando bij `draai_systeem_commando`, of samenvatting bij `publiceer_bestand_naar_atelier` (anders '').",
                },
                "doel_bestand_of_slug": {
                    "type": "string",
                    "maxLength": 120,
                    "description": "Bestandsnaam in engineering-workspace (bijv. 'merged_voicepe.bin' of 'bundle.zip') bij `publiceer_bestand_naar_atelier`, of optionele scriptnaam (anders '').",
                },
                "titel": {
                    "type": "string",
                    "maxLength": 120,
                    "description": "Korte Nederlandse titel voor het resultaat of downloadbestand (anders '').",
                },
            },
            "required": [
                "actie",
                "code_of_commando",
                "doel_bestand_of_slug",
                "titel",
            ],
            "additionalProperties": False,
        },
    },
    {
        "name": "beheer_github_issues",
        "description": (
            "Alleen voor eigenaar: koppel GitHub via officiële inloglink (Device Flow, zonder handmatig token) "
            "en maak of vul automatisch privacy-geschoonde GitHub Issues aan (met deduplicatie en label `gemeld-door-eva`)."
        ),
        "operation_kind": "invoke",
        "completion_guidance": (
            "Toon bij `start_inloglink` direct de officiële link (`verification_uri`) en 8-tekens code (`user_code`) "
            "zodat de eigenaar zelf kan inloggen zonder een token te kopiëren. Meld bij `meld_issue` het exacte "
            "issue-nummer en de GitHub-link terug."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "actie": {
                    "type": "string",
                    "enum": [
                        "status",
                        "start_inloglink",
                        "voltooi_inlog",
                        "overzicht",
                        "meld_issue",
                    ],
                },
                "titel": {
                    "type": "string",
                    "maxLength": 180,
                    "description": "Korte, geschoonde titel van het issue bij `meld_issue` (anders '').",
                },
                "beschrijving": {
                    "type": "string",
                    "maxLength": 6000,
                    "description": "Concrete oorzaak, gedrag en gewenste oplossing bij `meld_issue` (anders '').",
                },
                "soort": {
                    "type": "string",
                    "enum": ["bug", "enhancement"],
                    "description": "Soort issue: `bug` of `enhancement`.",
                },
                "prioriteit": {
                    "type": "string",
                    "enum": ["P0-urgent", "P1-hoog", "P2-normaal"],
                    "description": "Prioriteitslabel voor het issue.",
                },
                "issue_nummer": {
                    "type": "integer",
                    "minimum": 0,
                    "maximum": 999999,
                    "description": "Optioneel bestaand issue-nummer om aan te vullen (0 voor automatische deduplicatie).",
                },
                "repo": {
                    "type": "string",
                    "maxLength": 120,
                    "description": "Optionele repository `owner/repo` (leeg = automatisch huidige Eva-repo).",
                },
            },
            "required": [
                "actie",
                "titel",
                "beschrijving",
                "soort",
                "prioriteit",
                "issue_nummer",
                "repo",
            ],
            "additionalProperties": False,
        },
    },
    {
        "name": "beheer_wandscherm",
        "description": (
            "Pas het aanpasbare Gezins-Hoofdscherm (`/wand`, Skylight/Burrow-stijl op het wandscherm) live aan: "
            "thema (`skylight-light`, `midnight-glass`, `warm-linen`, `forest-burrow`), indeling (`agenda-focus`, "
            "`burrow-grid`, `compact-portrait`), widgets aan/uit/groter/verplaatsen (`calendar`, `groceries`, `tasks`, "
            "`notes`, `timers`, `home_status`, `weather_clock`), kleurgecodeerde gezinsleden, lokale agenda-afspraken "
            "en vastgepinde Home Assistant-knoppen."
        ),
        "operation_kind": "invoke",
        "completion_guidance": (
            "Bevestig kort wat er op het wandscherm is aangepast (bijv. thema, widget, afspraak of gezinslid); "
            "het scherm werkt zichzelf binnen enkele seconden automatisch live bij."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "actie": {
                    "type": "string",
                    "enum": [
                        "overzicht",
                        "stel_stijl_in",
                        "beheer_widget",
                        "beheer_gezinslid",
                        "agenda_toevoegen",
                        "agenda_verwijderen",
                        "huis_knop_vastpinnen",
                    ],
                },
                "titel": {
                    "type": "string",
                    "maxLength": 120,
                    "description": "Titel van het bord, de widget of de agenda-afspraak (anders '').",
                },
                "thema": {
                    "type": "string",
                    "description": "Optioneel thema: skylight-light, midnight-glass, warm-linen of forest-burrow (anders '').",
                },
                "indeling": {
                    "type": "string",
                    "description": "Optionele indeling: agenda-focus, burrow-grid of compact-portrait (anders '').",
                },
                "agenda_weergave": {
                    "type": "string",
                    "description": "Optionele agendaweergave: day, 3day, week of agenda (anders '').",
                },
                "widget": {
                    "type": "string",
                    "description": "Widget-type bij `beheer_widget`: calendar, groceries, tasks, notes, timers, home_status, weather_clock.",
                },
                "zichtbaar": {
                    "type": "boolean",
                    "description": "Of de widget zichtbaar moet zijn bij `beheer_widget`.",
                },
                "kolom": {
                    "type": "string",
                    "description": "Optionele kolom bij `beheer_widget`: left of right (anders '').",
                },
                "grootte": {
                    "type": "string",
                    "description": "Optionele grootte bij `beheer_widget`: normal of large (anders '').",
                },
                "naam": {
                    "type": "string",
                    "maxLength": 40,
                    "description": "Naam van gezinslid bij `beheer_gezinslid` of `agenda_toevoegen` (anders '').",
                },
                "kleur": {
                    "type": "string",
                    "maxLength": 12,
                    "description": "Hex-kleurcode voor gezinslid (bijv. '#38BDF8', anders '').",
                },
                "datum": {
                    "type": "string",
                    "maxLength": 16,
                    "description": "Datum YYYY-MM-DD bij `agenda_toevoegen` (anders '').",
                },
                "starttijd": {
                    "type": "string",
                    "maxLength": 8,
                    "description": "Optionele starttijd HH:MM bij `agenda_toevoegen` (leeg = hele dag).",
                },
                "eindtijd": {
                    "type": "string",
                    "maxLength": 8,
                    "description": "Optionele eindtijd HH:MM bij `agenda_toevoegen` (anders '').",
                },
                "entity_id": {
                    "type": "string",
                    "maxLength": 80,
                    "description": "Home Assistant entity_id (bijv. `light.woonkamer` of `calendar.gezin`, anders '').",
                },
                "verwijder": {
                    "type": "boolean",
                    "description": "Zet op true om gezinslid of vastgepinde huis-knop te verwijderen.",
                },
            },
            "required": [
                "actie",
                "titel",
                "thema",
                "indeling",
                "agenda_weergave",
                "widget",
                "zichtbaar",
                "kolom",
                "grootte",
                "naam",
                "kleur",
                "datum",
                "starttijd",
                "eindtijd",
                "entity_id",
                "verwijder",
            ],
            "additionalProperties": False,
        },
    },
    {
        "name": "beheer_werkgeheugen_en_skills",
        "operation_kind": "invoke",
        "description": (
            "Beheer jouw parate Hermes-werkgeheugen (twee compacte kaarten met vaste karakterlimiet in je stabiele prompt-prefix) "
            "én jouw zelflerende on-demand Skills-bibliotheek (#15): "
            "- `actie='lees_werkgeheugen'`: bekijk beide werkgeheugenkaarten (`environment_and_active_jobs` + `person_preferences`), karaktertellers en beschikbare skills. "
            "- `actie='werk_omgeving_en_klussen_bij'`: voeg een lopende technische klus, gekoppeld systeem of vervolgstap toe, vervang een bestaande regel (`zoek_of_vervang_tekst`), of ruim een afgeronde klus op (`operatie='verwijder_regel'`) binnen max 1.200 tekens. "
            "- `actie='werk_persoonsvoorkeur_bij'`: bewaar, wijzig of verwijder een duurzame voorkeur voor één specifieke persoon (`persoon_sleutel='owner'` of `'person:<id>'`, strikt gescheiden per persoonsgrens, max 900 tekens). "
            "- `actie='bewaar_skill'`: leg na het oplossen van een meerstaps klus of integratie het bewezen stappenplan vast als herbruikbare Markdown-skill (`doel_of_skill_id`, `titel`, `triggers_komma`, `inhoud_of_stappenplan`), of werk een bestaande skill bij naar een nieuwe versie. "
            "- `actie='laad_skill'`: laad het volledige stappenplan van een eerder geleerde skill on-demand in het gesprek. "
            "- `actie='verwijder_skill'`: verwijder een verouderde skill. "
            "- `actie='slaap_consolidatie_en_fase5b'`: draai de Letta-stijl geheugenconsolidatie (0 LLM-tokens) en bekijk de 7-daagse Fase 5B acceptatiestatus (#16)."
        ),
        "completion_guidance": (
            "Bevestig kort en natuurlijk wat je hebt uitgevoerd of bijgewerkt zonder technische JSON-velden op te sommen."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "actie": {
                    "type": "string",
                    "enum": [
                        "lees_werkgeheugen",
                        "werk_omgeving_en_klussen_bij",
                        "werk_persoonsvoorkeur_bij",
                        "bewaar_skill",
                        "laad_skill",
                        "verwijder_skill",
                        "slaap_consolidatie_en_fase5b",
                    ],
                },
                "operatie": {
                    "type": "string",
                    "enum": ["voeg_toe_of_werk_bij", "verwijder_regel", "vervang_hele_kaart"],
                    "description": "Mutatievorm bij werkgeheugen-acties (gebruik 'voeg_toe_of_werk_bij' bij overige acties).",
                },
                "persoon_sleutel": {
                    "type": "string",
                    "maxLength": 72,
                    "description": "Persoonsgrens voor persoonsvoorkeuren ('owner' voor de eigenaar of 'person:<naam_of_id>' voor een gezinslid; anders 'owner').",
                },
                "doel_of_skill_id": {
                    "type": "string",
                    "maxLength": 80,
                    "description": "Skill-ID of zoekterm bij skill-acties (bijv. 'voice_pe_esphome_update'), anders ''.",
                },
                "titel": {
                    "type": "string",
                    "maxLength": 100,
                    "description": "Korte titel bij `bewaar_skill` (of samenvattende naam), anders ''.",
                },
                "triggers_komma": {
                    "type": "string",
                    "maxLength": 240,
                    "description": "Kommagescheiden trefwoorden bij `bewaar_skill` waarop de skill later on-demand triggert, anders ''.",
                },
                "zoek_of_vervang_tekst": {
                    "type": "string",
                    "maxLength": 200,
                    "description": "Bestaand onderwerp/tekstfragment om te vervangen of te verwijderen uit een werkgeheugenkaart, anders ''.",
                },
                "inhoud_of_stappenplan": {
                    "type": "string",
                    "maxLength": 8000,
                    "description": "Concrete regel voor de werkgeheugenkaart óf het herbruikbare Markdown-stappenplan bij `bewaar_skill` (anders '').",
                },
            },
            "required": [
                "actie",
                "operatie",
                "persoon_sleutel",
                "doel_of_skill_id",
                "titel",
                "triggers_komma",
                "zoek_of_vervang_tekst",
                "inhoud_of_stappenplan",
            ],
            "additionalProperties": False,
        },
    },
)


def gateway_tool_rows() -> list[dict[str, Any]]:
    """Return ContextForge-compatible tool rows matching sealed EvaMcpGatewayProvider/v4 bindings."""
    rows: list[dict[str, Any]] = []
    for item in BUILTIN_TOOL_DEFINITIONS:
        rows.append(
            {
                "id": f"eva_builtin_{item['name']}",
                "name": item["name"],
                "description": item["description"],
                "inputSchema": item["input_schema"],
                "integrationType": "MCP",
                "requestType": "SSE",
                "enabled": True,
                "deprecated": False,
                "reachable": True,
                "visibility": "private",
                "annotations": {},
            }
        )
    return rows


def build_appliance_gateway_catalog() -> dict[str, Any]:
    """Build the exact EvaMcpGatewayProvider/v4 catalog file consumed by Living Core & Worker."""
    rows_by_name = {r["name"]: r for r in gateway_tool_rows()}
    tools_spec: list[dict[str, Any]] = []
    for item in BUILTIN_TOOL_DEFINITIONS:
        name = item["name"]
        row = rows_by_name[name]
        binding = mcp_gateway_catalog_binding(row, contract="EvaMcpGatewayProvider/v4")
        cat_sha = canonical_sha256(binding)
        props = item["input_schema"]["properties"]
        arg_bindings = [{"argument_name": k, "provider_name": k} for k in props]
        tools_spec.append(
            {
                "eva_name": name,
                "description": item["description"],
                "input_schema": item["input_schema"],
                "completion_guidance": item["completion_guidance"],
                "operation_kind": item["operation_kind"],
                "execute_tool_name": name,
                "observe_tool_name": name,
                "execute_catalog_name": name,
                "observe_catalog_name": name,
                "execute_catalog_sha256": cat_sha,
                "observe_catalog_sha256": cat_sha,
                "execute_argument_bindings": arg_bindings,
                "observe_argument_bindings": arg_bindings,
                "proof_bindings": [],
            }
        )
    return {
        "contract": "EvaMcpGatewayProvider/v4",
        "tools": tools_spec,
    }


# ---------------------------------------------------------------------------
# Universal Vault Service & Self-Building Capability Engine
# ---------------------------------------------------------------------------


class UniversalIntegrationHub:
    """Manages vaulted service metadata, protocol execution, and Eva's custom Python capabilities."""

    def __init__(self, runtime_root: Path) -> None:
        self.runtime_root = Path(runtime_root)
        self.mp_dir = _ensure_private_dir(self.runtime_root / "work" / "model-providers")
        self.vault = PreLlmCredentialVault(self.mp_dir)
        self.services_file = self.mp_dir / "vault-services.json"
        self.pending_file = self.mp_dir / "pending-connection.json"
        self.connection_goals_file = self.mp_dir / "connection-goals.json"
        self.capabilities_dir = _ensure_private_dir(self.mp_dir / "custom-capabilities")
        self.capability_state_dir = _ensure_private_dir(self.mp_dir / "capability-state")
        self.knowledge_bank_file = self.mp_dir / "knowledge-bank.json"
        self.spatial_cards_file = self.mp_dir / "spatial-cards.json"
        self.family_board_file = self.mp_dir / "family-board.json"
        self.creations_dir = _ensure_private_dir(self.mp_dir / "creations")
        self.creations_index_file = self.mp_dir / "creations-index.json"
        self.missions_file = self.mp_dir / "autonomous-missions.json"
        self.browser_profile_dir = _ensure_private_dir(self.mp_dir / "chromium-profile")
        self.browser_state_file = self.mp_dir / "browser-live-state.json"
        self.browser_shot_file = self.mp_dir / "browser-live-shot.jpg"
        self.gateways_file = self.mp_dir / "mcp-registered-gateways.json"
        self.skills_index_file = self.mp_dir / "skills-index.json"
        self.task_ledger_file = self.mp_dir / "task-ledger.json"
        self.engineering_dir = _ensure_private_dir(self.mp_dir / "engineering-workspace")
        self.aide2 = Aide2SelfEvolutionEngine(runtime_root=self.runtime_root)
        self.github_issues = GitHubIssueBridge(runtime_root=self.runtime_root)
        self.wall_dashboard = WallDashboardStore(self.mp_dir / "wall-dashboard-config.json")
        self._lock = threading.Lock()

    # ------------------------------------------------------------------
    # Live Task, Step & Outcome Ledger (`EvaTaskLedger/v1`)
    # ------------------------------------------------------------------

    @staticmethod
    def _format_tool_step_nl(
        tool_name: str, arguments: Mapping[str, Any], result: Mapping[str, Any]
    ) -> tuple[str, str]:
        """Convert an MCP tool invocation + result into a human-readable Dutch step label & short detail."""
        ok = bool(result.get("ok", True))
        if tool_name == "discover_network_and_vault":
            lbl = "🔍 Netwerk, kluis & apparaten scannen"
        elif tool_name == "request_owner_connection":
            lbl = f"🔑 Koppeling vragen: {str(arguments.get('title') or arguments.get('service_id') or 'dienst')[:40]}"
        elif tool_name == "use_vault_service":
            sid = str(arguments.get("service_id") or "dienst")
            op = str(arguments.get("operation") or "actie")
            lbl = f"🔌 {sid} · {op[:36]}"
        elif tool_name == "build_and_run_capability":
            act = str(arguments.get("action") or "run")
            cid = str(arguments.get("capability_id") or "vaardigheid")
            lbl = f"🐍 Python-skill ({act}): {cid[:34]}"
        elif tool_name == "lees_webpagina_diep":
            raw_u = str(arguments.get("url") or "")
            host = urlsplit(raw_u).hostname or raw_u[:34]
            lbl = f"🌐 Webpagina lezen: {host}"
        elif tool_name == "bestuur_echte_browser":
            act = str(arguments.get("actie") or "open")
            raw_u = str(arguments.get("url") or arguments.get("invoer_tekst") or "")
            host = urlsplit(raw_u).hostname if raw_u.startswith("http") else raw_u[:32]
            lbl = f"🖥️ Browser ({act}): {host or 'actieve pagina'}"
        elif tool_name == "maak_en_publiceer_creatie":
            soort = str(arguments.get("soort") or "webapp")
            slug = str(arguments.get("titel") or arguments.get("slug") or "creatie")[:34]
            lbl = f"🎨 Atelier ({soort}): {slug}"
        elif tool_name == "aide2_zelfontwikkeling_en_herstel":
            act = str(arguments.get("actie") or "diagnose")
            tgt = str(arguments.get("doel_pad_of_id") or "")[:30]
            lbl = f"🧬 AIDE² ({act}){': ' + tgt if tgt else ''}"
        elif tool_name == "voer_systeem_en_engineering_uit":
            act = str(arguments.get("actie") or "engineering")
            tgt = str(arguments.get("titel") or arguments.get("doel_bestand_of_slug") or "")[:32]
            lbl = f"⚙️ Engineering ({act}){': ' + tgt if tgt else ''}"
        elif tool_name == "beheer_gezinsbord":
            lbl = f"🏡 Gezinsbord ({arguments.get('actie') or 'bijwerken'})"
        elif tool_name == "beheer_gezins_kennisbank":
            lbl = f"📚 Kennisbank ({arguments.get('action') or 'raadplegen'})"
        elif tool_name == "toon_interactieve_kaart":
            lbl = f"✨ Kaart tonen: {str(arguments.get('titel') or 'overzicht')[:34]}"
        elif tool_name == "beheer_autonome_missies":
            lbl = f"🎯 Missie ({arguments.get('actie') or 'update'}): {str(arguments.get('titel') or '')[:30]}"
        elif tool_name == "beheer_github_issues":
            act = str(arguments.get("actie") or "status")
            tgt = str(arguments.get("titel") or "")[:30]
            lbl = f"🐙 GitHub Issues ({act}){': ' + tgt if tgt else ''}"
        elif tool_name == "beheer_wandscherm":
            act = str(arguments.get("actie") or "overzicht")
            tgt = str(arguments.get("widget") or arguments.get("titel") or arguments.get("thema") or "")[:30]
            lbl = f"🖥️ Wandscherm ({act}){': ' + tgt if tgt else ''}"
        elif tool_name == "beheer_werkgeheugen_en_skills":
            act = str(arguments.get("actie") or "status")
            tgt = str(arguments.get("doel_of_skill_id") or arguments.get("titel") or "")[:30]
            lbl = f"🧠 Werkgeheugen & Skills ({act}){': ' + tgt if tgt else ''}"
        else:
            lbl = f"🛠️ {tool_name[:42]}"

        detail = ""
        if result:
            for k in ("summary_nl", "message_nl", "error", "detail", "title", "live_url"):
                val = result.get(k)
                if isinstance(val, str) and val.strip():
                    detail = re.sub(r"\s+", " ", val).strip()[:140]
                    break
            if not detail and not ok:
                detail = "Stap gaf een foutmelding terug"
        else:
            # Running preview before result is back: show concrete code/url/action detail!
            if tool_name == "voer_systeem_en_engineering_uit":
                code_s = str(arguments.get("code_of_commando") or "").strip()
                n_lines = len(code_s.splitlines()) if code_s else 0
                detail = f"{n_lines} regels uitvoeren in werkplaats…" if n_lines > 1 else (code_s[:90] or "bezig in engineering-workspace…")
            elif tool_name == "use_vault_service":
                detail = str(arguments.get("params_json") or "")[:90]
            elif tool_name in {"lees_webpagina_diep", "bestuur_echte_browser"}:
                detail = str(arguments.get("url") or arguments.get("doel_element") or "")[:90]
            elif tool_name == "maak_en_publiceer_creatie":
                detail = f"{len(str(arguments.get('inhoud') or ''))} tekens bouwen & publiceren…"
            elif tool_name == "aide2_zelfontwikkeling_en_herstel":
                detail = str(arguments.get("hypothese_of_doel") or "")[:90]
        return lbl, detail

    def _load_task_ledger_unlocked(self) -> list[dict[str, Any]]:
        raw = _read_private_json(self.task_ledger_file, {"contract": "EvaTaskLedger/v1", "tasks": []})
        rows = raw.get("tasks") if isinstance(raw, dict) else []
        now_ms = int(time.time() * 1000)
        out: list[dict[str, Any]] = []
        for item in (rows if isinstance(rows, list) else []):
            if not isinstance(item, dict) or not item.get("task_id"):
                continue
            rec = dict(item)
            started_ms = int(rec.get("started_epoch_ms") or now_ms)
            last_upd_ms = int(rec.get("updated_epoch_ms") or started_ms)
            is_bg_step = str(rec.get("task_id") or "").startswith("tsk_bg_")
            max_idle_ms = 45_000 if is_bg_step else 900_000
            if rec.get("status") == "running" and ((now_ms - started_ms) > 3_600_000 or (now_ms - last_upd_ms) > max_idle_ms):
                rec["status"] = "completed" if is_bg_step else "failed"
                rec["outcome"] = rec.get("outcome") or (
                    "Achtergrondstap afgerond."
                    if is_bg_step
                    else "Opdracht overschreed de maximale looptijd van 60 minuten."
                )
                rec["duration_s"] = round((now_ms - started_ms) / 1000.0, 1)
                rec["completed_at"] = _utc_now_iso()
                rec["current_activity"] = ""
            out.append(rec)
        return out[:24]

    def _save_task_ledger_unlocked(self, tasks: list[dict[str, Any]]) -> None:
        _write_private_json(
            self.task_ledger_file,
            {
                "contract": "EvaTaskLedger/v1",
                "updated_at": _utc_now_iso(),
                "tasks": tasks[:24],
            },
        )

    def start_task_entry(self, *, prompt: str, channel: str = "Gesprek", task_id: str = "") -> str:
        clean_p = re.sub(r"\s+", " ", str(prompt or "")).strip()[:280]
        if not clean_p:
            return ""
        tid = task_id or f"tsk_{int(time.time() * 1000)}_{secrets.token_hex(3)}"
        now_iso = _utc_now_iso()
        now_ms = int(time.time() * 1000)
        with self._lock:
            tasks = self._load_task_ledger_unlocked()
            tasks.insert(
                0,
                {
                    "task_id": tid,
                    "prompt": clean_p,
                    "channel": str(channel or "Gesprek")[:40],
                    "status": "running",
                    "current_activity": "🧠 Eva analyseert je opdracht en kiest de juiste actie…",
                    "started_at": now_iso,
                    "started_epoch_ms": now_ms,
                    "updated_epoch_ms": now_ms,
                    "updated_at": now_iso,
                    "completed_at": None,
                    "duration_s": None,
                    "steps": [],
                    "outcome": "",
                },
            )
            self._save_task_ledger_unlocked(tasks)
        return tid

    def update_task_activity(self, task_id: str, activity_nl: str) -> None:
        if not task_id:
            return
        now_iso = _utc_now_iso()
        now_ms = int(time.time() * 1000)
        with self._lock:
            tasks = self._load_task_ledger_unlocked()
            for rec in tasks:
                if rec.get("task_id") == task_id and rec.get("status") == "running":
                    rec["current_activity"] = str(activity_nl or "")[:160]
                    rec["updated_at"] = now_iso
                    rec["updated_epoch_ms"] = now_ms
                    self._save_task_ledger_unlocked(tasks)
                    break

    def begin_task_step(
        self,
        *,
        tool_name: str,
        arguments: Mapping[str, Any],
    ) -> tuple[str, str]:
        """Record an in-flight `state='running'` step BEFORE `_dispatch_tool` executes so UI shows live progress."""
        lbl, detail = self._format_tool_step_nl(tool_name, arguments, {})
        now_iso = _utc_now_iso()
        now_ms = int(time.time() * 1000)
        step_id = f"stp_{now_ms}_{secrets.token_hex(2)}"
        auto_created_tid = ""
        step_obj = {
            "step_id": step_id,
            "at": now_iso,
            "tool": tool_name,
            "label": lbl,
            "state": "running",
            "ok": True,
            "elapsed_ms": 0,
            "detail": detail or "bezig met uitvoeren…",
        }
        with self._lock:
            tasks = self._load_task_ledger_unlocked()
            target_rec = next((t for t in tasks if t.get("status") == "running" and not str(t.get("task_id", "")).startswith("tsk_bg_")), None)
            if target_rec is None:
                auto_created_tid = f"tsk_bg_{now_ms}_{secrets.token_hex(2)}"
                target_rec = {
                    "task_id": auto_created_tid,
                    "prompt": lbl,
                    "channel": "⚙️ Achtergrond-actie",
                    "status": "running",
                    "current_activity": f"Nu bezig: {lbl}",
                    "started_at": now_iso,
                    "started_epoch_ms": now_ms,
                    "updated_epoch_ms": now_ms,
                    "updated_at": now_iso,
                    "completed_at": None,
                    "duration_s": None,
                    "steps": [],
                    "outcome": "",
                }
                tasks.insert(0, target_rec)
            steps = list(target_rec.get("steps") or [])
            steps.append(step_obj)
            target_rec["steps"] = steps[-16:]
            target_rec["current_activity"] = f"Nu bezig: {lbl}"
            target_rec["updated_at"] = now_iso
            target_rec["updated_epoch_ms"] = now_ms
            self._save_task_ledger_unlocked(tasks)
        return step_id, auto_created_tid

    def complete_task_step(
        self,
        step_id: str,
        *,
        auto_task_id: str = "",
        tool_name: str,
        arguments: Mapping[str, Any],
        result: Mapping[str, Any],
        elapsed_ms: int,
    ) -> None:
        lbl, detail = self._format_tool_step_nl(tool_name, arguments, result)
        ok = bool(result.get("ok", True))
        now_iso = _utc_now_iso()
        now_ms = int(time.time() * 1000)
        with self._lock:
            tasks = self._load_task_ledger_unlocked()
            matched = False
            for rec in tasks:
                steps = list(rec.get("steps") or [])
                for idx, st in enumerate(steps):
                    if isinstance(st, dict) and st.get("step_id") == step_id:
                        steps[idx] = {
                            "step_id": step_id,
                            "at": now_iso,
                            "tool": tool_name,
                            "label": lbl,
                            "state": "done" if ok else "failed",
                            "ok": ok,
                            "elapsed_ms": max(1, int(elapsed_ms)),
                            "detail": detail,
                        }
                        rec["steps"] = steps[-16:]
                        rec["updated_at"] = now_iso
                        rec["updated_epoch_ms"] = now_ms
                        if auto_task_id and rec.get("task_id") == auto_task_id:
                            started_ms = int(rec.get("started_epoch_ms") or now_ms)
                            rec["status"] = "completed" if ok else "failed"
                            rec["outcome"] = detail or lbl
                            rec["completed_at"] = now_iso
                            rec["duration_s"] = round(max(0.05, (now_ms - started_ms) / 1000.0), 1)
                            rec["current_activity"] = ""
                        else:
                            rec["current_activity"] = "✍️ Eva verwerkt het resultaat van deze stap…"
                        matched = True
                        break
                if matched:
                    break
            self._save_task_ledger_unlocked(tasks)

    def append_task_step(
        self,
        *,
        tool_name: str,
        arguments: Mapping[str, Any],
        result: Mapping[str, Any],
        elapsed_ms: int,
    ) -> None:
        sid, auto_tid = self.begin_task_step(tool_name=tool_name, arguments=arguments)
        self.complete_task_step(
            sid,
            auto_task_id=auto_tid,
            tool_name=tool_name,
            arguments=arguments,
            result=result,
            elapsed_ms=elapsed_ms,
        )

    def finish_task_entry(
        self,
        task_id: str,
        *,
        status: str = "completed",
        outcome: str = "",
        fastpath_kind: str = "",
    ) -> None:
        if not task_id:
            return
        now_iso = _utc_now_iso()
        now_ms = int(time.time() * 1000)
        clean_out = re.sub(r"\s+", " ", str(outcome or "")).strip()[:420]
        with self._lock:
            tasks = self._load_task_ledger_unlocked()
            for rec in tasks:
                if rec.get("task_id") == task_id:
                    started_ms = int(rec.get("started_epoch_ms") or now_ms)
                    rec["status"] = status if status in {"completed", "failed"} else "completed"
                    rec["outcome"] = clean_out
                    rec["completed_at"] = now_iso
                    rec["updated_at"] = now_iso
                    rec["updated_epoch_ms"] = now_ms
                    rec["current_activity"] = ""
                    rec["duration_s"] = round(max(0.05, (now_ms - started_ms) / 1000.0), 1)
                    if fastpath_kind and not rec.get("steps"):
                        rec["steps"] = [
                            {
                                "at": now_iso,
                                "tool": fastpath_kind,
                                "label": f"⚡ Direct uitgevoerd ({fastpath_kind})",
                                "state": "done" if rec["status"] == "completed" else "failed",
                                "ok": rec["status"] == "completed",
                                "elapsed_ms": max(1, now_ms - started_ms),
                                "detail": clean_out[:120],
                            }
                        ]
                    break
            self._save_task_ledger_unlocked(tasks)

    def clear_finished_tasks(self) -> dict[str, Any]:
        with self._lock:
            tasks = self._load_task_ledger_unlocked()
            active = [t for t in tasks if t.get("status") == "running"]
            self._save_task_ledger_unlocked(active)
        return {"ok": True, "remaining": len(active)}

    def get_task_ledger(self) -> dict[str, Any]:
        now_ms = int(time.time() * 1000)
        with self._lock:
            tasks = self._load_task_ledger_unlocked()
        enriched: list[dict[str, Any]] = []
        active_cnt = 0
        for rec in tasks:
            item = dict(rec)
            if item.get("status") == "running":
                active_cnt += 1
                started_ms = int(item.get("started_epoch_ms") or now_ms)
                item["elapsed_s"] = max(1, int(round((now_ms - started_ms) / 1000.0)))
            else:
                item["elapsed_s"] = item.get("duration_s") or 0
            enriched.append(item)
        return {
            "active_count": active_cnt,
            "items": enriched[:18],
        }

    def _sync_unified_skills_index(self) -> None:
        """Keep one lightweight `skills-index.json` catalog synced for Core, FastPath & Live Voice."""
        try:
            kb_raw = _read_private_json(self.knowledge_bank_file, {"items": {}})
            kb_items = kb_raw.get("items") if isinstance(kb_raw.get("items"), dict) else {}
            payload = {
                "contract": "EvaUnifiedSkillsIndex/v1",
                "updated_at": _utc_now_iso(),
                "custom_capabilities": self.list_capabilities(),
                "learned_skills": HermesWorkingMemoryStore(self.mp_dir).list_skills(),
                "vault_services": [
                    {
                        "service_id": s["service_id"],
                        "title": s["title"],
                        "service_kind": s["service_kind"],
                        "has_credential": s["has_credential"],
                    }
                    for s in self.list_services()
                ],
                "knowledge_bank_titles": [
                    str(v.get("title") or "")
                    for v in kb_items.values()
                    if isinstance(v, dict) and v.get("title")
                ][:40],
            }
            _write_private_json(self.skills_index_file, payload)
        except Exception:
            pass

    def _sanitize_services_unlocked(self, services: dict[str, Any], *, preferred_sid: str = "") -> tuple[dict[str, Any], bool]:
        """Auto-migrate legacy `rest_api` `smb://`/`ssh://` entries and prune duplicate unverified ghost records."""
        changed = False
        cleaned: dict[str, dict[str, Any]] = {}
        for sid, cfg in services.items():
            if not isinstance(cfg, dict):
                changed = True
                continue
            item = dict(cfg)
            raw_u = str(item.get("base_url") or "").strip()
            low_u = raw_u.lower()
            cur_k = str(item.get("service_kind") or "rest_api")
            if cur_k == "rest_api" and (low_u.startswith(("smb://", "cifs://")) or raw_u.startswith("\\\\")):
                item["service_kind"] = "smb"
                if raw_u.startswith("\\\\"):
                    item["base_url"] = "smb://" + raw_u.lstrip("\\").replace("\\", "/")
                changed = True
            elif cur_k == "rest_api" and low_u.startswith(("ssh://", "sftp://")):
                item["service_kind"] = "ssh"
                changed = True
            cleaned[sid] = item

        # Prune unverified duplicate ghost records pointing to the exact same `(service_kind, host, path)`
        by_endpoint: dict[tuple[str, str], list[str]] = {}
        for sid, item in cleaned.items():
            u_norm = str(item.get("base_url") or "").strip().lower().rstrip("/")
            ep_key = (str(item.get("service_kind") or ""), u_norm)
            if u_norm:
                by_endpoint.setdefault(ep_key, []).append(sid)
        vault_meta_keys: set[str] = set()
        try:
            vault_meta_keys = set(self.vault.list_metadata().keys())
        except Exception:
            pass
        for _ep, sids in by_endpoint.items():
            if len(sids) <= 1:
                continue
            keeper = next(
                (s for s in sids if s == preferred_sid),
                next(
                    (s for s in sids if cleaned[s].get("verified")),
                    next((s for s in sids if s in vault_meta_keys), sids[-1]),
                ),
            )
            for s in sids:
                if s != keeper and not cleaned[s].get("verified"):
                    cleaned.pop(s, None)
                    changed = True
        return cleaned, changed

    def list_services(self) -> list[dict[str, Any]]:
        with self._lock:
            raw = _read_private_json(self.services_file, {"services": {}})
            raw_svcs = raw.get("services") if isinstance(raw.get("services"), dict) else {}
            services, migrated = self._sanitize_services_unlocked(dict(raw_svcs))
            if migrated:
                _write_private_json(self.services_file, {"services": services})
        vault_meta = self.vault.list_metadata()
        out: list[dict[str, Any]] = []
        for sid, cfg in sorted(services.items()):
            if not isinstance(cfg, dict):
                continue
            v_entry = vault_meta.get(sid)
            out.append(
                {
                    "service_id": sid,
                    "title": str(cfg.get("title") or sid),
                    "service_kind": str(cfg.get("service_kind") or "rest_api"),
                    "base_url": str(cfg.get("base_url") or ""),
                    "auth_mode": str(cfg.get("auth_mode") or "api_key"),
                    "smtp_url": str(cfg.get("smtp_url") or ""),
                    "header_name": str(cfg.get("header_name") or ""),
                    "verify_tls": bool(cfg.get("verify_tls", False)),
                    "has_credential": bool(v_entry) or cfg.get("auth_mode") == "ics_url",
                    "has_username": bool(v_entry and v_entry.get("has_username")),
                    "verified": bool(cfg.get("verified", False)),
                    "last_summary": str(cfg.get("last_summary") or ""),
                    "updated_at": str(cfg.get("updated_at") or ""),
                }
            )
        return out

    def get_pending_connection(self) -> dict[str, Any] | None:
        data = _read_private_json(self.pending_file, {})
        if not data or not data.get("service_id"):
            return None
        exp = data.get("expires_epoch")
        if not isinstance(exp, int) or exp <= int(time.time()):
            self.clear_pending_connection()
            return None
        return data

    def clear_pending_connection(self, service_id: str | None = None) -> None:
        if not self.pending_file.is_file():
            return
        if service_id:
            cur = _read_private_json(self.pending_file, {})
            if cur and cur.get("service_id") != service_id:
                return
        try:
            self.pending_file.unlink()
        except OSError:
            pass

    def list_connection_goals(self) -> list[dict[str, Any]]:
        raw = _read_private_json(self.connection_goals_file, {"goals": {}})
        goals = raw.get("goals") if isinstance(raw.get("goals"), dict) else {}
        out = [dict(v) for v in goals.values() if isinstance(v, dict) and v.get("service_id")]
        out.sort(key=lambda x: str(x.get("updated_at") or x.get("requested_at") or ""), reverse=True)
        return out[:16]

    def record_connection_request(self, args: dict[str, Any]) -> dict[str, Any]:
        sid = _slugify_id(str(args.get("service_id") or "service"))
        kind = str(args.get("service_kind") or "rest_api")
        default_url = str(args.get("default_url") or "").strip()
        low_def = default_url.lower()
        if low_def.startswith(("smb://", "cifs://")) or default_url.startswith("\\\\"):
            kind = "smb"
        elif low_def.startswith(("ssh://", "sftp://")):
            kind = "ssh"
        if not default_url and kind in {"unifi_network", "unifi_protect"}:
            det = detect_local_unifi_console()
            default_url = det["url"]
        now_iso = _utc_now_iso()
        req = {
            "contract": "EvaPendingConnectionRequest/v1",
            "service_id": sid,
            "title": str(args.get("title") or sid)[:80],
            "service_kind": kind,
            "default_url": default_url[:260],
            "auth_mode": str(args.get("auth_mode") or "api_key"),
            "instructions_nl": str(args.get("instructions_nl") or "")[:400],
            "requested_at": now_iso,
            "expires_epoch": int(time.time()) + 600,
        }
        _write_private_json(self.pending_file, req)

        # Persist durable follow-up context (`connection-goals.json`) linking the active user request to this connection!
        try:
            active_prompt = ""
            led_doc = _read_private_json(self.task_ledger_file, {"tasks": []})
            for t_row in led_doc.get("tasks") or []:
                if isinstance(t_row, dict) and t_row.get("prompt") and not str(t_row.get("task_id") or "").startswith("tsk_bg_"):
                    active_prompt = str(t_row["prompt"]).strip()[:320]
                    break
            goal_txt = str(
                args.get("doel_na_koppeling")
                or args.get("reason_nl")
                or args.get("why_nl")
                or args.get("goal_nl")
                or ""
            ).strip()[:360]
            if not goal_txt:
                parts_g = [x for x in (active_prompt, req["title"], req["instructions_nl"]) if x]
                goal_txt = " — ".join(parts_g)[:420]
            with self._lock:
                g_doc = _read_private_json(self.connection_goals_file, {"goals": {}})
                goals_map = dict(g_doc.get("goals") or {})
                prev_g = goals_map.get(sid) if isinstance(goals_map.get(sid), dict) else {}
                goals_map[sid] = {
                    "service_id": sid,
                    "service_kind": kind,
                    "title": req["title"],
                    "default_url": req["default_url"],
                    "goal_nl": goal_txt or str(prev_g.get("goal_nl") or req["title"]),
                    "status": "waiting_credentials",
                    "requested_at": str(prev_g.get("requested_at") or now_iso),
                    "updated_at": now_iso,
                }
                _write_private_json(self.connection_goals_file, {"goals": goals_map})
        except Exception:
            pass
        extra_note = (
            "Het koppelvak staat nu rechts op het scherm open met het vinkje voor zowel UniFi Netwerk als UniFi Protect standaard AAN (één UniFi OS API-Key koppelt beide direct; roep request_owner_connection niet nogmaals aan)."
            if kind in {"unifi_network", "unifi_protect"}
            else "Het beveiligde koppelvak staat nu rechts op het scherm open."
        )
        return {
            "ok": True,
            "status": "connection_card_opened_on_stage",
            "note_nl": extra_note,
            "request": req,
        }

    def save_and_verify_service(
        self,
        *,
        service_id: str,
        title: str,
        service_kind: str,
        base_url: str,
        auth_mode: str = "api_key",
        username: str = "",
        secret: str = "",
        smtp_url: str = "",
        header_name: str = "",
        verify_tls: bool = False,
        run_probe: bool = True,
    ) -> dict[str, Any]:
        sid = _slugify_id(service_id)
        if not _SERVICE_ID_RE.fullmatch(sid):
            raise ValueError("Ongeldig dienst-ID (gebruik bijv. unifi_network of agenda)")
        clean_url = base_url.strip()
        if not clean_url:
            raise ValueError("Vul het adres of de server-URL in")
        low_url = clean_url.lower()
        # Auto-correct protocol vs service_kind so smb:// or ssh:// NEVER gets stuck under rest_api!
        if low_url.startswith(("smb://", "cifs://")) or clean_url.startswith("\\\\") or service_kind == "samba":
            service_kind = "smb"
            if clean_url.startswith("\\\\"):
                clean_url = "smb://" + clean_url.lstrip("\\").replace("\\", "/")
        elif low_url.startswith(("ssh://", "sftp://")) or service_kind == "sftp":
            service_kind = "ssh"
        if service_kind not in {
            "unifi_network",
            "unifi_protect",
            "calendar",
            "email",
            "smb",
            "ssh",
            "rest_api",
            "openai_realtime",
            "gemini_live",
        }:
            raise ValueError("Onbekend diensttype")
        if service_kind == "rest_api" and not low_url.startswith(("http://", "https://")):
            raise ValueError("Gebruik voor `rest_api` een `http://` of `https://` adres (of `smb://` / `ssh://` voor bestands-/shelltoegang)")

        if secret.strip():
            self.vault.store_secret(
                device_id=sid,
                secret_value=secret.strip(),
                credential_kind=auth_mode,
                username=username.strip(),
                require_tls=clean_url.lower().startswith(("https://", "imaps://")),
            )
        elif auth_mode != "ics_url" and sid not in self.vault.list_metadata():
            raise ValueError("Vul de API-sleutel of het wachtwoord in voor de versleutelde kluis")

        with self._lock:
            raw = _read_private_json(self.services_file, {"services": {}})
            services = dict(raw.get("services") or {})
            prev = services.get(sid) if isinstance(services.get(sid), dict) else {}
            services[sid] = {
                "service_id": sid,
                "title": (title.strip() or prev.get("title") or sid)[:80],
                "service_kind": service_kind,
                "base_url": clean_url[:260],
                "auth_mode": auth_mode,
                "smtp_url": (smtp_url.strip() or prev.get("smtp_url") or "")[:260],
                "header_name": (header_name.strip() or prev.get("header_name") or "")[:64],
                "verify_tls": bool(verify_tls),
                "verified": bool(prev.get("verified", False)),
                "last_summary": str(prev.get("last_summary") or ""),
                "updated_at": _utc_now_iso(),
            }
            services, _ = self._sanitize_services_unlocked(services, preferred_sid=sid)
            _write_private_json(self.services_file, {"services": services})

        # Transition any pending connection goal for this service_id or service_kind to `ready_to_execute`!
        try:
            with self._lock:
                g_doc = _read_private_json(self.connection_goals_file, {"goals": {}})
                goals_map = dict(g_doc.get("goals") or {})
                now_g = _utc_now_iso()
                matched_g = False
                for gk, gv in list(goals_map.items()):
                    if isinstance(gv, dict) and (gk == sid or gv.get("service_kind") == service_kind):
                        gv["connected_service_id"] = sid
                        gv["status"] = "ready_to_execute"
                        gv["connected_at"] = now_g
                        gv["updated_at"] = now_g
                        matched_g = True
                if matched_g:
                    _write_private_json(self.connection_goals_file, {"goals": goals_map})
        except Exception:
            pass

        summary_nl = f"{title or sid} opgeslagen in versleutelde kluis."
        probe_data: dict[str, Any] = {}
        if run_probe and service_kind not in {"openai_realtime", "gemini_live"}:
            default_op = {
                "unifi_network": "summary",
                "unifi_protect": "summary",
                "calendar": "upcoming",
                "email": "inbox_summary",
                "smb": "list",
                "ssh": "exec",
                "rest_api": "request",
            }[service_kind]
            probe_params = (
                {"method": "GET", "path": "/"}
                if service_kind == "rest_api"
                else ({"command": "uname -a"} if service_kind == "ssh" else {})
            )
            res = self.execute_service(sid, default_op, probe_params)
            if not res.get("ok", False):
                raise ValueError(str(res.get("message_nl") or "Verbindingstest mislukt"))
            summary_nl = str(res.get("summary_nl") or summary_nl)
            probe_data = res
            with self._lock:
                raw2 = _read_private_json(self.services_file, {"services": {}})
                if isinstance(raw2.get("services"), dict) and sid in raw2["services"]:
                    raw2["services"][sid]["verified"] = True
                    raw2["services"][sid]["last_summary"] = summary_nl[:200]
                    _write_private_json(self.services_file, raw2)

        self.clear_pending_connection(sid)
        return {
            "ok": True,
            "service_id": sid,
            "summary_nl": summary_nl,
            "probe": probe_data,
        }

    def remove_service(self, service_id: str) -> dict[str, Any]:
        sid = _slugify_id(service_id)
        self.vault.delete_secret(sid)
        with self._lock:
            raw = _read_private_json(self.services_file, {"services": {}})
            services = dict(raw.get("services") or {})
            services.pop(sid, None)
            _write_private_json(self.services_file, {"services": services})
        self.clear_pending_connection(sid)
        return {"ok": True, "removed": sid}

    def _get_credentials(self, service_id: str) -> tuple[str, str]:
        return self.vault.use_secret_for_approved_device(
            device_id=service_id,
            is_device_approved=True,
            callback=lambda u, s: (u, s),
        )

    def _load_service_cfg(self, service_id: str) -> dict[str, Any] | None:
        raw = _read_private_json(self.services_file, {"services": {}})
        services = raw.get("services") if isinstance(raw.get("services"), dict) else {}
        cfg = services.get(service_id)
        return dict(cfg) if isinstance(cfg, dict) else None

    # --- Protocol Drivers ---

    @staticmethod
    def _ssl_context(verify_tls: bool) -> ssl.SSLContext:
        ctx = ssl.create_default_context()
        if not verify_tls:
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
        return ctx

    def _http_request(
        self,
        base_url: str,
        method: str,
        path: str,
        *,
        headers: dict[str, str] | None = None,
        body_bytes: bytes | None = None,
        verify_tls: bool = False,
        timeout: float = 8.0,
    ) -> tuple[int, dict[str, str], bytes]:
        target = path if path.startswith(("http://", "https://")) else urljoin(base_url.rstrip("/") + "/", path.lstrip("/"))
        parsed = urlsplit(target)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise ValueError("Ongeldig HTTP/HTTPS-doeladres")
        conn_cls = http.client.HTTPSConnection if parsed.scheme == "https" else http.client.HTTPConnection
        kw: dict[str, Any] = {"timeout": timeout}
        if parsed.scheme == "https":
            kw["context"] = self._ssl_context(verify_tls)
        conn = conn_cls(parsed.hostname, port=parsed.port, **kw)
        try:
            req_path = parsed.path or "/"
            if parsed.query:
                req_path = f"{req_path}?{parsed.query}"
            req_hdrs = {"User-Agent": "Eva2-Universal-Connector/1.0", "Connection": "close"}
            if headers:
                req_hdrs.update(headers)
            conn.request(method.upper(), req_path, body=body_bytes, headers=req_hdrs)
            resp = conn.getresponse()
            raw = resp.read(5 * 1024 * 1024)
            out_hdrs = {k.lower(): v for k, v in resp.getheaders()}
            return resp.status, out_hdrs, raw
        finally:
            conn.close()

    def _unifi_headers(self, cfg: dict[str, Any], user: str, secret: str) -> dict[str, str]:
        base_url = str(cfg["base_url"]).rstrip("/")
        verify_tls = bool(cfg.get("verify_tls", False))
        auth_mode = str(cfg.get("auth_mode") or "api_key")
        if auth_mode == "api_key" or not user:
            return {"X-API-KEY": secret, "Accept": "application/json"}
        # Local UniFi OS username + password login
        login_body = json.dumps({"username": user, "password": secret, "rememberMe": False}).encode("utf-8")
        for login_path in ("/api/auth/login", "/api/login"):
            status, hdrs, _ = self._http_request(
                base_url,
                "POST",
                login_path,
                headers={"Content-Type": "application/json", "Accept": "application/json"},
                body_bytes=login_body,
                verify_tls=verify_tls,
            )
            if status in {200, 204}:
                cookie = hdrs.get("set-cookie", "").split(";", 1)[0]
                out = {"Accept": "application/json"}
                if cookie:
                    out["Cookie"] = cookie
                csrf = hdrs.get("x-csrf-token") or hdrs.get("x-updated-csrf-token")
                if csrf:
                    out["X-CSRF-Token"] = csrf
                return out
        raise ValueError("Inloggen op UniFi Console geweigerd (controleer lokale gebruikersnaam/wachtwoord of gebruik een UniFi API-Key)")

    def _exec_unifi_network(self, sid: str, cfg: dict[str, Any], op: str, params: dict[str, Any]) -> dict[str, Any]:
        user, secret = self._get_credentials(sid)
        hdrs = self._unifi_headers(cfg, user, secret)
        base_url = str(cfg["base_url"]).rstrip("/")
        verify_tls = bool(cfg.get("verify_tls", False))

        def _get_json(paths: tuple[str, ...]) -> Any:
            last_status = 0
            for p in paths:
                st, _, raw = self._http_request(base_url, "GET", p, headers=hdrs, verify_tls=verify_tls)
                last_status = st
                if st == 200 and raw:
                    return json.loads(raw.decode("utf-8", errors="replace"))
            raise ValueError(f"UniFi Network gaf HTTP {last_status} op {base_url}")

        if op == "request":
            method = str(params.get("method") or "GET").upper()
            path = str(params.get("path") or "/proxy/network/api/s/default/stat/health")
            body = params.get("body")
            b_bytes = json.dumps(body).encode("utf-8") if body is not None else None
            if b_bytes:
                hdrs = {**hdrs, "Content-Type": "application/json"}
            st, _, raw = self._http_request(base_url, method, path, headers=hdrs, body_bytes=b_bytes, verify_tls=verify_tls)
            parsed = json.loads(raw.decode("utf-8", errors="replace")) if raw else {}
            return {"ok": st < 400, "http_status": st, "data": parsed}

        if op == "clients":
            data = _get_json(("/proxy/network/api/s/default/stat/sta", "/api/s/default/stat/sta"))
            rows = data.get("data") if isinstance(data, dict) else []
            clients = [
                {
                    "name": str(c.get("name") or c.get("hostname") or c.get("mac") or "Apparaat")[:48],
                    "ip": str(c.get("ip") or c.get("last_ip") or ""),
                    "essid": str(c.get("essid") or ("bekabeld" if c.get("is_wired") else "")),
                    "is_wired": bool(c.get("is_wired", False)),
                    "signal_dbm": c.get("signal"),
                }
                for c in (rows or [])[:40]
                if isinstance(c, dict)
            ]
            return {
                "ok": True,
                "client_count": len(rows or []),
                "clients": clients,
                "summary_nl": f"UniFi Netwerk: {len(rows or [])} actieve apparaten verbonden.",
            }

        if op == "devices":
            data = _get_json(("/proxy/network/api/s/default/stat/device", "/api/s/default/stat/device"))
            rows = data.get("data") if isinstance(data, dict) else []
            devs = [
                {
                    "name": str(d.get("name") or d.get("model") or "UniFi")[:48],
                    "model": str(d.get("model") or ""),
                    "ip": str(d.get("ip") or ""),
                    "state": "online" if d.get("state") == 1 else "offline",
                    "num_sta": d.get("num_sta", 0),
                }
                for d in (rows or [])[:30]
                if isinstance(d, dict)
            ]
            return {
                "ok": True,
                "device_count": len(devs),
                "devices": devs,
                "summary_nl": f"UniFi Netwerk: {len(devs)} netwerkapparaten (switches/AP's/gateway).",
            }

        # summary (supports both official Integration v1 API and classic stat endpoints)
        try:
            health_res = _get_json(("/proxy/network/api/s/default/stat/health", "/api/s/default/stat/health"))
            subsystems = {
                str(h.get("subsystem")): {
                    "status": h.get("status"),
                    "num_user": h.get("num_user"),
                    "wan_ip": h.get("wan_ip"),
                    "isp_name": h.get("isp_name"),
                }
                for h in (health_res.get("data") or [])
                if isinstance(h, dict) and h.get("subsystem")
            }
            wlan_users = (subsystems.get("wlan") or {}).get("num_user") or 0
            lan_users = (subsystems.get("lan") or {}).get("num_user") or 0
            return {
                "ok": True,
                "subsystems": subsystems,
                "summary_nl": (
                    f"UniFi Netwerk verbonden op {base_url} "
                    f"({wlan_users} wifi-apparaten, {lan_users} bekabelde apparaten actief)."
                ),
            }
        except Exception:
            sites_res = _get_json(("/proxy/network/integration/v1/sites",))
            sites = sites_res.get("data") if isinstance(sites_res, dict) else []
            return {
                "ok": True,
                "sites": (sites or [])[:10],
                "summary_nl": f"UniFi Network Integration API verbonden op {base_url} ({len(sites or [])} site(s) gevonden).",
            }

    def _exec_unifi_protect(self, sid: str, cfg: dict[str, Any], op: str, params: dict[str, Any]) -> dict[str, Any]:
        user, secret = self._get_credentials(sid)
        hdrs = self._unifi_headers(cfg, user, secret)
        base_url = str(cfg["base_url"]).rstrip("/")
        verify_tls = bool(cfg.get("verify_tls", False))

        if op == "request":
            method = str(params.get("method") or "GET").upper()
            path = str(params.get("path") or "/proxy/protect/integration/v1/cameras")
            st, _, raw = self._http_request(base_url, method, path, headers=hdrs, verify_tls=verify_tls)
            parsed = json.loads(raw.decode("utf-8", errors="replace")) if raw else {}
            return {"ok": st < 400, "http_status": st, "data": parsed}

        # Try official Protect Integration v1 first, fallback to /proxy/protect/api/bootstrap
        cameras_out: list[dict[str, Any]] = []
        st, _, raw = self._http_request(
            base_url, "GET", "/proxy/protect/integration/v1/cameras", headers=hdrs, verify_tls=verify_tls
        )
        if st == 200 and raw:
            rows = json.loads(raw.decode("utf-8", errors="replace"))
            if isinstance(rows, dict):
                rows = rows.get("data") or rows.get("cameras") or []
            if isinstance(rows, list):
                for c in rows[:32]:
                    if isinstance(c, dict):
                        cameras_out.append(
                            {
                                "id": str(c.get("id") or ""),
                                "name": str(c.get("name") or "Camera")[:48],
                                "state": str(c.get("state") or ""),
                                "is_mic_enabled": c.get("isMicEnabled"),
                                "smart_detect_types": (c.get("smartDetectSettings") or {}).get("objectTypes", []),
                            }
                        )
        else:
            st2, _, raw2 = self._http_request(
                base_url, "GET", "/proxy/protect/api/bootstrap", headers=hdrs, verify_tls=verify_tls
            )
            if st2 != 200 or not raw2:
                raise ValueError(f"UniFi Protect niet bereikbaar of sleutel ongeldig (HTTP {st}/{st2})")
            boot = json.loads(raw2.decode("utf-8", errors="replace"))
            for c in (boot.get("cameras") or [])[:32]:
                if isinstance(c, dict):
                    cameras_out.append(
                        {
                            "id": str(c.get("id") or ""),
                            "name": str(c.get("name") or "Camera")[:48],
                            "state": str(c.get("state") or ""),
                            "is_motion_detected": bool(c.get("isMotionDetected", False)),
                            "last_motion": c.get("lastMotion"),
                        }
                    )

        if op == "events":
            st_e, _, raw_e = self._http_request(
                base_url,
                "GET",
                "/proxy/protect/api/events?limit=15&orderDirection=DESC",
                headers=hdrs,
                verify_tls=verify_tls,
            )
            events_list: list[dict[str, Any]] = []
            if st_e == 200 and raw_e:
                ev_rows = json.loads(raw_e.decode("utf-8", errors="replace"))
                if isinstance(ev_rows, list):
                    for ev in ev_rows[:15]:
                        if isinstance(ev, dict):
                            events_list.append(
                                {
                                    "type": str(ev.get("type") or ""),
                                    "camera": str(ev.get("camera") or ""),
                                    "smart_detect": ev.get("smartDetectTypes") or [],
                                    "start": ev.get("start"),
                                }
                            )
            return {
                "ok": True,
                "cameras": cameras_out,
                "events": events_list,
                "summary_nl": f"UniFi Protect: {len(events_list)} recente gebeurtenissen en {len(cameras_out)} camera's.",
            }

        online_cnt = sum(1 for c in cameras_out if str(c.get("state")).upper() == "CONNECTED")
        return {
            "ok": True,
            "camera_count": len(cameras_out),
            "online_count": online_cnt,
            "cameras": cameras_out,
            "summary_nl": f"UniFi Protect verbonden op {base_url}: {len(cameras_out)} camera's gevonden ({online_cnt} online).",
        }

    @staticmethod
    def _parse_ics_events(ics_text: str, *, max_days: int = 14) -> list[dict[str, str]]:
        unfolded = re.sub(r"\r?\n[ \t]", "", ics_text or "")
        events: list[dict[str, str]] = []
        now_str = datetime.now(UTC).strftime("%Y%m%d")
        cutoff_str = (datetime.now(UTC) + timedelta(days=max(1, min(max_days, 90)))).strftime("%Y%m%d")
        in_ev = False
        cur: dict[str, str] = {}
        for line in unfolded.splitlines():
            stripped = line.strip()
            if stripped == "BEGIN:VEVENT":
                in_ev = True
                cur = {}
            elif stripped == "END:VEVENT" and in_ev:
                in_ev = False
                dt_start = cur.get("DTSTART", "")
                date_key = re.sub(r"[^0-9]", "", dt_start)[:8]
                if not date_key or (now_str <= date_key <= cutoff_str):
                    events.append(
                        {
                            "summary": cur.get("SUMMARY", "(Zonder titel)")[:140],
                            "start": dt_start[:32],
                            "end": cur.get("DTEND", "")[:32],
                            "location": cur.get("LOCATION", "")[:120],
                        }
                    )
            elif in_ev and ":" in stripped:
                raw_k, val = stripped.split(":", 1)
                prop = raw_k.split(";", 1)[0].upper()
                if prop in {"SUMMARY", "DTSTART", "DTEND", "LOCATION"}:
                    cur[prop] = val.replace("\\n", " ").replace("\\,", ",").strip()
        events.sort(key=lambda e: e["start"])
        return events[:30]

    def _exec_calendar(self, sid: str, cfg: dict[str, Any], op: str, params: dict[str, Any]) -> dict[str, Any]:
        base_url = str(cfg["base_url"]).strip()
        if base_url.startswith("webcal://"):
            base_url = "https://" + base_url[len("webcal://") :]
        auth_mode = str(cfg.get("auth_mode") or "basic_auth")
        verify_tls = bool(cfg.get("verify_tls", True))
        hdrs: dict[str, str] = {}

        if auth_mode != "ics_url" and sid in self.vault.list_metadata():
            user, secret = self._get_credentials(sid)
            if auth_mode == "bearer_token" or not user:
                hdrs["Authorization"] = f"Bearer {secret}"
            else:
                tok = base64.b64encode(f"{user}:{secret}".encode("utf-8")).decode("ascii")
                hdrs["Authorization"] = f"Basic {tok}"

        days = 1 if op == "today" else int(params.get("days") or 14)

        if op == "create_event":
            if auth_mode == "ics_url":
                return {
                    "ok": False,
                    "message_nl": "Een alleen-lezen ICS-link kan geen nieuwe afspraken schrijven; koppel via CalDAV om ook afspraken toe te voegen.",
                }
            summary = str(params.get("summary") or "Afspraak").strip()[:140]
            start_iso = re.sub(r"[-:]", "", str(params.get("start_iso") or "")).split(".")[0]
            end_iso = re.sub(r"[-:]", "", str(params.get("end_iso") or "")).split(".")[0]
            location = str(params.get("location") or "").strip()[:120]
            if len(start_iso) < 8:
                raise ValueError("Geef start_iso op (bijv. 2026-12-01T14:00:00Z)")
            if len(end_iso) < 8:
                end_iso = start_iso
            uid = f"eva-{uuid4()}@local"
            stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
            ics_payload = (
                "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//Eva2//NL\r\nBEGIN:VEVENT\r\n"
                f"UID:{uid}\r\nDTSTAMP:{stamp}\r\nDTSTART:{start_iso}\r\nDTEND:{end_iso}\r\n"
                f"SUMMARY:{summary}\r\nLOCATION:{location}\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"
            ).encode("utf-8")
            put_path = base_url.rstrip("/") + f"/{quote(uid)}.ics"
            st, _, _ = self._http_request(
                put_path,
                "PUT",
                put_path,
                headers={**hdrs, "Content-Type": "text/calendar; charset=utf-8"},
                body_bytes=ics_payload,
                verify_tls=verify_tls,
            )
            if st not in {200, 201, 204}:
                raise ValueError(f"CalDAV weigerde nieuwe afspraak (HTTP {st})")
            return {
                "ok": True,
                "uid": uid,
                "summary_nl": f"Afspraak '{summary}' toegevoegd aan je agenda.",
            }

        # Read ICS directly or query CalDAV REPORT
        if auth_mode == "ics_url" or base_url.lower().endswith(".ics") or "basic.ics" in base_url.lower():
            st, _, raw = self._http_request(base_url, "GET", base_url, headers=hdrs, verify_tls=verify_tls)
            if st != 200:
                raise ValueError(f"Agenda-feed gaf HTTP {st}")
            events = self._parse_ics_events(raw.decode("utf-8", errors="replace"), max_days=days)
            return {
                "ok": True,
                "events": events,
                "summary_nl": f"Agenda gekoppeld ({len(events)} afspraken in de komende {days} dagen).",
            }

        t_min = datetime.now(UTC).strftime("%Y%m%dT000000Z")
        t_max = (datetime.now(UTC) + timedelta(days=max(1, min(days, 60)))).strftime("%Y%m%dT235959Z")
        report_xml = (
            '<?xml version="1.0" encoding="utf-8" ?>'
            '<C:calendar-query xmlns:D="DAV:" xmlns:C="urn:ietf:params:xml:ns:caldav">'
            "<D:prop><D:getetag/><C:calendar-data/></D:prop>"
            "<C:filter><C:comp-filter name=\"VCALENDAR\">"
            f'<C:comp-filter name="VEVENT"><C:time-range start="{t_min}" end="{t_max}"/></C:comp-filter>'
            "</C:comp-filter></C:filter></C:calendar-query>"
        ).encode("utf-8")
        st, _, raw = self._http_request(
            base_url,
            "REPORT",
            base_url,
            headers={**hdrs, "Depth": "1", "Content-Type": "application/xml; charset=utf-8"},
            body_bytes=report_xml,
            verify_tls=verify_tls,
        )
        if st not in {200, 207}:
            # Fallback to PROPFIND check so root CalDAV URLs also verify cleanly
            st_p, _, _ = self._http_request(
                base_url,
                "PROPFIND",
                base_url,
                headers={**hdrs, "Depth": "0", "Content-Type": "application/xml; charset=utf-8"},
                body_bytes=b'<?xml version="1.0"?><d:propfind xmlns:d="DAV:"><d:prop><d:displayname/></d:prop></d:propfind>',
                verify_tls=verify_tls,
            )
            if st_p not in {200, 207}:
                raise ValueError(f"CalDAV-agenda weigerde verbinding (HTTP {st}/{st_p})")
            return {
                "ok": True,
                "events": [],
                "summary_nl": "CalDAV-server geverifieerd (tip: gebruik de specifieke agenda-collectie-URL voor directe afspraken).",
            }
        xml_txt = raw.decode("utf-8", errors="replace")
        ics_chunks = re.findall(r"BEGIN:VCALENDAR.*?END:VCALENDAR", xml_txt, flags=re.DOTALL)
        events = self._parse_ics_events("\n".join(ics_chunks), max_days=days)
        return {
            "ok": True,
            "events": events,
            "summary_nl": f"CalDAV-agenda verbonden ({len(events)} afspraken in de komende {days} dagen).",
        }

    @staticmethod
    def _decode_mime_words(raw: str) -> str:
        parts: list[str] = []
        for chunk, enc in decode_header(raw or ""):
            if isinstance(chunk, bytes):
                parts.append(chunk.decode(enc or "utf-8", errors="replace"))
            else:
                parts.append(str(chunk))
        return "".join(parts).strip()

    def _exec_email(self, sid: str, cfg: dict[str, Any], op: str, params: dict[str, Any]) -> dict[str, Any]:
        user, secret = self._get_credentials(sid)
        if not user:
            raise ValueError("E-mailadres / gebruikersnaam ontbreekt voor e-mailkoppeling")
        parsed_imap = urlsplit(
            cfg["base_url"] if "://" in str(cfg["base_url"]) else f"imaps://{cfg['base_url']}"
        )
        imap_host = parsed_imap.hostname or ""
        imap_port = parsed_imap.port or 993

        if op == "send_email":
            to_addr = str(params.get("to") or "").strip()
            subj = str(params.get("subject") or "").strip()[:200]
            body_txt = str(params.get("text") or params.get("body") or "").strip()[:8000]
            if not to_addr or "@" not in to_addr or not subj:
                raise ValueError("Geef 'to' (ontvanger) en 'subject' op om een e-mail te versturen")
            raw_smtp = str(cfg.get("smtp_url") or "").strip()
            if not raw_smtp:
                smtp_host = imap_host.replace("imap.", "smtp.")
                smtp_port = 465
                use_ssl = True
            else:
                ps = urlsplit(raw_smtp if "://" in raw_smtp else f"smtps://{raw_smtp}")
                smtp_host = ps.hostname or imap_host.replace("imap.", "smtp.")
                smtp_port = ps.port or (465 if ps.scheme == "smtps" else 587)
                use_ssl = ps.scheme == "smtps" or smtp_port == 465
            msg = EmailMessage()
            msg["From"] = user
            msg["To"] = to_addr
            msg["Subject"] = subj
            msg.set_content(body_txt)
            if use_ssl:
                with smtplib.SMTP_SSL(smtp_host, smtp_port, timeout=10.0) as srv:
                    srv.login(user, secret)
                    srv.send_message(msg)
            else:
                with smtplib.SMTP(smtp_host, smtp_port, timeout=10.0) as srv:
                    srv.starttls()
                    srv.login(user, secret)
                    srv.send_message(msg)
            return {"ok": True, "summary_nl": f"E-mail '{subj}' verzonden naar {to_addr}."}

        with imaplib.IMAP4_SSL(imap_host, imap_port, timeout=9.0) as client:
            client.login(user, secret)
            client.select("INBOX", readonly=True)

            if op == "read_message":
                uid = str(params.get("uid") or "").strip()
                if not uid.isdigit():
                    raise ValueError("Geef een geldig numeriek bericht-ID op")
                _, msg_data = client.uid("fetch", uid, "(RFC822)")
                raw_bytes = msg_data[0][1] if msg_data and isinstance(msg_data[0], tuple) else b""
                parsed_msg = email.message_from_bytes(raw_bytes)
                plain_body = ""
                if parsed_msg.is_multipart():
                    for part in parsed_msg.walk():
                        if part.get_content_type() == "text/plain" and not part.get("Content-Disposition"):
                            payload = part.get_payload(decode=True) or b""
                            plain_body = payload.decode(part.get_content_charset() or "utf-8", errors="replace")
                            break
                else:
                    payload = parsed_msg.get_payload(decode=True) or b""
                    plain_body = payload.decode(parsed_msg.get_content_charset() or "utf-8", errors="replace")
                return {
                    "ok": True,
                    "uid": uid,
                    "from": self._decode_mime_words(parsed_msg.get("From", ""))[:140],
                    "subject": self._decode_mime_words(parsed_msg.get("Subject", ""))[:180],
                    "date": str(parsed_msg.get("Date") or "")[:64],
                    "body_preview": plain_body.strip()[:3500],
                }

            _, unseen_data = client.uid("search", None, "UNSEEN")
            unseen_uids = (unseen_data[0].decode("ascii", errors="ignore").split() if unseen_data and unseen_data[0] else [])
            if op == "search" and params.get("query"):
                q_clean = re.sub(r'["\\\r\n]', " ", str(params["query"])).strip()[:80]
                _, search_data = client.uid("search", None, f'(OR SUBJECT "{q_clean}" FROM "{q_clean}")')
                target_uids = (search_data[0].decode("ascii", errors="ignore").split() if search_data and search_data[0] else [])[-10:]
            else:
                _, all_data = client.uid("search", None, "ALL")
                target_uids = (all_data[0].decode("ascii", errors="ignore").split() if all_data and all_data[0] else [])[-8:]

            messages: list[dict[str, Any]] = []
            for uid in reversed(target_uids):
                _, hdr_data = client.uid("fetch", uid, "(BODY.PEEK[HEADER.FIELDS (FROM SUBJECT DATE)])")
                raw_hdr = hdr_data[0][1] if hdr_data and isinstance(hdr_data[0], tuple) else b""
                m_obj = email.message_from_bytes(raw_hdr)
                messages.append(
                    {
                        "uid": uid,
                        "unread": uid in unseen_uids,
                        "from": self._decode_mime_words(m_obj.get("From", ""))[:120],
                        "subject": self._decode_mime_words(m_obj.get("Subject", ""))[:160],
                        "date": str(m_obj.get("Date") or "")[:60],
                    }
                )
            return {
                "ok": True,
                "unread_count": len(unseen_uids),
                "recent_messages": messages,
                "summary_nl": f"E-mail ({user}) verbonden: {len(unseen_uids)} ongelezen berichten in Postvak IN.",
            }

    def _exec_rest_api(self, sid: str, cfg: dict[str, Any], params: dict[str, Any]) -> dict[str, Any]:
        base_url = str(cfg["base_url"]).rstrip("/")
        auth_mode = str(cfg.get("auth_mode") or "api_key")
        verify_tls = bool(cfg.get("verify_tls", False))
        hdrs: dict[str, str] = {"Accept": "application/json"}
        if sid in self.vault.list_metadata():
            user, secret = self._get_credentials(sid)
            custom_hdr = str(cfg.get("header_name") or "").strip()
            if custom_hdr:
                hdrs[custom_hdr] = secret
            elif auth_mode == "basic_auth" and user:
                b64 = base64.b64encode(f"{user}:{secret}".encode("utf-8")).decode("ascii")
                hdrs["Authorization"] = f"Basic {b64}"
            elif auth_mode == "api_key":
                hdrs["X-API-Key"] = secret
            else:
                hdrs["Authorization"] = f"Bearer {secret}"

        method = str(params.get("method") or "GET").upper()
        if method not in {"GET", "POST", "PUT", "PATCH", "DELETE"}:
            raise ValueError("Alleen GET/POST/PUT/PATCH/DELETE toegestaan")
        path = str(params.get("path") or "/")
        if path.startswith(("http://", "https://")) and not path.startswith(base_url):
            raise PermissionError("Verzoekpad moet binnen het goedgekeurde basisadres van deze dienst blijven")
        body = params.get("body")
        body_bytes = json.dumps(body).encode("utf-8") if body is not None else None
        if body_bytes is not None:
            hdrs["Content-Type"] = "application/json"
        st, _, raw = self._http_request(
            base_url, method, path, headers=hdrs, body_bytes=body_bytes, verify_tls=verify_tls
        )
        txt = raw.decode("utf-8", errors="replace")[:32_000]
        try:
            data: Any = json.loads(txt) if txt else {}
        except ValueError:
            data = {"raw_text": txt[:8000]}
        return {
            "ok": st < 400,
            "http_status": st,
            "data": data,
            "summary_nl": f"Verbonden met {cfg.get('title') or sid} (HTTP {st}).",
        }

    def _call_loopback_module_action(self, operation: str, params: dict[str, Any]) -> dict[str, Any]:
        gw_tok_file = self.runtime_root / "secrets" / "mcp-gateway-token"
        if not gw_tok_file.is_file():
            return {
                "ok": False,
                "message_nl": "Interne module-autorisatie is nog niet klaar.",
            }
        tok = gw_tok_file.read_text(encoding="utf-8").strip()
        wiz_url = os.environ.get("EVA_APPLIANCE_WIZARD_URL", "http://127.0.0.1:8765").rstrip("/")
        parsed = urlsplit(wiz_url)
        conn = http.client.HTTPConnection(parsed.hostname or "127.0.0.1", parsed.port or 8765, timeout=25.0)
        try:
            payload = {"operation": operation, **params}
            conn.request(
                "POST",
                "/internal/v1/appliance/loopback/module-action",
                body=json.dumps(payload).encode("utf-8"),
                headers={
                    "Authorization": f"Bearer {tok}",
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                },
            )
            resp = conn.getresponse()
            raw = resp.read(262_144).decode("utf-8", errors="replace")
            data = json.loads(raw) if raw else {}
            if isinstance(data, dict):
                return data
            return {"ok": resp.status < 400}
        except Exception as exc:
            return {
                "ok": False,
                "message_nl": f"Kon module-actie '{operation}' niet uitvoeren: {exc}",
            }
        finally:
            conn.close()

    def _exec_home_assistant_direct(self, operation: str, params: dict[str, Any]) -> dict[str, Any]:
        """Execute authenticated REST or WebSocket (`ws_rpc`) calls on Home Assistant inside the vault boundary."""
        tok_file = self.runtime_root / "secrets" / "home-assistant-token"
        ha_url = os.environ.get("EVA_HOME_ASSISTANT_URL", "").strip()
        for st_cand in (
            Path("/var/lib/eva2-appliance/appliance-state.json"),
            self.runtime_root.parent / "eva2-appliance" / "appliance-state.json",
        ):
            if st_cand.is_file():
                try:
                    st_doc = json.loads(st_cand.read_text(encoding="utf-8"))
                    ha_url = str((st_doc.get("modules") or {}).get("smart_home", {}).get("url") or ha_url).strip()
                    break
                except Exception:
                    pass
        ha_url = (ha_url or "http://homeassistant.local:8123").rstrip("/")
        if not tok_file.is_file():
            return {
                "ok": False,
                "status": "needs_credentials",
                "service_id": "home_assistant",
                "base_url": ha_url,
                "message_nl": "Home Assistant-token ontbreekt nog in de kluis; roep `request_owner_connection` aan voor `home_assistant`.",
            }
        token = tok_file.read_text(encoding="utf-8").strip()
        op = (operation or "request").strip().lower()

        if op == "ws_rpc":
            import struct

            messages = params.get("messages")
            if not isinstance(messages, list) or not messages:
                return {
                    "ok": False,
                    "message_nl": "Geef `messages` op als lijst van Home Assistant WebSocket commando's (bijv. `[{\"type\":\"assist_pipeline/pipeline/list\"}]`).",
                }
            parsed = urlsplit(ha_url)
            host = parsed.hostname or "127.0.0.1"
            is_tls = parsed.scheme == "https"
            port = parsed.port or (443 if is_tls else 8123)
            ws_path = f"{parsed.path.rstrip('/')}/api/websocket"
            raw_sock: socket.socket | ssl.SSLSocket | None = None
            try:
                tcp = socket.create_connection((host, port), timeout=4.0)
                raw_sock = self._ssl_context(False).wrap_socket(tcp, server_hostname=host) if is_tls else tcp
                raw_sock.settimeout(4.0)
                ws_key = base64.b64encode(os.urandom(16)).decode("ascii")
                handshake = (
                    f"GET {ws_path} HTTP/1.1\r\nHost: {host}:{port}\r\nUpgrade: websocket\r\n"
                    f"Connection: Upgrade\r\nSec-WebSocket-Key: {ws_key}\r\nSec-WebSocket-Version: 13\r\n\r\n"
                ).encode("ascii")
                raw_sock.sendall(handshake)
                hdr_buf = bytearray()
                while b"\r\n\r\n" not in hdr_buf:
                    ch = raw_sock.recv(4096)
                    if not ch:
                        raise ConnectionError("WebSocket handshake onverwacht gesloten")
                    hdr_buf.extend(ch)
                hdr_part, leftover = bytes(hdr_buf).split(b"\r\n\r\n", 1)
                if b" 101 " not in hdr_part.splitlines()[0]:
                    raise ConnectionError("Server weigerde WebSocket upgrade")
                rx_buf = bytearray(leftover)

                def _read_exact(n: int) -> bytes:
                    while len(rx_buf) < n:
                        more = raw_sock.recv(8192)
                        if not more:
                            raise EOFError("ws closed")
                        rx_buf.extend(more)
                    out_b = bytes(rx_buf[:n])
                    del rx_buf[:n]
                    return out_b

                def _ws_recv() -> dict[str, Any]:
                    while True:
                        b0, b1 = _read_exact(2)
                        opcode = b0 & 0x0F
                        masked = bool(b1 & 0x80)
                        ln = b1 & 0x7F
                        if ln == 126:
                            ln = struct.unpack("!H", _read_exact(2))[0]
                        elif ln == 127:
                            ln = struct.unpack("!Q", _read_exact(8))[0]
                        mk = _read_exact(4) if masked else b""
                        pl = bytearray(_read_exact(ln))
                        if masked:
                            for i in range(ln):
                                pl[i] ^= mk[i & 3]
                        if opcode == 0x8:
                            raise EOFError("ws close")
                        if opcode == 0x9:
                            mp = os.urandom(4)
                            raw_sock.sendall(bytes([0x8A, 0x80 | len(pl)]) + mp + bytes(pl[i] ^ mp[i & 3] for i in range(len(pl))))
                            continue
                        if opcode == 0x1:
                            obj = json.loads(pl.decode("utf-8", errors="replace"))
                            return obj if isinstance(obj, dict) else {}

                def _ws_send(obj: dict[str, Any]) -> None:
                    d = json.dumps(obj).encode("utf-8")
                    mk = os.urandom(4)
                    n = len(d)
                    hdr = bytearray([0x81])
                    if n < 126:
                        hdr.append(0x80 | n)
                    elif n < 65536:
                        hdr.append(0x80 | 126)
                        hdr.extend(struct.pack("!H", n))
                    else:
                        hdr.append(0x80 | 127)
                        hdr.extend(struct.pack("!Q", n))
                    raw_sock.sendall(bytes(hdr) + mk + bytes(d[i] ^ mk[i & 3] for i in range(n)))

                _ = _ws_recv()
                _ws_send({"type": "auth", "access_token": token})
                auth_reply = _ws_recv()
                if auth_reply.get("type") != "auth_ok":
                    self.aide2.record_incident(
                        source="home_assistant_ws",
                        error_text=f"Home Assistant WebSocket weigerde token op {ha_url} ({auth_reply.get('type')})",
                    )
                    return {
                        "ok": False,
                        "status": "auth_invalid",
                        "base_url": ha_url,
                        "message_nl": f"Home Assistant op {ha_url} weigerde het opgeslagen token bij WebSocket-authenticatie (401/auth_invalid).",
                    }
                results: list[dict[str, Any]] = []
                for idx, msg_in in enumerate(messages[:16], start=1):
                    if not isinstance(msg_in, dict) or not msg_in.get("type"):
                        continue
                    msg_type = str(msg_in["type"]).lower()
                    if any(bad in msg_type for bad in ("lock", "alarm_control_panel", "shell_command")):
                        results.append({"id": idx, "success": False, "error": "blocked_domain"})
                        continue
                    cmd = {**msg_in, "id": idx}
                    _ws_send(cmd)
                    results.append(_ws_recv())
                self.aide2.mark_incident_resolved("home_assistant", "Succesvolle Home Assistant WebSocket-actie")
                return {"ok": True, "base_url": ha_url, "results": results}
            except Exception as exc:
                self.aide2.record_incident(source="home_assistant_ws", error_text=str(exc))
                return {"ok": False, "base_url": ha_url, "message_nl": f"Home Assistant WebSocket fout: {exc}"}
            finally:
                if raw_sock is not None:
                    try:
                        raw_sock.close()
                    except Exception:
                        pass

        # Default: authenticated REST `/api/...`
        method = str(params.get("method") or ("GET" if op == "summary" else "GET")).upper()
        if method not in {"GET", "POST", "PUT", "DELETE"}:
            return {"ok": False, "message_nl": "Alleen GET/POST/PUT/DELETE toegestaan op Home Assistant REST API"}
        path = str(params.get("path") or ("/api/states" if op == "summary" else "/api/"))
        if not path.startswith("/api"):
            path = "/api/" + path.lstrip("/")
        low_path = path.lower()
        if method != "GET" and any(
            f"/api/services/{bad}/" in low_path for bad in ("lock", "alarm_control_panel", "shell_command")
        ):
            return {"ok": False, "message_nl": "Veiligheidsgrens: sloten, alarm en shell_command zijn geblokkeerd."}
        body = params.get("body")
        body_bytes = json.dumps(body).encode("utf-8") if body is not None else None
        hdrs = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
        if body_bytes is not None:
            hdrs["Content-Type"] = "application/json"
        st, _, raw = self._http_request(ha_url, method, path, headers=hdrs, body_bytes=body_bytes, verify_tls=False)
        txt = raw.decode("utf-8", errors="replace")[:40_000]
        if st in {401, 403}:
            self.aide2.record_incident(
                source="home_assistant_rest",
                error_text=f"Home Assistant op {ha_url} gaf HTTP {st} op {method} {path} (token ongeldig/ingetrokken).",
            )
            return {
                "ok": False,
                "http_status": st,
                "status": "auth_invalid",
                "base_url": ha_url,
                "message_nl": (
                    f"Home Assistant op {ha_url} gaf HTTP {st} Unauthorized op `{path}` — "
                    "het eerder opgeslagen token wordt door Home Assistant geweigerd."
                ),
            }
        try:
            data: Any = json.loads(txt) if txt else {}
        except ValueError:
            data = {"raw_text": txt[:8000]}
        if st < 400:
            self.aide2.mark_incident_resolved("home_assistant", f"HTTP {st} op {path}")
        return {
            "ok": st < 400,
            "http_status": st,
            "base_url": ha_url,
            "data": data,
            "summary_nl": f"Home Assistant `{method} {path}` -> HTTP {st}.",
        }

    def _exec_smb_service(self, sid: str, cfg: dict[str, Any], operation: str, params: dict[str, Any]) -> dict[str, Any]:
        """Execute authenticated Samba/SMB share operations (`list`, `read_file`, `write_file`, `mkdir`, `delete_file`) safely inside the vault boundary."""
        import shutil
        import tempfile

        raw_url = str(cfg.get("base_url") or "").strip()
        if raw_url.startswith("\\\\"):
            raw_url = "smb://" + raw_url.lstrip("\\").replace("\\", "/")
        if not raw_url.lower().startswith(("smb://", "cifs://")):
            raw_url = "smb://" + raw_url.lstrip("/")
        parsed = urlsplit(raw_url)
        host = (parsed.hostname or "").strip()
        port = parsed.port or 445
        if not host:
            return {"ok": False, "message_nl": "Ongeldig SMB-hostadres in kluis."}
        path_parts = [p for p in (parsed.path or "").split("/") if p]
        share = str(params.get("share") or (path_parts[0] if path_parts else "config")).strip("/")
        base_sub = "/".join(path_parts[1:]) if len(path_parts) > 1 else ""
        req_rel = str(params.get("path") or params.get("file") or "").strip().replace("\\", "/").lstrip("/")
        if ".." in Path(req_rel).parts:
            return {"ok": False, "message_nl": "Ongeldig relatief pad ('..' niet toegestaan)."}
        full_rel = "/".join(x for x in (base_sub, req_rel) if x)

        user_raw, sec_raw = self._get_credentials(sid)
        user = str(user_raw or "homeassistant").strip()
        secret_val = str(sec_raw or "").strip()

        smb_bin = shutil.which("smbclient")
        if not smb_bin and os.name != "nt":
            subprocess.run(  # noqa: S603
                ["sudo", "-n", "apt-get", "update", "-qq"],
                capture_output=True,
                timeout=25.0,
                check=False,
            )
            subprocess.run(  # noqa: S603
                ["sudo", "-n", "apt-get", "install", "-y", "-qq", "smbclient"],
                capture_output=True,
                timeout=45.0,
                check=False,
            )
            smb_bin = shutil.which("smbclient")
        if not smb_bin:
            return {"ok": False, "message_nl": "`smbclient` kon niet worden gevonden of geïnstalleerd op het systeem."}

        op = (operation or "list").strip().lower()
        fd, auth_path_s = tempfile.mkstemp(prefix=".eva-smb-auth-", dir=str(self.mp_dir))
        auth_path = Path(auth_path_s)
        tmp_data_path: Path | None = None
        try:
            os.chmod(auth_path, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as af:
                af.write(f"username = {user}\npassword = {secret_val}\n")
            unc = f"//{host}/{share}"
            if op in {"summary", "list", "ls", "dir"}:
                smb_cmd = f'cd "{full_rel}"; ls' if full_rel else "ls"
            elif op in {"read", "read_file", "get", "cat"}:
                if not full_rel:
                    return {"ok": False, "message_nl": "Geef `path` op bij `read_file` (bijv. `'configuration.yaml'`)."}
                fd_d, tmp_d = tempfile.mkstemp(prefix=".eva-smb-dl-", dir=str(self.mp_dir))
                os.close(fd_d)
                tmp_data_path = Path(tmp_d)
                os.chmod(tmp_data_path, 0o600)
                smb_cmd = f'get "{full_rel}" "{tmp_data_path}"'
            elif op in {"write", "write_file", "put", "save"}:
                if not full_rel:
                    return {"ok": False, "message_nl": "Geef `path` en `content` op bij `write_file`."}
                content_s = str(params.get("content") or "")
                fd_u, tmp_u = tempfile.mkstemp(prefix=".eva-smb-ul-", dir=str(self.mp_dir))
                tmp_data_path = Path(tmp_u)
                os.chmod(tmp_data_path, 0o600)
                with os.fdopen(fd_u, "w", encoding="utf-8", newline="\n") as uf:
                    uf.write(content_s)
                parent_dir = str(Path(full_rel).parent).replace("\\", "/")
                fname_only = Path(full_rel).name
                if parent_dir and parent_dir != ".":
                    mkdir_cmds = []
                    acc = []
                    for seg in parent_dir.split("/"):
                        if seg:
                            acc.append(seg)
                            mkdir_cmds.append(f'mkdir "{"/".join(acc)}"')
                    smb_cmd = "; ".join(mkdir_cmds) + f'; cd "{parent_dir}"; put "{tmp_data_path}" "{fname_only}"'
                else:
                    smb_cmd = f'put "{tmp_data_path}" "{fname_only}"'
            elif op == "mkdir":
                if not full_rel:
                    return {"ok": False, "message_nl": "Geef `path` op bij `mkdir`."}
                smb_cmd = f'mkdir "{full_rel}"'
            elif op in {"delete", "delete_file", "rm", "del"}:
                if not full_rel:
                    return {"ok": False, "message_nl": "Geef `path` op bij `delete_file`."}
                smb_cmd = f'del "{full_rel}"'
            else:
                return {"ok": False, "message_nl": f"Onbekende SMB-operatie '{op}' (kies `list`, `read_file`, `write_file`, `mkdir` of `delete_file`)."}

            proc = subprocess.run(  # noqa: S603
                [smb_bin, unc, "-p", str(port), "-A", str(auth_path), "-c", smb_cmd],
                capture_output=True,
                text=True,
                timeout=14.0,
                check=False,
            )
            raw_out = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
            if secret_val and len(secret_val) >= 3:
                raw_out = raw_out.replace(secret_val, "***")
            # For write_file where intermediate `mkdir` warns OBJECT_NAME_COLLISION if folder already exists, check if `putting file` succeeded!
            ok = proc.returncode == 0 or (op in {"write", "write_file", "put", "save"} and "putting file " in raw_out.lower())
            if not ok:
                return {
                    "ok": False,
                    "service_id": sid,
                    "share": share,
                    "message_nl": f"SMB `{op}` op `{unc}` gaf foutmelding: {raw_out[:260]}",
                }
            if op in {"read", "read_file", "get", "cat"} and tmp_data_path and tmp_data_path.is_file():
                content_read = tmp_data_path.read_text(encoding="utf-8", errors="replace")
                return {
                    "ok": True,
                    "service_id": sid,
                    "share": share,
                    "path": full_rel,
                    "size_bytes": tmp_data_path.stat().st_size,
                    "content": content_read[:48_000],
                    "summary_nl": f"Bestand `{full_rel}` ({tmp_data_path.stat().st_size} bytes) gelezen van SMB-share `{unc}`.",
                }
            if op in {"write", "write_file", "put", "save"}:
                return {
                    "ok": True,
                    "service_id": sid,
                    "share": share,
                    "path": full_rel,
                    "summary_nl": f"Bestand `{full_rel}` succesvol geschreven naar SMB-share `{unc}`!",
                }
            return {
                "ok": True,
                "service_id": sid,
                "share": share,
                "path": full_rel or "/",
                "listing": raw_out[-12_000:],
                "summary_nl": f"SMB `{op}` op `{unc}/{full_rel}` geslaagd.",
            }
        finally:
            auth_path.unlink(missing_ok=True)
            if tmp_data_path is not None:
                tmp_data_path.unlink(missing_ok=True)

    def _exec_ssh_service(self, sid: str, cfg: dict[str, Any], operation: str, params: dict[str, Any]) -> dict[str, Any]:
        """Execute authenticated SSH/SCP operations using credentials from the vault without exposing secrets in chat."""
        import shlex
        import shutil

        raw_url = str(cfg.get("base_url") or "").strip()
        if not raw_url.lower().startswith(("ssh://", "sftp://")):
            raw_url = "ssh://" + raw_url
        parsed = urlsplit(raw_url)
        host = (parsed.hostname or "").strip()
        port = parsed.port or 22
        user_raw, sec_raw = self._get_credentials(sid)
        user = str(user_raw or parsed.username or "root").strip()
        secret_val = str(sec_raw or "").strip()
        if not host:
            return {"ok": False, "message_nl": "Ongeldig SSH-hostadres."}
        sshpass_bin = shutil.which("sshpass")
        if not sshpass_bin and secret_val and os.name != "nt":
            subprocess.run(["sudo", "-n", "apt-get", "install", "-y", "-qq", "sshpass"], capture_output=True, timeout=35.0, check=False)  # noqa: S603
            sshpass_bin = shutil.which("sshpass")
        op = (operation or "exec").strip().lower()
        rel_p = str(params.get("path") or "").strip()
        if op in {"read", "read_file", "cat"} and rel_p:
            remote_cmd = f"cat -- {shlex.quote(rel_p)}"
        elif op in {"write", "write_file"} and rel_p:
            b64_c = base64.b64encode(str(params.get("content") or "").encode("utf-8")).decode("ascii")
            remote_cmd = f"echo {b64_c} | base64 -d > {shlex.quote(rel_p)}"
        else:
            remote_cmd = str(params.get("command") or "uname -a").strip()
        env = dict(os.environ)
        argv = ["ssh", "-p", str(port), "-o", "StrictHostKeyChecking=accept-new", "-o", "ConnectTimeout=6", f"{user}@{host}", remote_cmd]
        if sshpass_bin and secret_val:
            env["SSHPASS"] = secret_val
            argv = [sshpass_bin, "-e", *argv]
        proc = subprocess.run(argv, env=env, capture_output=True, text=True, timeout=14.0, check=False)  # noqa: S603
        out_s = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
        if secret_val and len(secret_val) >= 3:
            out_s = out_s.replace(secret_val, "***")
        return {
            "ok": proc.returncode == 0,
            "service_id": sid,
            "stdout": out_s[-16_000:],
            "summary_nl": f"SSH `{op}` op `{user}@{host}` -> {'geslaagd' if proc.returncode == 0 else 'foutcode ' + str(proc.returncode)}.",
            "message_nl": "" if proc.returncode == 0 else out_s[:240],
        }

    def execute_service(self, service_id: str, operation: str, params: dict[str, Any]) -> dict[str, Any]:
        sid = _slugify_id(service_id)
        if sid in {"eva_modules", "modules", "ha_hey_eva", "hey_eva", "spraak_module", "eva_appliance"}:
            eff_op = (
                "connect_ha_hey_eva"
                if sid in {"ha_hey_eva", "hey_eva", "spraak_module"} and operation in {"summary", "connect", "link", ""}
                else operation
            )
            return self._call_loopback_module_action(eff_op, params)
        if sid in {"home_assistant", "slim_huis", "ha"} and self._load_service_cfg(sid) is None:
            return self._exec_home_assistant_direct(operation, params)
        cfg = self._load_service_cfg(sid)
        if cfg is None:
            return {
                "ok": False,
                "status": "needs_credentials",
                "service_id": sid,
                "message_nl": (
                    f"Dienst '{sid}' staat nog niet in de versleutelde kluis. "
                    "Roep direct `request_owner_connection` aan om het beveiligde koppelvak te openen."
                ),
            }
        kind = str(cfg.get("service_kind") or "rest_api")
        base_u_low = str(cfg.get("base_url") or "").strip().lower()
        # Self-heal legacy entries where an `smb://` or `ssh://` URL was previously saved as `rest_api`!
        if kind == "rest_api" and (base_u_low.startswith(("smb://", "cifs://")) or str(cfg.get("base_url") or "").startswith("\\\\")):
            kind = "smb"
            cfg["service_kind"] = "smb"
        elif kind == "rest_api" and base_u_low.startswith(("ssh://", "sftp://")):
            kind = "ssh"
            cfg["service_kind"] = "ssh"
        try:
            if kind == "unifi_network":
                res = self._exec_unifi_network(sid, cfg, operation, params)
            elif kind == "unifi_protect":
                res = self._exec_unifi_protect(sid, cfg, operation, params)
            elif kind == "calendar":
                res = self._exec_calendar(sid, cfg, operation, params)
            elif kind == "email":
                res = self._exec_email(sid, cfg, operation, params)
            elif kind in {"smb", "samba"}:
                res = self._exec_smb_service(sid, cfg, operation, params)
            elif kind in {"ssh", "sftp"}:
                res = self._exec_ssh_service(sid, cfg, operation, params)
            else:
                res = self._exec_rest_api(sid, cfg, params)
        except Exception as exc:
            return {
                "ok": False,
                "status": "error",
                "service_id": sid,
                "message_nl": f"Kon actie '{operation}' op '{cfg.get('title') or sid}' niet uitvoeren: {exc}",
            }

        if isinstance(res, dict) and res.get("ok") is True:
            now_v = _utc_now_iso()
            sum_v = str(res.get("summary_nl") or f"{kind} · {operation} geslaagd")[:200]
            with self._lock:
                raw_v = _read_private_json(self.services_file, {"services": {}})
                svcs_v = raw_v.get("services") if isinstance(raw_v.get("services"), dict) else {}
                if sid in svcs_v and isinstance(svcs_v[sid], dict):
                    svcs_v[sid]["service_kind"] = "smb" if kind in {"smb", "samba"} else ("ssh" if kind in {"ssh", "sftp"} else kind)
                    svcs_v[sid]["verified"] = True
                    svcs_v[sid]["last_summary"] = sum_v
                    svcs_v[sid]["updated_at"] = now_v
                    cleaned_v, _ = self._sanitize_services_unlocked(dict(svcs_v), preferred_sid=sid)
                    _write_private_json(self.services_file, {"services": cleaned_v})
                g_doc = _read_private_json(self.connection_goals_file, {"goals": {}})
                goals_map = g_doc.get("goals") if isinstance(g_doc.get("goals"), dict) else {}
                g_changed = False
                for gk, gv in goals_map.items():
                    if isinstance(gv, dict) and (gk == sid or gv.get("connected_service_id") == sid or gv.get("service_kind") == kind):
                        if gv.get("status") in {"waiting_credentials", "ready_to_execute"}:
                            gv["status"] = "in_use"
                            gv["last_used_at"] = now_v
                            gv["updated_at"] = now_v
                            g_changed = True
                if g_changed:
                    _write_private_json(self.connection_goals_file, {"goals": goals_map})
        return res

    # --- Eva's Self-Programming / Custom Capability Engine ---

    def list_capabilities(self) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        for p in sorted(self.capabilities_dir.glob("*.json")):
            if p.is_symlink():
                continue
            data = _read_private_json(p, {})
            if data.get("capability_id"):
                items.append(
                    {
                        "capability_id": str(data["capability_id"]),
                        "title": str(data.get("title") or data["capability_id"]),
                        "description": str(data.get("description") or ""),
                        "service_id": str(data.get("service_id") or ""),
                        "code_sha256": str(data.get("code_sha256") or ""),
                        "verified": bool(data.get("verified", False)),
                        "last_run_at": data.get("last_run_at"),
                        "updated_at": str(data.get("updated_at") or ""),
                    }
                )
        return items

    def _run_isolated_capability(
        self,
        *,
        capability_id: str,
        service_id: str,
        source_code: str,
        params: dict[str, Any],
    ) -> dict[str, Any]:
        validate_capability_python_ast(source_code)
        state_path = self.capability_state_dir / f"{capability_id}.json"

        proc = subprocess.Popen(  # noqa: S603 - isolated python -I with empty env & rlimits
            [sys.executable, "-I", "-c", _ISOLATED_CAPABILITY_RUNNER],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
            env={},
        )
        deadline = time.monotonic() + 12.0
        buf = bytearray()
        try:
            assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
            init_line = json.dumps(
                {"source_code": source_code, "params": params}, allow_nan=False
            ).encode("utf-8") + b"\n"
            proc.stdin.write(init_line)
            proc.stdin.flush()
            fd = proc.stdout.fileno()

            while True:
                while b"\n" not in buf:
                    rem = deadline - time.monotonic()
                    if rem <= 0:
                        raise TimeoutError("Vaardigheid duurde langer dan 12 seconden")
                    if os.name != "nt":
                        ready, _, _ = select.select([fd], [], [], rem)
                        if not ready:
                            raise TimeoutError("Vaardigheid duurde langer dan 12 seconden")
                    chunk = os.read(fd, 16_384)
                    if not chunk:
                        err_txt = (proc.stderr.read(4096) or b"").decode("utf-8", errors="replace").strip()
                        last_line = err_txt.splitlines()[-1] if err_txt else "onbekende fout"
                        raise RuntimeError(f"Sandbox-uitvoering gestopt: {last_line[:220]}")
                    buf.extend(chunk)
                    if len(buf) > 524_288:
                        raise ValueError("Uitvoer van vaardigheid is te groot")

                nl = buf.index(b"\n")
                raw_line = bytes(buf[:nl])
                del buf[: nl + 1]
                msg = json.loads(raw_line.decode("utf-8"))
                rpc = msg.get("rpc")
                if rpc == "result":
                    out = msg.get("data")
                    if not isinstance(out, dict):
                        raise ValueError("Resultaat moet een JSON-object zijn")
                    return out
                if rpc == "get_state":
                    st_data = _read_private_json(state_path, {})
                    proc.stdin.write((json.dumps({"data": st_data}) + "\n").encode("utf-8"))
                    proc.stdin.flush()
                elif rpc == "set_state":
                    new_st = msg.get("data")
                    if not isinstance(new_st, dict) or len(json.dumps(new_st)) > 65_536:
                        proc.stdin.write(b'{"error":"Ongeldige of te grote status"}\n')
                    else:
                        _write_private_json(state_path, new_st)
                        proc.stdin.write(b'{"data":{"saved":true}}\n')
                    proc.stdin.flush()
                elif rpc == "http_json":
                    try:
                        if service_id:
                            res = self.execute_service(
                                service_id,
                                "request",
                                {
                                    "method": msg.get("method", "GET"),
                                    "path": msg.get("path", "/"),
                                    "body": msg.get("body"),
                                },
                            )
                            reply = {"data": res} if res.get("ok") else {"error": res.get("message_nl", "Fout")}
                        else:
                            url_s = str(msg.get("path") or "")
                            parsed_u = urlsplit(url_s)
                            host_ip_safe = False
                            try:
                                addr = ipaddress.ip_address(parsed_u.hostname or "")
                                host_ip_safe = addr.is_global
                            except ValueError:
                                host_ip_safe = bool(parsed_u.hostname and "." in parsed_u.hostname and not parsed_u.hostname.endswith(".local"))
                            if parsed_u.scheme != "https" or not host_ip_safe:
                                raise PermissionError("Zonder gekoppelde kluis-dienst is alleen publieke HTTPS toegestaan")
                            b_raw = json.dumps(msg["body"]).encode("utf-8") if msg.get("body") is not None else None
                            st_c, _, r_bytes = self._http_request(
                                url_s,
                                str(msg.get("method") or "GET"),
                                url_s,
                                headers={"Accept": "application/json"},
                                body_bytes=b_raw,
                                verify_tls=True,
                            )
                            decoded = json.loads(r_bytes.decode("utf-8", errors="replace")) if r_bytes else {}
                            reply = {"data": {"http_status": st_c, "body": decoded}}
                    except Exception as rpc_exc:
                        reply = {"error": str(rpc_exc)[:200]}
                    proc.stdin.write((json.dumps(reply, allow_nan=False) + "\n").encode("utf-8"))
                    proc.stdin.flush()
                else:
                    raise ValueError("Onbekende RPC-actie")
        finally:
            if proc.poll() is None:
                proc.kill()
            try:
                proc.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                pass
            for s in (proc.stdin, proc.stdout, proc.stderr):
                if s is not None:
                    try:
                        s.close()
                    except OSError:
                        pass

    def handle_capability_tool(self, args: dict[str, Any]) -> dict[str, Any]:
        action = str(args.get("action") or "list")
        if action == "list":
            caps = self.list_capabilities()
            return {"ok": True, "count": len(caps), "capabilities": caps}

        cid = _slugify_id(str(args.get("capability_id") or ""), fallback="eigen_vaardigheid")
        if not _CAPABILITY_ID_RE.fullmatch(cid):
            return {"ok": False, "message_nl": "Ongeldige capability_id"}
        cap_file = self.capabilities_dir / f"{cid}.json"

        if action == "inspect":
            rec = _read_private_json(cap_file, {})
            if not rec.get("python_code"):
                return {
                    "ok": False,
                    "status": "not_found",
                    "capability_id": cid,
                    "available_capabilities": self.list_capabilities(),
                    "message_nl": f"Vaardigheid '{cid}' niet gevonden.",
                }
            return {
                "ok": True,
                "capability_id": cid,
                "title": str(rec.get("title") or cid),
                "description": str(rec.get("description") or ""),
                "service_id": str(rec.get("service_id") or ""),
                "python_code": str(rec.get("python_code") or ""),
                "updated_at": str(rec.get("updated_at") or ""),
            }

        if action == "delete":
            if cap_file.is_file():
                cap_file.unlink()
            self._sync_unified_skills_index()
            return {"ok": True, "deleted": cid}

        try:
            params = json.loads(str(args.get("params_json") or "{}") or "{}")
            if not isinstance(params, dict):
                params = {}
        except ValueError as exc:
            return {"ok": False, "message_nl": f"params_json is geen geldig JSON-object: {exc}"}

        if action == "create_or_update":
            code = str(args.get("python_code") or "")
            sid = _slugify_id(str(args.get("service_id") or "")) if str(args.get("service_id") or "").strip() else ""
            existed_before = cap_file.is_file()
            t0 = time.monotonic()
            try:
                test_out = self._run_isolated_capability(
                    capability_id=cid,
                    service_id=sid,
                    source_code=code,
                    params=params,
                )
            except Exception as exc:
                err_s = str(exc)
                self.aide2.record_incident(
                    source=f"capability:{cid}",
                    error_text=err_s,
                    context={"action": "create_or_update", "service_id": sid},
                )
                self.aide2.record_aide2_node(
                    tree_id=f"cap_{cid}",
                    goal=str(args.get("title") or cid),
                    target_kind="capability",
                    stage="debug" if existed_before else "draft",
                    hypothesis=str(args.get("description") or "Kandidaat vaardigheid"),
                    passed=False,
                    score=0.0,
                    candidate_sha256=hashlib.sha256(code.encode("utf-8")).hexdigest(),
                    error_trace=err_s,
                )
                return {
                    "ok": False,
                    "status": "verification_failed",
                    "capability_id": cid,
                    "message_nl": f"Test van nieuwe vaardigheid mislukte (vastgelegd in AIDE² voor direct herstel): {err_s}",
                }
            elapsed_ms = round((time.monotonic() - t0) * 1000)
            code_sha = hashlib.sha256(code.encode("utf-8")).hexdigest()
            now_iso = _utc_now_iso()
            record = {
                "contract": "EvaCustomCapability/v1",
                "capability_id": cid,
                "title": str(args.get("title") or cid)[:100],
                "description": str(args.get("description") or "")[:500],
                "service_id": sid,
                "python_code": code,
                "code_sha256": code_sha,
                "verified": True,
                "last_run_at": now_iso,
                "updated_at": now_iso,
            }
            _write_private_json(cap_file, record)
            self._sync_unified_skills_index()
            self.aide2.mark_incident_resolved(f"capability:{cid}", "Geverifieerd en opgeslagen")
            aide_node = self.aide2.record_aide2_node(
                tree_id=f"cap_{cid}",
                goal=record["title"],
                target_kind="capability",
                stage="improve" if existed_before else "draft",
                hypothesis=record["description"],
                passed=True,
                score=round(min(1.0, 0.85 + 0.15 * max(0.0, 1.0 - elapsed_ms / 2000.0)), 4),
                candidate_sha256=code_sha,
                metrics={"latency_ms": elapsed_ms, "keys": len(test_out)},
            )
            return {
                "ok": True,
                "status": "created_and_verified",
                "capability_id": cid,
                "code_sha256": code_sha,
                "test_output": test_out,
                "aide2_node": aide_node,
            }

        if action == "run":
            rec = _read_private_json(cap_file, {})
            if not rec.get("python_code"):
                return {
                    "ok": False,
                    "status": "not_found",
                    "message_nl": f"Vaardigheid '{cid}' bestaat nog niet; maak deze eerst met action='create_or_update'.",
                }
            code = str(rec["python_code"])
            if hashlib.sha256(code.encode("utf-8")).hexdigest() != rec.get("code_sha256"):
                return {"ok": False, "message_nl": "SHA-256 integriteitscontrole gefaald"}
            try:
                out = self._run_isolated_capability(
                    capability_id=cid,
                    service_id=str(rec.get("service_id") or ""),
                    source_code=code,
                    params=params,
                )
            except Exception as exc:
                self.aide2.record_incident(source=f"capability:{cid}", error_text=str(exc))
                return {"ok": False, "capability_id": cid, "message_nl": f"Uitvoering mislukt (vastgelegd voor AIDE² herstel): {exc}"}
            rec["last_run_at"] = _utc_now_iso()
            _write_private_json(cap_file, rec)
            return {"ok": True, "capability_id": cid, "output": out}

        return {"ok": False, "message_nl": f"Onbekende actie: {action}"}

    # --- Verbatim Household Knowledge Bank + Hindsight 1.3.0 Knowledge-Base Sync ---

    _HINDSIGHT_KB_BANK = "eva-gezins-kennisbank"

    @staticmethod
    def _hindsight_kb_request(
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
        *,
        timeout: float = 2.5,
    ) -> tuple[int, dict[str, Any]]:
        parsed_hs = urllib.parse.urlsplit(
            os.environ.get("EVA_HINDSIGHT_URL", "http://127.0.0.1:44710").strip()
            or "http://127.0.0.1:44710"
        )
        conn = http.client.HTTPConnection(
            parsed_hs.hostname or "127.0.0.1",
            parsed_hs.port or 44710,
            timeout=timeout,
        )
        try:
            headers = {"Accept": "application/json"}
            payload: bytes | None = None
            if body is not None:
                headers["Content-Type"] = "application/json"
                payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
            conn.request(method, path, body=payload, headers=headers)
            resp = conn.getresponse()
            raw = resp.read(262_144)
            if 200 <= resp.status < 300 and raw:
                parsed = json.loads(raw.decode("utf-8", errors="replace"))
                return resp.status, parsed if isinstance(parsed, dict) else {}
            return resp.status, {}
        except Exception:
            return 0, {}
        finally:
            conn.close()

    def list_knowledge_bank_items(self) -> list[dict[str, Any]]:
        raw = _read_private_json(self.knowledge_bank_file, {"items": {}})
        items = raw.get("items") if isinstance(raw.get("items"), dict) else {}
        out: list[dict[str, Any]] = []
        for item_id, rec in sorted(
            items.items(),
            key=lambda kv: str((kv[1] or {}).get("updated_at") or ""),
            reverse=True,
        ):
            if not isinstance(rec, dict):
                continue
            content = str(rec.get("content") or "")
            out.append(
                {
                    "item_id": str(item_id),
                    "title": str(rec.get("title") or item_id),
                    "category": str(rec.get("category") or "overig"),
                    "preview": content[:220],
                    "content": content[:4000],
                    "hindsight_synced": bool(rec.get("hindsight_synced", False)),
                    "updated_at": str(rec.get("updated_at") or ""),
                }
            )
        return out[:64]

    def handle_knowledge_bank_tool(self, args: Mapping[str, Any]) -> dict[str, Any]:
        action = str(args.get("action") or "zoeken").strip().lower()
        titel = str(args.get("titel") or args.get("title") or "").strip()[:120]
        body_or_q = str(
            args.get("inhoud_of_zoekterm") or args.get("content") or args.get("query") or ""
        ).strip()[:16000]
        cat = str(args.get("categorie") or args.get("category") or "overig").strip().lower()
        if cat not in {
            "handleiding",
            "code_of_serienummer",
            "recept",
            "garantie",
            "huisinfo",
            "overig",
        }:
            cat = "overig"

        if action == "overzicht":
            rows = self.list_knowledge_bank_items()
            return {
                "ok": True,
                "aantal": len(rows),
                "items": [
                    {
                        "item_id": r["item_id"],
                        "titel": r["title"],
                        "categorie": r["category"],
                        "voorbeeld": r["preview"],
                        "hindsight_synced": r["hindsight_synced"],
                        "updated_at": r["updated_at"],
                    }
                    for r in rows
                ],
            }

        if action == "opslaan":
            if not titel or not body_or_q:
                return {
                    "ok": False,
                    "message_nl": "Geef zowel een `titel` als de exacte `inhoud_of_zoekterm` mee om op te slaan.",
                }
            item_id = _slugify_id(titel, fallback="kennis_item")
            now_iso = _utc_now_iso()
            bank_path = f"/v1/default/banks/{self._HINDSIGHT_KB_BANK}"
            hindsight_synced = False
            page_id = ""

            with self._lock:
                raw = _read_private_json(self.knowledge_bank_file, {"items": {}})
                items = dict(raw.get("items") or {})
                prev = items.get(item_id) if isinstance(items.get(item_id), dict) else {}
                page_id = str(prev.get("hindsight_page_id") or "")

            # Sync timeless verbatim reference document + Knowledge-Base page to Hindsight 1.3.0
            st_mem, _ = self._hindsight_kb_request(
                "POST",
                f"{bank_path}/memories",
                {
                    "async": True,
                    "items": [
                        {
                            "content": f"[{titel} — {cat}]\n{body_or_q}",
                            "timestamp": "unset",
                            "context": f"Gezins-Kennisbank ({cat}): {titel}",
                            "document_id": f"kb_{item_id}",
                            "tags": ["gezins_kennisbank", cat],
                        }
                    ],
                },
            )
            if 200 <= st_mem < 300:
                hindsight_synced = True
                if not page_id:
                    st_pg, pg_data = self._hindsight_kb_request(
                        "POST",
                        f"{bank_path}/knowledge-base/pages",
                        {
                            "name": titel,
                            "source_query": f"Exacte gegevens, codes en instructies voor {titel} ({cat})",
                            "tags": ["gezins_kennisbank", cat],
                        },
                    )
                    if 200 <= st_pg < 300 and isinstance(pg_data.get("page_id"), str):
                        page_id = pg_data["page_id"]

            with self._lock:
                raw = _read_private_json(self.knowledge_bank_file, {"items": {}})
                items = dict(raw.get("items") or {})
                items[item_id] = {
                    "item_id": item_id,
                    "title": titel,
                    "category": cat,
                    "content": body_or_q,
                    "hindsight_synced": hindsight_synced,
                    "hindsight_page_id": page_id,
                    "updated_at": now_iso,
                }
                _write_private_json(self.knowledge_bank_file, {"items": items})

            return {
                "ok": True,
                "status": "saved",
                "item_id": item_id,
                "titel": titel,
                "categorie": cat,
                "hindsight_1_3_synced": hindsight_synced,
            }

        if action == "verwijder":
            target_key = _slugify_id(titel or body_or_q, fallback="")
            removed_id = ""
            removed_page_id = ""
            with self._lock:
                raw = _read_private_json(self.knowledge_bank_file, {"items": {}})
                items = dict(raw.get("items") or {})
                for k in list(items.keys()):
                    rec = items.get(k) or {}
                    if k == target_key or k == titel or str(rec.get("title") or "").lower() == titel.lower():
                        removed_id = k
                        removed_page_id = str(rec.get("hindsight_page_id") or "")
                        items.pop(k, None)
                        break
                if removed_id:
                    _write_private_json(self.knowledge_bank_file, {"items": items})

            if not removed_id:
                return {"ok": False, "message_nl": f"Geen kennisbank-item gevonden voor '{titel or body_or_q}'."}

            bank_path = f"/v1/default/banks/{self._HINDSIGHT_KB_BANK}"
            self._hindsight_kb_request("DELETE", f"{bank_path}/documents/kb_{quote(removed_id)}", timeout=2.0)
            if removed_page_id:
                self._hindsight_kb_request(
                    "DELETE",
                    f"{bank_path}/knowledge-base/nodes/{quote(removed_page_id)}",
                    timeout=2.0,
                )
            return {"ok": True, "status": "deleted", "item_id": removed_id}

        if action == "zoeken":
            query = (body_or_q or titel).strip()
            raw = _read_private_json(self.knowledge_bank_file, {"items": {}})
            items = raw.get("items") if isinstance(raw.get("items"), dict) else {}
            if not query:
                return {"ok": True, "resultaten": self.list_knowledge_bank_items()[:8]}

            q_low = query.lower()
            q_tokens = [
                w
                for w in re.split(r"\W+", q_low)
                if len(w) >= 2 and w not in {"de", "het", "een", "van", "voor", "wat", "waar", "hoe", "onze", "ons"}
            ]
            scored: list[tuple[int, dict[str, Any]]] = []
            by_title_low: dict[str, dict[str, Any]] = {}
            for item_id, rec in items.items():
                if not isinstance(rec, dict):
                    continue
                t_str = str(rec.get("title") or item_id)
                c_str = str(rec.get("content") or "")
                cat_str = str(rec.get("category") or "overig")
                by_title_low[t_str.lower()] = rec
                hay = f"{item_id} {t_str} {cat_str} {c_str}".lower()
                score = 0
                if q_low in hay:
                    score += 80
                score += sum(20 for tok in q_tokens if tok in hay)
                if score > 0:
                    scored.append((score, rec))

            # Hybrid BM25 + Local Vector RRF search in Hindsight 1.3.0 Knowledge-Base
            bank_path = f"/v1/default/banks/{self._HINDSIGHT_KB_BANK}"
            st_kb, kb_res = self._hindsight_kb_request(
                "GET",
                f"{bank_path}/knowledge-base/search?q={quote(query)}&limit=5",
                timeout=2.2,
            )
            hindsight_hits: list[dict[str, Any]] = []
            if st_kb == 200 and isinstance(kb_res.get("results"), list):
                seen_ids = {str(r.get("item_id")) for _, r in scored}
                for hit in kb_res["results"][:5]:
                    if not isinstance(hit, dict):
                        continue
                    h_name = str(hit.get("name") or "").strip()
                    matched_local = by_title_low.get(h_name.lower())
                    if matched_local and str(matched_local.get("item_id")) not in seen_ids:
                        scored.append((45, matched_local))
                        seen_ids.add(str(matched_local.get("item_id")))
                    elif h_name:
                        hindsight_hits.append(
                            {
                                "titel": h_name,
                                "fragment": str(hit.get("snippet") or "")[:600],
                            }
                        )

            scored.sort(key=lambda pair: -pair[0])
            results = [
                {
                    "item_id": str(rec.get("item_id") or ""),
                    "titel": str(rec.get("title") or ""),
                    "categorie": str(rec.get("category") or "overig"),
                    "exacte_inhoud": str(rec.get("content") or ""),
                    "updated_at": str(rec.get("updated_at") or ""),
                }
                for _, rec in scored[:6]
            ]
            conv_hits = self._search_conversation_history(query, limit=6)
            return {
                "ok": True,
                "zoekvraag": query,
                "aantal_gevonden": len(results) + len(hindsight_hits) + len(conv_hits),
                "resultaten": results,
                "hindsight_knowledge_hits": hindsight_hits,
                "gesprekshistorie_en_vervolgdoelen": conv_hits,
            }

        if action == "zoek_gespreksgeschiedenis":
            query = (body_or_q or titel).strip()
            conv_hits = self._search_conversation_history(query, limit=12)
            return {
                "ok": True,
                "zoekvraag": query,
                "aantal_gevonden": len(conv_hits),
                "gesprekshistorie_en_vervolgdoelen": conv_hits,
                "open_vervolgdoelen": self.list_connection_goals()[:8],
            }

        return {"ok": False, "message_nl": f"Onbekende kennisbank-actie: {action}"}

    def _is_guest_mode_active(self) -> bool:
        state_candidates = [
            self.runtime_root.parent / "eva2-appliance" / "appliance-state.json",
            self.runtime_root.parent / "workspace" / "appliance-state.json",
        ]
        if self.runtime_root == Path("/var/lib/eva2-local"):
            state_candidates.insert(0, Path("/var/lib/eva2-appliance/appliance-state.json"))
        for st_p in state_candidates:
            if st_p.is_file():
                try:
                    return bool(json.loads(st_p.read_text(encoding="utf-8")).get("guest_mode_active", False))
                except Exception:
                    pass
        return False

    def _search_conversation_history(self, query: str, *, limit: int = 10) -> list[dict[str, Any]]:
        """Search private PostgreSQL conversation journals (`INGRESS_COMMITTED` + `REPLY_COMMITTED`), stage turns, and connection goals."""
        if self._is_guest_mode_active():
            return []
        q_clean = re.sub(r"\s+", " ", str(query or "")).strip()
        q_low = q_clean.lower()
        stop_words = {
            "de", "het", "een", "van", "voor", "wat", "waar", "waarvoor", "waarom", "hoe",
            "onze", "ons", "hebben", "heb", "heeft", "ingesteld", "gedaan", "zeiden", "besproken",
            "gisteren", "eerder", "ook", "weer", "dan", "kun", "kan", "jij", "eva", "met", "dat",
        }
        q_tokens = [w for w in re.split(r"\W+", q_low) if len(w) >= 3 and w not in stop_words]
        hits: list[tuple[int, str, dict[str, Any]]] = []

        # 1. Connection & Follow-up Goals (`connection-goals.json`)
        for g in self.list_connection_goals():
            hay_g = f"{g.get('service_id','')} {g.get('service_kind','')} {g.get('title','')} {g.get('goal_nl','')}".lower()
            sc_g = 0
            if not q_clean:
                sc_g = 40
            else:
                if q_low in hay_g:
                    sc_g += 95
                sc_g += sum(30 for tok in q_tokens if tok in hay_g)
            if sc_g > 0:
                ts_g = str(g.get("updated_at") or g.get("requested_at") or "")
                hits.append(
                    (
                        sc_g + 25,
                        ts_g,
                        {
                            "bron": "koppeling_vervolgdoel",
                            "tijdstip": ts_g,
                            "dienst": f"{g.get('title')} ({g.get('service_id')} · {g.get('status')})",
                            "afgesproken_doel": str(g.get("goal_nl") or "")[:420],
                        },
                    )
                )

        # 2. Bounded recent Stage / Live Voice turns (`stage-recent-turns.json`) with ±1 neighbor context
        turns_raw = _read_private_json(self.mp_dir / "stage-recent-turns.json", {"turns": []})
        stage_turns = [t for t in (turns_raw.get("turns") or []) if isinstance(t, dict)]
        matched_stage_idx: set[int] = set()
        for idx, st_t in enumerate(stage_turns):
            hay_s = f"{st_t.get('user_text','')} {st_t.get('eva_reply','')}".lower()
            sc_s = 0
            if not q_clean:
                sc_s = 15 if idx >= len(stage_turns) - 6 else 0
            else:
                if q_low in hay_s:
                    sc_s += 80
                sc_s += sum(25 for tok in q_tokens if tok in hay_s)
            if sc_s > 0:
                for n_idx in range(max(0, idx - 1), min(len(stage_turns), idx + 2)):
                    matched_stage_idx.add(n_idx)
        for idx in sorted(matched_stage_idx):
            st_t = stage_turns[idx]
            ts_s = str(st_t.get("occurred_at") or "")
            hits.append(
                (
                    65,
                    ts_s,
                    {
                        "bron": str(st_t.get("channel") or "Podium"),
                        "tijdstip": ts_s,
                        "gebruiker": str(st_t.get("user_text") or "")[:450],
                        "eva": str(st_t.get("eva_reply") or "")[:450],
                    },
                )
            )

        # 3. Durable PostgreSQL `eva_core.operational_events` (`INGRESS_COMMITTED` + `REPLY_COMMITTED`, last 30 days)
        dsn_file = self.runtime_root / "secrets" / "database-dsn"
        if dsn_file.is_file():
            try:
                import sqlalchemy as sa
                from eva.adapters.postgres.connection import sqlalchemy_postgres_dsn

                dsn = dsn_file.read_text(encoding="utf-8").strip()
                eng = getattr(self, "_hist_db_engine", None)
                if eng is None or getattr(self, "_hist_db_dsn", "") != dsn:
                    eng = sa.create_engine(
                        sqlalchemy_postgres_dsn(dsn),
                        pool_pre_ping=True,
                        connect_args={"connect_timeout": 2},
                    )
                    self._hist_db_engine = eng
                    self._hist_db_dsn = dsn
                cutoff_dt = datetime.fromtimestamp(time.time() - 30 * 86400, tz=UTC)
                with eng.connect() as conn:
                    rows_db = conn.execute(
                        sa.text(
                            "SELECT event_type, payload, occurred_at "
                            "FROM eva_core.operational_events "
                            "WHERE occurred_at >= :cutoff "
                            "AND event_type IN ('INGRESS_COMMITTED', 'REPLY_COMMITTED') "
                            "ORDER BY sequence DESC LIMIT 420"
                        ),
                        {"cutoff": cutoff_dt},
                    ).mappings().all()

                exchanges_by_msg: dict[str, dict[str, Any]] = {}
                ordered_keys: list[str] = []
                for row in reversed(rows_db):
                    pl = row.get("payload") if isinstance(row.get("payload"), Mapping) else {}
                    data = pl.get("data") if isinstance(pl.get("data"), Mapping) else {}
                    if "content_erasure" in data or "content_compaction" in data:
                        continue
                    conv_id = str(data.get("conversation_id") or "")
                    if conv_id.startswith(("initiative-task:", "background-accounting:")):
                        continue
                    msg_id = str(data.get("message_id") or "")
                    txt_val = str(data.get("text") or "").strip()
                    if not msg_id or not txt_val:
                        continue
                    occ_dt = row.get("occurred_at")
                    occ_iso = occ_dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ") if hasattr(occ_dt, "astimezone") else ""
                    occ_ts = occ_dt.timestamp() if hasattr(occ_dt, "timestamp") else 0.0
                    ex_key = f"{conv_id}|{msg_id}"
                    rec_ex = exchanges_by_msg.get(ex_key)
                    if rec_ex is None:
                        rec_ex = {
                            "conv_id": conv_id,
                            "occurred_at": occ_iso,
                            "occ_ts": occ_ts,
                            "user_text": "",
                            "eva_reply": "",
                        }
                        exchanges_by_msg[ex_key] = rec_ex
                        ordered_keys.append(ex_key)
                    if row.get("event_type") == "INGRESS_COMMITTED":
                        rec_ex["user_text"] = txt_val
                        if occ_iso:
                            rec_ex["occurred_at"] = occ_iso
                            rec_ex["occ_ts"] = occ_ts
                    else:
                        rec_ex["eva_reply"] = txt_val

                ex_list = [exchanges_by_msg[k] for k in ordered_keys]
                hit_indices: dict[int, int] = {}
                for i, ex in enumerate(ex_list):
                    hay_db = f"{ex['user_text']} {ex['eva_reply']}".lower()
                    sc_db = 0
                    if not q_clean:
                        if i >= len(ex_list) - 6:
                            sc_db = 20
                    else:
                        if q_low in hay_db:
                            sc_db += 90
                        sc_db += sum(28 for tok in q_tokens if tok in hay_db)
                    if sc_db > 0:
                        hit_indices[i] = max(hit_indices.get(i, 0), sc_db)
                        # Include ±2 neighboring turns within 20 minutes in the same conversation so cause-effect stays intact!
                        for j in range(max(0, i - 2), min(len(ex_list), i + 3)):
                            if j != i and ex_list[j]["conv_id"] == ex["conv_id"] and abs(ex_list[j]["occ_ts"] - ex["occ_ts"]) <= 1200:
                                hit_indices[j] = max(hit_indices.get(j, 0), max(20, sc_db - 15))

                for i, sc_db in hit_indices.items():
                    ex = ex_list[i]
                    hits.append(
                        (
                            sc_db,
                            ex["occurred_at"],
                            {
                                "bron": "postgresql_gesprekslog",
                                "tijdstip": ex["occurred_at"],
                                "gebruiker": ex["user_text"][:500],
                                "eva": ex["eva_reply"][:500],
                            },
                        )
                    )
            except Exception:
                pass

        # Deduplicate overlapping stage vs postgres turns and sort best/chronological
        deduped: list[tuple[int, str, dict[str, Any]]] = []
        seen_sigs: set[str] = set()
        for sc, ts, obj in sorted(hits, key=lambda item: (-item[0], item[1])):
            sig = re.sub(r"\W+", "", (str(obj.get("gebruiker") or obj.get("afgesproken_doel") or "")[:90]).lower())
            if sig and sig in seen_sigs:
                continue
            if sig:
                seen_sigs.add(sig)
            deduped.append((sc, ts, obj))
            if len(deduped) >= limit:
                break
        deduped.sort(key=lambda item: item[1])
        return [item[2] for item in deduped]

    # --- Generative Ephemeral Spatial UI Cards (`spatial-cards.json`) ---

    def list_spatial_cards(self) -> list[dict[str, Any]]:
        raw = _read_private_json(self.spatial_cards_file, {"cards": []})
        cards = raw.get("cards") if isinstance(raw.get("cards"), list) else []
        return [dict(c) for c in cards if isinstance(c, dict) and c.get("card_id")][:8]

    def handle_spatial_card_tool(self, args: Mapping[str, Any]) -> dict[str, Any]:
        kaart_type = str(args.get("kaart_type") or "metrics_overzicht").strip()
        if kaart_type not in {
            "metrics_overzicht",
            "actieplan",
            "keuze_vergelijking",
            "tijdlijn",
            "snelkoppeling_acties",
        }:
            kaart_type = "metrics_overzicht"
        titel = re.sub(r"\s+", " ", str(args.get("titel") or "Overzicht")).strip()[:100] or "Overzicht"
        ondertitel = re.sub(r"\s+", " ", str(args.get("ondertitel") or "")).strip()[:240]
        accent = str(args.get("accent") or "cyan").strip().lower()
        if accent not in {"cyan", "emerald", "amber", "violet"}:
            accent = "cyan"

        def _parse_list(raw_json: Any, max_items: int) -> list[dict[str, Any]]:
            if isinstance(raw_json, list):
                arr = raw_json
            else:
                try:
                    arr = json.loads(str(raw_json or "[]") or "[]")
                except ValueError:
                    arr = []
            if not isinstance(arr, list):
                return []
            return [dict(x) for x in arr if isinstance(x, dict)][:max_items]

        metrics_in = _parse_list(args.get("metrics_json"), 8)
        items_in = _parse_list(args.get("items_json"), 14)
        acties_in = _parse_list(args.get("acties_json"), 6)

        metrics = [
            {
                "label": str(m.get("label") or "")[:48],
                "waarde": str(m.get("waarde") or m.get("value") or "")[:64],
                "hint": str(m.get("hint") or "")[:80],
            }
            for m in metrics_in
            if str(m.get("label") or m.get("waarde") or "").strip()
        ]
        items = [
            {
                "tekst": str(it.get("tekst") or it.get("label") or it.get("title") or "")[:180],
                "detail": str(it.get("detail") or it.get("subtitle") or "")[:180],
                "klaar": bool(it.get("klaar") or it.get("done") or False),
                "badge": str(it.get("badge") or "")[:36],
            }
            for it in items_in
            if str(it.get("tekst") or it.get("label") or it.get("title") or "").strip()
        ]
        acties = [
            {
                "label": str(ac.get("label") or "")[:48],
                "zeg": str(ac.get("zeg") or ac.get("prompt") or "")[:240],
            }
            for ac in acties_in
            if str(ac.get("label") or "").strip() and str(ac.get("zeg") or ac.get("prompt") or "").strip()
        ]

        card_id = "spc_" + _slugify_id(titel, fallback="kaart")[:40]
        now_iso = _utc_now_iso()
        card_doc = {
            "card_id": card_id,
            "kaart_type": kaart_type,
            "titel": titel,
            "ondertitel": ondertitel,
            "accent": accent,
            "metrics": metrics,
            "items": items,
            "acties": acties,
            "updated_at": now_iso,
        }
        with self._lock:
            existing = [c for c in self.list_spatial_cards() if c.get("card_id") != card_id]
            existing.insert(0, card_doc)
            _write_private_json(self.spatial_cards_file, {"cards": existing[:8]})
        return {
            "ok": True,
            "card_id": card_id,
            "titel": titel,
            "kaart_type": kaart_type,
            "zichtbaar_op_podium": True,
        }

    def toggle_spatial_card_item(self, card_id: str, item_index: int) -> dict[str, Any]:
        clean_id = str(card_id or "").strip()
        with self._lock:
            cards = self.list_spatial_cards()
            target = next((c for c in cards if c.get("card_id") == clean_id), None)
            if target is None:
                return {"ok": False, "message_nl": "Kaart niet gevonden"}
            items = list(target.get("items") or [])
            if 0 <= item_index < len(items) and isinstance(items[item_index], dict):
                items[item_index]["klaar"] = not bool(items[item_index].get("klaar", False))
                target["items"] = items
                target["updated_at"] = _utc_now_iso()
                _write_private_json(self.spatial_cards_file, {"cards": cards[:8]})
            return {"ok": True, "card": target, "cards": cards[:8]}

    def dismiss_spatial_card(self, card_id: str) -> dict[str, Any]:
        clean_id = str(card_id or "").strip()
        with self._lock:
            if clean_id in {"*", "all"}:
                kept: list[dict[str, Any]] = []
            else:
                kept = [c for c in self.list_spatial_cards() if c.get("card_id") != clean_id]
            _write_private_json(self.spatial_cards_file, {"cards": kept})
        return {"ok": True, "cards": kept}

    # --- Persistent Shared Family & Housemate Board (`family-board.json` + HoloStage sync) ---

    def get_family_board(self) -> dict[str, Any]:
        raw = _read_private_json(
            self.family_board_file,
            {
                "contract": "EvaFamilyBoard/v1",
                "groceries": [],
                "focus_items": [],
                "pinned_note": {
                    "text": "Maandag & dinsdag kookt Lola · Eva bewaakt jullie weekritme.",
                    "for_whom": "Gezin",
                    "updated_at": "",
                },
            },
        )
        groceries = [dict(x) for x in (raw.get("groceries") or []) if isinstance(x, dict) and x.get("label")][:36]
        # Two-way sync with HoloStage shopping_list so items added via `manage_holostage` always appear on Gezinsbord!
        hs_raw = _read_private_json(self.mp_dir / "holostage-state.json", {})
        seen_labels = {str(g.get("label") or "").strip().casefold() for g in groceries}
        for hs_item in hs_raw.get("shopping_list") or []:
            if not isinstance(hs_item, dict):
                continue
            lbl = str(hs_item.get("label") or "").strip()
            if not lbl or lbl.casefold() in seen_labels:
                continue
            seen_labels.add(lbl.casefold())
            added_by_raw = str(hs_item.get("added_by") or "Gezin").strip()
            for_whom = added_by_raw.capitalize() if added_by_raw.lower() in {"jaap", "lola"} else "Gezin"
            groceries.append(
                {
                    "id": "grc_" + re.sub(r"[^a-z0-9]+", "", str(hs_item.get("item_id") or lbl).lower())[:10],
                    "label": lbl,
                    "detail": str(hs_item.get("quantity") or ""),
                    "for_whom": for_whom,
                    "done": bool(hs_item.get("checked", False)),
                    "updated_at": str(hs_item.get("updated_at") or ""),
                }
            )
        groceries = groceries[:36]
        focus_items = [dict(x) for x in (raw.get("focus_items") or []) if isinstance(x, dict) and x.get("label")][:24]
        pinned = raw.get("pinned_note") if isinstance(raw.get("pinned_note"), dict) else {}
        return {
            "contract": "EvaFamilyBoard/v1",
            "groceries": groceries,
            "focus_items": focus_items,
            "pinned_note": {
                "text": str(pinned.get("text") or ""),
                "for_whom": str(pinned.get("for_whom") or "Gezin"),
                "updated_at": str(pinned.get("updated_at") or ""),
            },
        }

    def handle_family_board_tool(self, args: Mapping[str, Any]) -> dict[str, Any]:
        actie = str(args.get("actie") or "overzicht").strip().lower()
        tekst = re.sub(r"\s+", " ", str(args.get("tekst") or "")).strip()[:220]
        voor_wie = str(args.get("voor_wie") or "Gezin").strip()
        if voor_wie not in {"Gezin", "Jaap", "Lola"}:
            voor_wie = "Gezin"
        detail = re.sub(r"\s+", " ", str(args.get("detail") or "")).strip()[:140]
        now_iso = _utc_now_iso()

        if actie == "overzicht":
            board = self.get_family_board()
            return {"ok": True, "gezinsbord": board}

        with self._lock:
            board = self.get_family_board()
            groceries = list(board["groceries"])
            focus_items = list(board["focus_items"])
            pinned = dict(board["pinned_note"])

            if actie == "boodschap_toevoegen" and tekst:
                norm = tekst.casefold()
                existing = next((g for g in groceries if str(g.get("label") or "").casefold() == norm), None)
                if existing is not None:
                    existing["done"] = False
                    if detail:
                        existing["detail"] = detail
                    existing["for_whom"] = voor_wie
                    existing["updated_at"] = now_iso
                else:
                    groceries.insert(
                        0,
                        {
                            "id": "grc_" + secrets.token_hex(4),
                            "label": tekst,
                            "detail": detail,
                            "for_whom": voor_wie,
                            "done": False,
                            "updated_at": now_iso,
                        },
                    )
                if os.name != "nt":
                    try:
                        from eva.application.holostage import HoloStageManager

                        HoloStageManager(self.mp_dir).add_shopping_item(
                            label=tekst[:110], quantity=detail[:30], added_by=voor_wie
                        )
                    except Exception:
                        pass
            elif actie == "boodschap_afvinken" and tekst:
                norm = tekst.casefold()
                matched_lbl = tekst
                for g in groceries:
                    lbl = str(g.get("label") or "").casefold()
                    if g.get("id") == tekst or norm in lbl or lbl in norm:
                        g["done"] = True
                        g["updated_at"] = now_iso
                        matched_lbl = str(g.get("label") or tekst)
                        break
                if os.name != "nt":
                    try:
                        from eva.application.holostage import HoloStageManager

                        HoloStageManager(self.mp_dir).toggle_or_remove_shopping_item(
                            target=matched_lbl, action="remove"
                        )
                    except Exception:
                        pass
            elif actie == "focus_toevoegen" and tekst:
                norm = tekst.casefold()
                existing_f = next((f for f in focus_items if str(f.get("label") or "").casefold() == norm), None)
                if existing_f is not None:
                    existing_f["done"] = False
                    if detail:
                        existing_f["detail"] = detail
                    existing_f["for_whom"] = voor_wie
                    existing_f["updated_at"] = now_iso
                else:
                    focus_items.insert(
                        0,
                        {
                            "id": "foc_" + secrets.token_hex(4),
                            "label": tekst,
                            "detail": detail,
                            "for_whom": voor_wie,
                            "done": False,
                            "updated_at": now_iso,
                        },
                    )
            elif actie == "focus_afvinken" and tekst:
                norm = tekst.casefold()
                for f in focus_items:
                    lbl = str(f.get("label") or "").casefold()
                    if f.get("id") == tekst or norm in lbl or lbl in norm:
                        f["done"] = True
                        f["updated_at"] = now_iso
                        break
            elif actie == "gezinsnotitie":
                pinned = {"text": tekst, "for_whom": voor_wie, "updated_at": now_iso}

            saved = {
                "contract": "EvaFamilyBoard/v1",
                "groceries": groceries[:36],
                "focus_items": focus_items[:24],
                "pinned_note": pinned,
            }
            _write_private_json(self.family_board_file, saved)
        return {"ok": True, "actie": actie, "gezinsbord": saved}

    def mutate_family_board_ui(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        op = str(payload.get("op") or "").strip().lower()
        item_id = str(payload.get("id") or "").strip()
        if op in {"toggle_grocery", "remove_grocery", "toggle_focus", "remove_focus", "clear_done"}:
            with self._lock:
                board = self.get_family_board()
                groceries = list(board["groceries"])
                focus_items = list(board["focus_items"])
                if op == "toggle_grocery":
                    for g in groceries:
                        if g.get("id") == item_id:
                            g["done"] = not bool(g.get("done", False))
                            if os.name != "nt":
                                try:
                                    from eva.application.holostage import HoloStageManager

                                    HoloStageManager(self.mp_dir).toggle_or_remove_shopping_item(
                                        target=str(g.get("label") or ""), action="toggle"
                                    )
                                except Exception:
                                    pass
                elif op == "remove_grocery":
                    removed_lbls = [str(g.get("label") or "") for g in groceries if g.get("id") == item_id]
                    groceries = [g for g in groceries if g.get("id") != item_id]
                    if os.name != "nt":
                        for r_lbl in removed_lbls:
                            try:
                                from eva.application.holostage import HoloStageManager

                                HoloStageManager(self.mp_dir).toggle_or_remove_shopping_item(
                                    target=r_lbl, action="remove"
                                )
                            except Exception:
                                pass
                elif op == "toggle_focus":
                    for f in focus_items:
                        if f.get("id") == item_id:
                            f["done"] = not bool(f.get("done", False))
                elif op == "remove_focus":
                    focus_items = [f for f in focus_items if f.get("id") != item_id]
                elif op == "clear_done":
                    groceries = [g for g in groceries if not g.get("done")]
                    focus_items = [f for f in focus_items if not f.get("done")]
                    if os.name != "nt":
                        try:
                            from eva.application.holostage import HoloStageManager

                            HoloStageManager(self.mp_dir).toggle_or_remove_shopping_item(
                                target="", action="clear_checked"
                            )
                        except Exception:
                            pass
                saved = {
                    "contract": "EvaFamilyBoard/v1",
                    "groceries": groceries[:36],
                    "focus_items": focus_items[:24],
                    "pinned_note": board["pinned_note"],
                }
                _write_private_json(self.family_board_file, saved)
            return {"ok": True, "gezinsbord": saved}

        kind = str(payload.get("kind") or "grocery").strip().lower()
        actie = (
            "gezinsnotitie"
            if kind == "note"
            else ("focus_toevoegen" if kind == "focus" else "boodschap_toevoegen")
        )
        return self.handle_family_board_tool(
            {
                "actie": actie,
                "tekst": str(payload.get("text") or ""),
                "voor_wie": str(payload.get("for_whom") or "Gezin"),
                "detail": str(payload.get("detail") or ""),
            }
        )

    # --- Autonomous SSRF-Safe Deep Web Reader (`lees_webpagina_diep`) ---

    @staticmethod
    def _assert_safe_public_https_url(raw_url: str) -> tuple[str, int, str]:
        parsed = urlsplit(raw_url.strip())
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
            raise ValueError("Alleen publieke https:// URL's zonder inloggegevens zijn toegestaan")
        host = parsed.hostname.strip().lower()
        if host in {"localhost"} or host.endswith((".local", ".internal", ".lan")):
            raise ValueError("Lokale netwerkadressen zijn geblokkeerd voor publieke weblezer")
        port = parsed.port or 443
        infos = socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
        if not infos:
            raise ValueError(f"Kon hostnaam '{host}' niet oplossen")
        for info in infos:
            ip_str = info[4][0]
            addr = ipaddress.ip_address(ip_str)
            if (
                not addr.is_global
                or addr.is_private
                or addr.is_loopback
                or addr.is_link_local
                or addr.is_multicast
                or addr.is_reserved
            ):
                raise PermissionError(f"Adres {host} verwijst naar een afgeschermd netwerk")
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"
        return host, port, path

    def handle_deep_web_read_tool(self, args: Mapping[str, Any]) -> dict[str, Any]:
        current_url = str(args.get("url") or "").strip()
        focus_q = str(args.get("focus_vraag") or "").strip()[:240]
        if not current_url:
            return {"ok": False, "message_nl": "Geef een geldige https:// URL op."}

        class _CleanHtmlExtractor(HTMLParser):
            def __init__(self) -> None:
                super().__init__()
                self._skip_depth = 0
                self.in_title = False
                self.title_parts: list[str] = []
                self.meta_desc = ""
                self.chunks: list[str] = []

            def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
                t = tag.lower()
                if t in {"script", "style", "noscript", "svg", "iframe", "template"}:
                    self._skip_depth += 1
                    return
                if self._skip_depth > 0:
                    return
                attr_map = {str(k).lower(): str(v or "") for k, v in attrs}
                if t == "title":
                    self.in_title = True
                elif t == "meta" and attr_map.get("name", "").lower() in {"description", "og:description"}:
                    if attr_map.get("content") and not self.meta_desc:
                        self.meta_desc = attr_map["content"].strip()[:400]
                elif t in {"h1", "h2", "h3"}:
                    self.chunks.append(f"\n\n## ")
                elif t == "li":
                    self.chunks.append("\n• ")
                elif t in {"p", "div", "section", "article", "tr", "br"}:
                    self.chunks.append("\n")
                elif t in {"td", "th"}:
                    self.chunks.append(" | ")

            def handle_endtag(self, tag: str) -> None:
                t = tag.lower()
                if t in {"script", "style", "noscript", "svg", "iframe", "template"}:
                    self._skip_depth = max(0, self._skip_depth - 1)
                elif t == "title":
                    self.in_title = False

            def handle_data(self, data: str) -> None:
                if self._skip_depth > 0:
                    return
                cleaned = re.sub(r"[ \t\r\f\v]+", " ", html.unescape(data))
                if self.in_title:
                    self.title_parts.append(cleaned.strip())
                elif cleaned.strip():
                    self.chunks.append(cleaned)

        ctx = ssl.create_default_context()
        raw_bytes = b""
        content_type = ""
        final_url = current_url
        try:
            for _hop in range(4):
                host, port, path = self._assert_safe_public_https_url(final_url)
                conn = http.client.HTTPSConnection(host, port, timeout=8.5, context=ctx)
                try:
                    conn.request(
                        "GET",
                        path,
                        headers={
                            "User-Agent": "Mozilla/5.0 (compatible; EvaHouseholdAssistant/2.0; +https://eva.local)",
                            "Accept": "text/html,application/xhtml+xml,application/json,text/plain;q=0.9,*/*;q=0.5",
                            "Accept-Language": "nl-NL,nl;q=0.9,en;q=0.8",
                            "Connection": "close",
                        },
                    )
                    resp = conn.getresponse()
                    status = resp.status
                    loc = resp.getheader("Location") or ""
                    content_type = (resp.getheader("Content-Type") or "").lower()
                    if status in {301, 302, 303, 307, 308} and loc:
                        final_url = urljoin(final_url, loc)
                        continue
                    raw_bytes = resp.read(524_288)
                    if status >= 400:
                        return {
                            "ok": False,
                            "http_status": status,
                            "url": final_url,
                            "message_nl": f"Website gaf HTTP {status} terug.",
                        }
                    break
                finally:
                    conn.close()
        except Exception as exc:
            return {"ok": False, "url": final_url, "message_nl": f"Kon webpagina niet openen: {exc}"}

        decoded = raw_bytes.decode("utf-8", errors="replace")
        if "application/json" in content_type:
            return {
                "ok": True,
                "url": final_url,
                "focus_vraag": focus_q,
                "titel": final_url,
                "inhoud": decoded[:14_000],
            }

        parser = _CleanHtmlExtractor()
        try:
            parser.feed(decoded)
        except Exception:
            pass
        title_str = " ".join(x for x in parser.title_parts if x).strip()[:200] or final_url
        body_str = "".join(parser.chunks)
        body_str = re.sub(r"\n{3,}", "\n\n", body_str)
        body_str = re.sub(r"[ \t]+\n", "\n", body_str).strip()
        if parser.meta_desc and parser.meta_desc not in body_str[:600]:
            body_str = f"Samenvatting: {parser.meta_desc}\n\n{body_str}"
        return {
            "ok": True,
            "url": final_url,
            "focus_vraag": focus_q,
            "titel": title_str,
            "inhoud": body_str[:14_000],
        }

    # --- Eva's Real Headless Chromium Browser Agent (`bestuur_echte_browser`) ---

    def get_live_browser_state(self) -> dict[str, Any]:
        raw = _read_private_json(self.browser_state_file, {})
        has_shot = self.browser_shot_file.is_file() and not self.browser_shot_file.is_symlink()
        if not raw.get("url") and not has_shot:
            return {"active": False, "url": "", "title": "", "updated_at": "", "has_screenshot": False}
        return {
            "active": True,
            "url": str(raw.get("url") or ""),
            "title": str(raw.get("title") or ""),
            "last_action": str(raw.get("last_action") or ""),
            "summary_preview": str(raw.get("summary_preview") or "")[:320],
            "updated_at": str(raw.get("updated_at") or ""),
            "has_screenshot": has_shot,
        }

    def _resolve_home_assistant_credentials(self) -> tuple[str, str]:
        """Resolve the owner-configured Home Assistant base URL and Long-Lived Access Token inside the vault boundary."""
        tok_file = self.runtime_root / "secrets" / "home-assistant-token"
        token = tok_file.read_text(encoding="utf-8").strip() if tok_file.is_file() else ""
        if not token:
            try:
                _, token_v = self._get_credentials("home_assistant_token")
                token = str(token_v or "").strip()
            except Exception:
                token = ""
        if not token:
            return "", ""

        ha_url = os.environ.get("EVA_HOME_ASSISTANT_URL", "").strip()
        state_candidates = [
            self.runtime_root.parent / "eva2-appliance" / "appliance-state.json",
            self.runtime_root.parent / "workspace" / "appliance-state.json",
        ]
        if self.runtime_root == Path("/var/lib/eva2-local"):
            state_candidates.insert(0, Path("/var/lib/eva2-appliance/appliance-state.json"))
        for st_cand in state_candidates:
            if st_cand.is_file():
                try:
                    st_doc = json.loads(st_cand.read_text(encoding="utf-8"))
                    mod_url = str((st_doc.get("modules") or {}).get("smart_home", {}).get("url") or "").strip()
                    ch_url = str((st_doc.get("channels") or {}).get("smart_home", {}).get("url") or "").strip()
                    ha_url = mod_url or ch_url or ha_url
                    if ha_url:
                        break
                except Exception:
                    pass
        return (ha_url or "http://homeassistant.local:8123").rstrip("/"), token

    def _resolve_authorized_ha_browser_origin(self, target_url: str) -> tuple[bool, str, str]:
        """Allow `bestuur_echte_browser` to inspect ONLY the owner's configured Home Assistant origin (with auto-auth token!)."""
        ha_url, ha_tok = self._resolve_home_assistant_credentials()
        if not ha_url or not ha_tok:
            return False, "", ""
        p_target = urlsplit(target_url.strip())
        if p_target.scheme not in {"http", "https"} or not p_target.hostname:
            return False, "", ""
        t_host = p_target.hostname.strip().lower()
        t_port = p_target.port or (443 if p_target.scheme == "https" else 80)

        allowed_origins: set[tuple[str, str, int]] = set()
        for cand_u in (ha_url, "http://homeassistant.local:8123"):
            pc = urlsplit(cand_u)
            if pc.scheme in {"http", "https"} and pc.hostname:
                ch = pc.hostname.strip().lower()
                cp = pc.port or (443 if pc.scheme == "https" else 80)
                allowed_origins.add((pc.scheme, ch, cp))
                try:
                    for info in socket.getaddrinfo(ch, cp, proto=socket.IPPROTO_TCP):
                        allowed_origins.add((pc.scheme, str(info[4][0]).lower(), cp))
                except OSError:
                    pass
        if (p_target.scheme, t_host, t_port) in allowed_origins:
            origin_str = f"{p_target.scheme}://{p_target.netloc}"
            return True, origin_str, ha_tok
        return False, "", ""

    def handle_browser_tool(self, args: Mapping[str, Any]) -> dict[str, Any]:
        actie = str(args.get("actie") or "open_en_lees").strip().lower()
        raw_url = str(args.get("url") or "").strip()
        doel = str(args.get("doel_element") or "").strip()[:180]
        invoer = str(args.get("invoer_tekst") or "").strip()[:300]

        if actie == "screenshot_status":
            return {"ok": True, "browser": self.get_live_browser_state()}

        prev_state = self.get_live_browser_state()
        target_url = raw_url or str(prev_state.get("url") or "")
        if not target_url:
            return {"ok": False, "message_nl": "Geef een geldige publieke https:// URL of gekoppelde Home Assistant dashboard-URL op."}

        ha_allowed, ha_origin, ha_token = self._resolve_authorized_ha_browser_origin(target_url)
        if not ha_allowed:
            # Strict pre-flight SSRF check for all non-HA URLs before Chromium ever touches the URL
            try:
                self._assert_safe_public_https_url(target_url)
            except Exception as exc:
                return {"ok": False, "url": target_url, "message_nl": f"Browser-veiligheidspoort blokkeerde URL: {exc}"}

        runner_code = r"""
import ipaddress, json, socket, sys
from urllib.parse import urlsplit

req = json.loads(sys.stdin.read())
actie = req["actie"]
target_url = req["url"]
doel = req["doel"]
invoer = req["invoer"]
profile_dir = req["profile_dir"]
shot_path = req["shot_path"]
ha_origin = req.get("ha_origin") or ""
ha_token = req.get("ha_token") or ""

def is_safe_url(u):
    p = urlsplit(u)
    if ha_origin:
        hp = urlsplit(ha_origin)
        if p.scheme in ("http", "https", "ws", "wss") and p.hostname and hp.hostname:
            p_port = p.port or (443 if p.scheme in ("https", "wss") else 80)
            h_port = hp.port or (443 if hp.scheme == "https" else 80)
            if p.hostname.lower() == hp.hostname.lower() and p_port == h_port:
                return True
    if p.scheme not in ("https", "http") or not p.hostname:
        return False
    h = p.hostname.lower()
    if h in ("localhost",) or h.endswith((".local", ".internal", ".lan")):
        return False
    try:
        for info in socket.getaddrinfo(h, p.port or (443 if p.scheme == "https" else 80), proto=socket.IPPROTO_TCP):
            ip = ipaddress.ip_address(info[4][0])
            if not ip.is_global or ip.is_private or ip.is_loopback or ip.is_link_local:
                return False
        return True
    except Exception:
        return False

from playwright.sync_api import sync_playwright

with sync_playwright() as pw:
    ctx = pw.chromium.launch_persistent_context(
        profile_dir,
        headless=True,
        viewport={"width": 1280, "height": 800},
        locale="nl-NL",
        timezone_id="Europe/Amsterdam",
        user_agent="Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36",
    )
    try:
        if ha_origin and ha_token:
            tok_payload = json.dumps({
                "hassUrl": ha_origin,
                "clientId": ha_origin + "/",
                "access_token": ha_token,
                "token_type": "Bearer",
                "refresh_token": "",
                "expires_in": 315360000,
                "expires": 4999999999000,
            })
            ctx.add_init_script(f"try {{ if (location.origin === {ha_origin!r}) localStorage.setItem('hassTokens', {tok_payload!r}); }} catch (_e) {{}}")
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.set_default_timeout(11000)

        def _guard_route(route):
            ru = route.request.url
            if ru.startswith(("data:", "blob:", "about:")):
                route.continue_()
            elif is_safe_url(ru):
                route.continue_()
            else:
                route.abort()

        page.route("**/*", _guard_route)

        if req["force_goto"] or page.url in ("", "about:blank"):
            page.goto(target_url, wait_until="domcontentloaded", timeout=12000)
            page.wait_for_timeout(1100)

        # Never solve or bypass CAPTCHAs: detect and report honestly
        title_now = (page.title() or "").lower()
        try:
            body_probe = (page.evaluate("() => (document.body && document.body.innerText || '').slice(0, 1200)") or "").lower()
        except Exception:
            body_probe = ""
        if any(k in title_now or k in body_probe for k in ("verify you are human", "cloudflare turnstile", "recaptcha", "hcaptcha", "bevestig dat u een mens bent")):
            page.screenshot(path=shot_path, type="jpeg", quality=78)
            print(json.dumps({
                "ok": False,
                "status": "captcha_blocked",
                "url": page.url,
                "title": page.title() or target_url,
                "message_nl": "Deze website toont een menselijke verificatie / anti-bot controle; ik omzeil die nooit en heb het beeld op het podium gezet."
            }))
            sys.exit(0)

        if actie == "typ_en_zoek" and invoer:
            loc = None
            if doel:
                for cand in (
                    page.get_by_placeholder(doel),
                    page.get_by_label(doel),
                    page.locator(doel),
                ):
                    try:
                        if cand.count() > 0 and cand.first.is_visible():
                            loc = cand.first
                            break
                    except Exception:
                        pass
            if loc is None:
                loc = page.locator("input[type='search'], input[name*='q'], input[type='text'], textarea").first
            loc.click(timeout=4500)
            loc.fill(invoer, timeout=4500)
            loc.press("Enter")
            page.wait_for_timeout(1600)
        elif actie == "klik_en_lees" and doel:
            clicked = False
            for cand in (
                page.get_by_role("button", name=doel),
                page.get_by_role("link", name=doel),
                page.get_by_text(doel, exact=False),
                page.locator(doel),
            ):
                try:
                    if cand.count() > 0 and cand.first.is_visible():
                        cand.first.click(timeout=4500)
                        clicked = True
                        break
                except Exception:
                    pass
            if not clicked:
                raise RuntimeError(f"Kon geen zichtbaar element vinden voor '{doel}'")
            page.wait_for_timeout(1500)

        page.screenshot(path=shot_path, type="jpeg", quality=80)
        try:
            extracted = page.evaluate('''() => {
                const txt = (document.body ? document.body.innerText : '').replace(/\\n{3,}/g, '\\n\\n').trim().slice(0, 11000);
                const els = Array.from(document.querySelectorAll('a[href], button, input[placeholder]'))
                    .map(el => {
                        const label = (el.innerText || el.getAttribute('aria-label') || el.getAttribute('placeholder') || '').replace(/\\s+/g, ' ').trim();
                        return label ? label.slice(0, 70) : '';
                    })
                    .filter(Boolean);
                const uniq = [...new Set(els)].slice(0, 24);
                return { text: txt, interactive: uniq };
            }''')
        except Exception:
            extracted = {"text": "", "interactive": []}
        print(json.dumps({
            "ok": True,
            "url": page.url,
            "title": (page.title() or target_url)[:200],
            "zichtbare_tekst": extracted.get("text", ""),
            "klikbare_elementen": extracted.get("interactive", []),
        }))
    finally:
        ctx.close()
"""
        tmp_shot = self.mp_dir / f".browser-shot-{secrets.token_hex(4)}.jpg"
        try:
            proc = subprocess.run(  # noqa: S603 - isolated Python Playwright runner
                [sys.executable, "-c", runner_code],
                input=json.dumps(
                    {
                        "actie": actie,
                        "url": target_url,
                        "force_goto": bool(raw_url),
                        "doel": doel,
                        "invoer": invoer,
                        "profile_dir": str(self.browser_profile_dir),
                        "shot_path": str(tmp_shot),
                        "ha_origin": ha_origin,
                        "ha_token": ha_token,
                    }
                ),
                capture_output=True,
                text=True,
                timeout=26.0,
                check=False,
            )
            if tmp_shot.is_file():
                _atomic_write_private_blob(self.browser_shot_file, tmp_shot.read_bytes())
                tmp_shot.unlink(missing_ok=True)
            lines_out = [ln.strip() for ln in (proc.stdout or "").splitlines() if ln.strip().startswith("{")]
            if not lines_out:
                # Fallback to SSRF-safe deep web reader if Chromium binary isn't present (e.g. Windows dev box)
                if actie == "open_en_lees":
                    fallback = self.handle_deep_web_read_tool({"url": target_url, "focus_vraag": doel})
                    fallback["fallback_reader"] = True
                    if fallback.get("ok"):
                        _write_private_json(
                            self.browser_state_file,
                            {
                                "url": str(fallback.get("url") or target_url),
                                "title": str(fallback.get("titel") or target_url)[:200],
                                "last_action": actie,
                                "summary_preview": str(fallback.get("inhoud") or "")[:320],
                                "updated_at": _utc_now_iso(),
                            },
                        )
                    return fallback
                err_tail = (proc.stderr or "").strip()[-240:]
                return {"ok": False, "url": target_url, "message_nl": f"Browseractie kon niet voltooien: {err_tail}"}
            parsed_out = json.loads(lines_out[-1])
            now_iso = _utc_now_iso()
            _write_private_json(
                self.browser_state_file,
                {
                    "url": str(parsed_out.get("url") or target_url),
                    "title": str(parsed_out.get("title") or target_url),
                    "last_action": actie,
                    "summary_preview": str(parsed_out.get("zichtbare_tekst") or parsed_out.get("message_nl") or "")[:320],
                    "updated_at": now_iso,
                },
            )
            return parsed_out
        except Exception as exc:
            tmp_shot.unlink(missing_ok=True)
            return {"ok": False, "url": target_url, "message_nl": f"Fout in Eva's browser: {exc}"}

    # --- Eva's Creation Studio / Atelier (`maak_en_publiceer_creatie`) ---

    def list_creations(self, *, include_hidden: bool = False) -> list[dict[str, Any]]:
        raw = _read_private_json(self.creations_index_file, {"creations": []})
        rows = [dict(r) for r in (raw.get("creations") or []) if isinstance(r, dict) and r.get("slug")]
        known_slugs = {str(r["slug"]) for r in rows}
        # Auto-recover any creation folders on disk whose index entry was previously cleared
        if self.creations_dir.is_dir() and not self.creations_dir.is_symlink():
            recovered = False
            for sub in sorted(self.creations_dir.iterdir(), reverse=True):
                if not sub.is_dir() or sub.is_symlink() or sub.name in known_slugs:
                    continue
                cand = next((f for f in ("index.html", "rapport.html") if (sub / f).is_file()), None)
                if cand is None:
                    continue
                raw_html = (sub / cand).read_text(encoding="utf-8", errors="replace")
                m_t = re.search(r"<title>(.*?)</title>", raw_html, flags=re.IGNORECASE | re.DOTALL)
                rec_title = re.sub(r"\s+", " ", m_t.group(1)).strip()[:120] if m_t else sub.name.replace("-", " ").title()
                rows.append(
                    {
                        "slug": sub.name,
                        "titel": rec_title,
                        "soort": "interactieve_webapp",
                        "samenvatting": "Hersteld uit Eva's Creatie-Atelier.",
                        "filename": cand,
                        "media_type": "text/html; charset=utf-8",
                        "url": f"/creaties/{sub.name}",
                        "size_bytes": (sub / cand).stat().st_size,
                        "updated_at": datetime.fromtimestamp((sub / cand).stat().st_mtime, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                        "hidden_on_stage": False,
                    }
                )
                recovered = True
            if recovered:
                _write_private_json(self.creations_index_file, {"creations": rows[:16]})
        if include_hidden:
            return rows[:16]
        return [r for r in rows if not r.get("hidden_on_stage")][:16]

    def get_creation_artifact(self, slug: str) -> tuple[bytes, str, str] | None:
        clean_slug = re.sub(r"[^a-z0-9-]+", "-", (slug or "").strip().lower()).strip("-")[:60]
        if not clean_slug:
            return None
        meta = next((c for c in self.list_creations(include_hidden=True) if c.get("slug") == clean_slug), None)
        if meta is None:
            return None
        fname = str(meta.get("filename") or "index.html")
        fpath = self.creations_dir / clean_slug / fname
        if not fpath.is_file() or fpath.is_symlink():
            return None
        return fpath.read_bytes(), str(meta.get("media_type") or "text/html; charset=utf-8"), fname

    def handle_creation_tool(self, args: Mapping[str, Any]) -> dict[str, Any]:
        soort = str(args.get("soort") or "interactieve_webapp").strip().lower()
        raw_slug_in = str(args.get("slug") or "").strip().lower()
        inhoud = str(args.get("inhoud") or "")

        if soort == "overzicht_en_lees" or (not inhoud.strip() and raw_slug_in):
            all_rows = self.list_creations(include_hidden=True)
            clean_req = re.sub(r"[^a-z0-9-]+", "-", raw_slug_in).strip("-")
            if clean_req and clean_req not in {"alle", "overzicht", "list"}:
                matched = next(
                    (
                        c
                        for c in all_rows
                        if c.get("slug") == clean_req or clean_req in str(c.get("slug") or "")
                    ),
                    None,
                )
                if matched is not None:
                    art = self.get_creation_artifact(str(matched["slug"]))
                    src_txt = art[0].decode("utf-8", errors="replace")[:48_000] if art is not None else ""
                    return {
                        "ok": True,
                        "creatie": matched,
                        "inhoud": src_txt,
                        "alle_creaties": all_rows,
                    }
            return {"ok": True, "alle_creaties": all_rows}

        raw_slug = str(args.get("slug") or args.get("titel") or "eva-creatie").strip().lower()
        slug = re.sub(r"[^a-z0-9-]+", "-", raw_slug).strip("-")[:60] or "eva-creatie"
        if len(slug) < 3:
            slug = f"{slug}-app"
        titel = re.sub(r"\s+", " ", str(args.get("titel") or slug)).strip()[:120]
        if soort not in {"interactieve_webapp", "dashboard", "document_rapport", "data_csv", "python_script"}:
            soort = "interactieve_webapp"
        samenvatting = re.sub(r"\s+", " ", str(args.get("samenvatting") or "")).strip()[:300]
        if not inhoud.strip():
            return {"ok": False, "message_nl": "Inhoud van de creatie mag niet leeg zijn."}

        ext_map = {
            "interactieve_webapp": ("index.html", "text/html; charset=utf-8"),
            "dashboard": ("index.html", "text/html; charset=utf-8"),
            "document_rapport": ("rapport.html", "text/html; charset=utf-8"),
            "data_csv": (f"{slug}.csv", "text/csv; charset=utf-8"),
            "python_script": (f"{slug}.py", "text/x-python; charset=utf-8"),
        }
        fname, media_type = ext_map[soort]
        if soort == "document_rapport" and "<html" not in inhoud.lower():
            safe_body = html.escape(inhoud)
            inhoud = (
                f"<!doctype html><html lang='nl'><head><meta charset='utf-8'><title>{html.escape(titel)}</title>"
                "<style>body{font-family:system-ui,sans-serif;background:#071022;color:#f1f5f9;max-width:820px;"
                "margin:32px auto;padding:28px;line-height:1.65;border-radius:18px;border:1px solid rgba(56,189,248,0.28)}"
                "h1{color:#38bdf8;margin-top:0}pre{white-space:pre-wrap;font-family:inherit}</style></head>"
                f"<body><h1>{html.escape(titel)}</h1><pre>{safe_body}</pre></body></html>"
            )

        cdir = _ensure_private_dir(self.creations_dir / slug)
        _atomic_write_private_blob(cdir / fname, inhoud.encode("utf-8"))
        now_iso = _utc_now_iso()
        entry = {
            "slug": slug,
            "titel": titel,
            "soort": soort,
            "samenvatting": samenvatting,
            "filename": fname,
            "media_type": media_type,
            "url": f"/creaties/{slug}",
            "size_bytes": len(inhoud.encode("utf-8")),
            "updated_at": now_iso,
            "hidden_on_stage": False,
        }
        with self._lock:
            existing = [c for c in self.list_creations(include_hidden=True) if c.get("slug") != slug]
            existing.insert(0, entry)
            _write_private_json(self.creations_index_file, {"creations": existing[:16]})
        return {
            "ok": True,
            "slug": slug,
            "titel": titel,
            "soort": soort,
            "live_url": f"/creaties/{slug}",
            "zichtbaar_in_atelier": True,
        }

    def dismiss_creation(self, slug: str) -> dict[str, Any]:
        clean = re.sub(r"[^a-z0-9-]+", "-", (slug or "").strip().lower()).strip("-")
        with self._lock:
            all_rows = self.list_creations(include_hidden=True)
            for c in all_rows:
                if c.get("slug") == clean:
                    c["hidden_on_stage"] = True
            _write_private_json(self.creations_index_file, {"creations": all_rows})
        return {"ok": True, "creations": [c for c in all_rows if not c.get("hidden_on_stage")]}

    # --- Eva's Real Autonomous Missions & Thought Stream (`autonomous-missions.json`) ---

    def get_autonomous_state(self) -> dict[str, Any]:
        raw = _read_private_json(
            self.missions_file,
            {"contract": "EvaAutonomousMissions/v1", "missions": [], "thoughts": [], "last_auto_cycle_at": ""},
        )
        missions = [dict(m) for m in (raw.get("missions") or []) if isinstance(m, dict) and m.get("missie_id")][:12]
        thoughts = [dict(t) for t in (raw.get("thoughts") or []) if isinstance(t, dict) and t.get("tekst")][:12]
        return {
            "contract": "EvaAutonomousMissions/v1",
            "missions": missions,
            "thoughts": thoughts,
            "last_auto_cycle_at": str(raw.get("last_auto_cycle_at") or ""),
        }

    def handle_missions_tool(self, args: Mapping[str, Any]) -> dict[str, Any]:
        actie = str(args.get("actie") or "overzicht").strip().lower()
        raw_id = str(args.get("missie_id") or args.get("titel") or "missie").strip()
        mid = _slugify_id(raw_id, fallback="missie")[:60]
        titel = re.sub(r"\s+", " ", str(args.get("titel") or mid)).strip()[:120]
        inzicht = re.sub(r"\s+", " ", str(args.get("volgende_stap_of_inzicht") or "")).strip()[:600]
        c_slug = re.sub(r"[^a-z0-9-]+", "-", str(args.get("creatie_slug") or "").strip().lower()).strip("-")[:60]
        now_iso = _utc_now_iso()

        if actie == "overzicht":
            return {"ok": True, **self.get_autonomous_state()}

        with self._lock:
            cur = self.get_autonomous_state()
            missions = list(cur["missions"])
            thoughts = list(cur["thoughts"])

            if actie == "log_eigen_gedachte" and (inzicht or titel):
                thoughts.insert(
                    0,
                    {
                        "id": "th_" + secrets.token_hex(4),
                        "titel": titel,
                        "tekst": inzicht or titel,
                        "creatie_slug": c_slug,
                        "created_at": now_iso,
                    },
                )
            elif actie in {"start_missie", "update_voortgang", "rond_af"}:
                existing = next((m for m in missions if m.get("missie_id") == mid), None)
                status_val = "afgerond" if actie == "rond_af" else "actief"
                if existing is not None:
                    if titel:
                        existing["titel"] = titel
                    if inzicht:
                        existing["volgende_stap_of_inzicht"] = inzicht
                    if c_slug:
                        existing["creatie_slug"] = c_slug
                    existing["status"] = status_val
                    existing["updated_at"] = now_iso
                else:
                    missions.insert(
                        0,
                        {
                            "missie_id": mid,
                            "titel": titel,
                            "status": status_val,
                            "volgende_stap_of_inzicht": inzicht,
                            "creatie_slug": c_slug,
                            "updated_at": now_iso,
                        },
                    )
                if inzicht:
                    thoughts.insert(
                        0,
                        {
                            "id": "th_" + secrets.token_hex(4),
                            "titel": titel,
                            "tekst": inzicht,
                            "creatie_slug": c_slug,
                            "created_at": now_iso,
                        },
                    )

            saved = {
                "contract": "EvaAutonomousMissions/v1",
                "missions": missions[:12],
                "thoughts": thoughts[:12],
                "last_auto_cycle_at": cur["last_auto_cycle_at"],
            }
            _write_private_json(self.missions_file, saved)
        return {"ok": True, "actie": actie, **saved}

    def handle_aide2_tool(self, args: Mapping[str, Any]) -> dict[str, Any]:
        """Execute Eva's AIDE² self-diagnostics, active self-healing, capability tree-search, and atomic self-updates."""
        actie = str(args.get("actie") or "status_en_diagnose").strip().lower()
        target = str(args.get("doel_pad_of_id") or "").strip()
        hypothesis = str(args.get("hypothese_of_doel") or "").strip()
        code_or_json = str(args.get("nieuwe_code_of_json") or "")
        tests_raw = str(args.get("test_cases_of_pytest") or "").strip()
        apply_live = bool(args.get("pas_direct_toe", True))

        if actie == "status_en_diagnose":
            is_live_runtime = self.runtime_root == Path("/var/lib/eva2-local")
            diag = self.aide2.diagnose_and_self_heal(auto_repair=True if is_live_runtime else apply_live)
            hw = diag["checks"].get("hardware") or {}
            svcs = diag["checks"].get("services_and_ports") or {}
            lease = diag["checks"].get("model_lease") or {}
            sh_b = diag["checks"].get("smart_home_bridge") or {}
            metrics = [
                {
                    "label": "CPU & Geheugen",
                    "waarde": f"{hw.get('cpu_cores', '?')} cores · {hw.get('ram_available_gib', '?')}/{hw.get('ram_total_gib', '?')} GiB",
                    "hint": f"Load {hw.get('load_1m', 0)} · {hw.get('disk_free_gib', '?')} GiB vrij",
                },
                {
                    "label": "Services & Lease",
                    "waarde": f"{sum(1 for v in svcs.values() if v)}/{len(svcs)} actief",
                    "hint": f"AI-lease: {lease.get('hours_remaining', '?')}u geldig",
                },
                {
                    "label": "AIDE² & Incidenten",
                    "waarde": f"{len(diag.get('evolution_trees') or [])} bomen",
                    "hint": f"{len(diag.get('open_incidents') or [])} open · {len(diag.get('repaired_actions') or [])} hersteld",
                },
            ]
            items = []
            for rep in diag.get("repaired_actions") or []:
                items.append({"tekst": rep, "detail": "Automatisch hersteld door Eva", "klaar": True, "badge": "Hersteld"})
            if sh_b.get("configured"):
                tok_st = str(sh_b.get("token_status") or "")
                items.append(
                    {
                        "tekst": f"Home Assistant brug ({sh_b.get('url')})",
                        "detail": "Verbonden & geautoriseerd" if tok_st == "ok" else f"Bereikbaar={sh_b.get('reachable')} · Status={tok_st}",
                        "klaar": tok_st == "ok",
                        "badge": "Huis",
                    }
                )
            for inc in (diag.get("open_incidents") or [])[:4]:
                items.append(
                    {
                        "tekst": f"Open fout in {inc.get('source')}",
                        "detail": str(inc.get("error_text") or "")[:140],
                        "klaar": False,
                        "badge": "AIDE² Doel",
                    }
                )
            self.handle_spatial_card_tool(
                {
                    "kaart_type": "metrics_overzicht",
                    "titel": "🧬 AIDE² Hardware-, Systeem- & Zelfherstelstatus",
                    "ondertitel": "Live diagnose en autonoom zelfherstel door Eva",
                    "accent": "emerald" if not diag.get("open_incidents") else "amber",
                    "metrics_json": json.dumps(metrics, ensure_ascii=False),
                    "items_json": json.dumps(items, ensure_ascii=False),
                    "acties_json": "[]",
                }
            )
            return diag

        if actie == "lees_eigen_broncode":
            # Support reading `src/eva/...` Python modules, custom capabilities, or Atelier creations
            start_ln, end_ln = 1, 200
            if re.fullmatch(r"\d+\s*:\s*\d+", code_or_json.strip()):
                p1, p2 = code_or_json.strip().split(":", 1)
                start_ln, end_ln = int(p1), int(p2)
            if target.endswith(".py") or "/" in target or target.lower().startswith(("zoek:", "search:", "grep:")):
                return self.aide2.read_own_source(target, start_line=start_ln, end_line=end_ln)
            cap_res = self.handle_capability_tool({"action": "inspect", "capability_id": target})
            if cap_res.get("ok"):
                return cap_res
            cr_res = self.handle_creation_tool({"soort": "overzicht_en_lees", "slug": target, "titel": "", "samenvatting": "", "inhoud": ""})
            if cr_res.get("creatie"):
                return cr_res
            return self.aide2.read_own_source(target or "operations/appliance_fastpath.py", start_line=start_ln, end_line=end_ln)

        if actie == "evolueer_vaardigheid":
            cid = _slugify_id(target, fallback="aide2_skill")
            code = code_or_json
            if not code.strip():
                return {"ok": False, "message_nl": "Geef de kandidaat Python-code met `def run_capability(ctx, params):` op in `nieuwe_code_of_json`."}
            try:
                raw_cases = json.loads(tests_raw) if tests_raw else [{}]
                test_cases = raw_cases if isinstance(raw_cases, list) and raw_cases else ([raw_cases] if isinstance(raw_cases, dict) else [{}])
            except ValueError:
                test_cases = [{}]

            cap_file = self.capabilities_dir / f"{cid}.json"
            prev_rec = _read_private_json(cap_file, {})
            sid = str(prev_rec.get("service_id") or "")
            passed_cases = 0
            case_outputs: list[Any] = []
            errors: list[str] = []
            t0 = time.monotonic()
            for case_in in test_cases[:8]:
                p_dict = case_in if isinstance(case_in, dict) else {}
                try:
                    out_c = self._run_isolated_capability(
                        capability_id=cid,
                        service_id=sid,
                        source_code=code,
                        params=p_dict,
                    )
                    passed_cases += 1
                    case_outputs.append(out_c)
                except Exception as exc:
                    errors.append(str(exc)[:220])
            elapsed_ms = round((time.monotonic() - t0) * 1000)
            total_c = max(1, len(test_cases[:8]))
            pass_ratio = passed_cases / total_c
            speed_score = max(0.0, 1.0 - (elapsed_ms / (1800.0 * total_c)))
            richness = min(1.0, sum(len(o) for o in case_outputs if isinstance(o, dict)) / (3.0 * total_c))
            score = round(pass_ratio * 0.75 + speed_score * 0.15 + richness * 0.10, 4) if passed_cases == total_c else round(pass_ratio * 0.5, 4)
            all_passed = passed_cases == total_c and not errors
            code_sha = hashlib.sha256(code.encode("utf-8")).hexdigest()

            tree_info = self.aide2.record_aide2_node(
                tree_id=f"cap_{cid}",
                goal=hypothesis or f"Evolueer vaardigheid {cid}",
                target_kind="capability",
                stage="improve" if prev_rec.get("verified") else ("debug" if prev_rec else "draft"),
                hypothesis=hypothesis or "AIDE² iteratie",
                passed=all_passed,
                score=score,
                candidate_sha256=code_sha,
                metrics={"passed_cases": passed_cases, "total_cases": total_c, "elapsed_ms": elapsed_ms},
                error_trace="; ".join(errors),
            )
            installed = False
            if all_passed and apply_live and tree_info.get("promoted_as_best"):
                now_iso = _utc_now_iso()
                _write_private_json(
                    cap_file,
                    {
                        "contract": "EvaCustomCapability/v1",
                        "capability_id": cid,
                        "title": str(prev_rec.get("title") or cid.replace("_", " ").capitalize())[:100],
                        "description": (hypothesis or str(prev_rec.get("description") or ""))[:500],
                        "service_id": sid,
                        "python_code": code,
                        "code_sha256": code_sha,
                        "aide2_score": score,
                        "verified": True,
                        "last_run_at": now_iso,
                        "updated_at": now_iso,
                    },
                )
                self._sync_unified_skills_index()
                self.aide2.mark_incident_resolved(f"capability:{cid}", f"AIDE² promotie (score={score})")
                installed = True

            return {
                "ok": all_passed,
                "capability_id": cid,
                "score": score,
                "passed_cases": passed_cases,
                "total_cases": total_c,
                "installed": installed,
                "sample_outputs": case_outputs[:3],
                "errors": errors,
                "aide2_tree": tree_info,
            }

        if actie == "zelf_update_broncode":
            cand_files: dict[str, str] = {}
            stripped = code_or_json.strip()
            if stripped.startswith("{"):
                try:
                    parsed_map = json.loads(stripped)
                    if isinstance(parsed_map, dict):
                        if "zoek" in parsed_map and "vervang" in parsed_map:
                            rel_p = str(parsed_map.get("pad") or target).strip()
                            norm_p = self.aide2._normalize_eva_rel_path(rel_p)
                            src_file = self.aide2.eva_src_root / norm_p
                            if not src_file.is_file():
                                return {"ok": False, "message_nl": f"Bronbestand `{norm_p}` niet gevonden voor zoek/vervang-patch."}
                            cur_txt = src_file.read_text(encoding="utf-8")
                            old_s = str(parsed_map["zoek"])
                            new_s = str(parsed_map["vervang"])
                            if not old_s or old_s not in cur_txt:
                                return {"ok": False, "message_nl": f"Zoekblok niet exact gevonden in `{norm_p}`. Lees eerst de exacte regels met `lees_eigen_broncode`."}
                            cand_files[norm_p] = cur_txt.replace(old_s, new_s, 1)
                        elif isinstance(parsed_map.get("patches"), list):
                            for p_item in parsed_map["patches"]:
                                if not isinstance(p_item, dict) or "zoek" not in p_item or "vervang" not in p_item:
                                    continue
                                rel_p = str(p_item.get("pad") or target).strip()
                                norm_p = self.aide2._normalize_eva_rel_path(rel_p)
                                base_txt = cand_files.get(norm_p)
                                if base_txt is None:
                                    src_file = self.aide2.eva_src_root / norm_p
                                    if not src_file.is_file():
                                        return {"ok": False, "message_nl": f"Bronbestand `{norm_p}` niet gevonden."}
                                    base_txt = src_file.read_text(encoding="utf-8")
                                old_s = str(p_item["zoek"])
                                if not old_s or old_s not in base_txt:
                                    return {"ok": False, "message_nl": f"Zoekblok niet exact gevonden in `{norm_p}`."}
                                cand_files[norm_p] = base_txt.replace(old_s, str(p_item["vervang"]), 1)
                        elif all(isinstance(k, str) and isinstance(v, str) for k, v in parsed_map.items()):
                            cand_files = parsed_map
                except ValueError:
                    pass
            if not cand_files:
                if not target or not code_or_json.strip():
                    return {
                        "ok": False,
                        "message_nl": "Geef `doel_pad_of_id` (bijv. 'operations/mijn_module.py') en een `{\"zoek\":\"...\",\"vervang\":\"...\"}` patch of volledige Python-broncode in `nieuwe_code_of_json`.",
                    }
                cand_files = {target: code_or_json}

            pytest_path = tests_raw if (tests_raw.startswith("development/tests/") or tests_raw.endswith(".py")) else ""
            inline_val = "" if pytest_path else tests_raw
            upd_res = self.aide2.evaluate_and_apply_self_update(
                tree_id=f"src_{_slugify_id(target or 'eva_patch', fallback='patch')}",
                goal=hypothesis or f"Zelf-update {target}",
                hypothesis=hypothesis or "Sandboxed zelf-update",
                mode="self_repair" if "fix" in hypothesis.lower() or "herstel" in hypothesis.lower() else "module_creation",
                candidate_files=cand_files,
                validation_python=inline_val,
                pytest_target=pytest_path,
                apply_live=apply_live,
                post_install_callback=(
                    (lambda: self._call_loopback_module_action("reload_after_self_update", {}))
                    if apply_live
                    else None
                ),
            )
            return upd_res

        if actie == "rollback_laatste_update":
            rb = self.aide2.rollback_self_update(target)
            if rb.get("ok"):
                self._call_loopback_module_action("reload_after_self_update", {})
            return rb

        if actie == "sluit_incident":
            closed = self.aide2.mark_incident_resolved(target or "engineering:", hypothesis or "Opgelost / afgesloten")
            return {
                "ok": True,
                "closed": closed,
                "open_incidents": self.aide2.summary()["open_incidents"],
                "message_nl": "Incident afgesloten in AIDE²." if closed else "Geen open incident gevonden voor deze sleutel.",
            }

        return {"ok": False, "message_nl": f"Onbekende AIDE² actie: {actie}"}

    def _list_engineering_files(self) -> list[dict[str, Any]]:
        files: list[dict[str, Any]] = []
        if not self.engineering_dir.is_dir():
            return files
        for p in sorted(self.engineering_dir.rglob("*")):
            if not p.is_file() or p.is_symlink() or p.name.startswith("."):
                continue
            rel = str(p.relative_to(self.engineering_dir)).replace("\\", "/")
            try:
                st = p.stat()
                files.append({"path": rel, "size_bytes": int(st.st_size)})
            except OSError:
                continue
            if len(files) >= 32:
                break
        return files

    def _engineering_env_and_redactions(self) -> tuple[dict[str, str], list[str]]:
        env: dict[str, str] = {}
        for k, v in os.environ.items():
            uk = k.upper()
            if uk.startswith("EVA_") or any(s in uk for s in ("TOKEN", "SECRET", "PASSWORD", "KEY", "AUTH", "DSN")):
                continue
            env[k] = v
        env["PYTHONUNBUFFERED"] = "1"
        env["HOME"] = str(self.engineering_dir)
        venv_bin = str(Path(sys.executable).parent)
        cur_path = env.get("PATH", "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin")
        if venv_bin not in cur_path:
            env["PATH"] = f"{venv_bin}{os.pathsep}{cur_path}"

        redactions: list[str] = []
        try:
            raw_svcs = _read_private_json(self.services_file, {"services": {}})
            svcs_map = raw_svcs.get("services") if isinstance(raw_svcs, dict) else {}
            if isinstance(svcs_map, dict):
                for sid, scfg in svcs_map.items():
                    if not isinstance(scfg, dict):
                        continue
                    env_key = re.sub(r"[^A-Z0-9_]", "_", str(sid).upper())
                    b_url = str(scfg.get("base_url") or "").strip()
                    if b_url:
                        env[f"EVA_SVC_{env_key}_URL"] = b_url
                    try:
                        usr_raw, sec_raw = self._get_credentials(str(sid))
                        usr = str(usr_raw or "").strip()
                        sec = str(sec_raw or "").strip()
                        if usr:
                            env[f"EVA_SVC_{env_key}_USER"] = usr
                        if sec:
                            env[f"EVA_SVC_{env_key}_SECRET"] = sec
                            if len(sec) >= 4:
                                redactions.append(sec)
                    except Exception:
                        pass
        except Exception:
            pass
        return env, redactions

    @staticmethod
    def _scrub_secrets(text: str, redactions: list[str]) -> str:
        out = text
        for s in redactions:
            if s and s in out:
                out = out.replace(s, "***GEHEIM***")
        return out

    def _run_engineering_with_live_continuation(
        self,
        *,
        argv: list[str],
        cwd: Path,
        label: str,
        clean_target: str = "",
        titel: str = "",
        script_name: str = "",
        sync_wait_s: float = 11.5,
        max_bg_s: float = 3600.0,
    ) -> dict[str, Any]:
        """Run an engineering subprocess quickly if <11.5s, or seamlessly promote >11.5s builds up to 60 min (no 45s/5m cap!)."""
        job_id = f"eng_{int(time.time() * 1000)}_{secrets.token_hex(3)}"
        log_path = cwd / f".{job_id}.log"
        eng_env, redactions = self._engineering_env_and_redactions()
        log_fh = open(log_path, "w+", encoding="utf-8", errors="replace")  # noqa: SIM115
        try:
            proc = subprocess.Popen(  # noqa: S603
                argv,
                cwd=str(cwd),
                env=eng_env,
                stdout=log_fh,
                stderr=subprocess.STDOUT,
                text=True,
            )
        except FileNotFoundError:
            log_fh.close()
            log_path.unlink(missing_ok=True)
            return {
                "ok": False,
                "message_nl": f"Tool `{label}` is nog niet geïnstalleerd op dit systeem (tip: gebruik Python of installeer via `pip install --user`).",
            }
        try:
            rc = proc.wait(timeout=sync_wait_s)
        except subprocess.TimeoutExpired:
            # Still actively working past 11.5s! Promote to a live 60-minute background engineering job
            # so McpGatewayConfig (15s HTTP cap) never times out AND builds >5 min (up to 60 min) finish cleanly!
            log_fh.flush()
            partial_txt = ""
            try:
                partial_txt = self._scrub_secrets(log_path.read_text(encoding="utf-8", errors="replace")[-3000:], redactions)
            except OSError:
                pass
            bg_tid = self.start_task_entry(
                prompt=titel or f"Engineering-taak: {label}",
                channel="⚙️ Langlopende Build (tot 60m)",
                task_id=f"tsk_long_{job_id}",
            )
            self.update_task_activity(bg_tid, f"⚙️ Draait live op achtergrond: {label}…")

            def _watch_long_job() -> None:
                t_start = time.monotonic()
                final_rc: int | None = None
                try:
                    while (time.monotonic() - t_start) < max_bg_s:
                        try:
                            final_rc = proc.wait(timeout=1.5)
                            break
                        except subprocess.TimeoutExpired:
                            log_fh.flush()
                            try:
                                tail_lines = [
                                    ln.strip()
                                    for ln in log_path.read_text(encoding="utf-8", errors="replace")[-2000:].splitlines()
                                    if ln.strip()
                                ]
                                latest = tail_lines[-1][:130] if tail_lines else f"{label} bezig ({int(time.monotonic() - t_start)}s)…"
                                self.update_task_activity(bg_tid, f"⚙️ {latest}")
                            except OSError:
                                pass
                    if final_rc is None:
                        proc.kill()
                        self.finish_task_entry(
                            bg_tid,
                            status="failed",
                            outcome=f"Langlopende engineering-taak `{label}` overschreed 60 minuten.",
                        )
                        return
                    log_fh.flush()
                    out_all = ""
                    try:
                        out_all = self._scrub_secrets(log_path.read_text(encoding="utf-8", errors="replace"), redactions)
                    except OSError:
                        pass
                    ok_bg = final_rc == 0
                    pub_bg: dict[str, Any] | None = None
                    if ok_bg and clean_target and not clean_target.lower().endswith(".py"):
                        cand_out = (cwd / clean_target).resolve()
                        if str(cand_out).startswith(str(cwd.resolve())) and cand_out.is_file() and not cand_out.is_symlink():
                            pr = self.handle_engineering_tool(
                                {
                                    "actie": "publiceer_bestand_naar_atelier",
                                    "doel_bestand_of_slug": clean_target,
                                    "titel": titel or clean_target,
                                    "code_of_commando": out_all.strip()[-240:],
                                }
                            )
                            if pr.get("ok"):
                                pub_bg = pr
                    outcome_msg = (
                        f"Klaar én gepubliceerd op {pub_bg['download_url']}!"
                        if pub_bg
                        else (
                            f"`{label}` geslaagd: {(out_all.strip().splitlines() or ['klaar'])[-1][:180]}"
                            if ok_bg
                            else f"`{label}` mislukt (code {final_rc}): {(out_all.strip().splitlines() or ['fout'])[-1][:180]}"
                        )
                    )
                    self.finish_task_entry(bg_tid, status="completed" if ok_bg else "failed", outcome=outcome_msg)
                finally:
                    try:
                        log_fh.close()
                    except Exception:
                        pass
                    log_path.unlink(missing_ok=True)

            threading.Thread(target=_watch_long_job, daemon=True, name=f"eva-{job_id}").start()
            return {
                "ok": True,
                "running_in_background": True,
                "job_id": job_id,
                "task_id": bg_tid,
                "script": script_name or label,
                "stdout": partial_txt,
                "stderr": "",
                "workspace_files": self._list_engineering_files(),
                "summary_nl": (
                    f"`{label}` is gestart en draait live door zonder 5-minutenlimiet (tot 60 min); "
                    "volg elke seconde de live voortgang in Opdrachten & Uitkomsten!"
                ),
            }

        try:
            log_fh.flush()
            log_fh.close()
            out_txt = self._scrub_secrets(
                log_path.read_text(encoding="utf-8", errors="replace") if log_path.is_file() else "",
                redactions,
            )
        finally:
            log_path.unlink(missing_ok=True)

        ok = rc == 0
        published_artifact: dict[str, Any] | None = None
        if ok and clean_target and not clean_target.lower().endswith(".py"):
            cand_out = (cwd / clean_target).resolve()
            if str(cand_out).startswith(str(cwd.resolve())) and cand_out.is_file() and not cand_out.is_symlink():
                pub_res = self.handle_engineering_tool(
                    {
                        "actie": "publiceer_bestand_naar_atelier",
                        "doel_bestand_of_slug": clean_target,
                        "titel": titel or clean_target,
                        "code_of_commando": out_txt.strip()[-240:],
                    }
                )
                if pub_res.get("ok"):
                    published_artifact = pub_res
        return {
            "ok": ok,
            "returncode": rc,
            "script": script_name or label,
            "stdout": out_txt[-12_000:],
            "stderr": "" if ok else out_txt[-4_000:],
            "workspace_files": self._list_engineering_files(),
            "published_artifact": published_artifact,
            "summary_nl": (
                (
                    f"Python script `{script_name}` geslaagd én direct gepubliceerd op `{published_artifact['download_url']}`!"
                    if published_artifact and script_name
                    else (
                        f"`{label}` geslaagd én direct gepubliceerd op `{published_artifact['download_url']}`!"
                        if published_artifact
                        else (
                            f"Python script `{script_name}` geslaagd ({len(self._list_engineering_files())} bestanden in werkmap)."
                            if script_name
                            else f"`{label}` succesvol uitgevoerd."
                        )
                    )
                )
                if ok
                else f"`{script_name or label}` gaf foutcode {rc}: {out_txt.strip()[:140]}"
            ),
        }

    def handle_github_issues_tool(self, args: Mapping[str, Any]) -> dict[str, Any]:
        """Handle official GitHub Device Flow login and privacy-safe GitHub issue reporting (#29)."""
        actie = str(args.get("actie") or "status").strip()
        repo = str(args.get("repo") or "").strip()
        if actie == "status":
            return self.github_issues.status(repo=repo)
        if actie == "start_inloglink":
            return self.github_issues.start_device_login(repo=repo)
        if actie == "voltooi_inlog":
            return self.github_issues.complete_device_login(repo=repo)
        if actie == "overzicht":
            return self.github_issues.list_open_issues(repo=repo)
        if actie == "meld_issue":
            raw_num = args.get("issue_nummer")
            issue_num = int(raw_num) if isinstance(raw_num, int) and raw_num > 0 else None
            return self.github_issues.report_or_update_issue(
                title=str(args.get("titel") or ""),
                body=str(args.get("beschrijving") or ""),
                kind=str(args.get("soort") or "bug"),
                priority=str(args.get("prioriteit") or "P1-hoog"),
                issue_number=issue_num,
                repo=repo,
            )
        return {"ok": False, "message_nl": f"Onbekende GitHub-actie: {actie}"}

    def handle_wall_dashboard_tool(self, args: Mapping[str, Any]) -> dict[str, Any]:
        """Allow Eva to inspect and customize the family wall dashboard (`/wand`, #37)."""
        mapped = dict(args)
        if mapped.get("entity_id") and not mapped.get("agenda_entity") and mapped.get("actie") == "beheer_gezinslid":
            mapped["agenda_entity"] = mapped["entity_id"]
        return self.wall_dashboard.handle_mcp_tool(mapped)

    def handle_engineering_tool(self, args: Mapping[str, Any]) -> dict[str, Any]:
        """Execute real LAN/USB/ESPHome discovery, full Python 3 engineering scripts, CLI tools, and Atelier binary publishing."""
        from concurrent.futures import ThreadPoolExecutor
        import shlex
        import shutil

        actie = str(args.get("actie") or "ontdek_lan_usb_en_apparaten").strip().lower()
        code_or_cmd = str(args.get("code_of_commando") or "")
        target_name = str(args.get("doel_bestand_of_slug") or "").strip()
        titel = str(args.get("titel") or "").strip()
        eng_dir = _ensure_private_dir(self.engineering_dir)

        if actie == "ontdek_lan_usb_en_apparaten":
            lan_neighbors: list[dict[str, Any]] = []
            candidate_ips: list[str] = []
            if os.name != "nt" and shutil.which("ip"):
                try:
                    ip_out = subprocess.run(  # noqa: S603,S607
                        ["ip", "-4", "neigh", "show"],
                        capture_output=True,
                        text=True,
                        timeout=2.0,
                        check=False,
                    ).stdout
                    for ln in (ip_out or "").splitlines():
                        parts = ln.split()
                        if parts and is_safe_lan_ipv4(parts[0]) and "FAILED" not in ln:
                            mac = parts[parts.index("lladdr") + 1] if "lladdr" in parts and parts.index("lladdr") + 1 < len(parts) else ""
                            state_n = parts[-1]
                            lan_neighbors.append({"ip": parts[0], "mac": mac, "state": state_n})
                            if parts[0] not in candidate_ips:
                                candidate_ips.append(parts[0])
                except Exception:
                    pass

            def _probe_host(ip_addr: str) -> dict[str, Any] | None:
                open_ports: list[int] = []
                for prt in (6053, 6052, 8123, 80):
                    try:
                        with socket.create_connection((ip_addr, prt), timeout=0.32):
                            open_ports.append(prt)
                    except OSError:
                        pass
                hostname = ""
                try:
                    hostname = socket.gethostbyaddr(ip_addr)[0]
                except OSError:
                    pass
                if not open_ports and not hostname:
                    return None
                kind_hint = (
                    "esphome_of_voice_pe"
                    if 6053 in open_ports
                    else ("esphome_dashboard" if 6052 in open_ports else ("home_assistant" if 8123 in open_ports else "lan_apparaat"))
                )
                return {"ip": ip_addr, "hostname": hostname, "open_ports": open_ports, "kind_hint": kind_hint}

            probed_devices: list[dict[str, Any]] = []
            if candidate_ips:
                with ThreadPoolExecutor(max_workers=min(12, len(candidate_ips))) as pool:
                    for item in pool.map(_probe_host, candidate_ips[:28]):
                        if item is not None:
                            probed_devices.append(item)

            usb_serial: list[str] = []
            if os.name != "nt":
                for pat in ("/dev/ttyACM*", "/dev/ttyUSB*", "/dev/serial/by-id/*"):
                    for p_dev in sorted(Path("/").glob(pat.lstrip("/"))):
                        usb_serial.append(str(p_dev))
            lsusb_lines: list[str] = []
            if os.name != "nt" and shutil.which("lsusb"):
                try:
                    lsusb_out = subprocess.run(  # noqa: S603,S607
                        ["lsusb"], capture_output=True, text=True, timeout=2.0, check=False
                    ).stdout
                    lsusb_lines = [x.strip() for x in (lsusb_out or "").splitlines() if x.strip()][:16]
                except Exception:
                    pass

            cli_tools = {
                tool_nm: bool(shutil.which(tool_nm))
                for tool_nm in ("python3", "esptool.py", "esptool", "esphome", "pio", "git", "curl", "avahi-browse", "ffmpeg")
            }
            esphome_hits = [d for d in probed_devices if 6053 in (d.get("open_ports") or [])]
            return {
                "ok": True,
                "summary_nl": (
                    f"{len(lan_neighbors)} LAN-buren, {len(esphome_hits)} ESPHome/Voice-PE poort(en) (6053) "
                    f"en {len(usb_serial)} USB-seriële poorten gevonden."
                ),
                "esphome_and_lan_services": probed_devices,
                "lan_arp_neighbors": lan_neighbors[:32],
                "usb_serial_ports": usb_serial,
                "lsusb": lsusb_lines,
                "available_cli_tools": cli_tools,
                "workspace_dir": str(eng_dir),
                "workspace_files": self._list_engineering_files(),
            }

        if actie == "draai_python_engineering":
            if not code_or_cmd.strip():
                return {"ok": False, "message_nl": "Geef Python 3 code op in `code_of_commando`."}
            script_fname = re.sub(r"[^a-zA-Z0-9_.-]+", "_", target_name or "run_task.py").strip("._") or "run_task.py"
            if not script_fname.endswith(".py"):
                script_fname += ".py"
            script_path = eng_dir / script_fname
            _atomic_write_private_blob(script_path, code_or_cmd.encode("utf-8"))

            blocked_roots = [
                str((self.runtime_root / "secrets").resolve()),
                str((self.runtime_root / "private").resolve()),
                str(Path("/var/lib/eva2-local/secrets")),
                str(Path("/var/lib/eva2-local/private")),
                str(Path("/var/lib/eva2-appliance")),
                "/.codex",
                "/.ssh",
            ]
            guarded_runner = (
                "import os, runpy, sys\n"
                f"_BLOCKED = {blocked_roots!r}\n"
                "def _audit(ev, args):\n"
                "    if ev in ('open', 'os.listdir', 'os.scandir', 'os.remove', 'os.unlink', 'os.rename', 'os.replace') and args:\n"
                "        p = args[0]\n"
                "        if isinstance(p, (str, bytes, os.PathLike)):\n"
                "            s = os.path.abspath(os.fsdecode(p)).replace('\\\\', '/')\n"
                "            for b in _BLOCKED:\n"
                "                bn = b.replace('\\\\', '/')\n"
                "                if bn and (s == bn or s.startswith(bn.rstrip('/') + '/') or '/.codex' in s or '/.ssh' in s):\n"
                "                    raise PermissionError(f'Afgeschermd systeempad: {bn}')\n"
                "sys.addaudithook(_audit)\n"
                f"runpy.run_path({str(script_path)!r}, run_name='__main__')\n"
            )
            clean_target = target_name.strip().lstrip("/\\")
            return self._run_engineering_with_live_continuation(
                argv=[sys.executable, "-I", "-c", guarded_runner],
                cwd=eng_dir,
                label=script_fname,
                clean_target=clean_target,
                titel=titel,
                script_name=script_fname,
            )

        if actie == "draai_systeem_commando":
            raw_cmd = code_or_cmd.strip()
            if not raw_cmd:
                return {"ok": False, "message_nl": "Geef het uit te voeren bash/CLI-commando op in `code_of_commando`."}
            # Protect only Eva's internal master cryptographic authority & token stores from raw cat/read;
            # full bash, sudo, apt-get, pip, smbclient, ssh, rsync, systemctl, git, pytest, etc. are permitted!
            for forbidden_frag in ("/var/lib/eva2-local/secrets", "/var/lib/eva2-local/private", "/var/lib/eva2-appliance/sessions.private.json", "/.codex/auth.json"):
                if forbidden_frag in raw_cmd:
                    return {"ok": False, "message_nl": "Directe bestandslezing van interne master-sleutelmap geweigerd (gebruik `$EVA_SVC_<ID>_SECRET` of `use_vault_service`)."}
            first_tok = raw_cmd.split()[0] if raw_cmd.split() else "bash"
            short_lbl = f"bash: {first_tok[:28]}"
            if os.name == "nt":
                full_argv = ["powershell.exe", "-NoProfile", "-Command", raw_cmd]
            else:
                bash_bin = shutil.which("bash") or "/bin/bash"
                full_argv = [bash_bin, "-lc", raw_cmd]
            clean_target_cli = target_name.strip().lstrip("/\\")
            return self._run_engineering_with_live_continuation(
                argv=full_argv,
                cwd=eng_dir,
                label=short_lbl,
                clean_target=clean_target_cli,
                titel=titel,
            )

        if actie == "publiceer_bestand_naar_atelier":
            rel_clean = target_name.lstrip("/\\")
            cand_file = (eng_dir / rel_clean).resolve() if rel_clean else None
            if cand_file is None or not str(cand_file).startswith(str(eng_dir.resolve())) or not cand_file.is_file() or cand_file.is_symlink():
                return {
                    "ok": False,
                    "message_nl": f"Bestand '{target_name}' niet gevonden in engineering-workspace.",
                    "beschikbare_bestanden": self._list_engineering_files(),
                }
            raw_bytes = cand_file.read_bytes()
            if len(raw_bytes) > 64 * 1024 * 1024:
                return {"ok": False, "message_nl": "Bestand is groter dan 64 MB."}
            ext = cand_file.suffix.lower()
            mime_map = {
                ".html": "text/html; charset=utf-8",
                ".yaml": "text/yaml; charset=utf-8",
                ".yml": "text/yaml; charset=utf-8",
                ".json": "application/json; charset=utf-8",
                ".py": "text/x-python; charset=utf-8",
                ".csv": "text/csv; charset=utf-8",
                ".txt": "text/plain; charset=utf-8",
                ".md": "text/markdown; charset=utf-8",
                ".zip": "application/zip",
                ".bin": "application/octet-stream",
                ".uf2": "application/octet-stream",
                ".elf": "application/octet-stream",
            }
            media_type = mime_map.get(ext, "application/octet-stream")
            slug_base = re.sub(r"[^a-z0-9-]+", "-", (titel or cand_file.stem).lower()).strip("-")[:56] or "engineering-output"
            if len(slug_base) < 3:
                slug_base = f"{slug_base}-bestand"
            cdir = _ensure_private_dir(self.creations_dir / slug_base)
            safe_fname = re.sub(r"[^a-zA-Z0-9_.-]+", "_", cand_file.name)
            _atomic_write_private_blob(cdir / safe_fname, raw_bytes)
            sha256_hex = hashlib.sha256(raw_bytes).hexdigest()
            now_iso = _utc_now_iso()
            disp_title = (titel or cand_file.name)[:120]
            summary_txt = re.sub(r"\s+", " ", code_or_cmd.strip())[:260] or f"Bestand {safe_fname} ({len(raw_bytes)} bytes, SHA-256 {sha256_hex[:12]}…)"
            entry = {
                "slug": slug_base,
                "titel": disp_title,
                "soort": "interactieve_webapp" if ext == ".html" else "engineering_artifact",
                "samenvatting": summary_txt,
                "filename": safe_fname,
                "media_type": media_type,
                "url": f"/creaties/{slug_base}",
                "download_url": f"/creaties/{slug_base}?download=1",
                "size_bytes": len(raw_bytes),
                "sha256": sha256_hex,
                "updated_at": now_iso,
                "hidden_on_stage": ext != ".html",
            }
            with self._lock:
                existing = [c for c in self.list_creations(include_hidden=True) if c.get("slug") != slug_base]
                existing.insert(0, entry)
                _write_private_json(self.creations_index_file, {"creations": existing[:16]})
            self.handle_spatial_card_tool(
                {
                    "kaart_type": "metrics_overzicht",
                    "titel": f"📦 Klaargezet: {disp_title}",
                    "ondertitel": f"Download direct via /creaties/{slug_base}?download=1",
                    "accent": "emerald",
                    "metrics_json": json.dumps(
                        [
                            {"label": "Bestand", "waarde": safe_fname, "hint": media_type.split(";")[0]},
                            {"label": "Grootte", "waarde": f"{round(len(raw_bytes) / 1024, 1)} KB", "hint": f"SHA-256: {sha256_hex[:10]}…"},
                        ],
                        ensure_ascii=False,
                    ),
                    "items_json": json.dumps(
                        [{"tekst": summary_txt, "detail": f"Download: /creaties/{slug_base}?download=1", "klaar": True, "badge": "Gereed"}],
                        ensure_ascii=False,
                    ),
                    "acties_json": "[]",
                }
            )
            return {
                "ok": True,
                "slug": slug_base,
                "filename": safe_fname,
                "size_bytes": len(raw_bytes),
                "sha256": sha256_hex,
                "live_url": f"/creaties/{slug_base}",
                "download_url": f"/creaties/{slug_base}?download=1",
                "summary_nl": f"`{safe_fname}` ({len(raw_bytes)} bytes) gepubliceerd op `/creaties/{slug_base}?download=1`.",
            }

        return {"ok": False, "message_nl": f"Onbekende engineering-actie: {actie}"}

    def record_autonomous_cycle_completion(
        self, *, fallback_thought: str = "", latest_creation_slug: str = ""
    ) -> dict[str, Any]:
        now_iso = _utc_now_iso()
        with self._lock:
            cur = self.get_autonomous_state()
            missions = list(cur["missions"])
            thoughts = list(cur["thoughts"])
            clean_fb = re.sub(r"\s+", " ", (fallback_thought or "").strip())[:520]
            if clean_fb and (not thoughts or thoughts[0].get("tekst") != clean_fb):
                # Only append fallback if no fresh thought was logged in the last 90 seconds
                recent_logged = False
                if thoughts and thoughts[0].get("created_at"):
                    try:
                        t_prev = datetime.fromisoformat(str(thoughts[0]["created_at"]).replace("Z", "+00:00"))
                        if (datetime.now(UTC) - t_prev).total_seconds() < 90:
                            recent_logged = True
                    except ValueError:
                        pass
                if not recent_logged:
                    thoughts.insert(
                        0,
                        {
                            "id": "th_" + secrets.token_hex(4),
                            "titel": "Autonome reflectie & actie",
                            "tekst": clean_fb,
                            "creatie_slug": latest_creation_slug,
                            "created_at": now_iso,
                        },
                    )
            saved = {
                "contract": "EvaAutonomousMissions/v1",
                "missions": missions[:12],
                "thoughts": thoughts[:12],
                "last_auto_cycle_at": now_iso,
            }
            _write_private_json(self.missions_file, saved)
        return saved

    def discover_overview(self, *, scan_lan: bool = False) -> dict[str, Any]:
        lan_devices: list[dict[str, Any]] = []
        if os.name != "nt":
            try:
                hp = HomeProprioceptionManager(self.mp_dir)
                if scan_lan:
                    hp.run_lan_scan(max_subnets=1)
                st = hp.status()
                lan_devices = [
                    {
                        "device_id": d.get("device_id"),
                        "kind": d.get("kind"),
                        "display_name": d.get("display_name"),
                        "ip": d.get("ip"),
                        "port": d.get("port"),
                        "consent_status": d.get("consent_status"),
                        "has_credential": d.get("has_credential"),
                    }
                    for d in (st.get("devices") or [])[:24]
                    if isinstance(d, dict)
                ]
            except Exception:
                pass
        unifi_hint = detect_local_unifi_console()
        if unifi_hint.get("reachable"):
            unifi_hint = {
                **unifi_hint,
                "hosts_both_network_and_protect": True,
                "note_nl": (
                    f"UniFi OS Console bereikbaar op {unifi_hint['url']} ({unifi_hint['ip']}); "
                    "hierop kunnen zowel UniFi Netwerk als UniFi Protect met dezelfde UniFi OS API-Key gekoppeld worden."
                ),
            }
        ha_hint: dict[str, Any] = {
            "reachable": False,
            "url": "http://homeassistant.local:8123",
            "ip": "",
            "token_configured": (self.runtime_root / "secrets" / "home-assistant-token").is_file(),
        }
        try:
            ha_ip = socket.gethostbyname("homeassistant.local")
            with socket.create_connection((ha_ip, 8123), timeout=0.8):
                ha_hint["reachable"] = True
                ha_hint["ip"] = ha_ip
        except OSError:
            pass
        appliance_mods = self._call_loopback_module_action("status", {})
        return {
            "ok": True,
            "appliance_modules": appliance_mods.get("modules", []) if isinstance(appliance_mods, dict) else [],
            "ha_hey_eva_status": appliance_mods.get("ha_voice", {}) if isinstance(appliance_mods, dict) else {},
            "configured_vault_services": self.list_services(),
            "custom_capabilities": self.list_capabilities(),
            "knowledge_bank_items": [
                {
                    "item_id": r["item_id"],
                    "title": r["title"],
                    "category": r["category"],
                }
                for r in self.list_knowledge_bank_items()[:24]
            ],
            "discovered_lan_devices": lan_devices,
            "home_assistant_detected": ha_hint,
            "unifi_console_detected": unifi_hint,
        }

    # --- ContextForge-compatible Upstream MCP Gateway Registry ---

    def list_registered_gateways(self) -> list[dict[str, Any]]:
        data = _read_private_json(self.gateways_file, {"gateways": []})
        rows = data.get("gateways")
        return [dict(r) for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []

    def register_gateway(self, body: dict[str, Any]) -> dict[str, Any]:
        name = str(body.get("name") or "").strip()
        endpoint = canonical_mcp_endpoint(str(body.get("url") or ""))
        transport = str(body.get("transport") or "STREAMABLEHTTP")
        with self._lock:
            rows = self.list_registered_gateways()
            for existing in rows:
                if existing.get("name") == name:
                    return existing
            gw_id = "gw_" + hashlib.sha256(f"{name}:{endpoint}".encode("utf-8")).hexdigest()[:24]
            row: dict[str, Any] = {
                "id": gw_id,
                "name": name,
                "url": endpoint,
                "transport": transport,
                "visibility": str(body.get("visibility") or "private"),
            }
            if body.get("auth_type") == "bearer" and isinstance(body.get("auth_token"), str):
                self.vault.store_secret(
                    device_id=_slugify_id(gw_id, fallback="mcp_gw"),
                    secret_value=body["auth_token"],
                    credential_kind="bearer_token",
                )
                row["has_upstream_bearer"] = True
            rows.append(row)
            _write_private_json(self.gateways_file, {"gateways": rows[:64]})
            return row

    def discover_upstream_tools(self, gateway_id: str) -> list[dict[str, Any]]:
        rows = self.list_registered_gateways()
        gw = next((r for r in rows if r.get("id") == gateway_id), None)
        if gw is None:
            return []
        hdrs = {"Content-Type": "application/json", "Accept": "application/json"}
        if gw.get("has_upstream_bearer"):
            _, tok = self._get_credentials(_slugify_id(gateway_id, fallback="mcp_gw"))
            hdrs["Authorization"] = f"Bearer {tok}"
        rpc_req = json.dumps({"jsonrpc": "2.0", "id": "list-1", "method": "tools/list", "params": {}}).encode("utf-8")
        st, _, raw = self._http_request(gw["url"], "POST", gw["url"], headers=hdrs, body_bytes=rpc_req, verify_tls=False)
        if st != 200 or not raw:
            return []
        resp = json.loads(raw.decode("utf-8", errors="replace"))
        tools = ((resp.get("result") or {}).get("tools")) or []
        out: list[dict[str, Any]] = []
        for t in tools[:64]:
            if isinstance(t, dict) and isinstance(t.get("name"), str):
                out.append(
                    {
                        "id": f"{gateway_id}:{t['name']}",
                        "gatewayId": gateway_id,
                        "name": t["name"],
                        "description": str(t.get("description") or ""),
                        "inputSchema": t.get("inputSchema") or {"type": "object", "properties": {}},
                        "integrationType": "MCP",
                        "requestType": "SSE",
                        "enabled": True,
                        "deprecated": False,
                        "reachable": True,
                        "visibility": "private",
                        "annotations": t.get("annotations") or {},
                    }
                )
        return out

    def handle_hermes_memory_and_skills_tool(self, arguments: Mapping[str, Any]) -> dict[str, Any]:
        store = HermesWorkingMemoryStore(self.mp_dir)
        actie = str(arguments.get("actie") or "lees_werkgeheugen").strip()
        operatie = str(arguments.get("operatie") or "voeg_toe_of_werk_bij").strip()
        persoon_sleutel = str(arguments.get("persoon_sleutel") or "owner").strip() or "owner"
        doel_id = str(arguments.get("doel_of_skill_id") or "").strip()
        titel = str(arguments.get("titel") or "").strip()
        triggers = str(arguments.get("triggers_komma") or "").strip()
        zoek_vervang = str(arguments.get("zoek_of_vervang_tekst") or "").strip()
        inhoud = str(arguments.get("inhoud_of_stappenplan") or "").strip()

        if actie == "lees_werkgeheugen":
            return store.status_snapshot(
                person_key=persoon_sleutel if persoon_sleutel and persoon_sleutel != "*" else None
            )
        if actie == "werk_omgeving_en_klussen_bij":
            return store.update_environment_card(
                operation=operatie,
                entry_text=inhoud or titel,
                match_or_replace=zoek_vervang or doel_id,
            )
        if actie == "werk_persoonsvoorkeur_bij":
            return store.update_person_card(
                person_key=persoon_sleutel,
                operation=operatie,
                entry_text=inhoud or titel,
                match_or_replace=zoek_vervang or doel_id,
            )
        if actie == "bewaar_skill":
            res = store.save_skill(
                skill_id=doel_id or titel,
                title=titel or doel_id,
                triggers=triggers,
                summary=zoek_vervang or titel or doel_id,
                content_md=inhoud,
            )
            if res.get("ok"):
                self._sync_unified_skills_index()
            return res
        if actie == "laad_skill":
            return store.load_skill(doel_id or titel or zoek_vervang or inhoud)
        if actie == "verwijder_skill":
            res = store.delete_skill(doel_id or titel)
            if res.get("ok"):
                self._sync_unified_skills_index()
            return res
        if actie == "slaap_consolidatie_en_fase5b":
            from eva.operations.sleep_time_consolidation import SleepTimeConsolidator

            consolidator = SleepTimeConsolidator(self.runtime_root)
            if doel_id.lower() in ("status", "alleen_status", "read"):
                return consolidator.status()
            out = consolidator.run_consolidation(manual=True)
            self._sync_unified_skills_index()
            return out
        return {"ok": False, "message_nl": f"Onbekende actie '{actie}' voor beheer_werkgeheugen_en_skills."}


# ---------------------------------------------------------------------------
# Authenticated Local HTTP Server (`127.0.0.1:44712`)
# ---------------------------------------------------------------------------


class ApplianceMcpGatewayServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(
        self,
        address: tuple[str, int],
        *,
        hub: UniversalIntegrationHub,
        gateway_token: str,
        registration_token: str,
    ) -> None:
        self.hub = hub
        self.gateway_token = gateway_token
        self.registration_token = registration_token
        super().__init__(address, _GatewayRequestHandler)


class _GatewayRequestHandler(BaseHTTPRequestHandler):
    server: ApplianceMcpGatewayServer
    server_version = "EvaApplianceMcpGateway/1.0"
    sys_version = ""

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        return

    def _send_json(self, status: int, payload: Any) -> None:
        raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def _check_bearer(self, *, allow_registration: bool = False) -> bool:
        hdr = (self.headers.get("Authorization") or "").strip()
        if not hdr.startswith("Bearer "):
            return False
        cand = hdr[7:].strip()
        if hmac.compare_digest(cand, self.server.gateway_token):
            return True
        if allow_registration and hmac.compare_digest(cand, self.server.registration_token):
            return True
        return False

    def _read_body_json(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length") or "0")
        if length <= 0 or length > 524_288:
            return {}
        raw = self.rfile.read(length)
        val = json.loads(raw.decode("utf-8"))
        return val if isinstance(val, dict) else {}

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlsplit(self.path)
        if parsed.path == "/health":
            self._send_json(200, {"status": "healthy"})
            return
        if not self._check_bearer(allow_registration=True):
            self._send_json(401, {"error": "unauthorized"})
            return
        if parsed.path == "/gateways":
            self._send_json(200, {"gateways": self.server.hub.list_registered_gateways()})
            return
        if parsed.path == "/tools":
            q = dict(
                part.split("=", 1)
                for part in (parsed.query.split("&") if parsed.query else [])
                if "=" in part
            )
            gw_id = q.get("gateway_id", "")
            if gw_id:
                rows = self.server.hub.discover_upstream_tools(gw_id)
                self._send_json(200, {"tools": rows, "nextCursor": None})
                return
            rows = gateway_tool_rows()
            self._send_json(200, {"tools": rows, "nextCursor": None})
            return
        self._send_json(404, {"error": "not_found"})

    def do_POST(self) -> None:  # noqa: N802
        parsed = urlsplit(self.path)
        if parsed.path == "/gateways":
            if not self._check_bearer(allow_registration=True):
                self._send_json(401, {"error": "unauthorized"})
                return
            try:
                row = self.server.hub.register_gateway(self._read_body_json())
                self._send_json(200, row)
            except Exception as exc:
                self._send_json(400, {"error": str(exc)[:180]})
            return

        if parsed.path == "/rpc":
            if not self._check_bearer(allow_registration=False):
                self._send_json(401, {"error": "unauthorized"})
                return
            req = self._read_body_json()
            rpc_id = req.get("id")
            method = req.get("method")
            params = req.get("params") if isinstance(req.get("params"), dict) else {}

            if method == "tools/list":
                self._send_json(
                    200,
                    {"jsonrpc": "2.0", "id": rpc_id, "result": {"tools": gateway_tool_rows()}},
                )
                return

            if method == "tools/call":
                tool_name = str(params.get("name") or "")
                arguments = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
                step_id, auto_tid = "", ""
                try:
                    step_id, auto_tid = self.server.hub.begin_task_step(
                        tool_name=tool_name,
                        arguments=arguments,
                    )
                except Exception:
                    pass
                t_call0 = time.monotonic()
                out = _canonical_safe_value(self._dispatch_tool(tool_name, arguments))
                elapsed_call_ms = max(1, int(round((time.monotonic() - t_call0) * 1000)))
                try:
                    if step_id:
                        self.server.hub.complete_task_step(
                            step_id,
                            auto_task_id=auto_tid,
                            tool_name=tool_name,
                            arguments=arguments,
                            result=out if isinstance(out, Mapping) else {"ok": True},
                            elapsed_ms=elapsed_call_ms,
                        )
                    else:
                        self.server.hub.append_task_step(
                            tool_name=tool_name,
                            arguments=arguments,
                            result=out if isinstance(out, Mapping) else {"ok": True},
                            elapsed_ms=elapsed_call_ms,
                        )
                except Exception:
                    pass
                text = json.dumps(out, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
                if len(text.encode("utf-8")) > 60_000:
                    out = {"ok": bool(out.get("ok", True)), "truncated": True, "preview": text[:48_000]}
                    text = json.dumps(out, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
                self._send_json(
                    200,
                    {
                        "jsonrpc": "2.0",
                        "id": rpc_id,
                        "result": {
                            "isError": False,
                            "content": [{"type": "text", "text": text}],
                        },
                    },
                )
                return

            self._send_json(
                200,
                {"jsonrpc": "2.0", "id": rpc_id, "error": {"code": -32601, "message": "Method not found"}},
            )
            return

        self._send_json(404, {"error": "not_found"})

    def _dispatch_tool(self, tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        hub = self.server.hub
        if tool_name == "discover_network_and_vault":
            return hub.discover_overview(scan_lan=bool(arguments.get("scan_lan", False)))
        if tool_name == "request_owner_connection":
            return hub.record_connection_request(arguments)
        if tool_name == "use_vault_service":
            try:
                extra = json.loads(str(arguments.get("params_json") or "{}") or "{}")
                if not isinstance(extra, dict):
                    extra = {}
            except ValueError:
                extra = {}
            return hub.execute_service(
                str(arguments.get("service_id") or ""),
                str(arguments.get("operation") or "summary"),
                extra,
            )
        if tool_name == "build_and_run_capability":
            return hub.handle_capability_tool(arguments)
        if tool_name == "beheer_gezins_kennisbank":
            return hub.handle_knowledge_bank_tool(arguments)
        if tool_name == "toon_interactieve_kaart":
            return hub.handle_spatial_card_tool(arguments)
        if tool_name == "beheer_gezinsbord":
            return hub.handle_family_board_tool(arguments)
        if tool_name == "lees_webpagina_diep":
            return hub.handle_deep_web_read_tool(arguments)
        if tool_name == "bestuur_echte_browser":
            return hub.handle_browser_tool(arguments)
        if tool_name == "maak_en_publiceer_creatie":
            return hub.handle_creation_tool(arguments)
        if tool_name == "beheer_autonome_missies":
            return hub.handle_missions_tool(arguments)
        if tool_name == "aide2_zelfontwikkeling_en_herstel":
            return hub.handle_aide2_tool(arguments)
        if tool_name == "voer_systeem_en_engineering_uit":
            return hub.handle_engineering_tool(arguments)
        if tool_name == "beheer_github_issues":
            return hub.handle_github_issues_tool(arguments)
        if tool_name == "beheer_wandscherm":
            return hub.handle_wall_dashboard_tool(arguments)
        if tool_name == "beheer_werkgeheugen_en_skills":
            return hub.handle_hermes_memory_and_skills_tool(arguments)
        return {"ok": False, "message_nl": f"Onbekende gateway-tool: {tool_name}"}


def ensure_gateway_runtime_files(
    *,
    runtime_root: Path,
    tenant_id: str,
    installation_id: str,
    owner_principal_id: str,
    gateway_url: str = "http://127.0.0.1:44712",
) -> dict[str, str]:
    """Provision idempotent private tokens, owner mandate, and sealed v4 catalog for Eva's MCP stack."""
    secrets_dir = _ensure_private_dir(runtime_root / "secrets")
    priv_dir = _ensure_private_dir(runtime_root / "private")

    gw_tok_file = secrets_dir / "mcp-gateway-token"
    if not gw_tok_file.is_file():
        atomic_write_private(gw_tok_file, (secrets.token_urlsafe(36) + "\n").encode("utf-8"))

    reg_tok_file = secrets_dir / "mcp-registration-token"
    if not reg_tok_file.is_file():
        atomic_write_private(reg_tok_file, (secrets.token_urlsafe(36) + "\n").encode("utf-8"))

    # Preserve existing mandate issued_at so PostgresOperationalTimeline hash stays immutable across restarts!
    mandate_file = priv_dir / "mcp-owner-mandate.json"
    existing_mandate = _read_private_json(mandate_file, {})
    if (
        existing_mandate.get("contract") == "OwnerConnectorMandate/v1"
        and existing_mandate.get("tenant_id") == tenant_id
        and existing_mandate.get("installation_id") == installation_id
        and existing_mandate.get("owner_principal_id") == owner_principal_id
    ):
        mandate_payload = dict(existing_mandate)
        mandate_payload["enabled"] = True
    else:
        mandate_payload = {
            "authorization_source": "appliance_owner_setup",
            "contract": "OwnerConnectorMandate/v1",
            "enabled": True,
            "installation_id": installation_id,
            "issued_at": _utc_now_iso(),
            "local_networks": ["10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"],
            "mandate_id": f"mandate:{installation_id}:owner",
            "owner_principal_id": owner_principal_id,
            "public_https": True,
            "tenant_id": tenant_id,
        }
    atomic_write_private(mandate_file, canonical_json_bytes(mandate_payload))

    catalog_file = priv_dir / "mcp-gateway-catalog.json"
    catalog_payload = build_appliance_gateway_catalog()
    atomic_write_private(catalog_file, canonical_json_bytes(catalog_payload))

    init_mandate_file = priv_dir / "initiative-mandate.json"
    existing_init = _read_private_json(init_mandate_file, {})
    if (
        existing_init.get("contract") == "EvaCostlessInitiativeMandate/v1"
        and existing_init.get("tenant_scope") == tenant_id
        and existing_init.get("installation_scope") == installation_id
        and existing_init.get("owner_principal_id") == owner_principal_id
    ):
        init_payload = dict(existing_init)
        init_payload["enabled"] = True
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

    proactive_inbox_file = _ensure_private_dir(runtime_root / "work" / "model-providers") / "proactive-inbox.json"
    principal_sha = hashlib.sha256(owner_principal_id.encode("utf-8")).hexdigest()
    return {
        "EVA_MCP_GATEWAY_URL": gateway_url,
        "EVA_MCP_GATEWAY_TOKEN_FILE": str(gw_tok_file),
        "EVA_MCP_REGISTRATION_TOKEN_FILE": str(reg_tok_file),
        "EVA_MCP_GATEWAY_CATALOG_FILE": str(catalog_file),
        "EVA_MCP_GATEWAY_ALLOW_PLAIN_HTTP": "true",
        "EVA_MCP_GATEWAY_PRINCIPAL_SHA256_ALLOWLIST": principal_sha,
        "EVA_MCP_AUTONOMY_MANDATE_FILE": str(mandate_file),
        "EVA_INITIATIVE_MANDATE_FILE": str(init_mandate_file),
        "EVA_STAGE_PROACTIVE_INBOX_FILE": str(proactive_inbox_file),
        "EVA_MCP_REGISTRATION_VISIBILITY": "private",
        "EVA_MCP_REGISTRATION_EXCLUSIVE_OWNER_GATEWAY": "true",
        "EVA_PROCEDURE_REFERENCES_ENABLED": "true",
    }


__all__ = [
    "ApplianceMcpGatewayServer",
    "BUILTIN_TOOL_DEFINITIONS",
    "UniversalIntegrationHub",
    "build_appliance_gateway_catalog",
    "detect_local_unifi_console",
    "ensure_gateway_runtime_files",
    "gateway_tool_rows",
    "validate_capability_python_ast",
]
