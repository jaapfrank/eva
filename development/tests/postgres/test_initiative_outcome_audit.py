"""Real PostgreSQL timeline with synthetic observations, grants and provider receipts."""
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

from eva.adapters.postgres.operational_timeline import PostgresOperationalTimeline, TimelineScope
from eva.contracts.base import JsonValue
from tests.postgres.test_delegated_delivery_store import NOW
from tests.postgres.test_scheduled_failure_return import database as database

BINDING: dict[str, JsonValue] = {"device_id": "b" * 32, "policy_sha256": "c" * 64}
QUERY = (Path(__file__).resolve().parents[2] / "tools/initiative_outcomes.sql").read_text()
START = ("WILL_MODEL_STARTED", {})
SILENCE = ("WILL_DECIDED", {"disposition": "silence", "provider": "model",
                            "usage": {"measurement": "measured", "input_tokens": 9, "output_tokens": 3}})
LOCAL = ("WILL_DECIDED", {"disposition": "silence", "provider": "eva:bounded-prefilter"})
PREPARE = ("PROACTIVE_EXPRESSION_PREPARED", {"disposition": "respond",
            "usage": {"measurement": "measured", "input_tokens": 11, "output_tokens": 5}})
CLAIM = ("PROACTIVE_EXPRESSION_CLAIMED", {})
ACK = ("PROACTIVE_EXPRESSION_DELIVERED", {"channel": "telegram", "provider_message_id": "telegram:11:12"})


def audit(engine, day):
    with engine.begin() as conn:
        conn.exec_driver_sql("SET TRANSACTION READ ONLY")
        conn.exec_driver_sql("SELECT set_config('eva.audit_start', %s, true)", (day.isoformat(),))
        result = {(row.route, row.outcome): row for row in conn.exec_driver_sql(QUERY)}
        assert "private-fixture" not in repr(result)
        return result


def record(engine, day, *events, source="initiative-review", key=None, scope=None, original_binding=BINDING):
    timeline = PostgresOperationalTimeline(engine, scope or TimelineScope(uuid4(), uuid4()))
    key = key or uuid4().hex
    thread = "sensory:" + key
    timeline.create_thread(thread_id=thread, operation_id=key, checkpoint_id=key + ":1",
        occurred_at=day, phase="sensory_observed", event_type="SENSORY_EVENT_OBSERVED",
        data={"source": source, "source_event_id": key, "payload": {"household_binding": original_binding, "label": "private-fixture"}})
    for seq, (kind, data) in enumerate(events, 2):
        timeline.transition(thread_id=thread, operation_id=key, checkpoint_id=f"{key}:{seq}",
            occurred_at=day + timedelta(seconds=seq-1), expected_revision=seq-1,
            phase="recorded", status="active", event_type=kind,
            data={"source_event_id": key, **data})


def test_observation_local_decision_and_measured_silence_are_distinct(database):
    record(database, NOW, source="private-fixture")
    record(database, NOW, LOCAL, source="home_assistant")
    record(database, NOW, START, SILENCE)
    record(database, NOW, START, ("WILL_USAGE_UNCERTAIN", {"usage": None}))
    record(database, NOW, START, ("WILL_DECISION_REJECTED", {
        "usage": {"measurement": "partial", "input_tokens": 7}}))
    record(database, NOW, START)
    rows = audit(database, NOW)
    assert rows["other", "observed_only"].observations == 1
    assert rows["home_assistant", "local"].model_reservations == 0
    assert rows["initiative-review", "model_silence"].known_input == 9
    for status in ("usage_uncertain", "unresolved", "rejected"):
        assert rows["initiative-review", status].unknown_usage == 1
    assert rows["initiative-review", "usage_uncertain"].known_input is None
    assert rows["initiative-review", "rejected"].known_input == 7


def test_receipt_requires_same_scope_source_order_and_valid_channel(database):
    day = NOW + timedelta(days=10)
    record(database, day, START, PREPARE, CLAIM, ACK)
    record(database, day, START, PREPARE, CLAIM, key="same")
    record(database, day, ACK, key="same")
    record(database, day, START, PREPARE, CLAIM, (ACK[0], {**ACK[1], "source_event_id": "wrong"}))
    record(database, day, START, PREPARE, CLAIM, (ACK[0], {**ACK[1], "channel": "test"}))
    record(database, day, START, PREPARE, ACK, CLAIM)
    for proof, binding in (("ha-offered:" + "d" * 64, BINDING), ("offer", BINDING),
                           ("ha-offered:" + "f" * 64, {})):
        record(database, day, START, (PREPARE[0], {**PREPARE[1], "household_binding": BINDING}), CLAIM,
               ("PROACTIVE_EXPRESSION_OFFERED", {"channel": "home_assistant", "household_binding": binding,
                "provider_message_id": proof, "disposition": "offered"}), source="household-initiative")
    rows = audit(database, day)
    receipt = rows["initiative-review", "telegram_receipt"]
    assert receipt.known_input == 11 and receipt.paths == 1 and receipt.send_reservations == 1
    assert rows["initiative-review", "no_confirmed_delivery"].paths == 3
    assert rows["initiative-review", "unlinked"].paths == 1
    assert rows["household-initiative", "speaker_offer"].paths == 1
    assert rows["household-initiative", "no_confirmed_delivery"].paths == 2


