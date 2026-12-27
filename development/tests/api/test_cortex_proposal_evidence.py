from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from eva.adapters.api.dashboard_access import DashboardAccess
from eva.adapters.api.dashboard_cortex import _ensure_pulse_engine, install_dashboard_cortex
from eva.application.living_entity_pulse import LivingEntityPulseEngine


def test_empty_dashboard_does_not_invent_people_or_accept_unknown_proposals(monkeypatch):
    engine = LivingEntityPulseEngine()
    monkeypatch.setattr(LivingEntityPulseEngine, "_singleton", engine)
    recorded = []
    runtime = SimpleNamespace(_household_observation=SimpleNamespace(
        record_proactive_decision=lambda **data: recorded.append(data)))
    assert _ensure_pulse_engine(runtime) is engine
    before = engine.snapshot().to_payload()
    assert before["residents"] == [] and before["jarvis_staged_actions"] == []
    assert before["causal_graph"] is None and before["last_sleep_consolidation"] is None
    app = FastAPI()
    install_dashboard_cortex(app, access=DashboardAccess(None), runtime=runtime)
    response = TestClient(app).post("/internal/v1/dashboard/cortex/jarvis-action",
        json={"action_id": "jarvis-causal-unknown", "decision": "confirm"})
    assert response.status_code == 409 and not recorded
    summary = engine.run_sleep_consolidation()
    assert summary.causal_edges_discovered == summary.counterfactual_dreams_replayed == 0
    after = engine.snapshot().to_payload()
    assert after["jarvis_staged_actions"] == []
    assert after["causal_graph"]["total_events_recorded"] == 0
    assert after["last_sleep_consolidation"]["last_consolidated_at"] == summary.last_consolidated_at


def test_stale_provider_proposal_cannot_be_confirmed_after_counterevidence():
    from datetime import UTC, datetime, timedelta

    start = datetime(2026, 11, 1, 14, tzinfo=UTC)
    engine = LivingEntityPulseEngine(now=start)
    for day in range(8):
        at = start + timedelta(days=day)
        if day % 2:
            engine.record_causal_event("provider.http_503_unavailable", now=at)
        else:
            engine.record_causal_event("provider.http_429_rate_limit", now=at)
            engine.record_causal_event("provider.failover_recovered", now=at + timedelta(seconds=3))
    engine.run_sleep_consolidation(now=start + timedelta(days=8))
    proposal, = engine.snapshot().jarvis_staged_actions
    for day in range(8, 24):
        event = "provider.http_429_rate_limit" if day % 2 else "provider.failover_recovered"
        engine.record_causal_event(event, now=start + timedelta(days=day))
    result = engine.run_sleep_consolidation(now=start + timedelta(days=24))
    assert result.causal_edges_discovered == 0
    assert not engine.snapshot().jarvis_staged_actions
    assert engine.decide_jarvis_staged_action(proposal.action_id, decision="confirm") is None
