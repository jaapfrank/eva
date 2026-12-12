"""The production heartbeat, idle consumer and real disposable PG lane. No transport."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
import hashlib
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from eva.adapters.postgres.sensory_events import PostgresSensoryEventStore
from eva.application.conversation import IdentityProfile
from eva.application.free_will import FreeWillDecision, PersonalInitiativeProposal
from eva.application.resident_attention import NextAttention
from eva.bootstrap import eva_heartbeat_runtime as heartbeat, private_followup
from eva.adapters.connectors.home_assistant_events import HomeAssistantEventStream
from eva.adapters.postgres import initiative_execution
from eva.adapters.postgres.owner_initiatives import PostgresOwnerInitiatives
from eva.adapters.postgres.runtime_resource_usage import PostgresDailyReflectionBudget
from eva.application.sensory import SensoryEvent
from tests.postgres.test_delegated_work_store import _id, _seed_authority
from tests.postgres.test_runtime_resource_usage import _budget

NOW = datetime(2026, 8, 26, 12, 0, tzinfo=UTC)
SOURCE = ({"work_id": "work:eva-initiative:" + "a"*64, "spec_sha256": "b"*64,
           "result_sha256": "c"*64, "verified_reads": [{"status": "verified_original_read"}]},)


@pytest.fixture
def scope(postgres_engine, tmp_path, monkeypatch):
    label = "heartbeat-" + tmp_path.name
    authority, _, binding = _seed_authority(postgres_engine, label)
    owner = _id(label, "principal")
    ids = SimpleNamespace(tenant_id=label, installation_id="home", principal_id=str(owner))
    control = PostgresOwnerInitiatives(postgres_engine, tenant_id=label, installation_id="home",
        owner=owner, binding=binding, authority_scope=authority)
    policy = {"contract": "EvaCostlessInitiativeMandate/v1", "mandate_id": "followup-test",
        "owner_principal_id": str(owner), "tenant_scope": str(control._scope.tenant_id),
        "installation_scope": str(control._scope.installation_id), "enabled": True,
        "authorization_source": "test", "capabilities": []}
    monkeypatch.setattr(initiative_execution, "datetime", SimpleNamespace(now=lambda tz: NOW))
    auth = initiative_execution.PostgresInitiativeAuthority(control, lambda: json.dumps(policy))
    return auth, ids


def reviews(auth, old, **kw):
    return PostgresSensoryEventStore(
        auth.owner._engine, tenant_id=old.tenant_id, installation_id=old.installation_id,
        initiative_principal_id=old.principal_id, initiative_authorizer=auth.policy,
        context_reviews_only=True, **kw)


def finish(store, at=NOW, choice=None, proposal=None):
    pending = store.claim_next(now=at)
    assert pending is not None
    claim = store.mark_model_started(pending, now=at)
    assert claim is not None
    store.complete(claim, FreeWillDecision("silence", "Context", 0, "test",
        next_attention=choice, initiative=proposal), now=at)
    return claim


def signal(name, at, entity="sensor.alpha", new="1"):
    return SensoryEvent("home_assistant", "home-assistant:" + hashlib.sha256(name.encode()).hexdigest(),
        "state_changed", at, {"entity_id": entity, "old_state": "0", "new_state": new})


def followups(auth, old, **kw):
    return reviews(auth, old, private_followups_only=True, **kw)


def test_no_source_even_on_first_boot_or_profile_change(scope):
    auth, old = scope
    for i in range(3):
        at = NOW + timedelta(hours=i)
        store = followups(auth, old, private_review_profile=f"revision-{i}")
        assert store.schedule_context_review(now=at) == "idle"
        assert store.claim_next(now=at) is None


def test_only_the_watched_change_wakes_attention(scope):
    auth, old = scope
    originals = PostgresSensoryEventStore(auth.owner._engine, tenant_id=old.tenant_id,
        installation_id=old.installation_id, initiative_principal_id=old.principal_id)
    first = signal("original", NOW - timedelta(seconds=2))
    originals.retain(first)
    stream = HomeAssistantEventStream(base_url="http://synthetic.invalid", token="test",
                                     admitted_domains=("sensor",))
    legacy = reviews(auth, old, attention_source_resolver=stream.attention_source)
    assert legacy.schedule_context_review(now=NOW) == "scheduled"
    finish(legacy, choice=NextAttention(NOW + timedelta(hours=1), "Watch", first.source_event_id))
    store = followups(auth, old, attention_source_resolver=stream.attention_source)
    originals.retain(signal("other", NOW + timedelta(minutes=1), "sensor.beta"))
    due = NOW + timedelta(minutes=5)
    assert store.schedule_context_review(now=due) == "idle"
    originals.retain(signal("chosen", NOW + timedelta(minutes=2), new="2"))
    assert store.schedule_context_review(now=due) == "scheduled"
    assert "attention_source_change" in finish(store, due).event.payload
    assert store.schedule_context_review(now=due + timedelta(hours=2)) == "idle"


@pytest.fixture
def lane(scope, monkeypatch, tmp_path):
    auth, old = scope
    control = auth.owner
    budget = PostgresDailyReflectionBudget(control._engine, tenant_id=old.tenant_id,
        installation_id=old.installation_id, resource_budget=replace(_budget(),
            tenant_id=old.tenant_id, installation_id=old.installation_id))
    legacy = reviews(auth, old)
    assert legacy.schedule_context_review(now=NOW) == "scheduled"
    monkeypatch.setenv("EVA_TIMEZONE", "Europe/Amsterdam")
    monkeypatch.setenv("EVA_WILL_MIN_INTERVAL_SECONDS", "2700")
    monkeypatch.setenv("EVA_MODEL_PROVIDER_DIRECTORY", str(tmp_path / "work/model-providers"))
    monkeypatch.setattr(heartbeat, "_load_agentmail_reader_and_owner", lambda: (None, None))
    monkeypatch.setattr(heartbeat, "_build_house_hooks", lambda root: None)
    monkeypatch.setattr(heartbeat, "register_active_heartbeat", lambda hb: None)
    state = SimpleNamespace(now=NOW, outcomes=(), guest=False)
    monkeypatch.setattr(private_followup, "is_guest_mode_active", lambda *args: state.guest)
    bundle = heartbeat.build_eva_heartbeat_bundle(
        engine=None, tenant_id=None, installation_id=None, settings_dir=tmp_path,
        runtime_root=tmp_path, clock=lambda: state.now)
    runtime = SimpleNamespace(
        _cold_path=SimpleNamespace(foreground_active=False),
        _initiative_authority=lambda: auth,
        _initiative_source_outcomes=Mock(side_effect=lambda **kw: state.outcomes),
        _owner_memory_sources=lambda: SimpleNamespace(recent_private_exchanges=lambda **kw: ()),
    )
    model = SimpleNamespace(
        credential_status=Mock(return_value=SimpleNamespace(ready=True)),
        autonomous_admission_blocker=Mock(return_value=None),
        existing_subscription_autonomy=lambda **scope: True,
        evaluate_sensory_event=Mock(return_value=FreeWillDecision("silence", "No action", 0, "test")),
    )
    memory = SimpleNamespace(recall_for_presence=Mock(return_value=object()))
    store = followups(auth, old)
    settings = SimpleNamespace(
        background_tenant_id=old.tenant_id, background_installation_id=old.installation_id,
        background_principal_id=old.principal_id, background_work_enabled=True)
    state.run = private_followup.build_private_followup(
        tick=bundle.private_followup_tick, runtime=lambda: runtime, store=store, settings=settings,
        memory=memory, model=model, identity=IdentityProfile("Eva", "Fixture", ("Honest",), 80),
        budget=budget, clock=lambda: state.now)
    state.tick = bundle.service_task
    state.model, state.memory, state.runtime = model, memory, runtime
    state.store, state.auth, state.old, state.control, state.legacy = store, auth, old, control, legacy
    return state


def test_old_hourly_observation_retires_without_recall_or_model(lane):
    assert lane.run() == "idle"
    lane.tick()
    assert lane.run() == "cancelled"
    lane.now += timedelta(hours=2)
    lane.tick()
    assert lane.run() == "idle"
    lane.memory.recall_for_presence.assert_not_called()
    lane.model.evaluate_sensory_event.assert_not_called()


def test_due_attention_wakes_once_and_resumes_after_foreground(lane):
    due = NOW + timedelta(minutes=5)
    finish(lane.legacy, choice=NextAttention(due, "Revisit retained context"))
    lane.now = due
    assert lane.run() == "idle"
    lane.tick()
    lane.tick()
    lane.model.evaluate_sensory_event.assert_not_called()
    def interrupt(query):
        assert query.principal_id == lane.old.principal_id
        lane.runtime._cold_path.foreground_active = True
        return object()
    lane.memory.recall_for_presence.side_effect = interrupt
    assert lane.run() == "deferred"
    lane.model.evaluate_sensory_event.assert_not_called()
    lane.runtime._cold_path.foreground_active = False
    lane.memory.recall_for_presence.side_effect = None
    assert lane.run() == "idle"
    lane.now += timedelta(minutes=1)
    lane.tick()
    assert lane.run() == "silence"
    event = lane.model.evaluate_sensory_event.call_args.args[0]
    assert event.source == "initiative-review" and "attention_origin" in event.payload
    lane.now += timedelta(hours=1)
    lane.tick()
    assert lane.run() == "idle"
    lane.model.evaluate_sensory_event.assert_called_once()


def test_only_new_success_and_owner_feedback_beyond_interval(lane):
    previous = finish(lane.legacy, proposal=PersonalInitiativeProposal(
        "An old project", "Test", "An old step"))
    old_intent = lane.store._timeline.events(previous.thread_id)[-1].payload["data"]["initiative"]["intent_id"]
    lane.control.stop(old_intent, now=NOW)
    outcome = {**SOURCE[0], "work_outcome": {"state": "ambiguous"},
               "reported_output": {"text": "Result", "output_sha256": "d" * 64}}
    lane.outcomes = (outcome,)
    lane.tick()
    assert lane.run() == "idle"
    outcome["work_outcome"] = {"state": "succeeded"}
    lane.now += timedelta(minutes=1)
    lane.tick()
    lane.model.evaluate_sensory_event.return_value = FreeWillDecision(
        "silence", "No authority", 0, "test", initiative=PersonalInitiativeProposal(
            "A project", "Test proposal", "Prepare"))
    assert lane.run() == "silence"
    event = lane.model.evaluate_sensory_event.call_args.args[0]
    assert event.payload["native_completion_source"]["result_sha256"] == outcome["result_sha256"]
    decision = lane.store._timeline.events("sensory:" + event.source_event_id)[-1].payload["data"]
    assert decision["initiative"]["status"] == "not_admitted"
    lane.control.feedback(old_intent, "New owner feedback", now=lane.now)
    lane.now += timedelta(minutes=44)
    lane.tick()
    assert lane.run() == "idle"
    lane.now += timedelta(minutes=1)
    lane.tick()
    assert lane.run() == "silence"
    assert lane.model.evaluate_sensory_event.call_args.args[0].payload["review_cause"] == "owner_feedback"
    lane.now += timedelta(hours=1)
    lane.tick()
    assert lane.run() == "idle"
    assert lane.model.evaluate_sensory_event.call_count == 2


@pytest.mark.parametrize("reason", ["quiet", "guest", "foreground", "credentials", "cost", "revoked"])
def test_blocked_before_retained_sources_or_provider(lane, reason, monkeypatch):
    finish(lane.legacy, choice=NextAttention(NOW + timedelta(minutes=5), "Later"))
    lane.now += timedelta(minutes=5)
    if reason == "quiet":
        lane.now = NOW.replace(hour=21)
        monkeypatch.setenv("EVA_WILL_MIN_INTERVAL_SECONDS", "0")
    elif reason == "guest":
        lane.guest = True
    elif reason == "foreground":
        lane.runtime._cold_path.foreground_active = True
    elif reason == "credentials":
        lane.model.credential_status.return_value.ready = False
    elif reason == "cost":
        lane.model.autonomous_admission_blocker.return_value = "unverified_model_cost"
    elif reason == "revoked":
        lane.auth.revoke()
    lane.tick()
    assert lane.run() == "idle"
    lane.runtime._initiative_source_outcomes.assert_not_called()
    lane.memory.recall_for_presence.assert_not_called()
    lane.model.evaluate_sensory_event.assert_not_called()


def test_stale_result_between_schedule_and_dispatch_spends_no_model_call(lane):
    finish(lane.legacy)
    outcome = {**SOURCE[0], "work_outcome": {"state": "verified"},
               "reported_output": {"text": "Result", "output_sha256": "d" * 64}}
    lane.outcomes = (outcome,)
    def remove_result(query):
        lane.outcomes = ()
        return object()
    lane.memory.recall_for_presence.side_effect = remove_result
    lane.now += timedelta(minutes=5)
    lane.tick()
    assert lane.run() == "silence"
    lane.model.evaluate_sensory_event.assert_not_called()


def test_no_admission_no_recall_no_model(lane, monkeypatch):
    finish(lane.legacy, choice=NextAttention(NOW + timedelta(minutes=5), "Later"))
    denied = Mock(return_value=SimpleNamespace(admitted=False))
    monkeypatch.setattr(private_followup, "admit_initiative_review", denied)
    lane.now += timedelta(minutes=5)
    lane.tick()
    assert lane.run() == "waiting_for_budget"
    denied.assert_called_once()
    lane.memory.recall_for_presence.assert_not_called()
    lane.model.evaluate_sensory_event.assert_not_called()
