"""Bound the two PostgreSQL observation routes without consulting real sensors."""
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from eva.application.task_runtime import engine
from eva.contracts.base import JsonValue
from eva.contracts.canonical_json import canonical_json_bytes, canonical_sha256


@pytest.mark.parametrize("extra", [0, 1])
def test_exact_utf8_budget_and_single_event_exception(extra):
    first: dict[str, Any] = {"value": 'quote " and newline\n and emoji 🍐'}
    room = 6144 - len(canonical_json_bytes([first, {"value": ""}]))
    second = {"value": "a" * (room + extra)}
    rows = [SimpleNamespace(source="fixture", payload={"entity_id": str(i)}, public=public)
            for i, public in enumerate([first, second])]
    binding = SimpleNamespace(observation_event=lambda event: SimpleNamespace(payload={"observation": event.public}))
    selected, members, keys = engine().observation_members(rows, binding)
    assert selected == rows[:2-extra] and members == [first, second][:2-extra]
    assert len(keys) == len(selected)
    rows[0].public = {"value": "x" * 8000}
    assert engine().observation_members(rows[:1], binding)[0] == rows[:1]
    assert not engine().observation_members(rows, binding)[0]


def test_history_preserves_original_offsets_and_verifies_each_selected_payload():
    at = datetime(2026, 12, 1, tzinfo=UTC)
    payload: dict[str, Any] = {"data": {"payload": {"state": "é"}}}
    row = {"payload": payload, "payload_sha256": memoryview(bytes.fromhex(canonical_sha256(payload))),
           "occurred_at": at}
    selected, members = engine().observation_history([row, row])
    assert selected == [row, row]
    assert members == [{**payload["data"], "occurred_at": at.isoformat()}] * 2
    assert "occurred_at" not in payload["data"]
    with pytest.raises(RuntimeError, match="historical observation hash differs"):
        engine().observation_history([row, {**row, "payload_sha256": bytes(32)}])


def test_household_and_attention_use_same_source_clock_or_defer():
    from itertools import permutations
    from eva.application.sensory import SensoryEvent
    from eva.adapters.postgres.initiative_attention import latest_push

    at = datetime(2026, 12, 1, tzinfo=UTC)
    binding = SimpleNamespace(observation_event=lambda event: SimpleNamespace(
        payload={"observation": {"id": event.source_event_id}}))

    def event(key, stamp):
        return SensoryEvent("home_assistant", key, "state_changed", at,
            {"entity_id": "sensor.fixture", "time_fired": stamp})

    def push(item: SensoryEvent):
        payload: dict[str, JsonValue] = {"data": {"payload": item.payload}}
        return SimpleNamespace(occurred_at=at, payload=payload, payload_sha256=bytes.fromhex(canonical_sha256(payload)))

    first = event("z", "2026-12-01T00:00:00.000100Z")
    newest = event("a", "2026-12-01T01:00:00.000200+01:00")
    reset = event("b", "2026-12-01T00:00:00.000150+00:00")
    for group in permutations((first, newest, reset)):
        assert engine().observation_members(group, binding)[0] == [newest]
        assert latest_push([push(item) for item in group]) == push(newest)
    for stamp in ("2026-12-01T00:00:00.000200Z", None, "2026-12-01T00:00:00.000300", "2026-12-01T00:00:01Z"):
        other = event("c", stamp)
        assert not engine().observation_members([newest, other], binding)[0]
        assert latest_push([push(newest), push(other)]) is None
    assert not engine().observation_members([newest], binding, at)[0]
    assert not engine().observation_members([first] * 16 + [newest], binding)[0]


def test_source_time_rejects_noncanonical_clocks_and_invalid_offsets():
    from eva.application.sensory import source_event_time
    for value in (None, {}, "", "2026-12-01 00:00:00Z", "2026-12-01T00:00:00+00:60",
                  "2026-12-01T00:00:00.1234567Z", "0001-01-01T00:00:00+01:00", "2026-12-01T00:00:00"):
        assert source_event_time(value) is None
    assert source_event_time("2026-12-01T00:00:00.1Z") == datetime(2026, 12, 1, microsecond=100000, tzinfo=UTC)


def test_conflicting_review_digests_cannot_promote_a_different_source():
    from eva.adapters.postgres.sensor_inbox import promote_review

    first = {"source": "home_assistant", "source_event_id": "home-assistant:synthetic", "source_sha256": "a" * 64}
    review = {"life_context": {"observations": [first]},
              "attention_source_change": {**first, "source_sha256": "b" * 64}}
    with pytest.raises(ValueError, match="conflicting sensor review source hashes"):
        promote_review(None, None, review)


def test_pre_dispatch_recovery_never_reclassifies_unknown_provider_usage():
    events = [SimpleNamespace(event_type="SENSORY_EVENT_OBSERVED"),
              SimpleNamespace(event_type="WILL_EVALUATION_CLAIMED"),
              SimpleNamespace(event_type="RECOVERY_FAILED", payload={"data": {"error_fingerprint": "cost"}})]
    assert engine().sensor_retryable(events, "cost")
    for kind in ("WILL_MODEL_STARTED", "WILL_USAGE_UNCERTAIN", "WILL_DECIDED", "PROACTIVE_EXPRESSION_PREPARED"):
        assert not engine().sensor_retryable([*events, SimpleNamespace(event_type=kind)], "cost")


def test_silence_cache_stays_bounded_across_many_entities():
    from eva.adapters.postgres.sensory_events import PostgresSensoryEventStore
    store = PostgresSensoryEventStore.__new__(PostgresSensoryEventStore)
    store._recent_sensory_silences = {}
    now = datetime(2026, 12, 1, tzinfo=UTC)
    for i in range(1000):
        PostgresSensoryEventStore._remember_silence(store, (f"sensor.{i}", "digest"), now)
    assert len(store._recent_sensory_silences) == 256
    assert "sensor.0" not in store._recent_sensory_silences
    assert store._recent_sensory_silences["sensor.999"] == ("digest", now)
