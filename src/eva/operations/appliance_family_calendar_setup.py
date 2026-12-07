"""Validate a locally selected installation-wide family calendar before saving."""

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from eva.adapters.connectors.home_assistant_family_calendar import FAMILY_CALENDAR_ENV, configured_family_calendar_entity
from eva.adapters.connectors.home_assistant_service_query import ha_entity_is_readable
from eva.adapters.connectors.installer_home_assistant_probe import HomeAssistantInstallerReadOnlyProbe


def update_family_calendar_env(env: dict[str, str], module: Mapping[str, Any]) -> None:
    entity = configured_family_calendar_entity(module.get("family_calendar_entity") or "")
    if entity:
        env[FAMILY_CALENDAR_ENV] = entity
    else:
        env.pop(FAMILY_CALENDAR_ENV, None)


def home_assistant_connection_inputs(
    payload: Mapping[str, Any], token_path: Path, *, dry_run: bool,
) -> tuple[str, str, str, bool, bool, str | None]:
    url = str(payload.get("url") or "http://homeassistant.local:8123").strip().rstrip("/")
    token = str(payload.get("token") or "").strip()
    if token and (len(token) < 16 or any(ord(char) <= 0x20 for char in token)):
        raise ValueError("Home Assistant-token is te kort of ongeldig")
    effective = token or (token_path.read_text(encoding="utf-8").strip() if token_path.is_file() else "")
    if not effective:
        raise ValueError("plak eerst je Home Assistant Long-Lived Access Token")
    calendar = validate_family_calendar_selection(payload, url, effective, dry_run=dry_run)
    return url, token, effective, bool(payload.get("allow_effects", True)), bool(payload.get("skip_probe", False)), calendar


def validate_family_calendar_selection(
    payload: Mapping[str, Any], url: str, token: str, *, dry_run: bool = False,
) -> str | None:
    if "family_calendar_entity" not in payload:
        return None
    raw = payload["family_calendar_entity"]
    if isinstance(raw, str) and not raw.strip():
        return ""
    entity = configured_family_calendar_entity(raw) if isinstance(raw, str) else None
    if not entity:
        raise ValueError("Kies een Home Assistant-agenda met een ID zoals calendar.gezin.")
    if not dry_run:
        HomeAssistantInstallerReadOnlyProbe(base_url=url)
        if not ha_entity_is_readable(url, token, entity):
            raise ValueError("Deze agenda is niet leesbaar in Home Assistant. Controleer het agenda-ID en de verbinding.")
    return entity
