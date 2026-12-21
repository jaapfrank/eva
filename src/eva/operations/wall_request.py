"""Resolve explicit live views against the current wall's camera catalog."""
from __future__ import annotations

from contextvars import ContextVar
import re
from typing import Any, Callable

from eva.operations import wall_overlay
from eva.operations.wall_dashboard import wall_guest

destination: ContextVar[Callable[[], str] | None] = ContextVar("wall_destination", default=None)

_REQUEST = re.compile(
    r"(?:(?:hey |hé )?eva[ ,]+)?(?:(?:kun|kan|wil|zou) je )?"
    r"(?P<verb>laat|laten|toon|open|zet) (?:me |mij |ons )?(?:even )?(?:de |het )?"
    r"(?:live )?(?:camera(?:beeld)?|beelden) (?:van |bij |in |op )?(?:de |het )?"
    r"(?P<subject>[\w-]+(?: [\w-]+){0,4}?)(?P<screen> op (?:het |dit )?(?:wand)?scherm)?"
    r"(?P<end> zien)?[.?!]*"
)


def camera_view(service: Any, words: str, verify: Callable[[], str]) -> str | None:
    """Only for an admitted owner display turn. Never take an ID or URL from a model."""
    request = _REQUEST.fullmatch(" ".join(words.casefold().split()))
    if (not request or bool(request["end"]) != request["verb"].startswith("laat")
            or (request["verb"] == "zet" and not request["screen"])):
        return None
    subject = request["subject"]
    if re.search(r"\b(?:geen|niet|nooit|en|of|zonder|stop|sluit|gisteren|opname|vorige|om|van|uit|aan)\b", subject):
        return None
    verify()
    root = service.runtime_root
    if wall_guest(service, service._load_state()):
        return "De camera blijft dicht zolang gastmodus aanstaat."
    engine = service._fastpath
    connection = engine._ha_connection_params()
    if not connection:
        return "De cameraverbinding is niet beschikbaar."
    rows = engine._fetch_ha_states(*connection[:2], force_fresh=True)
    matches = []
    for row in rows:
        entity = str(row.get("entity_id", ""))
        if not entity.startswith("camera."):
            continue
        label = str((row.get("attributes") or {}).get("friendly_name") or "")
        if re.search(r"(?<!\w)" + re.escape(subject) + r"(?!\w)", label.casefold()):
            matches.append(row)
    if len(matches) != 1:
        return ("Welke van die camera’s bedoel je?" if matches else
                "Onder die naam vind ik geen camera. Hoe heet die op het dashboard?")
    if matches[0].get("state") in (None, "", "unknown", "unavailable"):
        return "Die camera geeft nu geen beeld door."
    if wall_guest(service, service._load_state()):
        return "De camera blijft dicht zolang gastmodus aanstaat."
    source = verify()
    overlay = wall_overlay.show_wall_overlay(root, camera_entity_id=matches[0]["entity_id"], source=source)
    try:
        answer = wall_overlay.camera_result(root, overlay)
        verify()
        if wall_guest(service, service._load_state()):
            wall_overlay.dismiss_wall_overlay(root, overlay_id=overlay["overlay_id"])
            return "De camera is gesloten voor de privacy."
        return answer["message_nl"]
    except Exception:
        wall_overlay.dismiss_wall_overlay(root, overlay_id=overlay["overlay_id"])
        raise
