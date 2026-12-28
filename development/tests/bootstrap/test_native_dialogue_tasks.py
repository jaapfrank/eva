"""Native tasks against fixed outcomes from the former reference implementation."""
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast
import hashlib
import random

import pytest

from eva.application import task_runtime
from eva.application.cron_schedule import next_cron_fire_utc, parse_cron_expression
from eva.application.eva_heartbeat import EvaHeartbeatEngine, TriggerSuppressed
from eva.application.free_will import _bounded_private_memory_search_context, _bounded_routine_decision
from eva.application.sensory import SensoryEvent

NOW = datetime(2026, 3, 29, 0, 10, 4, tzinfo=UTC)


def test_wall_clock_calendar_leap_and_dst():
    digest = hashlib.sha256()
    rng = random.Random(145)
    for expr in ("0 0 29 2 *", "5/15 0-23/3 * * 0,7", "30 2 * * *",
                 "0,30 1,2 1,31 1,3,10 1-5", "1 0 */2 2 0", "*/8 * * * *", "５ ２ * * 0"):
        assert parse_cron_expression(expr).minutes
        for tz in ("Europe/Amsterdam", "Australia/Lord_Howe", "Pacific/Apia", "UTC"):
            for day in (NOW, NOW + timedelta(days=210), NOW.replace(tzinfo=None),
                        NOW + timedelta(days=rng.randrange(2000))):
                digest.update(next_cron_fire_utc(expr, tz, day).isoformat().encode())
    assert digest.hexdigest() == "fa7b6b6b48d4461f61c9ae2002086ee6b39ed7a721c343bd366609d48686206f"


def test_invalid_calendar_inputs():
    digest = hashlib.sha256()
    def run(expr):
        with pytest.raises(ValueError) as error:
            next_cron_fire_utc(expr, "UTC", NOW)
        return str(error.value)
    for expr in ("0 0 31 2 *", "*/0 4 * * 4", "", "2-1 0 * * *",
                 "60 0 * * *", "1,,3 4 * * *", "* * * * 8", "a 3 2 1 4"):
        digest.update(run(expr).encode())
    assert digest.hexdigest() == "fc001a46a0b2760891993b3c7090a4cf51d0e8fcbe869b50bd3020ef71fd2048"


def test_recall_envelope_preserves_metadata_and_prefix():
    def make(n):
        return SimpleNamespace(model_dump=lambda **_: {"text": "é🌷" * n})
    for count, size in [(0, 0), (0, 1800), (1, 1500), (10, 140), (96, 19), (100, 200)]:
        for metadata in (30, 2000):
            memory: Any = SimpleNamespace(confirmed_facts=[make(size + i) for i in range(count)], recall=make(metadata))
            rendered = _bounded_private_memory_search_context(memory, "test")
            assert rendered["omitted_count"] + len(rendered["recalled_context"]) == count
            assert not rendered["is_execution_permission"]


def test_complete_batch_or_no_silence():
    def event(kind, data):
        return SensoryEvent("home_assistant", "sample", kind, NOW, data)
    members = []
    for name in ("light.room", "binary_sensor.motion", "binary_sensor.smoke_motion",
                 "binary_sensor.keuken_beweging", "binary_sensor.visitor", "event.camera_motion"):
        for device_class in (None, "motion", "safety"):
            payload = dict(entity_id=name, old_state="off", new_state="on", device_class=device_class)
            direct = _bounded_routine_decision(event("state_changed", payload))
            reviewed = _bounded_routine_decision(event("observation_revalidated", dict(payload, current_state="on")))
            routine = name == "light.room" or (
                device_class != "safety" and (
                    name in {"binary_sensor.motion", "binary_sensor.keuken_beweging"}
                    or (name == "binary_sensor.visitor" and device_class == "motion")
                )
            )
            for decision in (direct, reviewed):
                assert (decision is not None) == routine
                if decision is not None:
                    assert decision.disposition == "silence"
            members.append(dict(payload=payload, event_type="state_changed"))
            batch = _bounded_routine_decision(event("historical_observation_batch",
                {"historical_observations": members.copy()}))
            # The sixth member is safety-related. No later batch can be suppressed.
            assert (batch is not None) == (len(members) < 6)


@pytest.mark.parametrize("failure", ["claimed", "executing", "executed", "ack", "suppressed", "bad_id", "none"])
def test_claim_transition_never_replays_dispatch(failure):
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

    simulate()


