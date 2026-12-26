"""Private dashboard observations must never stand in for activity or successful work."""
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from eva.adapters.api.dashboard_access import DashboardAccess
from eva.adapters.api.dashboard_cortex import install_dashboard_cortex
from eva.application.living_entity_pulse import LivingEntityPulseEngine

BASE = "/internal/v1/dashboard/cortex/"


@pytest.fixture
def cockpit(tmp_path, monkeypatch):
    monkeypatch.setenv("EVA_MODEL_PROVIDER_DIRECTORY", str(tmp_path / "work" / "model-providers"))
    runtime = SimpleNamespace(_living_pulse_engine=LivingEntityPulseEngine())
    app = FastAPI()
    install_dashboard_cortex(app, access=DashboardAccess(), runtime=runtime)
    with TestClient(app) as client:
        yield client, runtime


def test_analysis_distinguishes_unmeasured_zero_and_measured_then_restart(cockpit):
    client, runtime = cockpit
    initial = client.get(BASE + "state")
    assert initial.status_code == 200 and initial.headers["cache-control"] == "no-store"
    state = initial.json()
    assert state["household_head"]["members"] == []
    assert state["architecture"]["runtime_ready"] is None
    assert state["architecture"]["database"] == state["architecture"]["memory_projection"] == "unknown"
    assert state["pulse"]["analyzed_signals"] is None
    assert state["pulse"]["last_sleep_consolidation"] is None
    runtime.health = lambda: SimpleNamespace(ready=False, database="unavailable", memory_projection="ready")
    zero = client.post(BASE + "sleep-consolidate", json={}).json()
    assert zero["architecture"]["runtime_ready"] is False
    assert zero["pulse"]["analyzed_signals"] == 0
    assert zero["pulse"]["last_sleep_consolidation"]["last_consolidated_at"]
    engine = runtime._living_pulse_engine
    engine.record_causal_event("provider.failed")
    engine.record_resident_signal(principal_id="private-person", context_hypothesis="sensitive")
    stable = client.get(BASE + "state").json()["pulse"]
    assert stable["last_sleep_consolidation"] == zero["pulse"]["last_sleep_consolidation"]
    assert stable["analyzed_signals"] == 0
    runtime.health = lambda: SimpleNamespace(ready=True, database="ready", memory_projection="ready")
    measured = client.post(BASE + "sleep-consolidate", json={}).json()
    assert measured["architecture"]["runtime_ready"] is True
    assert measured["pulse"]["analyzed_signals"] == 1
    assert measured["pulse"]["last_sleep_consolidation"]["cycles_completed"] == 2
    for private in ("sensitive", "private-person", "inner_monologue", "planned_intent", "mood", "drives"):
        assert private not in str(measured["pulse"])
    runtime._living_pulse_engine = LivingEntityPulseEngine()
    assert client.get(BASE + "state").json()["pulse"]["analyzed_signals"] is None


def test_guest_at_entry_or_before_delivery_blocks_private_details(cockpit, monkeypatch):
    client, runtime = cockpit
    guest = [True]
    monkeypatch.setattr("eva.bootstrap.private_followup.guest_present", lambda: guest[0])
    assert client.post(BASE + "sleep-consolidate", json={}).status_code == 403
    assert runtime._living_pulse_engine.snapshot().last_analysis is None
    guest[0] = False

    def change():
        guest[0] = True
        return SimpleNamespace(ready=True, database="private-marker", memory_projection="ready")

    runtime.health = change
    result = client.get(BASE + "state")
    assert guest[0] and result.status_code == 403
    assert "private-marker" not in result.text and result.headers["cache-control"] == "no-store"


def test_overview_never_downloads_private_settings_and_shield_blocks_both_views(cockpit):
    from eva.application.holostage import HoloStageManager
    from eva.data_paths import core_model_provider_dir

    client, runtime = cockpit
    engine = runtime._living_pulse_engine
    assert client.get(BASE + "analysis").json() == {"analyzed_at": None, "analyzed_signals": None}
    assert "holostage" not in client.get(BASE + "state").json()
    engine.record_causal_event("provider.failed")
    summary = engine.run_sleep_consolidation()
    data = client.get(BASE + "analysis")
    assert data.headers["cache-control"] == "no-store"
    assert data.json() == {"analyzed_at": summary.last_consolidated_at, "analyzed_signals": 1}
    shield = HoloStageManager(core_model_provider_dir()).biometrics
    shield.set_manual_privacy_shield(True)
    try:
        for path in ("analysis", "state"):
            assert client.get(BASE + path).status_code == 403
    finally:
        shield.set_manual_privacy_shield(False)
