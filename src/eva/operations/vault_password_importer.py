"""Local zero-LLM password vault importer (Bitwarden/Vaultwarden, 1Password, LastPass) (#195).

Raw passwords are parsed strictly in memory, never logged or returned in API previews,
and encrypted directly into `PreLlmCredentialVault` (`AES-256-GCM`, `0o600`).
"""

from __future__ import annotations

import csv
import io
import json
from pathlib import Path
import re
from typing import Any, Mapping, Sequence
from urllib.parse import urlsplit

from eva.operations.ha_headless_pairing import is_headless_ha_blocked
from eva.operations.mcp_plugins.common import slugify_id

_MAX_IMPORT_BYTES = 2 * 1024 * 1024
_MAX_IMPORT_ITEMS = 200


def _mask_username(raw: str) -> str:
    u = str(raw or "").strip()
    if not u:
        return ""
    if "@" in u:
        local, dom = u.split("@", 1)
        return f"{local[:1] or '*'}***@{dom[:40]}"
    return f"{u[:1]}***" if len(u) > 1 else "***"


def _clean_single_line(val: Any, *, max_len: int = 4096) -> str:
    s = str(val or "").replace("\x00", "").strip()
    return (s.splitlines()[0].strip() if ("\n" in s or "\r" in s) else s)[:max_len]


def classify_imported_service(title: str, raw_uri: str, username: str) -> tuple[str, str, str]:
    """Infer `(service_kind, normalized_url, auth_mode)` from an exported login item."""
    uri = _clean_single_line(raw_uri, max_len=260)
    low_u, low_t = uri.lower(), str(title or "").strip().lower()
    if uri.startswith("\\\\") or low_u.startswith(("smb://", "cifs://")):
        return "smb", (("smb://" + uri.lstrip("\\").replace("\\", "/")) if uri.startswith("\\\\") else uri), "basic_auth"
    if low_u.startswith(("ssh://", "sftp://")):
        return "ssh", uri, "basic_auth"
    if low_u.startswith(("imap://", "imaps://")):
        return "email", uri, "imap_password"
    if low_u.startswith("webcal://") or low_u.endswith(".ics") or "caldav" in low_u or "/remote.php/dav" in low_u:
        return "calendar", (("https://" + uri[9:]) if low_u.startswith("webcal://") else uri), ("basic_auth" if username else "bearer_token")

    if uri and not re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", uri):
        if re.match(r"^[A-Za-z0-9.-]+(?::\d+)?(?:/.*)?$", uri) and ("." in uri or ":" in uri or "localhost" in low_u):
            scheme = "http" if any(x in low_u for x in (".local", "192.168.", "10.", "172.", ":8123")) else "https"
            uri = f"{scheme}://{uri}"
            low_u = uri.lower()
        else:
            uri, low_u = "", ""

    parsed = urlsplit(uri) if uri else None
    port = parsed.port if parsed else None
    hay = f"{low_t} {low_u}"
    if ("unifi" in hay and "protect" in hay) or port == 7443:
        return "unifi_protect", uri, ("basic_auth" if username else "api_key")
    if "unifi" in hay or (port == 8443 and "unifi" in low_t):
        return "unifi_network", uri, ("basic_auth" if username else "api_key")
    if ("home assistant" in low_t or "homeassistant" in hay or port == 8123) and not username:
        return "home_assistant", uri or "http://homeassistant.local:8123", "bearer_token"
    if uri and parsed and parsed.scheme in {"http", "https"} and parsed.hostname:
        return "rest_api", uri, ("basic_auth" if username else "bearer_token")
    return "vault_only", "", ("basic_auth" if username else "api_key")


