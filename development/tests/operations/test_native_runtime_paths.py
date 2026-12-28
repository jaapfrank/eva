"""Check the production Rust routes against synthetic reference values."""
import json
import math
import random
import struct
from typing import Any
from unittest.mock import patch

import pytest

from eva.application.biometric_presence import extract_pcm16_voiceprint
from eva.operations import native_rust_bridge as bridge


def test_worker_tables() -> None:
    from eva.application.task_runtime import engine

    for size in range(1, 5):
        rows = engine().worker_release_orders(size)
        assert rows == tuple(tuple((i + j) % size for j in range(size)) for i in range(size))
    for interval in (0.05, 0.19, 0.2, 0.5, 1.0, 4.9, 5.0):
        for multi in (False, True):
            ceiling = max(interval, 0.75) if multi else 2.5
            assert engine().worker_idle_delays(interval, multi) == tuple(
                interval if interval < 0.2 or i <= 4 else min(ceiling, interval * 1.5 ** (i - 4))
                for i in range(11)
            )
    for size in (0, 5):
        with pytest.raises(ValueError):
            engine().worker_release_orders(size)
    for value in (0.0, math.nan, math.inf, 5.01):
        with pytest.raises(ValueError):
            engine().worker_idle_delays(value, False)


def test_native_voiceprint_matches_reference() -> None:
    from tests import native_biometrics as edge
    if not hasattr(edge.get_native_rust_lib(), "eva_voiceprint_s16le_v1"):
        pytest.skip("needs the complete native clip ABI")
    rng = random.Random(758)
    voice = b"".join(struct.pack("<h", round(7500 * math.sin(i * 0.1))) for i in range(16000))
    for clip in (voice, voice[:6400], bytes(4096) + voice, voice * 10, rng.randbytes(32000)):
        actual = edge.native_voiceprint(clip)
        assert actual is not None
        with patch.object(bridge, "get_native_rust_lib", return_value=None):
            reference, details = extract_pcm16_voiceprint(clip)
        assert actual[1] == details
        assert math.dist(actual[0], reference) < 1e-10
    with pytest.raises(ValueError, match="Onvoldoende"):
        extract_pcm16_voiceprint(bytes(6400))


def test_inventory_projection_preserves_nulls_and_raw_values() -> None:
    rows: list[dict[str, Any]] = [
        {"entity_id": "light.demo", "state": "on", "attributes": {
            "friendly_name": "💡", "entity_id": [], "temperature": 17.123456789012345,
            "private": "omit", "is_hue_group": True}},
        {"entity_id": "sensor.room", "state": None, "attributes": {"device_class": "humidity"}},
    ]
    screen = bridge.native_inventory(json.dumps(rows), wall=True)
    assert screen is not None
    assert json.loads(screen) == [{"entity_id": "light.demo", "state": "on", "attributes": {
        "friendly_name": "💡", "entity_id": [], "temperature": 17.123456789012345,
        "is_hue_group": True}}]
    frame = {"type": "result", "id": 4, "success": True, "result": rows}
    raw = bridge.native_inventory(json.dumps(frame), wall=False)
    assert raw is not None
    del rows[0]["attributes"]["private"]
    del rows[0]["attributes"]["is_hue_group"]
    assert json.loads(raw) == frame
    for bad in (dict(frame, success=False), dict(frame, result=[{"entity_id": "x.y", "attributes": None}])):
        assert bridge.native_inventory(json.dumps(bad), wall=False) is None
    assert bridge.native_inventory(b'[{"entity_id":"light.one"}]tail', wall=True) is None
