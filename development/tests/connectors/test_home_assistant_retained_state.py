"""Private live data and paged observations must remain independent."""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
import hashlib
import json
from threading import Event
from types import SimpleNamespace
import zlib

import pytest

from eva.adapters.connectors import home_assistant_events
from eva.adapters.connectors.home_assistant_admin import HomeAssistantAdminAdapter
from eva.adapters.connectors.home_assistant_context import HomeAssistantDeviceContext
from eva.application.task_runtime import engine


def test_private_cursor_archive_preserves_canonical_identity_and_nested_values():
    class Reader(HomeAssistantAdminAdapter):
        current = 0

        async def household_inventory(self):
            data = self._project_household([], [], [
                {"entity_id": "light.desk", "aliases": ["Bureau"]},
            ], [
                {"entity_id": "light.desk", "state": str(self.current % 8),
                 "attributes": {"entity_id": ["switch.first", "light.second"]}},
                {"entity_id": "climate.room", "state": "auto",
                 "attributes": {"current_temperature": 19.25}},
            ])
            data["captured_at"] = f"2026-10-10T12:00:{self.current:02}Z"
            return data

    async def verify():
        reader = Reader(base_url="http://ha.invalid", token="fixture")
        versions = []
        for n in range(8):
            reader.current = n
            expected, digest = await reader._inventory_for_snapshot("")
            stable = {k: v for k, v in expected.items() if k != "captured_at"}
            assert digest == hashlib.sha256(json.dumps(stable, ensure_ascii=False,
                sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()
            versions.append((expected, digest))
        assert len(reader._household_snapshots) == 8
        assert all(isinstance(packed, bytes) for packed, _ in reader._household_snapshots.values())
        for expected, digest in versions:
            restored, key = await reader._inventory_for_snapshot(digest)
            assert (restored, key) == (expected, digest)
            page = await reader.household_page(section="entities", query="Bureau", snapshot_sha256=digest)
            assert "_search_aliases" not in page
            page["items"][0]["attributes"]["entity_id"].clear()
            assert (await reader._inventory_for_snapshot(digest))[0] == expected
        # Same digest, new capture time. The previously opened copy must disappear.
        reader.current = 15
        fresh, digest = await reader._inventory_for_snapshot("")
        assert digest == versions[-1][1]
        assert fresh["captured_at"] == "2026-10-10T12:00:15Z"
        assert await reader._inventory_for_snapshot(digest) == (fresh, digest)

    asyncio.run(verify())


@pytest.mark.parametrize("operation", ["compress", "decompress"])
def test_concurrent_recapture_cannot_reopen_an_older_copy(monkeypatch, operation):
    earlier = "2026-10-10T12:00:00Z"
    later = "2026-10-10T12:00:00.500000+00:00"

    class Reader(HomeAssistantAdminAdapter):
        captured_at = earlier

        async def household_inventory(self):
            return {"captured_at": self.captured_at, "entities": []}

    reader = Reader(base_url="http://ha.invalid", token="fixture")
    key = reader._snapshot_digest(asyncio.run(reader.household_inventory()))
    cursor = ""
    if operation == "decompress":
        _, cursor = asyncio.run(reader._inventory_for_snapshot(""))
    entered, finish = Event(), Event()
    codec = getattr(zlib, operation)

    def pause(*args, **kwargs):
        if not entered.is_set():
            entered.set()
            assert finish.wait(5)
        return codec(*args, **kwargs)

    with ThreadPoolExecutor(max_workers=1) as pool:
        monkeypatch.setattr(zlib, operation, pause)
        previous = pool.submit(lambda: asyncio.run(reader._inventory_for_snapshot(cursor)))
        try:
            assert entered.wait(5)
            reader.captured_at = later
            current, digest = asyncio.run(reader._inventory_for_snapshot(""))
            assert digest == key
        finally:
            finish.set()
        assert previous.result()[0]["captured_at"] == earlier
    assert asyncio.run(reader._inventory_for_snapshot(key)) == (current, digest)


def test_nested_state_and_delta_values_do_not_escape_or_invalidate_unrelated_commands():
    ctx = HomeAssistantDeviceContext(scope_sha256="scope")
    ctx._registries = {"areas": [], "devices": [], "entities": [], "account": {}}
    ctx._delta({"a": {}})
    before = ctx._metadata()["binding_sha256"]
    source: dict = {"friendly_name": "Office", "device_class": "temperature", "extra": [{"nested": [1]}]}
    ctx._delta({"a": {"sensor.office": {"s": "12", "a": source, "lc": 10}}})
    source["extra"][0]["nested"].clear()
    native = engine()

    def catalog():
        return native.ha_catalog(ctx._states, "sensor", {"temperature": "Temperatuur"})

    exposed = catalog()[0]
    assert exposed["measurement_name"] == "Temperatuur"
    assert exposed["attributes"]["extra"] == [{"nested": [1]}]
    exposed["state"] = "off"
    exposed["attributes"]["extra"].clear()
    assert catalog()[0]["state"] == "12"
    assert catalog()[0]["attributes"]["extra"] == [{"nested": [1]}]
    update: dict = {"friendly_name": "Other", "extra": {"nested": [2]}}
    ctx._delta({"c": {"sensor.office": {"+": {"a": update}}}})
    update["extra"]["nested"].clear()
    assert catalog()[0]["attributes"]["extra"] == {"nested": [2]}
    ctx._delta({"r": ["sensor.office"]})
    assert ctx._binding == before
    ctx._delta({"a": {"switch.desk": {"s": "on", "a": {}, "lc": 11}}})
    assert ctx._metadata()["binding_sha256"] != before


def test_live_event_uses_the_already_decoded_frame(monkeypatch):
    context = HomeAssistantDeviceContext(scope_sha256="scope")
    stream = home_assistant_events.HomeAssistantEventStream(
        base_url="http://ha.invalid", token="fixture", device_context=context)
    raw = json.dumps({"id": 1, "type": "event", "event": {
        "event_type": "state_changed", "time_fired": "2026-02-01T10:00:00Z",
        "data": {"entity_id": "light.desk", "old_state": {"state": "off"},
                 "new_state": {"state": "on", "attributes": {"friendly_name": "Desk"}}},
    }})
    expected = stream._event_from_frame(raw)
    assert expected is not None
    frames = iter(['{"type":"auth_required"}', '{"type":"auth_ok"}', raw])
    socket = SimpleNamespace(send=lambda msg: None, recv=lambda timeout: next(frames))
    monkeypatch.setattr(home_assistant_events, "connect", lambda *a, **kw: nullcontext(socket))
    decoded = []
    loads = json.loads

    def counted(value, *args, **kwargs):
        if value == raw:
            decoded.append(value)
        return loads(value, *args, **kwargs)

    monkeypatch.setattr(json, "loads", counted)
    stop = Event()
    observations = []

    def store(event):
        observations.append(event)
        stop.set()

    stream._listen_once(stop, store)
    assert observations == [expected]
    assert decoded == [raw]