def _extract_bitwarden_json(doc: Mapping[str, Any]) -> list[dict[str, str]]:
    items = doc.get("items")
    if not isinstance(items, list):
        return []
    out: list[dict[str, str]] = []
    for it in items:
        if not isinstance(it, Mapping) or it.get("deletedDate"):
            continue
        login = it.get("login")
        if not isinstance(login, Mapping) and it.get("type") != 1:
            continue
        lmap = login if isinstance(login, Mapping) else {}
        secret = _clean_single_line(lmap.get("password") or "")
        if not secret:
            continue
        first_uri = ""
        for u in (lmap.get("uris") or []) if isinstance(lmap.get("uris"), list) else []:
            if isinstance(u, Mapping) and str(u.get("uri") or "").strip():
                first_uri = str(u["uri"]).strip()
                break
        first_uri = first_uri or str(lmap.get("uri") or "").strip()
        out.append({
            "title": _clean_single_line(it.get("name") or first_uri or "Kluis-item", max_len=80),
            "uri": first_uri,
            "username": _clean_single_line(lmap.get("username") or "", max_len=128),
            "secret": secret,
        })
    return out


def _extract_1password_json(doc: Any) -> list[dict[str, str]]:
    raw_items: list[Mapping[str, Any]] = []
    if isinstance(doc, list):
        raw_items = [x for x in doc if isinstance(x, Mapping)]
    elif isinstance(doc, Mapping):
        if isinstance(doc.get("items"), list):
            raw_items = [x for x in doc["items"] if isinstance(x, Mapping)]
        elif isinstance(doc.get("accounts"), list):
            for acc in doc["accounts"]:
                if isinstance(acc, Mapping):
                    for vlt in (acc.get("vaults") or []):
                        if isinstance(vlt, Mapping):
                            raw_items.extend(x for x in (vlt.get("items") or []) if isinstance(x, Mapping))
    out: list[dict[str, str]] = []
    for it in raw_items:
        if str(it.get("state") or "").lower() in {"archived", "trashed"}:
            continue
        ov_raw, det_raw = it.get("overview"), it.get("details")
        ov: Mapping[str, Any] = ov_raw if isinstance(ov_raw, Mapping) else {}
        det: Mapping[str, Any] = det_raw if isinstance(det_raw, Mapping) else {}
        title = _clean_single_line(ov.get("title") or it.get("title") or "1Password-item", max_len=80)
        uri = str(ov.get("url") or "").strip()
        for arr_key, src_map, url_key in (("urls", ov, "url"), ("urls", it, "href")):
            urls_val = src_map.get(arr_key)
            if not uri and isinstance(urls_val, list) and urls_val:
                first = urls_val[0]
                uri = str(first.get(url_key) if isinstance(first, Mapping) else first or "").strip()
        username, secret = "", ""
        fields_raw = det.get("loginFields") or it.get("fields") or []
        for fld in (fields_raw if isinstance(fields_raw, list) else []):
            if not isinstance(fld, Mapping):
                continue
            des = str(fld.get("designation") or fld.get("purpose") or fld.get("id") or fld.get("label") or "").lower()
            val = _clean_single_line(fld.get("value") or "")
            if val and des in {"username", "email"} and not username:
                username = val[:128]
            elif val and des in {"password", "credential", "api_credential"} and not secret:
                secret = val
        secret = secret or _clean_single_line(it.get("password") or "")
        if secret:
            out.append({"title": title, "uri": uri, "username": username, "secret": secret})
    return out


