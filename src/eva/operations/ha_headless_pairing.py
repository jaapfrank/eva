"""Zero-UI headless Home Assistant Config Entries Flow discovery and pairing (#195).

Drives Home Assistant's official `/api/config/config_entries/flow` and `/entry` REST endpoints
behind the scenes so household members pair Philips Hue bridges ("druk op de knop"), P1/DSMR
smart meters, Sonos, Chromecast, Shelly, cameras, and credential-gated integrations purely via
voice/chat and Eva's active-screen encrypted modal — without ever opening Home Assistant UI.
"""

from __future__ import annotations

import http.client
import json
from pathlib import Path
import re
import ssl
from typing import Any, Callable, Mapping
from urllib.parse import urlsplit

from eva.application.holostage import HoloStageManager
from eva.domain.lean_policy_gate import (
    SmartHomeRequest,
    classify_ha_domain,
    decide_smart_home_action,
    is_forbidden_ha_domain,
)
from eva.operations.personal_calendar_routes import _is_guest_mode
from eva.operations.wall_dashboard_boards import resolve_runtime_ha_credentials

_FLOW_ID_RE = re.compile(r"^[A-Za-z0-9_-]{4,96}$")
_HANDLER_RE = re.compile(r"^[a-z0-9_]{2,48}$")
_FIELD_KEY_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
_SECRET_FIELD_TOKENS = ("password", "secret", "token", "api_key", "apikey", "pin", "passphrase", "code", "2fa", "otp")

_INTEGRATION_CATALOG: dict[str, tuple[str, tuple[str, ...]]] = {
    "hue": ("Philips Hue", ("philips hue", "hue bridge", "hue lamp", "hue-knop", "hue")),
    "dsmr": ("Slimme Meter (P1 / DSMR)", ("p1 meter", "p1-meter", "slimme meter", "dsmr", "stroommeter", "gasmeter", "energiemeter", "p1")),
    "homewizard": ("HomeWizard P1 Energiemeter", ("homewizard p1", "homewizard energy", "homewizard")),
    "sonos": ("Sonos Speakers", ("sonos speaker", "sonos")),
    "cast": ("Google Cast / Chromecast", ("chromecast", "google cast", "nest hub", "cast")),
    "shelly": ("Shelly Slimme Schakelaar", ("shelly",)),
    "esphome": ("ESPHome Apparaat", ("esphome",)),
    "met": ("Weerdienst", ("weerdienst", "met.no")),
    "unifi": ("UniFi Netwerk", ("unifi netwerk", "unifi controller")),
    "unifiprotect": ("UniFi Protect Camera's & Deurbel", ("unifi protect", "protect camera")),
    "reolink": ("Reolink Camera / Deurbel", ("reolink",)),
    "onvif": ("ONVIF Beveiligingscamera", ("onvif",)),
    "tradfri": ("IKEA Trådfri", ("tradfri", "trådfri", "ikea lamp")),
    "matter": ("Matter Slim Apparaat", ("matter",)),
}

_FIELD_LABELS_NL: dict[str, str] = {
    "host": "IP-adres of hostnaam", "ip_address": "IP-adres", "port": "Poort",
    "serial_id": "USB / P1-poort", "username": "Gebruikersnaam", "email": "E-mailadres",
    "password": "Wachtwoord", "api_key": "API-sleutel", "access_token": "Toegangstoken",
    "pin": "Pincode", "code": "Verificatie- of 2FA-code", "dsmr_version": "Slimme-meter versie (bijv. 5 of 4)",
}

HaJsonRequester = Callable[[str, str, dict[str, Any] | None], tuple[int, Any]]


def is_headless_ha_blocked(runtime_root: Path, *, handler: str = "hue") -> bool:
    guest_mode = bool(_is_guest_mode(runtime_root))
    shield_active = False
    try:
        shield_active = bool(HoloStageManager(runtime_root / "work" / "model-providers").biometrics.is_privacy_shield_active()[0])
    except Exception:
        shield_active = False
    decision = decide_smart_home_action(
        SmartHomeRequest(
            role="owner",
            guest_shield=shield_active,
            guest_mode=guest_mode,
            domain_class=classify_ha_domain(handler),
            is_mutation=True,
        )
    )
    return decision != "allow"


