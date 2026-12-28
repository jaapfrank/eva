"""Parity of installed task decisions with a source-only installation."""
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
import random

import pytest

from eva.application import task_runtime
from eva.application.cron_schedule import next_cron_fire_utc, parse_cron_expression
from eva.application.eva_heartbeat import EvaHeartbeatEngine, TriggerSuppressed
from eva.application.free_will import _bounded_private_memory_search_context, _bounded_routine_decision
from eva.application.sensory import SensoryEvent

NOW = datetime(2026, 3, 29, 0, 10, 4, tzinfo=UTC)


@pytest.fixture()
def compare(monkeypatch):
    native = task_runtime.engine
    if native is None:
        pytest.skip("The native background library is optional for source installations")
    assert native.TASK_RUNTIME_VERSION == 1

    def both(fn, *args):
        monkeypatch.setattr(task_runtime, "engine", None)
        expected = fn(*args)
        monkeypatch.setattr(task_runtime, "engine", native)
        actual = fn(*args)
        assert expected == actual
        return actual

    return both


def test_wall_clock_calendar_leap_and_dst(compare):
    rng = random.Random(145)
    for expr in ("0 0 29 2 *", "5/15 0-23/3 * * 0,7", "30 2 * * *",
                 "0,30 1,2 1,31 1,3,10 1-5", "1 0 */2 2 0", "*/8 * * * *", "５ ２ * * 0"):
        compare(parse_cron_expression, expr)
        for tz in ("Europe/Amsterdam", "Australia/Lord_Howe", "Pacific/Apia", "UTC"):
            for day in (NOW, NOW + timedelta(days=210), NOW.replace(tzinfo=None),
                        NOW + timedelta(days=rng.randrange(2000))):
                compare(next_cron_fire_utc, expr, tz, day)


def test_invalid_calendar_inputs(compare):
    def run(expr):
        with pytest.raises(ValueError) as error:
            next_cron_fire_utc(expr, "UTC", NOW)
        return str(error.value)
    for expr in ("0 0 31 2 *", "*/0 4 * * 4", "", "2-1 0 * * *",
                 "60 0 * * *", "1,,3 4 * * *", "* * * * 8", "a 3 2 1 4"):
        compare(run, expr)


def test_recall_envelope_preserves_metadata_and_prefix(compare):
    def make(n):
        return SimpleNamespace(model_dump=lambda **_: {"text": "é🌷" * n})
    for count, size in [(0, 0), (0, 1800), (1, 1500), (10, 140), (96, 19), (100, 200)]:
        for metadata in (30, 2000):
            memory = SimpleNamespace(confirmed_facts=[make(size + i) for i in range(count)], recall=make(metadata))
            rendered = compare(_bounded_private_memory_search_context, memory, "test")
            assert rendered["omitted_count"] + len(rendered["recalled_context"]) == count
            assert not rendered["is_execution_permission"]


def test_complete_batch_or_no_silence(compare):
    def event(kind, data):
        return SensoryEvent("home_assistant", "sample", kind, NOW, data)
    members = []
    for name in ("light.room", "binary_sensor.motion", "binary_sensor.smoke_motion",
                 "binary_sensor.keuken_beweging", "binary_sensor.visitor", "event.camera_motion"):
        for device_class in (None, "motion", "safety"):
            payload = dict(entity_id=name, old_state="off", new_state="on", device_class=device_class)
            compare(_bounded_routine_decision, event("state_changed", payload))
            compare(_bounded_routine_decision, event("observation_revalidated", dict(payload, current_state="on")))
            members.append(dict(payload=payload, event_type="state_changed"))
            compare(_bounded_routine_decision, event("historical_observation_batch",
                {"historical_observations": members.copy()}))


@pytest.mark.parametrize("failure", ["claimed", "executing", "executed", "ack", "suppressed", "bad_id", "none"])
def test_claim_transition_never_replays_dispatch(compare, failure):
    def simulate():
        effects = []

        def advance(_trigger, expected, target, **_kw):
            effects.append((expected, target))
            if failure == expected:
                raise RuntimeError("unconfirmed transaction")
            return True

        def deliver(*args) -> Any:  # Deliberately return a malformed transport acknowledgement.
            effects.append("delivery")
            if failure == "suppressed":
                raise TriggerSuppressed()
            if failure == "ack":
                raise RuntimeError("ack lost")
            return 1 if failure == "bad_id" else True

        trigger = SimpleNamespace(trigger_id="test", trigger_kind="cron", principal_id="local",
                                  execution_mode="agent", action_payload={"prompt": "go", "max_tokens": 0}, name="timer")
        store: Any = SimpleNamespace(advance_fire=advance, claim_due_time_triggers=lambda *_: [trigger])
        engine = EvaHeartbeatEngine(store, agent_fn=lambda *_: effects.append("model") or "ok",
                                    deliver_fn=deliver)
        report = engine.tick(NOW)
        assert len(report.fired) == 1
        assert effects.count("delivery") <= 1 and effects.count("model") <= 1
        assert report.fired[0].delivered == (failure == "none")
        return effects, report

    compare(simulate)


def test_webhook_topic_keeps_case_and_python_whitespace(compare):
    from eva.adapters.postgres.household_triggers import InMemoryHouseholdTriggerStore

    def send(topic, configured):
        store = InMemoryHouseholdTriggerStore()
        store.add_trigger(principal_id="00000000-0000-0000-0000-000000000001",
                          trigger_kind="webhook", name="news", match_config={"topic": configured},
                          action_payload={"message": "test"}, now=NOW)
        engine = EvaHeartbeatEngine(store, deliver_fn=lambda *_: True)
        return [r.outcome for r in engine.ingest_event("webhook", {"topic": topic}, now=NOW)]

    assert compare(send, "news\x1f", "news") == ["delivered"]
    assert compare(send, "news", "\x1cnews") == ["delivered"]
    assert compare(send, "News", "news") == []