def test_webhook_topic_keeps_case_and_python_whitespace():
    from eva.adapters.postgres.household_triggers import InMemoryHouseholdTriggerStore

    def send(topic, configured):
        store = InMemoryHouseholdTriggerStore()
        store.add_trigger(principal_id="00000000-0000-0000-0000-000000000001",
                          trigger_kind="webhook", name="news", match_config={"topic": configured},
                          action_payload={"message": "test"}, now=NOW)
        engine = EvaHeartbeatEngine(store, deliver_fn=lambda *_: True)
        return [r.outcome for r in engine.ingest_event("webhook", {"topic": topic}, now=NOW)]

    assert send("news\x1f", "news") == ["delivered"]
    assert send("news", "\x1cnews") == ["delivered"]
    assert send("News", "news") == []


def test_recall_measurement_validates_even_omitted_rows():
    from eva.contracts.canonical_json import canonical_json_bytes, canonical_json_size

    def encoding(value):
        try:
            return len(canonical_json_bytes(value))
        except ValueError as exc:
            return str(exc)

    for value in ({"v": ["🌷", 'quote"\\', "\r\n", 12, False, None]}, {"x": "a" * 1048576},
                  {"x": "\x00"}, {"x": "e\u0301"}, [1.25]):
        try:
            result = canonical_json_size(cast(Any, value))
        except ValueError as exc:
            assert str(exc) == encoding(value)
        else:
            assert result == encoding(value)

    def rejected():
        memory: Any = SimpleNamespace(confirmed_facts=[
            SimpleNamespace(model_dump=lambda **kw: {"body": "z" * 10000}),
            SimpleNamespace(model_dump=lambda **kw: {"invalid": 0.1}),
        ], recall=SimpleNamespace(model_dump=lambda **kw: {}))
        with pytest.raises(ValueError) as err:
            _bounded_private_memory_search_context(memory, "test")
        return str(err.value)
    assert rejected()


def test_passive_state_keeps_existing_digests_and_last_row_semantics():
    from eva.application.free_will import passive_sensory_state_key
    entity = "binary_sensor.voordeur_é"
    for source in ("home_assistant", "home-assistant", "other"):
        def event(kind, **payload):
            return SensoryEvent(source, "sample", kind, NOW, {"entity_id": entity, **payload})
        for state in ("on", "off", "é🌷", 'quote"\\\n', "", 0, None):
            direct = passive_sensory_state_key(event("state_changed", new_state=state))
            assert direct == passive_sensory_state_key(event("observation_revalidated", current_state=state))
            history = [{"payload": {"new_state": "old"}}, {"payload": {"new_state": state}}]
            assert direct == passive_sensory_state_key(
                                     event("historical_observation_batch", historical_observations=history))
        assert passive_sensory_state_key(event("historical_observation_batch",
                       historical_observations=[{"payload": {"new_state": "old"}}, None])) is None


def test_stale_batch_normalizes_stored_utc_without_changing_history():
    from eva.adapters.postgres.sensory_events import PostgresSensoryEventStore
    from copy import deepcopy

    store: Any = SimpleNamespace(_context_reviews_only=False, _household_binding=None,
                            _timeline=SimpleNamespace(events=lambda _: []),
                            _max_historical_batch_age=timedelta(minutes=30))
    old = "2026-03-28T23:40:03"
    exact = "2026-03-28T23:40:04"
    for stamps, expected in [
        ([old + "+00:00"], True), ([old + "Z"], True), (["invalid"], False),
        ([old + "Z", exact + "+00:00"], False), ([exact + "Z", old + "+00:00"], False),
        ([old + "+02:00"], False),
    ]:
        rows: Any = [dict(occurred_at=stamp) for stamp in stamps]
        saved = deepcopy(rows)
        event = SensoryEvent("home_assistant", "sample", "historical_observation_batch", NOW,
                             {"historical_observations": rows})
        claim: Any = SimpleNamespace(event=event, thread_id="synthetic")
        def stale():
            return PostgresSensoryEventStore.stale_historical_observation(store, claim, now=NOW)
        assert stale() == expected
        assert rows == saved


def test_original_recall_callback_and_count_only_protocol_agree():
    from eva.contracts.canonical_json import canonical_json_bytes, canonical_json_size
    engine = task_runtime.engine()
    facts = [{"text": "é" * 800}] * 16
    def bounded(callback):
        result = {"recalled_context": list(facts), "omitted_count": 0, "truncated": False}
        return engine.fit_private_recall(result, facts, callback)
    assert bounded(canonical_json_bytes) == bounded(canonical_json_size)
