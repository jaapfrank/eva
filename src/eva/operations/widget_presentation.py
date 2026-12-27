"""Bounded card-local formatting authored at runtime. No default styles or executable content."""
from __future__ import annotations

import json
from pathlib import Path
import time
import re
from typing import Any

_PROPERTIES = {
    "color": r"#[a-fA-F0-9]{6}",
    "background-color": r"#[a-fA-F0-9]{6}",
    "font-size": r"(?:1[2-9]|[23][0-9]|4[0-8])px",
    "font-weight": r"[4-9]00|normal|bold",
    "font-style": r"normal|italic",
    "display": r"block|inline|flex|grid|none",
    "text-align": r"left|right|center|start|end",
    "gap": r"(?:[0-9]|[12][0-9]|3[0-2])px",
}
_GUIDE = (
    "Maak zelf de opmaak binnen de gekozen kaart via beheer_widget.stijl_json. "
    "Lees eerst de structuur via lees_eigen_broncode, zoek:renderWidget. "
    "Geef een JSON-object van CSS-selector naar stijlobject, alleen tags, klassen, "
    "spatie, >, :not() en :has(). Controleer de opgeslagen presentatie via overzicht. "
    "Een leeg veld behoudt de opmaak, {} wist haar. Lees schermcontrole na verversen: laatste treffers in de kaart, geen zichtbaarheidsgarantie. "
    "Geen ontvangst is onbevestigd. 0 treffers of -1 (ongeldige selector): controleer de bron en herstel zelf."
)
_TOKEN = re.compile(r"[a-z][a-z0-9-]*|\.[a-zA-Z_][\w-]*")


def guide() -> dict[str, Any]:
    return {"werkwijze": _GUIDE, "properties": list(_PROPERTIES)}


def _selector(text: str) -> bool:
    if not text or len(text) > 110 or text.count("(") > 2:
        return False
    atom = r"(?:" + _TOKEN.pattern + r")"
    qualifier = rf"(?::not\({atom}\)|:has\(\s*>?\s*{atom}\))"
    part = rf"{atom}(?:{qualifier}|:not\({qualifier}\))?"
    return bool(re.fullmatch(rf"{part}(?:(?: +| *> *){part}){{0,3}}", text))


def parse_style(raw: str) -> dict[str, dict[str, str]]:
    if len(raw) > 3000:
        raise ValueError("Opmaak te lang.")
    try:
        value = json.loads(raw)
    except (ValueError, RecursionError) as exc:
        raise ValueError("Geef stijl_json als JSON-object.") from exc
    if not valid_style(value):
        raise ValueError("Gebruik maximaal twaalf geldige selectoren met ondersteunde opmaak.")
    return value


def receipt_path(config: Path, kind: str) -> Path:
    return config.with_suffix(f".{kind}.render.json")


def report(service: Any, payload: dict[str, Any]) -> dict[str, bool]:
    from eva.operations.installer_identity_storage import atomic_write_private

    store = service._wall_dashboard_store(str(payload.get("board", "")))
    for card in store.load()["widgets"]:
        revision = card.get("presentation_id")
        if not revision or revision != payload.get("revision") or card["type"] != payload.get("widget"):
            continue
        hits = payload.get("counts")
        rules = card.get("presentation", {})
        if (not isinstance(hits, list) or len(hits) != len(rules)
                or not all(type(n) is int and -1 <= n <= 10000 for n in hits)):
            break
        data = {"revision": revision, "treffers": hits, "tijd": int(time.time())}
        atomic_write_private(receipt_path(store.config_path, card["type"]), json.dumps(data).encode())
        return {"ok": True}
    return {"ok": False}


def receipts(config: Path, widgets: list[dict[str, Any]]) -> dict[str, Any]:
    result = {}
    for card in widgets:
        if not card.get("presentation_id"):
            continue
        key = card["type"]
        result[key] = {"ontvangen": False}
        if not card.get("enabled"):
            continue
        try:
            event = json.loads(receipt_path(config, key).read_bytes())
            if event["revision"] != card["presentation_id"]:
                continue
            hits = event["treffers"]
            result[key] = {"ontvangen": True, "treffers": hits, "tijd": event["tijd"],
                           "gewist": not hits, "alle_selectoren_geraakt": bool(hits) and all(n > 0 for n in hits)}
        except (KeyError, OSError, TypeError, ValueError):
            pass
    return result


def valid_style(value: Any) -> bool:
    return isinstance(value, dict) and len(value) <= 12 and all(
        isinstance(key, str) and _selector(key) and isinstance(style, dict) and 0 < len(style) <= len(_PROPERTIES)
        and all(k in _PROPERTIES and isinstance(v, str) and re.fullmatch(_PROPERTIES[k], v) for k, v in style.items())
        for key, style in value.items()
    )
