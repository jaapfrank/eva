"""Separate a fresh door observation from the name of a camera or a remembered state."""

from __future__ import annotations

from datetime import UTC, datetime
import re
import threading
from collections.abc import Callable
from typing import Any, Literal

DoorScene = Literal["courier", "parcel", "unconfirmed"]
VISION_CHECK = (
    "Geef één antwoord. BEZORGER MET PAKKET uitsluitend bij een herkenbare bezorger die nu "
    "een pakket draagt. PAKKET IN BEELD bij alleen een duidelijk pakket. Bij twijfel, "
    "een gewone doos, logo, tekst of afwezigheid van een pakket zeg je ONBEVESTIGD."
)

# An entire positive observation is required, never a word in a negative or tentative answer.
_COURIER = re.compile(
    r"(?:een )?(?:pakketbezorger|bezorger|koerier) met (?:een )?(?:kartonnen )?"
    r"(?:pakket|pakje|doos)(?: staat (?:voor|bij) de (?:voor)?deur)?"
)
_PACKAGE_SENSOR = re.compile(r"_(?:package|pakket)(?:_detected|_gedetecteerd)?(?:_\d+)?$")
_RECENT_SECONDS = 20


class RingObservation:
    """Bound a bell press to one short wait. A late observation cannot initiate any action."""

    def __init__(self) -> None:
        self._slot = threading.BoundedSemaphore(1)

    def check(self, observe: Callable[[], DoorScene], *, timeout: float = 1.2) -> DoorScene:
        if not self._slot.acquire(blocking=False):
            return "unconfirmed"
        done = threading.Event()
        result: DoorScene = "unconfirmed"

        def run():
            nonlocal result
            try:
                result = observe()
            except Exception:
                result = "unconfirmed"
            finally:
                self._slot.release()
                done.set()

        try:
            threading.Thread(target=run, daemon=True, name="eva-ring-observation").start()
        except RuntimeError:
            self._slot.release()
            return "unconfirmed"
        return result if done.wait(timeout) else "unconfirmed"


def visual_evidence(description: str) -> DoorScene:
    answer = " ".join(description.casefold().split()).removesuffix(".")
    if _COURIER.fullmatch(answer):
        return "courier"
    if answer == "pakket in beeld":
        return "parcel"
    return "unconfirmed"


def door_trigger(entity_id: str) -> str | None:
    domain, _, name = (entity_id or "").strip().casefold().partition(".")
    if domain not in {"binary_sensor", "event"} or not any(k in name for k in ("doorbell", "deurbel", "voordeur")):
        return None
    if _PACKAGE_SENSOR.search(name) and "_detections_" not in name:
        return "package"
    # A Package Camera reports motion, person, audio and availability too.
    if "package" in name or "pakket" in name:
        return None
    if name.endswith(("_doorbell", "_deurbel", "_ring", "_ding")) or name in {"doorbell", "deurbel"}:
        return "ring"
    if domain == "binary_sensor" and ("person" in name or "persoon" in name):
        return "person"
    return None


def _time(value: Any) -> datetime | None:
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return None
    return value if isinstance(value, datetime) and value.tzinfo is not None else None


def current(value: Any, *, now: datetime | None = None) -> bool:
    stamp = _time(value)
    return stamp is not None and 0 <= ((now or datetime.now(UTC)) - stamp).total_seconds() <= _RECENT_SECONDS


def fresh_transition(entity_id: str, old: str, new: dict[str, Any], *,
                     now: datetime | None = None, since: datetime | None = None) -> bool:
    """A connection starting or recovering does not imply a new delivery or bell press."""
    state = str(new.get("state") or "")
    attrs = new.get("attributes")
    changed = _time(new.get("last_changed"))
    if (door_trigger(entity_id) is None or old in {"", "unavailable"} or old == state
            or new.get("entity_id", entity_id) != entity_id or not current(changed, now=now)
            or (since is not None and (changed is None or changed <= since))
            or (isinstance(attrs, dict) and attrs.get("restored"))):
        return False
    if entity_id.startswith("binary_sensor."):
        return old == "off" and state == "on"
    # An event entity is 'unknown' before the first occurrence. Require the occurrence
    # itself to be fresh too, since HA may restore an old event with a new last_changed.
    before, after = _time(old), _time(state)
    if (after is None or not current(after, now=now)
            or (old != "unknown" and (before is None or after <= before))):
        return False
    if isinstance(attrs, dict) and "event_type" in attrs:
        kind = str(attrs["event_type"]).casefold()
        if door_trigger(entity_id) == "package":
            # Protect uses 'detected' on the dedicated package event entity.
            return kind in {"detected", "package", "package_detected", "pakket", "pakket_gedetecteerd"}
        return kind in {"ring", "ding", "doorbell", "pressed", "doorbell_pressed", "deurbel"}
    return True


def package_readings(rows: list[dict[str, Any]], camera: str) -> dict[str, dict[str, Any]]:
    """Bind the follow-up to explicit package sensors on the same door camera."""
    readings = {}
    camera_name = camera.partition(".")[2].casefold()
    lens = re.sub(r"_(?:package_camera|pakket_camera|high|medium|low)$", "", camera_name)
    for row in rows:
        sensor = str(row.get("entity_id") or "")
        if door_trigger(sensor) != "package":
            continue
        base = _PACKAGE_SENSOR.sub("", sensor.partition(".")[2].casefold())
        if (camera_name == base or camera_name.startswith(base + "_")
                or (lens and lens not in {"doorbell", "deurbel", "voordeur"} and base.endswith("_" + lens))):
            readings[sensor] = row
    return readings
