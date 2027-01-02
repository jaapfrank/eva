"""Current HA device context on the existing authenticated event connection.

The supported subscribe_entities stream supplies an atomic initial state and
ordered deltas. Registry events invalidate selection until fresh lists arrive.
An application-level ping fences reads behind already queued updates. Nothing
here is execution proof; effects retain independent REST readback.
"""
from __future__ import annotations

from copy import deepcopy
from datetime import UTC, datetime
import json
import hashlib
import threading
import time
from uuid import uuid4

from eva.adapters.local_tokenizer import native_text
from eva.application.cancellation import WorkInterrupted
from eva.application.conversation import ConversationConflict
from eva.application.task_runtime import engine


class _RegistryChanged(RuntimeError):
    """An in-flight read no longer has the same device-to-room binding."""


class HomeAssistantDeviceContext:
    def __init__(self, *, scope_sha256: str, clock=time.monotonic):
        self._scope_sha256 = scope_sha256
        self._clock = clock
        self._lock = threading.RLock()
        self._states = {}
        self._registries = {}
        self._sender = None
        self._waiters = {}
        self._next_id = 20
        self._labels_request: int | None = None
        self._labels: dict[str, str] = {}
        self._initial = False
        self._subscriptions = set()
        self._pending = {}
        self._refresh_again = False
        self._last_pong = 0.0
        self._generation = 0
        self._binding = None
        self._version = None
        self._connection_epoch = None

    def disconnect(self):
        with self._lock:
            self._sender = None
            self._initial = False
            self._states = {}
            self._labels_request = None
            self._labels.clear()
            self._registries = {}
            self._binding = None
            self._connection_epoch = None
            self._generation += 1
            for waiter in self._waiters.values():
                if waiter is not None:
                    waiter.set()
            self._waiters.clear()

    def _ready(self):
        return (self._sender is not None and self._initial and not self._pending
                and not self._refresh_again and self._subscriptions == set(range(1, 7))
                and set(self._registries) == {"areas", "devices", "entities", "account"})

    def _send(self, kind, **fields):
        number = self._next_id
        self._next_id += 1
        self._sender(json.dumps({"id": number, "type": kind, **fields}))
        return number

    def _refresh(self):
        self._binding = None
        if self._pending:
            self._refresh_again = True
            return
        self._generation += 1
        for key, kind in (("areas", "config/area_registry/list"),
                          ("devices", "config/device_registry/list"),
                          ("entities", "config/entity_registry/list"),
                          ("account", "auth/current_user")):
            self._pending[self._send(kind)] = key

    def _delta(self, update):
        engine().ha_context_delta(self, update)

    def _consume(self, frame):
        with self._lock:
            engine().ha_context_consume(self, frame)

    def listen(self, socket, stop, handler, *, version):
        self.disconnect()
        with self._lock:
            self._version = version
            self._connection_epoch = str(uuid4())
            self._sender = socket.send
            self._subscriptions = set()
            self._pending = {}
            self._refresh_again = False
            self._last_pong = self._clock()
            socket.send(json.dumps({"id": 1, "type": "subscribe_events", "event_type": "state_changed"}))
            socket.send(json.dumps({"id": 2, "type": "subscribe_entities"}))
            for number, kind in enumerate(("area_registry_updated", "device_registry_updated",
                                           "entity_registry_updated", "core_config_updated"), 3):
                socket.send(json.dumps({"id": number, "type": "subscribe_events", "event_type": kind}))
            self._refresh()
            self._labels_request = self._send("frontend/get_translations", language="nl",
                                              category="entity_component", integration="sensor")
            number = self._send("ping")
            self._waiters[number] = None
        try:
            while not stop.is_set():
                try:
                    raw = socket.recv(timeout=.5)
                except TimeoutError:
                    raw = None
                if raw is not None:
                    frame = json.loads(raw.decode("utf-8") if isinstance(raw, bytes) else raw)
                    del raw
                    if not isinstance(frame, dict):
                        raise ValueError("HA live context frame is invalid")
                    self._consume(frame)
                    if frame.get("type") == "event" and frame.get("id") == 1:
                        handler(frame)
                    del frame
                with self._lock:
                    age = self._clock() - self._last_pong
                    if age > 8:
                        raise TimeoutError("HA live context heartbeat expired")
                    if age > 3 and not self._waiters:
                        self._waiters[self._send("ping")] = None
        finally:
            self.disconnect()

    def _read(self, project, *, timeout: float = 2):
        waiter = threading.Event()
        with self._lock:
            if not self._ready():
                if self._initial and (self._pending or self._refresh_again):
                    raise _RegistryChanged("HA registry is refreshing")
                raise RuntimeError("HA live context is not current")
            generation = self._generation
            number = self._send("ping")
            self._waiters[number] = waiter
        try:
            received = waiter.wait(timeout)
            with self._lock:
                if generation != self._generation:
                    raise _RegistryChanged("HA registry changed during read")
                if not received:
                    raise TimeoutError("HA context read barrier expired")
                if number in self._waiters or not self._stream_current():
                    raise RuntimeError("HA live context changed during read")
                return project()
        finally:
            with self._lock:
                self._waiters.pop(number, None)

    def _metadata(self):
        if self._binding is None:
            # A refresh fences reads but is not itself a selection change.
            # HA also updates an entity's bookkeeping timestamp when its
            # serialized selection/permission content remains identical.
            registries = {**self._registries, "entities": [
                {key: value for key, value in row.items() if key != "modified_at"}
                for row in self._registries["entities"]]}
            observed = {"scope": self._scope_sha256,
                "version": self._version,
                "connection_epoch": self._connection_epoch,
                "registries": registries,
                "names_and_groups": {k: {field: v["attributes"].get(field)
                    for field in ("friendly_name", "entity_id")} for k, v in self._states.items()
                    if k.startswith(("light.", "switch."))}}
            # HA registry metadata includes external finite JSON floats.
            self._binding = hashlib.sha256(json.dumps(observed, ensure_ascii=False,
                sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()
        return {"binding_sha256": self._binding, "source": "ha_subscribe_entities",
                "checked_at": datetime.now(UTC).isoformat(), "complete": True}

    def _stream_current(self) -> bool:
        return self._ready() and bool(self._last_pong) and 0 <= self._clock() - self._last_pong <= 8

    def home_zone(self) -> dict | None:
        """Read only the latest home coordinates from the existing live stream."""
        from eva.operations.home_zone import home_point
        with self._lock:
            if not self._stream_current():
                return None
            zone = self._states.get("zone.home")
            point = home_point(zone)
            if point is None or zone is None:
                return None
            return {"entity_id": "zone.home", "state": zone["state"],
                    "attributes": {"latitude": point[0], "longitude": point[1]}}

    def satellite_room(self, satellite: str, device: str) -> str | None:
        """Resolve only this admitted pair from the live registry under the stream lock."""
        with self._lock:
            if not self._stream_current():
                return None
            return engine().ha_satellite_room(self._registries, satellite, device)

    def room_measurement(self, room: str, humidity: bool, *, allow_sensor: bool) -> float | None:
        return self.room_reading(room, humidity, allow_sensor=allow_sensor)[1]

    def home_temperature(self, room: str) -> tuple[float | None, tuple[int, float, float] | None]:
        """A house reading or labelled thermostat bounds from the same resident-only snapshot."""
        return self._ambient(native_text().ha_home_temperature, (None, None), room)

    def room_reading(self, room: str, humidity: bool, *, allow_sensor: bool) -> tuple[bool, float | None]:
        """Check room identity and the requested measurement behind the same barrier."""
        return self._ambient(native_text().ha_room_reading, (False, None), room, humidity, allow_sensor)

    def _ambient(self, resolve, unavailable, *args):
        def project():
            try:
                return resolve(self._registries, self._states, *args)
            except (WorkInterrupted, ConversationConflict):
                raise
            except RuntimeError as exc:
                # A malformed live registry must never retry by REST label alone.
                raise ValueError("Invalid HA room projection") from exc

        try:
            return self._read(project, timeout=0.65)
        except _RegistryChanged:
            # A moved thermostat can still carry its former room in its ID.
            return unavailable

    def read_entity(self, entity_id: str) -> dict | None:
        """Read one exact entity only, never for effect verification."""
        return self._read(lambda: deepcopy(self._states.get(entity_id)), timeout=0.15)

    def _inventory(self):
        from eva.adapters.connectors.home_assistant_admin import HomeAssistantAdminAdapter
        return HomeAssistantAdminAdapter._project_household(
            self._registries["areas"], self._registries["devices"],
            self._registries["entities"], list(self._states.values()))

    def binding_snapshot(self, *, timeout=2):
        return self._read(self._metadata, timeout=timeout)

    def snapshot(self, *, timeout=2):
        return self._read(lambda: {**self._metadata(),
            "states": deepcopy(list(self._states.values())), "inventory": self._inventory()}, timeout=timeout)

    def inventory(self):
        return self._read(self._inventory)

    def catalog(self, domain, *, timeout=2):
        return self._read(lambda: engine().ha_catalog(self._states, domain, self._labels), timeout=timeout)
