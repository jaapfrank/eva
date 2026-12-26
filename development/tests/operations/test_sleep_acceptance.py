"""Synthetic release observations only. Never inspect a real household."""

from datetime import UTC, datetime, timedelta
import json
from pathlib import Path

import pytest

from eva.application.household_observation import HouseholdObservationLedger, observation_file
from eva.operations.sleep_time_consolidation import SleepTimeConsolidator

NIGHT = datetime(2026, 10, 23, 2, 20, tzinfo=UTC)
RELEASE = "rel-0123456789abcdef-0123456789abcdef"
NEXT = "rel-0123456789abcdef-fedcba9876543210"


@pytest.fixture
def tracker(tmp_path, monkeypatch):
    service = SleepTimeConsolidator(tmp_path)
    path = tmp_path / "existing" / "ledger-v1.json"
    monkeypatch.setenv("EVA_HOUSEHOLD_OBSERVATION_FILE", str(path))
    monkeypatch.setattr(service, "_probe_live_rust_edge_active", lambda: False)
    ledger = HouseholdObservationLedger(state_file=path, release_id=RELEASE, now=NIGHT - timedelta(days=2))
    return service, ledger, path


def nightly(service, ledger, offset, *, used=True, failed=False):
    night = NIGHT + timedelta(days=offset)
    at = night - timedelta(hours=12)
    if used:
        ledger.record_turn(principal_id="owner", channel="cockpit", used_model=False, elapsed_ms=2, now=at)
    else:
        ledger.record_zero_token_idle_tick(now=at)
    if failed:
        ledger.record_runtime_fault(now=at)
    return service.run_consolidation(now=night, manual=True)["fase5b_acceptance"]


@pytest.mark.parametrize("reason", ["missing_night", "idle", "fault", "changed_release"])
def test_streak_breaks_at_unproven_day(tracker, reason):
    service, ledger, path = tracker
    for offset in range(7):
        if offset == 3:
            if reason == "missing_night":
                ledger.record_turn(principal_id="owner", channel="cockpit", used_model=False, elapsed_ms=2, now=NIGHT + timedelta(days=2, hours=12))
                continue
            if reason == "changed_release":
                ledger = HouseholdObservationLedger(state_file=path, release_id=NEXT, now=NIGHT + timedelta(days=2))
        snap = nightly(service, ledger, offset, used=offset != 3 or reason != "idle",
                       failed=offset == 3 and reason == "fault")
    assert snap["consecutive_healthy_days"] == 3
    assert snap["ready_for_owner_signoff"] is False
    assert len(snap["daily_log"]) == (6 if reason == "missing_night" else 7)


def test_existing_history_is_retained_and_never_grants_readiness_by_itself(tracker):
    service, ledger, path = tracker
    for i in range(7):
        nightly(service, ledger, i)
    now = NIGHT + timedelta(days=6)

    def status():
        return service.status(now=now)["fase5b_acceptance"]

    assert status()["ready_for_owner_signoff"] is True
    assert service.status(now=now + timedelta(days=2))["fase5b_acceptance"]["ready_for_owner_signoff"] is False
    saved = service.fase5b_file.read_bytes()
    path.unlink()
    assert status()["consecutive_healthy_days"] == 0
    assert service.fase5b_file.read_bytes() == saved
    old = json.loads(saved)
    for row in old["daily_log"]:
        del row["release_id"]
    service.fase5b_file.write_text(json.dumps(old))
    HouseholdObservationLedger(state_file=path, release_id=NEXT, now=now)
    assert status()["ready_for_owner_signoff"] is False
    assert status()["daily_log"] == old["daily_log"]


def test_seven_nonconsecutive_nights_never_add_up_to_a_week(tracker):
    service, ledger, _ = tracker
    for i in range(7):
        snap = nightly(service, ledger, 2 * i)
        assert snap["consecutive_healthy_days"] == 1
        assert snap["ready_for_owner_signoff"] is False


