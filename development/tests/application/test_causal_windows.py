"""Retain the original lag and control-window boundaries in native evaluation."""
from datetime import datetime, UTC, timedelta

import pytest

from eva.application.causal_world_model import CausalWorldModel
from eva.application.task_runtime import engine


@pytest.mark.parametrize("delay", [0, 60, 61])
def test_strict_precedence_and_inclusive_horizon(delay):
    base = datetime(2026, 1, 1, tzinfo=UTC)
    model = CausalWorldModel(horizon_seconds=60)
    for offset in (120, 0):
        model.record_event("test", "b", occurred_at=base + timedelta(seconds=offset + delay))
        model.record_event("test", "a", occurred_at=base + timedelta(seconds=offset))
        model.record_event("test", "c", occurred_at=base + timedelta(seconds=offset + 2), active=False)
    graph = model.snapshot()
    if delay != 60:
        assert not graph.verified_causal_edges
    else:
        edge, = graph.verified_causal_edges
        assert (edge.cause_id, edge.effect_id) == ("test.a", "test.b")
        assert edge.support_count == 2 and edge.median_lag_seconds == 60
        assert edge.backdoor_ace == 0.4 and edge.confidence == 0.4303


def test_closest_lag_once_per_exposed_window_including_repeated_events():
    events = [("a", 0), ("b", 0), ("a", 1), ("b", 6), ("a", 63), ("b", 66)]
    rows, rejected = engine().causal_edges(events, 60)
    assert rows == [("a", "b", 0.8444, 0.7333, 0.9383, 0.8941, 4.0, 2, 0.7192)]
    assert rejected == 0


@pytest.mark.parametrize("events", [[("a", 0)] * 513, [("z", 10), ("a", 8)], [("x", float("nan"))]])
def test_bounded_ordered_input_before_native_calculation(events):
    with pytest.raises(ValueError):
        engine().causal_edges(events, 60)
