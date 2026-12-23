"""Channel-neutral sensory events and a bounded background ingestion worker."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
import re
import threading
from typing import Callable, Protocol, runtime_checkable

from eva.contracts.base import JsonValue, validate_json_value


def source_event_time(value: object) -> datetime | None:
    """Preserve subsecond ordering without interpreting a missing zone as local time."""
    if not isinstance(value, str) or not re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:[.][0-9]{1,6})?"
        r"(?:Z|[+-][0-9]{2}:[0-5][0-9])", value,
    ):
        return None
    try:
        stamp = datetime.fromisoformat(value)
        return stamp.astimezone(UTC) if stamp.tzinfo is not None else None
    except (ValueError, OverflowError):
        return None


@dataclass(frozen=True, slots=True)
class SensoryEvent:
    source: str
    source_event_id: str
    event_type: str
    occurred_at: datetime
    payload: dict[str, JsonValue]

    def __post_init__(self) -> None:
        if not all((self.source, self.source_event_id, self.event_type)):
            raise ValueError("sensory event identity is incomplete")
        if self.occurred_at.tzinfo is None:
            raise ValueError("sensory event timestamp must be timezone-aware")
        validate_json_value(self.payload)


def protected_sensor(entity_id: str) -> bool:
    """Never infer routine motion for a potential alert or visitor signal."""
    name = entity_id.lower()
    return any(token in name for token in (
        "smoke", "rook", "gas", "co_", "water", "leak", "lek", "alarm", "doorbell", "bel",
    ))


def routine_motion_event(event: SensoryEvent) -> bool:
    """Home Assistant event entities use timestamps instead of binary states."""
    data = event.payload
    entity = data.get("entity_id")
    if (event.source != "home_assistant" or event.event_type != "state_changed"
            or not isinstance(entity, str) or not entity.startswith("event.") or not entity[6:]
            or data.get("device_class") != "motion" or data.get("camera_observation") is not None
            or protected_sensor(entity)):
        return False
    # Timestamp signals may arrive before camera enrichment. Keep visitor and
    # camera notifications available even when they also carry class motion.
    if any(token in entity.casefold() for token in (
        "camera", "_cam_", ".cam_", "voordeur", ".door_", "_door_", "ring", "_ding", "person", "persoon",
        "visitor", "bezoek", "package", "pakket", "courier", "bezorger",
    )):
        return False
    old, new = data.get("old_state"), data.get("new_state")
    if not isinstance(old, str) or not isinstance(new, str) or "T" not in old or "T" not in new:
        return False
    try:
        before, after = datetime.fromisoformat(old), datetime.fromisoformat(new)
    except ValueError:
        return False
    return before.tzinfo is not None and after.tzinfo is not None and before < after


@dataclass(frozen=True, slots=True)
class SensoryAttentionSource:
    """Provider-owned event coverage, not an action or a subscription grant."""
    source: str
    event_type: str
    selector_key: str
    selector_value: str
    configuration_sha256: str
    coverage: str

    def __post_init__(self):
        import re
        if (any(not isinstance(v, str) or not v or len(v) > 255 for v in
                (self.source, self.event_type, self.selector_key, self.selector_value, self.coverage))
                or not self.selector_key.isidentifier() or len(self.selector_key) > 80
                or not isinstance(self.configuration_sha256, str)
                or re.fullmatch(r"[0-9a-f]{64}", self.configuration_sha256) is None):
            raise ValueError("source attention coverage is invalid")

    def to_payload(self):
        from dataclasses import asdict
        return asdict(self)


class SensoryEventSourcePort(Protocol):
    def listen(
        self,
        stop: threading.Event,
        handler: Callable[[SensoryEvent], None],
    ) -> None: ...


class SensoryEventStorePort(Protocol):
    def retain(self, event: SensoryEvent) -> str: ...


@runtime_checkable
class SensoryEventRevalidatorPort(Protocol):
    """Read current source evidence; never replay the historical external event."""

    def revalidate(self, event: SensoryEvent, *, now: datetime) -> SensoryEvent: ...


class SensoryObservationCurrentlyUnavailable(RuntimeError):
    """Source responded authoritatively that the entity has no current state."""


class SensoryIngestionWorker:
    """Keep connector I/O outside PostgreSQL and durably retain each event."""

    def __init__(
        self,
        source: SensoryEventSourcePort,
        store: SensoryEventStorePort,
    ) -> None:
        self._source = source
        self._store = store
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run,
            name="eva-sensory-ingress",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
            # A connector may still be unwinding blocked I/O. Keep ownership so
            # start() cannot clear its stop request and open a second listener.
            if not self._thread.is_alive():
                self._thread = None

    def _run(self) -> None:
        self._source.listen(self._stop, self._store.retain)


__all__ = [
    "SensoryEvent",
    "SensoryEventRevalidatorPort",
    "SensoryIngestionWorker",
    "SensoryObservationCurrentlyUnavailable",
]
