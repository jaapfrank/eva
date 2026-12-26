import json
from datetime import UTC, datetime, timedelta

import pytest

from eva.application.conversation import ConversationModelUsage
from eva.application.household_observation import HouseholdObservationLedger

START = datetime(2026, 12, 1, tzinfo=UTC)
USAGE = ConversationModelUsage.measured(model_attempts=2, tool_calls=1, input_tokens=940, output_tokens=51)


def test_daily_reply_totals_survive_restart_and_exclude_non_household(tmp_path):
    path = tmp_path / "ledger.json"
    ledger = HouseholdObservationLedger(state_file=path, release_id="sample", now=START)
    for delay in (1.25, 4.75):
        ledger.record_turn(principal_id="owner", channel="room", elapsed_ms=delay,
                           model_usage=USAGE, now=START)
    ledger.record_turn(principal_id="guest-room-visitor", channel="room", elapsed_ms=9,
                       model_usage=USAGE, now=START)
    ledger.record_runtime_fault(now=START)
    reopened = HouseholdObservationLedger(state_file=path, release_id="sample", now=START)
    snapshot = reopened.snapshot(now=START)
    day, = snapshot["daily_measurements"]
    assert day == {
        "date": "2026-12-01", "release_id": "sample", "turns": 2, "errors": 1,
        "timed_replies": 2, "mean_reply_ms": 3.0, "model_attempts": 4,
        "input_tokens": 1880, "output_tokens": 102, "measured_replies": 2,
        "partial_replies": 0, "unknown_replies": 0, "cost_eur": None, "complete": True,
    }
    assert snapshot["symbiotic_metrics"]["channel_turns"]["room"] == 2
    assert snapshot["symbiotic_metrics"]["channel_turns"]["cockpit"] == 0
    assert "guest-room-visitor" not in path.read_text()


@pytest.mark.parametrize("reason", ["missing", "unknown", "negative", "infinite", "partial",
                                     "tampered", "release", "valid", "local"])
def test_acceptance_needs_measured_usage_and_latency_on_every_day(tmp_path, reason):
    ledger = HouseholdObservationLedger(state_file=tmp_path / "m", release_id="r", now=START)
    for i in range(7):
        why = reason if i == 3 else "valid"
        duration = {"missing": None, "negative": -1, "infinite": float("inf")}.get(why, 3.5)
        usage = {"unknown": ConversationModelUsage.unmeasured(), "local": None,
                 "partial": ConversationModelUsage("partial", 2, 1, 50, 3)}.get(why, USAGE)
        ledger.record_turn(principal_id="owner", channel="cockpit", elapsed_ms=duration,
            model_usage=usage, used_model=why != "local", now=START + timedelta(days=i))
    end = START + timedelta(days=7)
    if reason in {"tampered", "release"}:
        with ledger._locked_state(write=True, now=end) as state:
            bucket = state["daily_buckets"]["2026-12-04"]
            if reason == "tampered":
                bucket["input_tokens"] = True
            else:
                bucket["release_id"] = "previous"
    snapshot = ledger.snapshot(now=end)
    json.dumps(snapshot, allow_nan=False)
    window = snapshot["release_window"]
    assert window["distinct_active_days"] == 7
    ok = reason in {"valid", "local"}
    assert window["consecutive_measured_days"] == (7 if ok else 3)
    assert window["seven_day_gate_met"] is ok
    day = snapshot["daily_measurements"][3]
    assert day["complete"] is ok
    if reason == "local":
        assert day["input_tokens"] == day["output_tokens"] == day["cost_eur"] == 0
    if reason == "partial":
        assert day["input_tokens"] == 50 and day["partial_replies"] == 1
    if reason == "unknown":
        assert day["input_tokens"] is day["cost_eur"] is day["model_attempts"] is None
        assert snapshot["symbiotic_metrics"]["zero_token_autonomy_ratio"] is None
    if not ok:
        with pytest.raises(ValueError):
            ledger.record_owner_acceptance(note="Te vroeg", now=end)


