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


def test_native_deduplication_preserves_threshold_spelling_and_character_budget():
    from eva.application.task_runtime import engine

    assert engine().CONSOLIDATION_VERSION == 1
    words = [f"word{i}" for i in range(20)]
    first = " ".join(words)
    same = "\t".join(words[:17]).upper()
    distinct = " ".join(words[:16])
    assert engine().consolidation_strings([first, same, distinct], 16, None) == ([first, distinct], 1)
    assert engine().consolidation_strings(
        ["\x1c猫😀 ", "toolong", "é", "É"], 16, 6
    ) == (["猫😀", "é"], 2)


def test_native_memory_filters_finished_work_and_keeps_each_person_separate(tracker):
    from eva.application.task_runtime import engine
    from eva.operations.hermes_working_memory import normalize_person_key

    doc = {
        "environment_and_active_jobs": ["[X] oude taak", "(Klaar) project", "  open   werk", "Open werk"],
        "person_preferences": {"owner": ["Thee"], "eigenaar": ["THEE", "Water"],
                               "person:guest": ["Thee", "Koffie"], "guest": ["KOFFIE"]},
    }
    assert engine().consolidation_memory(doc, (12, 1200), (10, 900), normalize_person_key) == 5
    assert doc == {
        "environment_and_active_jobs": ["open werk"],
        "person_preferences": {"owner": ["Thee", "Water"], "person:guest": ["Thee", "Koffie"]},
    }


def test_native_knowledge_deduplication_keeps_original_signature_and_metadata(tracker):
    service, _, _ = tracker
    path = service.mp_dir / "knowledge-bank.json"
    first = {"title": " A B", "content": "Voorbeeld", "category": "Algemeen", "meta": "first"}
    second = {**first, "title": "A  B"}
    path.write_text(json.dumps({"items": {
        "1": first, "2": {**first, "title": "a b", "meta": "later"},
        "3": second, "4": {**first, "title": r"a\ssb"}, "bad": None,
    }}))
    assert service._consolidate_knowledge_bank() == 3
    assert json.loads(path.read_text()) == {"items": {"1": first, "3": second}}
    assert service._consolidate_knowledge_bank() == 0


def test_native_task_retention_has_inclusive_cutoff_and_preserves_only_status(tracker):
    service, _, _ = tracker
    cutoff = int((NIGHT - timedelta(hours=48)).timestamp() * 1000)
    path = service.mp_dir / "task-ledger.json"
    rows = [
        {"task_id": "expired", "status": "failed", "updated_epoch_ms": cutoff - 1},
        {"task_id": "edge", "status": "completed", "updated_epoch_ms": cutoff, "prompt": "not retained"},
        {"task_id": "active", "status": "running", "updated_epoch_ms": cutoff - 1},
        *({"task_id": f"job-{i}", "status": "running"} for i in range(50)),
    ]
    path.write_text(json.dumps({"tasks": rows}))
    assert service._consolidate_tasks(NIGHT) == len(rows) - 36
    saved = json.loads(path.read_text())["tasks"]
    assert [row["task_id"] for row in saved] == ["edge", "active", *(f"job-{i}" for i in range(34))]
    assert "prompt" not in saved[0]
    assert service._consolidate_tasks(NIGHT) == 0


def test_native_day_history_retains_last_fourteen_and_merges_same_day_counts():
    from eva.application.task_runtime import engine

    days = [{"date": f"2026-10-{day:02}", "consolidation_pruned": 1} for day in range(20, 0, -1)]
    entry = {"date": "2026-10-20", "consolidation_pruned": 3}
    kept = engine().consolidation_history(days + [days[1]], entry, True)
    assert len(kept) == 14 and kept[0]["date"] == "2026-10-07"
    assert kept[-2] == {"date": "2026-10-19", "day_healthy": False, "duplicate": True}
    assert kept[-1] is entry and entry["consolidation_pruned"] == 4


def test_unpaired_surrogates_do_not_erase_records_or_abort_other_nightly_work(tracker):
    service, ledger, _ = tracker
    files = {
        service.mp_dir / "owner-person-card.json": {"facts": ["one", "one", "\ud800"]},
        service.mp_dir / "knowledge-bank.json": {"items": {"1": {"title": "\udfff"}}},
        service.fase5b_file: {"daily_log": [{"date": "\ud800", "day_healthy": True}]},
    }
    for path, data in files.items():
        path.write_text(json.dumps(data))
    result = nightly(service, ledger, 0)
    assert result["consecutive_healthy_days"] == 0
    assert result["daily_log"][-1]["day_healthy"] is False
    assert all(path.read_text() == json.dumps(data) for path, data in files.items())
    # A legitimate escaped surrogate pair decodes to an ordinary emoji.
    owner = service.mp_dir / "owner-person-card.json"
    owner.write_text(json.dumps({"facts": ["😀", "😀"]}))
    assert service._consolidate_owner_person_card() == 1
    assert json.loads(owner.read_text()) == {"facts": ["😀"]}


@pytest.mark.parametrize("readable", [True, False])
def test_bad_ledger_never_completes_a_healthy_week(tracker, readable):
    service, ledger, _ = tracker
    for offset in range(6):
        assert nightly(service, ledger, offset)["consecutive_healthy_days"] == offset + 1
    path = service.mp_dir / "task-ledger.json"
    timestamp = int((NIGHT + timedelta(days=6, hours=-1)).timestamp() * 1000)
    raw = json.dumps({"tasks": [{"status": "failed", "updated_epoch_ms": timestamp}],
                      "other": "\ud800"}) if readable else "{"
    path.write_text(raw)
    result = nightly(service, ledger, 6)
    assert result["consecutive_healthy_days"] == 0
    assert result["ready_for_owner_signoff"] is False
    assert result["daily_log"][-1]["day_healthy"] is False
    if readable:
        assert result["daily_log"][-1]["failed_tasks_24h"] == 1
    assert path.read_text() == raw