def friendly_integration_title(handler: str) -> str:
    clean = str(handler or "").strip().lower()
    entry = _INTEGRATION_CATALOG.get(clean)
    return entry[0] if entry is not None else (clean.replace("_", " ").title() or "Slim Apparaat")


def resolve_integration_handler(query: str, *, discovered_handlers: list[str] | None = None) -> str:
    q = re.sub(r"\s+", " ", str(query or "").strip().lower())
    if not q:
        return ""
    if _HANDLER_RE.fullmatch(q) and q in _INTEGRATION_CATALOG:
        return "homewizard" if (q == "dsmr" and discovered_handlers and "homewizard" in discovered_handlers and "dsmr" not in discovered_handlers) else q
    for handler, (_title, aliases) in _INTEGRATION_CATALOG.items():
        if any(a in q for a in aliases):
            return "homewizard" if (handler == "dsmr" and discovered_handlers and "homewizard" in discovered_handlers and "dsmr" not in discovered_handlers) else handler
    tok = re.sub(r"[^a-z0-9_]+", "", q)
    return tok if _HANDLER_RE.fullmatch(tok) else ""


def _is_secret_field_name(name: str) -> bool:
    low = name.strip().lower()
    return any(tok in low for tok in _SECRET_FIELD_TOKENS)


def _normalize_schema_fields(data_schema: Any) -> list[dict[str, Any]]:
    if not isinstance(data_schema, list):
        return []
    out: list[dict[str, Any]] = []
    for raw in data_schema[:14]:
        if not isinstance(raw, Mapping):
            continue
        name = str(raw.get("name") or "").strip()
        if not _FIELD_KEY_RE.fullmatch(name):
            continue
        ftype = str(raw.get("type") or "string").strip().lower()
        secret = _is_secret_field_name(name)
        options: list[dict[str, str]] = []
        if ftype == "select" and isinstance(raw.get("options"), list):
            for opt in raw["options"][:24]:
                if isinstance(opt, (list, tuple)) and len(opt) >= 2:
                    options.append({"value": str(opt[0])[:120], "label": str(opt[1])[:120]})
                elif isinstance(opt, (str, int)):
                    options.append({"value": str(opt)[:120], "label": str(opt)[:120]})
        elif isinstance(raw.get("selector"), Mapping):
            sel_cfg = raw["selector"]
            if isinstance(sel_cfg.get("text"), Mapping) and sel_cfg["text"].get("type") == "password":
                secret = True
            if isinstance(sel_cfg.get("select"), Mapping):
                for opt in (sel_cfg["select"].get("options") or [])[:24]:
                    if isinstance(opt, Mapping):
                        options.append({"value": str(opt.get("value") or "")[:120], "label": str(opt.get("label") or opt.get("value") or "")[:120]})
                    elif isinstance(opt, str):
                        options.append({"value": opt[:120], "label": opt[:120]})
        input_type = "password" if secret else ("select" if options else ("boolean" if ftype in {"boolean", "bool"} else ("number" if ftype in {"integer", "float"} else "text")))
        default_val = "" if secret else raw.get("default", raw.get("suggested_value", ""))
        if isinstance(default_val, (dict, list)):
            default_val = ""
        out.append({
            "name": name,
            "label_nl": (_FIELD_LABELS_NL.get(name.lower()) or name.replace("_", " ").capitalize())[:80],
            "input_type": input_type,
            "value_type": ftype,
            "required": bool(raw.get("required", not bool(raw.get("optional", False)))),
            "default": default_val if isinstance(default_val, (bool, int, float)) else str(default_val or "")[:200],
            "options": options,
            "is_secret": secret,
        })
    return out


