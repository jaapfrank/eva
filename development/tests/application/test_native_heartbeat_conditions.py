"""Duration evidence, read budgets and release boundaries for native heartbeat."""
from datetime import UTC, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from eva.adapters.postgres.household_triggers import InMemoryHouseholdTriggerStore
from eva.application.eva_heartbeat import EvaHeartbeatEngine

START = datetime(2026, 8, 24, 11, 0, 0, 123456, tzinfo=UTC)
DUE = START + timedelta(seconds=2.5)
EPS = timedelta(microseconds=1)
ENTITY = "person.test"


def _add(store, entity=ENTITY, *, kind="ha_state", duration="2.5", **extra):
    return store.add_trigger(
        principal_id="owner", name="Notice", trigger_kind=kind, now=START,
        match_config=dict(entity_id=entity, to_state="home", for_seconds=duration, **extra),
        action_payload={"message": "{entity_id} {new_state} {person_name}"},
    ).trigger_id


def _push(engine, entity=ENTITY, *, changed=START, now=START, binding=ENTITY):
    return engine.ingest_event(
        "ha_state", {"entity_id": entity, "old_state": "away", "new_state": " HOME "},
        binding=binding, changed=changed, now=now,
    )


def _engine(store, read):
    source = SimpleNamespace(condition_binding=lambda entity: entity, condition_state=read)
    return EvaHeartbeatEngine(store, condition_source=source, deliver_fn=lambda *_: True)


@pytest.mark.parametrize("duration", [True, False, None, "NaN", "invalid", "0", -1, []])
def test_nonpositive_or_invalid_duration_never_arms(duration):
    store = InMemoryHouseholdTriggerStore()
    item = _add(store, duration=duration)
    fired, = _push(_engine(store, None))
    assert fired.delivered and store.get_trigger(item).pending_since is None


@pytest.mark.parametrize("changed,binding,missed", [
    (None, ENTITY, True), (START + EPS, ENTITY, True), (START, None, True),
    (START, "unauthorized", True), (START - EPS, ENTITY, False),
])
def test_missing_future_unauthorized_and_precreation_edges(changed, binding, missed):
    store = InMemoryHouseholdTriggerStore()
    item = _add(store)
    assert not _push(_engine(store, None), changed=changed, binding=binding)
    row = store.get_trigger(item)
    assert row.pending_since is None and not row.fire_count
    expected = {"status": "missed", "checked_at": START.isoformat()} if missed else None
    assert row.match_config.get("_condition") == expected


@pytest.mark.parametrize("kind,overrides,terminal", [
    ("arrival", {}, True), ("arrival", {"one_shot_on_fire": False}, False),
    ("ha_state", {}, False), ("ha_state", {"one_shot_on_fire": True}, True),
])
def test_exact_boundary_and_fingerprint_survive_restart(kind, overrides, terminal):
    store = InMemoryHouseholdTriggerStore()
    item = _add(store, kind=kind, person_name="Test", **overrides)
    local_start = START.astimezone(timezone(timedelta(hours=2)))
    assert not _push(_engine(store, None), changed=local_start)
    reads = []
    worker = _engine(store, lambda *args: reads.append(args) or ("home", START))
    assert not worker.tick(DUE - EPS).fired and not reads
    fire, = worker.tick(DUE).fired
    assert fire.delivered and fire.rendered_text == "person.test home Test"
    row = store.get_trigger(item)
    assert row.last_event_fingerprint == f"{kind}:{item}:{START.isoformat()}"
    assert row.pending_since is None and row.status == ("completed" if terminal else "active")
    assert not _push(worker, changed=DUE, now=DUE)
    assert store.get_trigger(item).pending_since is None
    assert not worker.tick(DUE + timedelta(minutes=1)).fired
    assert reads == [(ENTITY, ENTITY)]


@pytest.mark.parametrize("reply,status", [
    (PermissionError, "missed"), ("denied", "missed"), (None, "uncertain"),
    (TimeoutError, "uncertain"), (KeyError, "uncertain"), (RuntimeError, "uncertain"),
    (TypeError, "uncertain"), (ValueError, "uncertain"), (("home",), "uncertain"),
    (("home", None), "uncertain"), (("home", DUE + EPS), "uncertain"),
    (("away", START), "not_met"), (("home", START + EPS), "interrupted"),
])
def test_one_read_covers_two_rows_and_uncertain_retry_needs_new_proof(reply, status):
    store = InMemoryHouseholdTriggerStore()
    items = [_add(store), _add(store)]
    reads = []

    def read(entity, binding):
        reads.append((entity, binding))
        if len(reads) > 1:
            return "home", START
        if isinstance(reply, type):
            raise reply()
        return reply

    engine = _engine(store, read)
    assert not _push(engine) and not engine.tick(DUE).fired
    for item in items:
        row = store.get_trigger(item)
        assert row.match_config["_condition"]["status"] == status
        assert row.pending_since == (START if status == "uncertain" else None)
    retry = DUE + timedelta(seconds=60)
    assert not engine.tick(retry - EPS).fired and len(reads) == 1
    delivered = _engine(store, read).tick(retry).fired
    assert [f.trigger_id for f in delivered] == (items if status == "uncertain" else [])
    assert len(reads) == (2 if status == "uncertain" else 1)


def test_oldest_first_budget_across_trigger_kinds_and_equal_update_times():
    store = InMemoryHouseholdTriggerStore()
    reads = []
    engine = _engine(store, lambda entity, binding: reads.append(entity) or ("home", START))
    for entity, kind in (("person.third", "ha_state"), ("person.second", "ha_state"),
                         ("person.first", "arrival"), ("person.fourth", "arrival")):
        _add(store, entity, kind=kind)
    for index, name in enumerate(("first", "second", "third", "fourth")):
        entity = "person." + name
        assert not _push(engine, entity, binding=entity, now=START + min(index, 2) * EPS)
    assert len(engine.tick(DUE).fired) == 2
    assert reads == ["person.first", "person.second"]
    assert len(engine.tick(DUE + EPS).fired) == 2
    assert reads[2:] == ["person.third", "person.fourth"]


def test_cancellation_crosses_native_boundary_without_changing_the_lease():
    store = InMemoryHouseholdTriggerStore()
    item = _add(store)

    def cancel(*args):
        raise KeyboardInterrupt

    engine = _engine(store, cancel)
    assert not _push(engine)
    armed = store.get_trigger(item)
    with pytest.raises(KeyboardInterrupt):
        engine.tick(DUE)
    assert store.get_trigger(item) == armed