def _extract_csv_rows(text: str) -> tuple[str, list[dict[str, str]]]:
    reader = csv.DictReader(io.StringIO(text.lstrip("\ufeff")))
    if not reader.fieldnames:
        return "unknown_csv", []
    headers = {str(h or "").strip().lower(): str(h or "") for h in reader.fieldnames if h}
    fmt = (
        "bitwarden_csv" if ("login_password" in headers or "login_uri" in headers)
        else ("lastpass_csv" if ("grouping" in headers or ("extra" in headers and "fav" in headers))
              else ("1password_csv" if ("otpauth" in headers or "website" in headers or ("title" in headers and "password" in headers)) else "generic_csv"))
    )

    def _pick(row: Mapping[str, Any], *keys: str) -> str:
        for k in keys:
            orig = headers.get(k)
            if orig is not None and row.get(orig) is not None and str(row.get(orig) or "").strip():
                return str(row.get(orig) or "").strip()
        return ""

    out: list[dict[str, str]] = []
    for row in reader:
        if not isinstance(row, Mapping):
            continue
        row_type = _pick(row, "type").lower()
        if row_type and row_type not in {"login", "1", "password", "api_credential"}:
            continue
        secret = _clean_single_line(_pick(row, "login_password", "password", "secret", "api_key"))
        uri = _clean_single_line(_pick(row, "login_uri", "url", "website", "uri", "host"), max_len=260)
        if not secret or uri == "http://sn":
            continue
        username = _clean_single_line(_pick(row, "login_username", "username", "email", "login"), max_len=128)
        title = _clean_single_line(_pick(row, "name", "title", "hostname") or (urlsplit(uri).hostname if "://" in uri else uri) or "Kluis-item", max_len=80)
        out.append({"title": title, "uri": uri, "username": username, "secret": secret})
        if len(out) >= 600:
            break
    return fmt, out


def parse_password_export(raw_content: str, *, filename: str = "") -> tuple[str, list[dict[str, Any]]]:
    """Parse Bitwarden/Vaultwarden, 1Password, or LastPass export in memory without leaking secrets."""
    if not isinstance(raw_content, str) or not raw_content.strip():
        raise ValueError("Plak of kies een geldig exportbestand (.json of .csv)")
    if len(raw_content.encode("utf-8")) > _MAX_IMPORT_BYTES:
        raise ValueError("Exportbestand is te groot (maximaal 2 MB)")
    stripped = raw_content.lstrip("\ufeff").strip()
    if stripped.startswith(("{", "[")) or filename.lower().endswith((".json", ".1pux")):
        try:
            doc = json.loads(stripped)
        except ValueError as exc:
            raise ValueError("Ongeldig JSON-exportbestand uit wachtwoordkluis") from exc
        is_bw = isinstance(doc, Mapping) and isinstance(doc.get("items"), list) and any(
            isinstance(x, Mapping) and ("login" in x or x.get("type") == 1) for x in doc["items"][:20]
        )
        fmt, extracted = ("bitwarden_json", _extract_bitwarden_json(doc)) if is_bw else ("1password_json", _extract_1password_json(doc))
    else:
        fmt, extracted = _extract_csv_rows(stripped)

    used_sids: set[str] = set()
    candidates: list[dict[str, Any]] = []
    for idx, row in enumerate(extracted[:_MAX_IMPORT_ITEMS]):
        kind, norm_url, auth_mode = classify_imported_service(row["title"], row["uri"], row["username"])
        base_sid = "home_assistant" if kind == "home_assistant" else slugify_id(row["title"], fallback=f"dienst_{idx + 1}")
        base_sid = base_sid[:52] if len(base_sid) >= 3 else f"kluis_{base_sid}_{idx + 1}"
        sid, suffix = base_sid, 2
        while sid in used_sids:
            sid = f"{base_sid[:46]}_{suffix}"
            suffix += 1
        used_sids.add(sid)
        candidates.append({
            "candidate_id": f"imp_{idx + 1}_{sid[:32]}",
            "service_id": sid,
            "title": row["title"],
            "service_kind": kind,
            "base_url": norm_url,
            "auth_mode": auth_mode,
            "username": row["username"],
            "username_masked": _mask_username(row["username"]),
            "has_username": bool(row["username"]),
            "secret": row["secret"],
        })
    return fmt, candidates