def _sanitize_flow_user_input(raw_input: Mapping[str, Any] | None, *, schema_fields: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    if not isinstance(raw_input, Mapping):
        return {}
    type_by_key = {
        str(f.get("name") or ""): str(f.get("value_type") or f.get("input_type") or "string").lower()
        for f in (schema_fields or [])
        if isinstance(f, Mapping) and f.get("name")
    }
    clean: dict[str, Any] = {}
    for k, v in list(raw_input.items())[:16]:
        key = str(k or "").strip()
        if not _FIELD_KEY_RE.fullmatch(key) or key.startswith("_"):
            continue
        vtype = type_by_key.get(key, "")
        if vtype in {"boolean", "bool"} or isinstance(v, bool):
            clean[key] = v if isinstance(v, bool) else (str(v).strip().lower() in {"1", "true", "yes", "ja", "on"})
        elif vtype == "integer" and not isinstance(v, bool):
            try:
                clean[key] = int(str(v).strip())
            except (TypeError, ValueError):
                if isinstance(v, int):
                    clean[key] = v
        elif vtype in {"float", "number"} and not isinstance(v, bool):
            try:
                num = float(str(v).strip())
                clean[key] = int(num) if vtype == "number" and num.is_integer() else num
            except (TypeError, ValueError):
                if isinstance(v, (int, float)):
                    clean[key] = v
        elif isinstance(v, (int, float)):
            clean[key] = v
        elif v is not None:
            clean[key] = str(v).replace("\x00", "").strip("\r\n")[:2048]
    return clean


class HeadlessHaPairingService:
    """Drive Home Assistant's Config Entries Flow API without exposing HA dashboards."""

    def __init__(self, runtime_root: Path, *, requester: HaJsonRequester | None = None, hub: Any | None = None) -> None:
        self.runtime_root = Path(runtime_root)
        self._requester = requester
        self._hub = hub

    def _get_hub(self) -> Any:
        if self._hub is None:
            from eva.operations.mcp_plugins import UniversalIntegrationHub

            self._hub = UniversalIntegrationHub(self.runtime_root)
        return self._hub

    def _ha_request(self, method: str, path: str, payload: dict[str, Any] | None = None) -> tuple[int, Any]:
        if not path.startswith("/api/config/config_entries/") or any(bad in path for bad in ("..", "\\", "\r", "\n", "%")):
            raise ValueError("Ongeldig Home Assistant config_entries pad")
        if self._requester is not None:
            return self._requester(method.upper(), path, payload)
        ha_url, token = resolve_runtime_ha_credentials(self.runtime_root)
        if not ha_url or not token:
            return 0, {"error": "ha_not_configured"}
        parsed = urlsplit(ha_url)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise ValueError("Ongeldige Home Assistant URL")
        kw: dict[str, Any] = {"timeout": 8.0}
        if parsed.scheme == "https":
            ctx = ssl.create_default_context()
            ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE
            kw["context"] = ctx
        conn = (http.client.HTTPSConnection if parsed.scheme == "https" else http.client.HTTPConnection)(parsed.hostname, port=parsed.port, **kw)
        try:
            body_b = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
            headers = {"Authorization": f"Bearer {token}", "Accept": "application/json", "Connection": "close", **({"Content-Type": "application/json"} if body_b is not None else {})}
            conn.request(method.upper(), path, body=body_b, headers=headers)
            resp = conn.getresponse()
            raw = resp.read(1_048_576).decode("utf-8", errors="replace")
            try:
                data = json.loads(raw) if raw else {}
            except ValueError:
                data = {"raw": raw[:400]}
            return resp.status, data
        except Exception as exc:
            return 0, {"error": str(exc)[:200]}
        finally:
            conn.close()

    def discover_flows(self) -> dict[str, Any]:
        if is_headless_ha_blocked(self.runtime_root):
            return {"ok": False, "status": "privacy_locked", "flows": [], "configured": [], "summary_nl": "Apparaatontdekking is vergrendeld tijdens gast-/visitemodus."}
        st_f, raw_flows = self._ha_request("GET", "/api/config/config_entries/flow")
        if st_f == 0 and isinstance(raw_flows, Mapping) and raw_flows.get("error") == "ha_not_configured":
            return {"ok": False, "status": "ha_not_configured", "flows": [], "configured": [], "summary_nl": "De lokale Home Assistant-driverlaag is nog niet voorzien van een intern token."}
        if st_f in {401, 403}:
            return {"ok": False, "status": "ha_auth_invalid", "flows": [], "configured": [], "summary_nl": "De interne Home Assistant-verbinding weigerde het token."}
        if st_f >= 400 or not isinstance(raw_flows, list):
            return {"ok": False, "status": "ha_unreachable", "flows": [], "configured": [], "summary_nl": "Kon Home Assistant apparaatontdekking momenteel niet bereiken."}

        st_e, raw_entries = self._ha_request("GET", "/api/config/config_entries/entry")
        configured: list[dict[str, str]] = []
        if st_e == 200 and isinstance(raw_entries, list):
            for ent in raw_entries[:60]:
                if isinstance(ent, Mapping):
                    dom = str(ent.get("domain") or "").strip().lower()
                    if dom and not is_forbidden_ha_domain(dom):
                        configured.append({
                            "entry_id": str(ent.get("entry_id") or "")[:64],
                            "domain": dom,
                            "title": str(ent.get("title") or friendly_integration_title(dom))[:80],
                            "state": str(ent.get("state") or "loaded")[:32],
                        })

        flows: list[dict[str, Any]] = []
        for item in raw_flows[:32]:
            if not isinstance(item, Mapping):
                continue
            fid, handler = str(item.get("flow_id") or "").strip(), str(item.get("handler") or "").strip().lower()
            if not _FLOW_ID_RE.fullmatch(fid) or not _HANDLER_RE.fullmatch(handler) or is_forbidden_ha_domain(handler):
                continue
            ctx_raw = item.get("context")
            ctx: Mapping[str, Any] = ctx_raw if isinstance(ctx_raw, Mapping) else {}
            source = str(ctx.get("source") or "discovery").strip().lower()
            if source == "ignore":
                continue
            ph_raw = ctx.get("title_placeholders")
            ph: Mapping[str, Any] = ph_raw if isinstance(ph_raw, Mapping) else {}
            name_hint = str(ph.get("name") or ph.get("host") or ph.get("model") or "").strip()[:80]
            friendly = friendly_integration_title(handler)
            display = f"{friendly} ({name_hint})" if name_hint and name_hint.lower() not in friendly.lower() else friendly
            is_hue = handler == "hue"
            offer = (
                f"Ik zie een {display} in je netwerk. Druk even op de ronde knop bovenop de Hue Bridge, dan koppel ik direct alle lampen!"
                if is_hue else f"Ik zie {display} op je thuisnetwerk/USB ({source}); zal ik deze direct voor je koppelen?"
            )
            flows.append({
                "flow_id": fid, "handler": handler, "title": display, "source": source,
                "step_id": str(item.get("step_id") or "")[:40], "requires_physical_button": is_hue, "spoken_offer_nl": offer,
            })

        summary = (
            f"Gevonden klaar om te koppelen ({len(flows)}): {', '.join(f['title'] for f in flows[:5])}."
            if flows else f"Geen nieuwe ongekoppelde apparaten in de wachtrij ({len(configured)} integraties al actief)."
        )
        return {"ok": True, "status": "ok", "flows": flows, "configured": configured, "summary_nl": summary}

    def start_or_advance_pairing(
        self, target: str = "", *, flow_id: str = "", user_input: Mapping[str, Any] | None = None, auto_confirm: bool = True, goal_nl: str = "",
    ) -> dict[str, Any]:
        if is_headless_ha_blocked(self.runtime_root):
            raise PermissionError("Apparaatkoppeling is vergrendeld tijdens gast-/visitemodus.")
        hub = self._get_hub()
        clean_fid = str(flow_id or "").strip()
        if not clean_fid:
            pend = hub.get_pending_connection()
            if isinstance(pend, Mapping) and pend.get("service_kind") == "ha_config_flow":
                pend_fid, pend_h = str(pend.get("ha_flow_id") or "").strip(), str(pend.get("ha_handler") or "").strip().lower()
                t_low = str(target or "").strip().lower()
                if pend_fid and (not t_low or t_low in {"ja", "knop", "gedrukt", "bevestig", "doorgaan", pend_h} or (pend_h and pend_h in t_low)):
                    clean_fid = pend_fid
                    if user_input is None:
                        user_input = {}

        if clean_fid:
            if not _FLOW_ID_RE.fullmatch(clean_fid):
                raise ValueError("Ongeldig Home Assistant flow-ID")
            pend_cur = hub.get_pending_connection() or {}
            pend_handler = str(pend_cur.get("ha_handler") or "").strip().lower()
            if pend_handler and is_forbidden_ha_domain(pend_handler):
                hub.clear_pending_connection()
                raise PermissionError(f"Integratie '{pend_handler}' is om veiligheidsredenen geblokkeerd.")
            pend_fields = list(pend_cur.get("flow_fields") or []) if pend_cur.get("ha_flow_id") == clean_fid else []
            sanitized = _sanitize_flow_user_input(user_input, schema_fields=pend_fields)
            self._mirror_secret_fields_to_vault(sanitized, hub=hub)
            st, step_doc = (
                self._ha_request("GET", f"/api/config/config_entries/flow/{clean_fid}")
                if user_input is None else self._ha_request("POST", f"/api/config/config_entries/flow/{clean_fid}", sanitized)
            )
            return self._interpret_flow_step(st, step_doc, fallback_handler=pend_handler, auto_confirm=False, goal_nl=goal_nl)

        disc = self.discover_flows()
        if not disc.get("ok"):
            return disc
        flows, configured = list(disc.get("flows") or []), list(disc.get("configured") or [])
        handler = resolve_integration_handler(target, discovered_handlers=[str(f.get("handler") or "") for f in flows])
        if not handler:
            if len(flows) == 1 and str(target or "").strip().lower() in {"", "ja", "koppel", "eerste"}:
                handler = str(flows[0]["handler"])
            else:
                return {
                    "ok": False, "status": "unknown_target", "flows": flows,
                    "summary_nl": disc["summary_nl"] if flows else "Zeg welk apparaat ik mag koppelen (bijv. Philips Hue, P1 slimme meter, Sonos of Chromecast).",
                }
        if is_forbidden_ha_domain(handler):
            raise PermissionError(f"Integratie '{handler}' is om veiligheidsredenen geblokkeerd.")

        matched_flow = next((f for f in flows if f.get("handler") == handler), None)
        if matched_flow is not None:
            st_g, step_g = self._ha_request("GET", f"/api/config/config_entries/flow/{matched_flow['flow_id']}")
            return self._interpret_flow_step(st_g, step_g, fallback_handler=handler, auto_confirm=auto_confirm, goal_nl=goal_nl)

        already = [c for c in configured if c.get("domain") == handler]
        if already and not user_input:
            return {"ok": True, "status": "already_configured", "handler": handler, "summary_nl": f"{', '.join(c['title'] for c in already[:3])} is al gekoppeld en direct klaar voor spraakbediening!"}

        st_init, init_doc = self._ha_request("POST", "/api/config/config_entries/flow", {"handler": handler, "show_advanced_options": False})
        if isinstance(init_doc, Mapping) and init_doc.get("type") == "abort" and init_doc.get("reason") == "already_in_progress":
            resumed = next((f for f in (self.discover_flows().get("flows") or []) if f.get("handler") == handler), None)
            if resumed is not None:
                st_r, doc_r = self._ha_request("GET", f"/api/config/config_entries/flow/{resumed['flow_id']}")
                return self._interpret_flow_step(st_r, doc_r, fallback_handler=handler, auto_confirm=auto_confirm, goal_nl=goal_nl)
        return self._interpret_flow_step(st_init, init_doc, fallback_handler=handler, auto_confirm=auto_confirm, goal_nl=goal_nl)

    @staticmethod
    def _mirror_secret_fields_to_vault(sanitized: Mapping[str, Any], *, hub: Any) -> None:
        pend = hub.get_pending_connection() or {}
        handler = str(pend.get("ha_handler") or "device").strip().lower()
        dev_id = re.sub(r"[^a-z0-9_-]+", "_", f"ha_{handler}").strip("_-")[:48] or "ha_device"
        user_val = str(sanitized.get("username") or sanitized.get("email") or "").strip()
        for k, v in sanitized.items():
            if isinstance(v, str) and v.strip() and _is_secret_field_name(k):
                try:
                    hub.vault.store_secret(device_id=dev_id, secret_value=v.strip(), credential_kind="ha_flow_secret", username=user_val)
                except Exception:
                    pass
                break

    def _interpret_flow_step(self, http_status: int, doc: Any, *, fallback_handler: str, auto_confirm: bool, goal_nl: str) -> dict[str, Any]:
        hub = self._get_hub()
        if http_status == 0 or http_status >= 500 or not isinstance(doc, Mapping):
            return {"ok": False, "status": "ha_flow_error", "summary_nl": "Home Assistant reageerde niet op de koppelstap."}
        if http_status == 404:
            hub.clear_pending_connection()
            return {"ok": False, "status": "flow_expired", "summary_nl": "Deze koppelstap was verlopen; vraag me gerust om opnieuw te koppelen."}

        step_type = str(doc.get("type") or "").strip().lower()
        handler = str(doc.get("handler") or fallback_handler or "device").strip().lower()
        if is_forbidden_ha_domain(handler):
            hub.clear_pending_connection()
            raise PermissionError(f"Integratie '{handler}' is om veiligheidsredenen geblokkeerd.")
        friendly = friendly_integration_title(handler)
        fid = str(doc.get("flow_id") or "").strip()
        sid = f"ha_flow_{re.sub(r'[^a-z0-9_]+', '_', handler).strip('_') or 'device'}"

        if step_type == "create_entry":
            hub.clear_pending_connection()
            consume_fn = getattr(hub, "consume_completed_connection_goal", None)
            resumed_goal = str(consume_fn(sid) or "") if callable(consume_fn) else ""
            entry_title = str(doc.get("title") or friendly).strip()[:80]
            res_raw = doc.get("result")
            res_obj: Mapping[str, Any] = res_raw if isinstance(res_raw, Mapping) else {}
            return {
                "ok": True, "status": "paired", "handler": handler, "entry_id": str(res_obj.get("entry_id") or "")[:64],
                "title": entry_title, "resumed_goal_nl": resumed_goal,
                "summary_nl": f"Gelukt! {entry_title} is direct gekoppeld en klaar voor gebruik via spraak en scherm.",
            }

        if step_type == "abort":
            reason = str(doc.get("reason") or "aborted").strip().lower()
            if reason in {"already_configured", "single_instance_allowed"}:
                hub.clear_pending_connection()
                return {"ok": True, "status": "already_configured", "handler": handler, "summary_nl": f"{friendly} is al gekoppeld!"}
            if reason in {"link_button_not_pressed", "register_failed"} and _FLOW_ID_RE.fullmatch(fid):
                req = self._open_flow_pending_card(
                    hub, sid=sid, flow_id=fid, handler=handler, friendly=friendly, button_only=True,
                    button_label_nl="🔘 Ik heb op de ronde Hue-knop gedrukt", flow_fields=[],
                    instructions_nl=f"Druk eerst op de fysieke knop bovenop je {friendly} en tik daarna op de bevestigknop.", goal_nl=goal_nl,
                )
                return {"ok": False, "status": "awaiting_physical_button", "handler": handler, "flow_id": fid, "pending_request": req, "summary_nl": req["instructions_nl"]}
            hub.clear_pending_connection(sid)
            msg_map = {
                "no_devices_found": f"Ik zie momenteel geen {friendly} op je thuisnetwerk of USB-poort. Controleer of het apparaat aanstaat.",
                "cannot_connect": f"Ik kon geen verbinding maken met {friendly}. Controleer het adres of de kabel.",
            }
            return {"ok": False, "status": "aborted", "reason": reason, "handler": handler, "summary_nl": msg_map.get(reason, f"Koppelen van {friendly} gestopt ({reason}).")}

        if step_type == "form" and _FLOW_ID_RE.fullmatch(fid):
            fields = _normalize_schema_fields(doc.get("data_schema"))
            err_raw = doc.get("errors")
            errors: Mapping[str, Any] = err_raw if isinstance(err_raw, Mapping) else {}
            step_id, err_base = str(doc.get("step_id") or "").strip().lower(), str(errors.get("base") or "").strip().lower()
            req_fields = [f for f in fields if f.get("required") and f.get("input_type") != "boolean"]
            is_hue_btn = handler == "hue" and (
                step_id in {"link", "await_link"}
                or err_base in {"register_failed", "link_button_not_pressed", "linking"}
                or not any(f["name"] in {"host", "api_key"} and not f.get("default") for f in fields)
            )
            if is_hue_btn:
                instr = (
                    "Ik zag nog geen druk op de knop — druk nu op de ronde knop bovenop je Philips Hue Bridge en bevestig hieronder!"
                    if err_base else "Ik zie je Philips Hue Bridge! Druk nu op de ronde knop bovenop de bridge en tik op 'Knop ingedrukt' (of zeg 'ik heb op de knop gedrukt')."
                )
                req = self._open_flow_pending_card(
                    hub, sid=sid, flow_id=fid, handler=handler, friendly=friendly, button_only=True,
                    button_label_nl="🔘 Ik heb op de ronde Hue-knop gedrukt", flow_fields=[], instructions_nl=instr, goal_nl=goal_nl,
                )
                return {"ok": True, "status": "awaiting_physical_button", "handler": handler, "flow_id": fid, "pending_request": req, "summary_nl": instr}

            if auto_confirm and not errors and not req_fields:
                defaults_payload = {f["name"]: f["default"] for f in fields if f.get("default") not in ("", None)}
                st_c, doc_c = self._ha_request("POST", f"/api/config/config_entries/flow/{fid}", defaults_payload)
                return self._interpret_flow_step(st_c, doc_c, fallback_handler=handler, auto_confirm=False, goal_nl=goal_nl)

            btn_only = len(fields) == 0
            err_hint = f" (Let op: {', '.join(f'{k}: {v}' for k, v in errors.items())})" if errors else ""
            instr_form = f"Bevestig met één tik om {friendly} te koppelen.{err_hint}" if btn_only else f"Vul de ontbrekende gegevens voor {friendly} veilig versleuteld in op je scherm.{err_hint}"
            req = self._open_flow_pending_card(
                hub, sid=sid, flow_id=fid, handler=handler, friendly=friendly, button_only=btn_only,
                button_label_nl=f"✓ Koppel {friendly} nu", flow_fields=fields, instructions_nl=instr_form, goal_nl=goal_nl,
            )
            return {"ok": True, "status": "awaiting_screen_input", "handler": handler, "flow_id": fid, "fields": fields, "pending_request": req, "summary_nl": instr_form}

        return {"ok": False, "status": step_type or "unsupported_step", "handler": handler, "summary_nl": f"Onverwachte koppelstap ({step_type or 'onbekend'}) voor {friendly}."}

    @staticmethod
    def _open_flow_pending_card(
        hub: Any, *, sid: str, flow_id: str, handler: str, friendly: str,
        button_only: bool, button_label_nl: str, flow_fields: list[dict[str, Any]], instructions_nl: str, goal_nl: str,
    ) -> dict[str, Any]:
        res = hub.record_connection_request({
            "service_id": sid, "title": friendly, "service_kind": "ha_config_flow", "default_url": f"ha://config_flow/{flow_id}",
            "auth_mode": "ha_flow", "instructions_nl": instructions_nl, "doel_na_koppeling": goal_nl,
            "ha_flow_id": flow_id, "ha_handler": handler, "button_only": button_only, "button_label_nl": button_label_nl, "flow_fields": flow_fields,
        })
        return dict(res.get("request") or {})
