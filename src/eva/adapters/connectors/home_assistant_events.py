"""Bounded Home Assistant websocket state-event source."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
import hashlib
import json
import threading
from urllib.error import HTTPError
from urllib.parse import urlsplit, urlunsplit

from websockets.sync.client import connect

from eva.application.sensory import (
    SensoryAttentionSource,
    SensoryEvent,
    SensoryObservationCurrentlyUnavailable,
    source_event_time,
)
from eva.adapters.connectors.home_assistant import HomeAssistantConfig, HomeAssistantToolAdapter
from eva.contracts.canonical_json import canonical_json_bytes


class _HomeAssistantAuthRejected(RuntimeError):
    """Authentication rejected by Home Assistant; avoid rapid reconnect spam."""


class HomeAssistantEventStream:
    def __init__(
        self,
        *,
        base_url: str,
        token: str,
        admitted_domains: tuple[str, ...] = ("light",),
        device_context=None,
    ) -> None:
        parsed = urlsplit(base_url)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError("Home Assistant event URL is invalid")
        if not token:
            raise ValueError("Home Assistant event token is required")
        domains = tuple(sorted(set(admitted_domains)))
        if not domains or any(not value.isidentifier() for value in domains):
            raise ValueError("Home Assistant event domains are invalid")
        self._url = urlunsplit(
            (
                "wss" if parsed.scheme == "https" else "ws",
                parsed.netloc,
                f"{parsed.path.rstrip('/')}/api/websocket",
                "",
                "",
            )
        )
        self._base_url = base_url
        self._token = token
        self._device_context = device_context
        self._domains = frozenset(domains)
        self._states = HomeAssistantToolAdapter(HomeAssistantConfig(base_url, token))
        self._conditions = HomeAssistantToolAdapter(HomeAssistantConfig(base_url, token, request_timeout_seconds=1))

    def satellite_room(self, satellite: str, device: str) -> str | None:
        if self._device_context is None:
            return None
        return self._device_context.satellite_room(satellite, device)

    def condition_binding(self, entity_id: str) -> str:
        """A delayed condition may recheck only its own admitted stream."""
        from eva.contracts.canonical_json import canonical_sha256
        if not isinstance(entity_id, str) or len(entity_id) > 255 or entity_id.count(".") != 1:
            raise ValueError("Invalid condition entity")
        domain, name = entity_id.split(".")
        if domain not in self._domains or not name or not name.replace("_", "a").isalnum():
            raise ValueError("Condition entity outside stream coverage")
        return canonical_sha256([self._url, self._token, entity_id])

    def condition_state(self, entity_id: str, binding: str) -> tuple[str, datetime]:
        reader = self._conditions
        if self.condition_binding(entity_id) != binding or reader._config.token != self._token:
            raise ValueError("Condition authority changed")
        try:
            row = reader.read_entity_state(entity_id=entity_id)
        except HTTPError as exc:
            if exc.code in (401, 403, 404):
                raise PermissionError("Condition source no longer available") from None
            raise
        state, stamp = row.get("state"), row.get("last_changed")
        if (row.get("entity_id") != entity_id or not isinstance(state, str)
                or state.strip().lower() in ("", "unknown", "unavailable") or not isinstance(stamp, str)):
            raise ValueError("Condition observation unavailable")
        changed = source_event_time(stamp)
        if changed is None or self.condition_binding(entity_id) != binding:
            raise ValueError("Condition observation changed")
        return state.strip().lower(), changed

    def attention_source(self, event: SensoryEvent) -> SensoryAttentionSource:
        """Describe only coverage already delivered by this configured stream."""
        entity = event.payload.get("entity_id")
        if (event.source != "home_assistant" or event.event_type != "state_changed"
                or not isinstance(entity, str) or "." not in entity
                or len(entity) > 255 or entity.split(".", 1)[0] not in self._domains):
            raise ValueError("source is not covered by the current event stream")
        from eva.contracts.canonical_json import canonical_sha256
        return SensoryAttentionSource(event.source, event.event_type, "entity_id", entity,
            canonical_sha256({"url": self._url, "domains": sorted(self._domains),
                "credential_sha256": hashlib.sha256(self._token.encode()).hexdigest()}),
            "state_value_changes_only; other_changes_require_scheduled_native_read")

    def revalidate(self, event: SensoryEvent, *, now: datetime) -> SensoryEvent:
        """Read only the admitted entity; retain history separately from current evidence."""
        entity_id = event.payload.get("entity_id")
        if (event.source != "home_assistant" or not isinstance(entity_id, str)
                or entity_id.split(".", 1)[0] not in self._domains
                or now.tzinfo is None or now < event.occurred_at):
            raise ValueError("Home Assistant revalidation target is not admitted")
        state = self._states.read_entity_state(entity_id=entity_id)
        value = state.get("state")
        last_updated = state.get("last_updated")
        if not isinstance(value, str) or not value or not isinstance(last_updated, str):
            raise RuntimeError("Home Assistant current state is unavailable")
        updated = datetime.fromisoformat(last_updated.replace("Z", "+00:00"))
        comparable_updated = updated.replace(microsecond=0) if now.microsecond == 0 else updated
        if updated.tzinfo is None or comparable_updated > now:
            raise RuntimeError("Home Assistant current state timestamp is invalid")
        if value in {"unknown", "unavailable"}:
            raise SensoryObservationCurrentlyUnavailable(
                "Home Assistant current state is unavailable"
            )
        attributes = state.get("attributes")
        payload = {
            "entity_id": entity_id,
            "current_state": value,
            "current_state_last_updated": last_updated,
            "checked_at": now.isoformat(),
            "historical_observation": {
                "occurred_at": event.occurred_at.isoformat(),
                "event_type": event.event_type,
                "payload": event.payload,
            },
        }
        for key in ("device_class", "friendly_name", "unit_of_measurement"):
            value = attributes.get(key) if isinstance(attributes, dict) else None
            payload[key] = value if isinstance(value, str) else None
        return SensoryEvent(
            event.source, event.source_event_id, "observation_revalidated", now, payload,
        )

    def _reload_token_if_updated(self) -> bool:
        import os
        from pathlib import Path

        token_file = os.environ.get("EVA_HOME_ASSISTANT_TOKEN_FILE", "").strip()
        if not token_file:
            return False
        try:
            fresh = Path(token_file).read_text(encoding="utf-8").strip()
        except OSError:
            return False
        if not fresh or fresh == self._token:
            return False
        self._conditions = HomeAssistantToolAdapter(HomeAssistantConfig(self._base_url, fresh, request_timeout_seconds=1))
        self._token = fresh
        self._states = HomeAssistantToolAdapter(HomeAssistantConfig(self._base_url, fresh))
        return True

    def listen(
        self,
        stop: threading.Event,
        handler: Callable[[SensoryEvent], None],
    ) -> None:
        backoff = 1.0
        while not stop.is_set():
            try:
                self._listen_once(stop, handler)
                backoff = 1.0
            except _HomeAssistantAuthRejected:
                wait_s = 2.0 if self._reload_token_if_updated() else 900.0
                if stop.wait(wait_s):
                    return
                backoff = 30.0
            except Exception:
                if stop.wait(backoff):
                    return
                backoff = min(backoff * 2, 30.0)

    def _listen_once(
        self,
        stop: threading.Event,
        handler: Callable[[SensoryEvent], None],
    ) -> None:
        with connect(
            self._url,
            open_timeout=5,
            close_timeout=2,
            max_size=8_388_608 if self._device_context is not None else 1_048_576,
            ping_interval=20,
            ping_timeout=10,
        ) as socket:
            self._expect_type(socket.recv(timeout=5), "auth_required")
            socket.send(json.dumps({"access_token": self._token, "type": "auth"}))
            authenticated = self._decode(socket.recv(timeout=5))
            if authenticated.get("type") != "auth_ok":
                raise _HomeAssistantAuthRejected("Home Assistant websocket authentication failed")
            if self._device_context is not None:
                def retain(raw):
                    event = self._event_from_frame(raw)
                    if event is not None:
                        handler(event)
                self._device_context.listen(socket, stop, retain, version=authenticated.get("ha_version"))
                return
            socket.send(
                json.dumps(
                    {"event_type": "state_changed", "id": 1, "type": "subscribe_events"}
                )
            )
            subscribed = self._decode(socket.recv(timeout=5))
            if (
                subscribed.get("type") != "result"
                or subscribed.get("id") != 1
                or subscribed.get("success") is not True
            ):
                raise RuntimeError("Home Assistant event subscription was rejected")
            while not stop.is_set():
                try:
                    raw = socket.recv(timeout=1)
                except TimeoutError:
                    continue
                event = self._event_from_frame(raw)
                if event is not None:
                    handler(event)

    def _event_from_frame(self, raw: str | bytes) -> SensoryEvent | None:
        frame = self._decode(raw)
        if frame.get("type") != "event" or frame.get("id") != 1:
            return None
        envelope = frame.get("event")
        data = envelope.get("data") if isinstance(envelope, dict) else None
        new_state = data.get("new_state") if isinstance(data, dict) else None
        old_state = data.get("old_state") if isinstance(data, dict) else None
        entity_id = data.get("entity_id") if isinstance(data, dict) else None
        if not isinstance(entity_id, str) or "." not in entity_id:
            return None
        domain = entity_id.split(".", 1)[0]
        if domain not in self._domains:
            return None
        if not isinstance(new_state, dict):
            return None
        if not isinstance(old_state, dict):
            if domain != "event":
                return None
            old_state = {"state": ""}
        new_value = str(new_state.get("state", ""))
        old_value = str(old_state.get("state", ""))
        if not new_value or new_value == old_value:
            return None
        attributes = new_state.get("attributes")
        context = new_state.get("context")
        time_fired = envelope.get("time_fired")
        stamp = source_event_time(time_fired)
        if stamp is None:
            return None
        occurred = stamp.replace(microsecond=0)
        payload = {
            "context_id": (
                context.get("id")
                if isinstance(context, dict) and isinstance(context.get("id"), str)
                else None
            ),
            "device_class": (
                attributes.get("device_class")
                if isinstance(attributes, dict)
                and isinstance(attributes.get("device_class"), str)
                else None
            ),
            "entity_id": entity_id,
            "friendly_name": (
                attributes.get("friendly_name")
                if isinstance(attributes, dict)
                and isinstance(attributes.get("friendly_name"), str)
                else None
            ),
            "unit_of_measurement": (
                attributes.get("unit_of_measurement")
                if isinstance(attributes, dict)
                and isinstance(attributes.get("unit_of_measurement"), str)
                else None
            ),
            "new_state": new_value,
            "old_state": old_value,
            "time_fired": time_fired,
        }
        identity = hashlib.sha256(canonical_json_bytes(payload)).hexdigest()
        return SensoryEvent(
            source="home_assistant",
            source_event_id=f"home-assistant:{identity}",
            event_type="state_changed",
            occurred_at=occurred,
            payload=payload,
        )

    @classmethod
    def _expect_type(cls, raw: str | bytes, expected: str) -> None:
        if cls._decode(raw).get("type") != expected:
            raise RuntimeError(f"Home Assistant websocket expected {expected}")

    @staticmethod
    def _decode(raw: str | bytes) -> dict[str, object]:
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8")
        decoded = json.loads(raw)
        if not isinstance(decoded, dict):
            raise RuntimeError("Home Assistant websocket frame is invalid")
        return decoded


__all__ = ["HomeAssistantEventStream"]