def test_room_activity_needs_one_exact_active_binding(tmp_path):
    from eva.application.household_usage import room_member

    p = tmp_path / "household.json"
    uid = "00000000-0000-0000-0000-000000000123"
    member = dict(principal_id=uid, member_id="family-test", display_name="Test", role="gezin", status="active")
    for entries in ([], [dict(member, status="paused")], [dict(member, role="gast")], [member, member], [member]):
        p.write_text(json.dumps({"contract": "EvaHouseholdHeadState/v1", "members": entries}))
        expected = "household-shared" if entries == [member] else None
        assert room_member(p, uid, "voice:room:" + uid) == expected
        assert room_member(p, "household-member:family-test", "household:member:family-test") == expected
        assert room_member(p, "household-member:test", "household:member:test") is None
        assert room_member(p, uid, "household:guest:1") is None
        assert room_member(p, "guest-room-visitor", "household:guest:1") is None


@pytest.mark.parametrize("reason", [
    "missing_channel", "wrong_day", "unknown_channel", "lost_activity", "bad_channel",
    "no_activity_yet", "idle_only", "rejected_only",
])
def test_incomplete_today_is_not_an_empty_day_after_a_full_week(tmp_path, reason):
    path = tmp_path / "ledger.json"
    ledger = HouseholdObservationLedger(state_file=path, release_id="sample", now=START)
    today = START + timedelta(days=7)
    for i in range(7):
        ledger.record_turn(principal_id="owner", channel="telegram", used_model=False,
                           elapsed_ms=2, now=START + timedelta(days=i))
    if reason == "idle_only":
        ledger.record_zero_token_idle_tick(now=today)
    elif reason == "rejected_only":
        ledger.record_turn(principal_id="guest-room-visitor", channel="room", now=today)
    elif reason != "no_activity_yet":
        ledger.record_turn(principal_id="owner", channel="CANARY" if reason == "unknown_channel" else "room",
                           model_usage=USAGE, elapsed_ms=5, now=today)
        with ledger._locked_state(write=True, now=today) as state:
            bucket = state["daily_buckets"][today.date().isoformat()]
            if reason == "missing_channel":
                del bucket["channel_turns"]
            elif reason == "wrong_day":
                bucket["date"] = START.date().isoformat()
            elif reason == "lost_activity":
                for key in ("turns_jaap", "turns_lola", "turns_shared_household"):
                    bucket[key] = 0
                bucket["channel_turns"]["room"] = 0
            elif reason == "bad_channel":
                bucket["channel_turns"]["room"] = "1"
    reopened = HouseholdObservationLedger(state_file=path, release_id="sample", now=today)
    snap = reopened.snapshot(now=today)
    permitted = reason in {"no_activity_yet", "idle_only", "rejected_only"}
    assert snap["release_window"]["seven_day_gate_met"] is permitted
    assert snap["symbiotic_metrics"]["channel_turns"]["cockpit"] == 0
    assert "CANARY" not in path.read_text()
    if not permitted:
        assert snap["daily_measurements"][-1]["turns"] is None
        with pytest.raises(ValueError):
            reopened.record_owner_acceptance(note="Te vroeg", now=today)


@pytest.mark.parametrize("damage", ["string", "null", "list"])
def test_writing_later_cannot_certify_a_damaged_day(tmp_path, damage):
    path = tmp_path / "ledger.json"
    ledger = HouseholdObservationLedger(state_file=path, release_id="sample", now=START)
    today = START + timedelta(days=7)
    for i in range(8):
        ledger.record_turn(principal_id="owner", channel="room", used_model=False,
                           elapsed_ms=2, now=START + timedelta(days=i))
    with ledger._locked_state(write=True, now=today) as state:
        key = today.date().isoformat()
        if damage == "string":
            state["daily_buckets"][key]["channel_turns"]["room"] = "1"
        else:
            state["daily_buckets"][key] = [] if damage == "list" else None
    ledger.record_zero_token_idle_tick(now=today)
    if damage == "string":
        ledger.record_turn(principal_id="owner", channel="room", used_model=False, elapsed_ms=2, now=today)
    snap = HouseholdObservationLedger(state_file=path, release_id="sample", now=today).snapshot(now=today)
    assert not snap["release_window"]["seven_day_gate_met"]
    assert snap["daily_measurements"][-1]["turns"] is None
    assert snap["symbiotic_metrics"]["zero_token_idle_ticks"] == 1