def test_no_household_evidence_does_not_make_an_unused_night_green(tracker):
    service, ledger, path = tracker
    idle = nightly(service, ledger, 0, used=False)["daily_log"][-1]
    assert idle["usage_observed"] is False and idle["day_healthy"] is False
    path.unlink()
    snap = service.run_consolidation(now=NIGHT + timedelta(days=1), manual=True)["fase5b_acceptance"]
    assert snap["consecutive_healthy_days"] == 0
    assert snap["daily_log"][-1]["usage_observed"] is None
    assert snap["daily_log"][-1]["day_healthy"] is False
    assert not path.exists()

def test_native_installation_records_the_day_where_nightly_reads_it(tmp_path: Path, monkeypatch):
    from eva.bootstrap.eva_heartbeat_runtime import _resolve_runtime_root

    monkeypatch.delenv("EVA_DATA_DIR", raising=False)
    monkeypatch.delenv("EVA_HOUSEHOLD_OBSERVATION_FILE", raising=False)
    monkeypatch.setenv("EVA_LOCAL_RUNTIME_ROOT", str(tmp_path))
    path = observation_file(_resolve_runtime_root())
    assert path == tmp_path / "work/household-observation/ledger-v1.json"
    ledger = HouseholdObservationLedger(state_file=path, release_id=RELEASE, now=NIGHT - timedelta(days=2))
    service = SleepTimeConsolidator(tmp_path)
    monkeypatch.setattr(service, "_probe_live_rust_edge_active", lambda: False)
    assert nightly(service, ledger, 0)["consecutive_healthy_days"] == 1
    isolated = tmp_path / "isolated"
    monkeypatch.setenv("EVA_DATA_DIR", str(isolated))
    assert observation_file(tmp_path).is_relative_to(isolated)
    monkeypatch.setenv("EVA_HOUSEHOLD_OBSERVATION_FILE", str(path))
    assert observation_file(tmp_path) == path


def test_nightly_hook_waits_out_recent_turn_then_runs_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from eva.bootstrap.eva_heartbeat_runtime import _build_house_hooks
    from types import SimpleNamespace
    from eva.operations import appliance_mcp_gateway

    monkeypatch.setenv("EVA_TIMEZONE", "UTC")
    hub = SimpleNamespace(run_due_scheduled_automations=lambda **_kw: None)
    monkeypatch.setattr(appliance_mcp_gateway, "UniversalIntegrationHub", lambda _path: hub)
    service = SleepTimeConsolidator(tmp_path)
    start = NIGHT.replace(hour=3, minute=0)
    (service.mp_dir / "stage-last-active.txt").write_text((start - timedelta(minutes=5)).isoformat())
    runs: list[datetime] = []

    def record(_service: object, *, now: datetime, manual: bool) -> dict[str, bool]:
        assert not manual
        runs.append(now)
        return {"ran": True}

    monkeypatch.setattr(SleepTimeConsolidator, "run_consolidation", record)
    tick = _build_house_hooks(tmp_path)
    assert tick is not None
    for minutes in (0, 24, 25, 30, 90, 120):
        tick(start + timedelta(minutes=minutes))
    assert runs == [start + timedelta(minutes=25)]


def test_counts_scoped_card_evidence_without_legacy_plaintext(tracker):
    service, ledger, _ = tracker
    service.mp_dir.mkdir(parents=True, exist_ok=True)
    card = service.mp_dir / "owner-person-card.json"
    card.write_text(json.dumps({"contract": "EvaOwnerPersonCard/v2", "entries": [
        {"source_sha256": "a" * 64, "epistemic_status": "model_inference_unconfirmed"}]}))
    assert nightly(service, ledger, 0)["daily_log"][-1]["person_card_facts"] == 1
    assert "facts" not in json.loads(card.read_text())


def test_duplicate_earliest_night_breaks_streak_on_read_and_next_write(tracker):
    service, ledger, _ = tracker
    for i in range(7):
        nightly(service, ledger, i)
    snap = json.loads(service.fase5b_file.read_bytes())
    snap["daily_log"].insert(0, snap["daily_log"][0])
    service.fase5b_file.write_text(json.dumps(snap))
    current = service.status(now=NIGHT + timedelta(days=6))["fase5b_acceptance"]
    assert current["consecutive_healthy_days"] == 6 and not current["ready_for_owner_signoff"]
    assert nightly(service, ledger, 6)["consecutive_healthy_days"] == 6
