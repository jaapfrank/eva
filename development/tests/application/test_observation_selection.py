"""Bound the two PostgreSQL observation routes without consulting real sensors."""
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from eva.application.task_runtime import engine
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
