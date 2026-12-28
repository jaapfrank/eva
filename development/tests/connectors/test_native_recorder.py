"""Eva's evidence selection must preserve byte order, local times and limits."""
from datetime import UTC, datetime, timedelta, timezone
import json
import random
from zoneinfo import ZoneInfo

import pytest

from eva.adapters.connectors import home_assistant as adapter
from eva.application import task_runtime

ZONE = "Europe/Amsterdam"
START = datetime(2026, 10, 25, tzinfo=ZoneInfo(ZONE))
END = START + timedelta(days=1)


@pytest.fixture()
def compare(monkeypatch):
    native = task_runtime.engine
    if getattr(native, "RECORDER_VERSION", None) != 1:
        pytest.skip("Optional recorder extension unavailable")

    def both(payloads, target="any"):
        def select(engine):
            monkeypatch.setattr(task_runtime, "engine", engine)
            ids = tuple(f"light.item_{i}" for i in reversed(range(len(payloads))))
            opts: dict = dict(period="today", transition_to=target, start=START, end=END, time_zone=ZONE)
            try:
                if len(ids) == 1:
                    result = adapter._select_history(payloads[0], entity_id=ids[0], **opts)
                else:
                    result = adapter._select_group_history(payloads, entity_ids=ids, **opts)
            except RuntimeError as err:
                return str(err)
            return json.dumps(result, ensure_ascii=False)

        expected = select(None)
        assert select(native) == expected
        return expected
    return both


def test_grouped_and_individual_history_with_mixed_offsets_and_ties(compare):
    rng = random.Random(421)
    start = START.astimezone(UTC)
    for count in (1, 2, 8):
        for _ in range(10):
            data = []
            for _i in range(count):
                rows = []
                for i in range(200):
                    t = start + timedelta(seconds=rng.randrange(-5, 1510) * 60, microseconds=i % 2)
                    stamp = t.astimezone(timezone(timedelta(hours=rng.randrange(-5, 6))))
                    rows.append({"state": rng.choice(["on", "off", "unknown"]), "last_changed": stamp.isoformat()})
                data.append([rows])
            for target in ("any", "on", "off"):
                assert len(json.loads(compare(data, target))["matches"]) <= 32


def test_sort_order_stability_and_boundaries(compare):
    def series(seconds):
        start = START.astimezone(UTC)
        return [[{"state": "on" if index % 2 else "off",
                  "last_changed": (start + timedelta(seconds=offset)).isoformat()}
                 for index, offset in enumerate(seconds)]]
    data = [series([-1, 0, 29.999999, 30, 60, 90000]), series([-1])]
    result = json.loads(compare(data))
    assert [r["stable_for_seconds"] for r in result["matches"]] == [30, 89940]
    single = json.loads(compare([series([-1, 1, 1, 1])]))
    assert [r["to"] for r in single["matches"]] == ["on", "off", "on"]


@pytest.mark.parametrize("bad", [
    None, [[], []], [[{}] * 10001], [[None]], [[{"entity_id": "wrong"}]],
    [[{"state": "on", "last_changed": "invalid"}]],
    [[{"state": "on", "last_changed": "2026-10-25T10:00:00"}]],
])
def test_bad_history_cannot_become_evidence(compare, bad):
    assert compare([bad]).startswith("Home Assistant")
    assert compare([bad, []]).startswith("Home Assistant")
