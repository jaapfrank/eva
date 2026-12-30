"""Bounded Home Assistant websocket state-event source."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
import json
import threading
from urllib.error import HTTPError
from urllib.parse import urlsplit, urlunsplit

from websockets.sync.client import connect

from eva.application.sensory import (
    SensoryAttentionSource,
    SensoryEvent,
)
from eva.adapters.connectors.home_assistant import HomeAssistantConfig, HomeAssistantToolAdapter
from eva.application.task_runtime import engine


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
        return engine().ha_condition_binding(self, entity_id)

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
        return engine().ha_condition_state(self, entity_id, binding, row)

    def attention_source(self, event: SensoryEvent) -> SensoryAttentionSource:
        """Describe only coverage already delivered by this configured stream."""
        return engine().ha_attention_source(self, event)

    def revalidate(self, event: SensoryEvent, *, now: datetime) -> SensoryEvent:
        """Read only the admitted entity; retain history separately from current evidence."""
        return engine().ha_revalidate(self, event, now)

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
                def retain(frame):
                    event = engine().ha_stream_frame(self, frame)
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
        return engine().ha_stream_frame(self, self._decode(raw))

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