def execute_vault_import(
    hub: Any,
    *,
    raw_content: str,
    filename: str = "",
    mode: str = "preview",
    selected_ids: Sequence[str] = (),
    filter_query: str = "",
    import_all: bool = False,
) -> dict[str, Any]:
    """Preview (metadata-only) or selectively import password vault items into AES-256 `/kluis`."""
    if is_headless_ha_blocked(hub.runtime_root):
        raise PermissionError("Kluis-import is vergrendeld tijdens gast-/visitemodus.")
    fmt, candidates = parse_password_export(raw_content, filename=filename)
    q = str(filter_query or "").strip().lower()
    if q:
        candidates = [c for c in candidates if q in f"{c['title']} {c['service_id']} {c['base_url']} {c['service_kind']}".lower()]

    public_rows = [
        {
            "candidate_id": c["candidate_id"], "service_id": c["service_id"], "title": c["title"],
            "service_kind": c["service_kind"], "base_url": c["base_url"], "auth_mode": c["auth_mode"],
            "has_username": c["has_username"], "username_masked": c["username_masked"], "has_secret": True,
            "recommended_default": (
                c["service_kind"] not in {"vault_only", "rest_api"}
                or any(h in f"{c['title']} {c['base_url']}".lower() for h in (".local", "192.168.", "10.", "172.", "somtoday", "magister", "nas", "solar", "zonnepaneel", "router", "hue", "sonos"))
            ),
        }
        for c in candidates
    ]
    if str(mode or "preview").strip().lower() == "preview":
        return {
            "ok": True, "mode": "preview", "detected_format": fmt, "count": len(public_rows), "candidates": public_rows,
            "summary_nl": f"{len(public_rows)} inloggegevens lokaal herkend ({fmt}) — kies welke je versleuteld in Eva's Kluis wilt zetten.",
        }

    chosen_set = {str(x).strip() for x in selected_ids if str(x).strip()}
    if not chosen_set and not import_all:
        raise ValueError("Selecteer minimaal één item om te importeren (of kies 'Alles importeren')")

    imported: list[dict[str, str]] = []
    skipped: list[str] = []
    for c in candidates:
        if not import_all and c["candidate_id"] not in chosen_set and c["service_id"] not in chosen_set:
            continue
        sid, kind = c["service_id"], c["service_kind"]
        try:
            if kind == "home_assistant":
                from eva.operations.installer_identity_storage import atomic_write_private

                sec_dir = Path(hub.runtime_root) / "secrets"
                sec_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
                tok_path = sec_dir / "home-assistant-token"
                is_jwt = c["secret"].count(".") == 2 and len(c["secret"]) >= 64
                if is_jwt and not tok_path.exists() and not tok_path.is_symlink():
                    atomic_write_private(tok_path, c["secret"].encode("utf-8"))
                hub.vault.store_secret(device_id=sid, secret_value=c["secret"], credential_kind="bearer_token", username=c["username"], require_tls=c["base_url"].lower().startswith("https://"))
            elif kind == "vault_only" or not c["base_url"]:
                hub.save_and_verify_service(
                    service_id=sid, title=c["title"], service_kind="vault_only", base_url="vault://local",
                    auth_mode=c["auth_mode"], username=c["username"], secret=c["secret"], run_probe=False,
                )
            else:
                hub.save_and_verify_service(
                    service_id=sid, title=c["title"], service_kind=kind, base_url=c["base_url"],
                    auth_mode=c["auth_mode"], username=c["username"], secret=c["secret"],
                    verify_tls=c["base_url"].lower().startswith("https://"), run_probe=False,
                )
            imported.append({"service_id": sid, "title": c["title"], "service_kind": kind})
        except Exception:
            skipped.append(sid)
    return {
        "ok": True, "mode": "import", "detected_format": fmt, "imported_count": len(imported),
        "skipped_count": len(skipped), "imported": imported,
        "summary_nl": f"{len(imported)} inloggegevens AES-256 versleuteld geïmporteerd in Eva's Kluis (0 tokens naar AI-model).",
    }