def test_incomplete_window_does_not_invent_receipt_or_zero_cost(database):
    day = NOW + timedelta(days=20)
    record(database, day - timedelta(seconds=1), START, SILENCE)
    record(database, day, START, ("WILL_DECIDED", {
        "disposition": "silence", "usage": {"measurement": "measured", "input_tokens": "9"}}))
    record(database, day + timedelta(days=7, seconds=-4), START, PREPARE, CLAIM, ACK)
    rows = audit(database, day)
    assert rows["unlinked", "unlinked"].known_input == 9
    assert rows["initiative-review", "model_silence"].known_input is None
    assert rows["initiative-review", "model_silence"].unknown_usage == 1
    assert rows["initiative-review", "no_confirmed_delivery"].paths == 1
    assert ("initiative-review", "telegram_receipt") not in rows
    assert audit(database, day + timedelta(days=7))["unlinked", "unlinked"].observations == 0


def test_reserved_but_never_dispatched_is_separate_from_a_model_decision(database):
    day = NOW + timedelta(days=30)
    record(database, day, START, LOCAL)
    record(database, day, START, ("WILL_DECIDED", {
        "disposition": "silence", "provider": "eva:private-context-unchanged",
        "usage": {"measurement": "measured", "model_attempts": 0, "input_tokens": 0,
                  "output_tokens": 0, "tool_calls": 0}}))
    deferred = ("WILL_DISPATCH_DEFERRED", {"provider_dispatched": False})
    record(database, day, START, deferred)
    record(database, day, START, deferred, START, SILENCE)
    record(database, day, START, ("WILL_PREPARATION_FAILED", {"provider_dispatched": "false"}))
    rows = audit(database, day)
    local = rows["initiative-review", "local"]
    assert local.paths == local.local_reservations == 2 and local.unknown_usage == 0
    assert rows["initiative-review", "before_dispatch"].unknown_usage == 0
    assert rows["initiative-review", "unresolved"].unknown_usage == 1
    model = rows["initiative-review", "model_silence"]
    assert model.model_reservations == 2 and model.known_input == 9 and model.unknown_usage == 0


def test_reused_receipt_within_an_installation_is_not_proof_of_two_deliveries(database):
    day = NOW + timedelta(days=40)
    scope = TimelineScope(uuid4(), uuid4())
    for _ in range(2):
        record(database, day, START, PREPARE, CLAIM, ACK, scope=scope)
    rows = audit(database, day)
    assert rows["initiative-review", "no_confirmed_delivery"].paths == 2
    assert ("initiative-review", "telegram_receipt") not in rows


def test_attempts_need_evidence_and_unmeasured_output_stays_unknown(database):
    day = NOW + timedelta(days=50)
    record(database, day, START, PREPARE, CLAIM, ACK)
    record(database, day, START, PREPARE, CLAIM, ("PROACTIVE_EXPRESSION_AMBIGUOUS", {}))
    for flag in (False, "false"):
        record(database, day, START, PREPARE, CLAIM, ("PROACTIVE_EXPRESSION_EXPIRED", {"provider_dispatched": flag}))
    record(database, day, START, ("WILL_DECIDED", {"disposition": "silence",
        "usage": {"measurement": "measured", "input_tokens": 4}}))
    rows = audit(database, day)
    sent = rows["initiative-review", "telegram_receipt"]
    assert sent.proven_attempts == 1 and sent.known_output == 5 and not sent.unproven_attempts
    stopped = rows["initiative-review", "send_prevented"]
    assert stopped.send_reservations == 1 and not stopped.proven_attempts and not stopped.unproven_attempts
    unknown = rows["initiative-review", "no_confirmed_delivery"]
    assert unknown.unproven_attempts == 2 and not unknown.proven_attempts
    incomplete = rows["initiative-review", "model_silence"]
    assert incomplete.known_input == 4 and incomplete.known_output is None and incomplete.unknown_usage == 1


def test_private_receipts_and_household_interruptions_cannot_cross_routes(database):
    day = NOW + timedelta(days=60)
    for source, receipt in (("initiative-review", "telegram:-100:12"),
                            ("initiative-review", "telegram:12345678901234567:12"),
                            ("other", "telegram:11:12")):
        record(database, day, START, PREPARE, CLAIM, (ACK[0], {**ACK[1], "provider_message_id": receipt}),
               source=source)
    for source, binding, proof in (("household-initiative", BINDING, None),
                                    ("household-initiative", {}, None),
                                    ("household-initiative", BINDING, "ha-offered:" + "a"*64),
                                    ("initiative-review", BINDING, None)):
        record(database, day, START, (PREPARE[0], {**PREPARE[1], "household_binding": binding}), CLAIM,
            ("PROACTIVE_EXPRESSION_INTERRUPTED", {"channel": "home_assistant", "disposition": "interrupted",
                "household_binding": binding, "provider_message_id": proof}), source=source,
            original_binding=binding)
    record(database, day, START, PREPARE, CLAIM, ("PROACTIVE_EXPRESSION_EXPIRED",
        {"provider_dispatched": False}), source="household-initiative")
    rows = audit(database, day)
    assert rows["household-initiative", "send_prevented"].paths == 1
    assert rows["household-initiative", "no_confirmed_delivery"].unproven_attempts == 3
    assert rows["initiative-review", "no_confirmed_delivery"].unproven_attempts == 3
    assert rows["other", "no_confirmed_delivery"].unproven_attempts == 1
    assert sum(row.proven_attempts for row in rows.values()) == 0
