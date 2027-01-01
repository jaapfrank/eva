"""The production heartbeat, idle consumer and real disposable PG lane. No transport."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
import hashlib
import json
from types import SimpleNamespace
from typing import Literal
from unittest.mock import Mock

import pytest

from eva.adapters.postgres.conversation_journal import PostgresConversationJournal
from eva.adapters.postgres.memory_outbox import PostgresMemoryOutbox
from eva.adapters.postgres.people_memory_overview import PostgresOwnerMemorySources
from eva.adapters.postgres.sensory_events import PostgresSensoryEventStore
from eva.application.conversation import ConversationModelUsage, ConversationTurn, GroundedReply, IdentityProfile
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
from tests.postgres.test_recent_private_exchanges import seed as seed_source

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
    ids.policy = policy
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
def idle_lane(scope, monkeypatch, tmp_path):
    auth, old = scope
    control = auth.owner
    budget = PostgresDailyReflectionBudget(control._engine, tenant_id=old.tenant_id,
        installation_id=old.installation_id, resource_budget=replace(_budget(),
            tenant_id=old.tenant_id, installation_id=old.installation_id))
    monkeypatch.delenv("EVA_PRIVATE_FOLLOWUP_AFTER_UTC", raising=False)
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
    store = followups(auth, old, private_exchange_reader=private_followup.PrivateExchangeSource(lambda: runtime))
    settings = SimpleNamespace(
        background_tenant_id=old.tenant_id, background_installation_id=old.installation_id,
        background_principal_id=old.principal_id, background_work_enabled=True)
    state.run = private_followup.build_private_followup(
        tick=bundle.private_followup_tick, runtime=lambda: runtime, store=store, settings=settings,
        memory=memory, model=model, identity=IdentityProfile("Eva", "Fixture", ("Honest",), 80),
        budget=budget, clock=lambda: state.now)
    state.tick = bundle.service_task
    state.model, state.memory, state.runtime = model, memory, runtime
    state.store, state.auth, state.old, state.control = store, auth, old, control
    return state


@pytest.fixture
def lane(idle_lane):
    idle_lane.legacy = reviews(idle_lane.auth, idle_lane.old)
    assert idle_lane.legacy.schedule_context_review(now=NOW) == "scheduled"
    return idle_lane


@pytest.fixture
def opening(idle_lane, monkeypatch):
    state = idle_lane
    owner = state.control
    scope = dict(tenant_id=state.old.tenant_id, installation_id=state.old.installation_id)
    reader = PostgresOwnerMemorySources(owner._engine, **scope, owner=owner._owner,
        binding=owner._binding, authority_scope=owner._authority)
    state.runtime._owner_memory_sources = Mock(return_value=reader)
    state.model.supports_private_context_search = True
    state.old.policy["private_contact"] = {"enabled": True, "channel": "telegram",
        "owner_principal_id": state.old.principal_id}
    journal = PostgresConversationJournal(owner._engine, owner._scope)
    state.runtime._journal = lambda turn: journal
    state.case = SimpleNamespace(owner=owner._owner, binding=owner._binding, journal=journal,
        query=SimpleNamespace(**scope, recall_id=state.old.tenant_id),
        timeline=state.store._timeline, outbox=PostgresMemoryOutbox(owner._engine, **scope))
    monkeypatch.setenv("EVA_PRIVATE_FOLLOWUP_AFTER_UTC", "2026-08-26T05:00:00Z")
    return state


def seed(case, name, *, reply_mode: Literal["reply", "silent"] | None = "reply", reply_delay=0, **kwargs):
    doc = seed_source(case, name, **kwargs)
    if reply_mode is not None:
        turn = ConversationTurn(tenant_id=doc.tenant_id, installation_id=doc.installation_id,
            principal_id=doc.principal_id, conversation_id=doc.conversation_id, message_id=doc.source_ref,
            text=doc.content, occurred_at=doc.occurred_at, audience=doc.audience, project_id=doc.project_id)
        at = datetime.fromisoformat(doc.occurred_at) + timedelta(seconds=reply_delay)
        reply = GroundedReply(turn.conversation_id, turn.message_id, "Synthetic answer " + name + "!"*475,
            (), at.strftime("%Y-%m-%dT%H:%M:%SZ"), "test", response_mode=reply_mode)
        case.journal.commit_reply(turn, reply)
    return doc


def erase(state, doc):
    state.case.outbox.erase_content(
        principal_sha256=hashlib.sha256(str(state.case.owner).encode()).hexdigest(),
        document_id=doc.document_id, operation_sha256="ab"*32, erased_at=state.now)


def test_private_check_distinguishes_missing_empty_failure_and_recovery(opening, monkeypatch):
    state = opening

    def check():
        return private_followup.private_followup_check(state.store, now=state.now)

    assert state.run() == "idle" and check() is None
    state.tick()
    assert check() == {"state": "queued", "at": None}
    assert state.run() == "idle"
    measured = {"state": "no_source", "at": NOW.isoformat()}
    assert check() == measured
    state.now += timedelta(minutes=1)
    assert state.run() == "idle" and check() == measured
    state.now += timedelta(minutes=4)
    assert check() == measured
    state.now += timedelta(minutes=6)
    assert check() == {**measured, "state": "stale"}
    assert private_followup.private_followup_check(followups(state.auth, state.old)) is None

    def broken(now):
        assert check() == {"state": "checking", "at": state.now.isoformat()}
        raise RuntimeError("PrivateMarker")

    with monkeypatch.context() as patch:
        patch.setattr(state.store, "refresh_private_family", broken)
        state.tick()
        with pytest.raises(RuntimeError, match="PrivateMarker"):
            state.run()
    assert check() == {"state": "failed", "at": state.now.isoformat()}
    assert state.run() == "idle" and check() == {"state": "failed", "at": state.now.isoformat()}
    state.now += timedelta(minutes=1)
    seed(state.case, "eligible", seconds=1200)
    state.tick()
    assert state.run() == "silence" and check() == {"state": "silence", "at": state.now.isoformat()}
    state.model.evaluate_sensory_event.assert_called_once()


@pytest.mark.parametrize("source", ["day", "family"])
def test_failed_source_is_not_an_empty_check(opening, source):
    from eva.bootstrap.family_life import FamilyMoments

    if source == "day":
        opening.runtime._owner_memory_sources.side_effect = RuntimeError("PrivateMarker")
    else:
        opening.store._family_reader = FamilyMoments(opening.old.principal_id, lambda: opening.runtime,
            read=Mock(side_effect=RuntimeError("PrivateMarker")))
    opening.tick()
    assert opening.run() == "idle"
    assert private_followup.private_followup_check(opening.store, now=NOW) == {
        "state": "failed", "at": NOW.isoformat()}
    opening.model.evaluate_sensory_event.assert_not_called()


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
    assert private_followup.private_followup_check(lane.store, now=lane.now) == {
        "state": "waiting", "at": lane.now.isoformat()}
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
    # The outcome here is synthetic, including its original worker binding.
    lane.store._family_reader = SimpleNamespace(refresh=lambda now: None, bindings=lambda now: (),
        result_current=lambda ref, now: ref["spec_sha256"] == outcome["spec_sha256"])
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
    assert private_followup.private_followup_check(lane.store, now=lane.now) == {
        "state": "decision", "at": lane.now.isoformat()}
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
    assert private_followup.private_followup_check(lane.store, now=lane.now) == {
        "state": "blocked", "at": lane.now.isoformat()}
    lane.runtime._initiative_source_outcomes.assert_not_called()
    lane.memory.recall_for_presence.assert_not_called()
    lane.model.evaluate_sensory_event.assert_not_called()


def test_stale_result_between_schedule_and_dispatch_spends_no_model_call(lane):
    finish(lane.legacy)
    outcome = {**SOURCE[0], "work_outcome": {"state": "verified"},
               "reported_output": {"text": "Result", "output_sha256": "d" * 64}}
    lane.outcomes = (outcome,)
    # The outcome here is synthetic, including its original worker binding.
    lane.store._family_reader = SimpleNamespace(refresh=lambda now: None, bindings=lambda now: (),
        result_current=lambda ref, now: ref["spec_sha256"] == outcome["spec_sha256"])
    def remove_result(query):
        lane.outcomes = ()
        return object()
    lane.memory.recall_for_presence.side_effect = remove_result
    lane.now += timedelta(minutes=5)
    lane.tick()
    assert lane.run() == "silence"
    assert private_followup.private_followup_check(lane.store, now=lane.now) == {
        "state": "cancelled", "at": lane.now.isoformat()}
    assert lane.control.page(now=lane.now)["latest_review"]["state"] == "not_admitted"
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


def test_same_exchange_only_once_across_restarts(opening):
    state = opening
    seed(state.case, "preactivation", seconds=8*3600)
    doc = seed(state.case, "completed", seconds=1200)
    state.tick()
    assert state.run() == "silence"
    call = state.model.evaluate_sensory_event.call_args
    event = call.args[0]
    assert event.payload["review_cause"] == "recent_private_exchange"
    binding = event.payload["private_exchange_source"]
    assert binding["local_date"] == "2026-08-26" and len(binding["source_sha256"]) == 64
    assert set(binding) == {"local_date", "source_sha256"}
    assert call.kwargs["private_contact_allowed"] is True
    assert "private_context_search" not in call.kwargs and "initiative_history" not in call.kwargs
    state.memory.recall_for_presence.assert_not_called()
    source, = call.kwargs["private_day_context"]["sources"]
    assert source["text"] == doc.content
    assert source["reply_text"].startswith("Synthetic answer completed")
    assert len(source["reply_text"]) == 450 and source["reply_truncated"] is True
    assert source["reply_classification"] == "unconfirmed_model_output_not_delivery_proof"
    recorded = str(state.store._timeline.events("sensory:" + event.source_event_id))
    assert doc.content not in recorded and doc.document_id not in recorded
    assert "Synthetic answer" not in recorded and "reply_text" not in recorded
    assert "life_context" not in event.payload
    state.now += timedelta(hours=2)
    state.runtime._owner_memory_sources.reset_mock()
    restarted = followups(state.auth, state.old,
        private_exchange_reader=private_followup.PrivateExchangeSource(lambda: state.runtime))
    assert restarted.schedule_context_review(now=state.now) == "idle"
    state.tick()
    assert state.run() == "idle"
    state.model.evaluate_sensory_event.assert_called_once()
    state.now = NOW + timedelta(days=1)
    assert restarted.schedule_context_review(now=state.now) == "idle"
    seed(state.case, "tomorrow", seconds=1800-86400)
    state.tick()
    assert state.run() == "silence"
    assert state.model.evaluate_sensory_event.call_count == 2


@pytest.mark.parametrize("reason", ["disabled", "invalid", "at_activation", "young", "expired",
                                    "absent", "erased", "unverified", "project", "newer", "no_contact",
                                    "no_reply", "silent", "recent_reply", "reply_before_turn"])
def test_first_review_requires_a_current_authorized_exchange(opening, monkeypatch, reason):
    state = opening
    if reason == "disabled":
        monkeypatch.delenv("EVA_PRIVATE_FOLLOWUP_AFTER_UTC")
    if reason == "invalid":
        monkeypatch.setenv("EVA_PRIVATE_FOLLOWUP_AFTER_UTC", "not-a-timestamp")
    if reason == "at_activation":
        monkeypatch.setenv("EVA_PRIVATE_FOLLOWUP_AFTER_UTC", "2026-08-26T11:30:00Z")
    if reason == "no_contact":
        del state.old.policy["private_contact"]
    if reason != "absent":
        doc = seed(state.case, "source",
            reply_mode={"no_reply": None, "silent": "silent"}.get(reason, "reply"),
            reply_delay={"recent_reply": 601, "reply_before_turn": -1}.get(reason, 0),
            seconds={"young": 1199, "expired": 21601}.get(reason, 1800),
            project="project:other" if reason == "project" else None,
            ingress_changes={"text": None} if reason == "unverified" else {})
        if reason == "erased":
            erase(state, doc)
        if reason == "newer":
            seed(state.case, "ongoing", seconds=20)
    state.tick()
    assert state.run() == "idle"
    state.memory.recall_for_presence.assert_not_called()
    state.model.evaluate_sensory_event.assert_not_called()
    if reason in {"disabled", "invalid", "no_contact"}:
        state.runtime._owner_memory_sources.assert_not_called()


def test_first_exchange_erased_after_scheduling_is_cancelled(opening):
    doc = seed(opening.case, "completed", seconds=1800)
    assert opening.store.schedule_context_review(now=opening.now) == "scheduled"
    erase(opening, doc)
    opening.tick()
    assert opening.run() == "cancelled"
    opening.model.evaluate_sensory_event.assert_not_called()


def test_first_exchange_needs_existing_review_budget(opening, monkeypatch):
    seed(opening.case, "completed", seconds=1800)
    denied = Mock(return_value=SimpleNamespace(admitted=False))
    monkeypatch.setattr(private_followup, "admit_initiative_review", denied)
    opening.tick()
    assert opening.run() == "waiting_for_budget"
    denied.assert_called_once()
    opening.memory.recall_for_presence.assert_not_called()
    opening.model.evaluate_sensory_event.assert_not_called()


@pytest.mark.parametrize("reason", ["erased", "journal_erased", "replaced", "too_old", "disabled"])
def test_exchange_rechecked_immediately_before_private_delivery(opening, reason, monkeypatch):
    state = opening
    doc = seed(state.case, "completed", seconds=21600 if reason == "too_old" else 1800,
        content="Long new turn. " * 89 + "different ending")
    state.model.evaluate_sensory_event.return_value = FreeWillDecision(
        "respond", "Useful", 1, "test", expression="Synthetic suggestion")
    state.tick()
    assert state.run() == "respond"
    claim = state.store.claim_next_expression(now=state.now)
    assert claim is not None
    state.store.authorize_private_expression(claim, now=state.now)
    if reason == "erased":
        erase(state, doc)
    elif reason == "journal_erased":
        receipt = state.case.journal.erase_message_content(
            principal_id=doc.principal_id, message_id=doc.source_ref,
            operation_sha256="ba"*32, erased_at=state.now)
        assert receipt.redacted_event_count == 2
    elif reason == "replaced":
        # A newer exchange remains disqualifying even if the bounded
        # model-visible fragment happens to be identical.
        seed(state.case, "new", seconds=1200, content="Long new turn. " * 90)
    elif reason == "disabled":
        monkeypatch.delenv("EVA_PRIVATE_FOLLOWUP_AFTER_UTC")
    state.now += timedelta(seconds=1)
    with pytest.raises(ValueError, match="private expression source"):
        state.store.authorize_private_expression(claim, now=state.now)


def test_exchange_erased_by_model_return_records_usage_without_effect_or_retry(opening):
    state = opening
    doc = seed(state.case, "completed", seconds=1800)

    def simulate_return(*args, **kwargs):
        erase(state, doc)
        return FreeWillDecision("respond", "Useful", 1, "test", expression="Synthetic",
            usage=ConversationModelUsage.measured(
                model_attempts=1, tool_calls=0, input_tokens=100, output_tokens=10))

    state.model.evaluate_sensory_event.side_effect = simulate_return
    state.tick()
    assert state.run() == "failed"
    event = state.model.evaluate_sensory_event.call_args.args[0]
    thread = "sensory:" + event.source_event_id
    assert state.store._timeline.load(thread).phase == "will_decision_rejected"
    data = state.store._timeline.events(thread)[-1].payload["data"]
    assert data["effects_applied"] is False and data["automatic_retry"] is False
    assert data["usage"]["model_attempts"] == 1
    assert state.store.claim_next_expression(now=state.now) is None
    state.now += timedelta(hours=2)
    state.tick()
    assert state.run() == "idle"
    state.model.evaluate_sensory_event.assert_called_once()


def test_new_exchange_cannot_override_pending_attention_or_duplicate_its_context(opening):
    state = opening
    seed(state.case, "completed", seconds=1800)
    earlier = reviews(state.auth, state.old)
    before = NOW - timedelta(hours=2)
    assert earlier.schedule_context_review(now=before) == "scheduled"
    finish(earlier, before, choice=NextAttention(NOW + timedelta(minutes=5), "Planned"))
    state.tick()
    assert state.run() == "idle"
    state.now += timedelta(minutes=5)
    state.tick()
    assert state.run() == "silence"
    event = state.model.evaluate_sensory_event.call_args.args[0]
    assert "attention_origin" in event.payload and "private_exchange_source" not in event.payload
    state.now += timedelta(hours=2)
    state.tick()
    assert state.run() == "idle"
    state.model.evaluate_sensory_event.assert_called_once()


def test_first_exchange_local_day_crossing_utc_midnight(opening, monkeypatch):
    state = opening
    monkeypatch.setenv("EVA_PRIVATE_FOLLOWUP_AFTER_UTC", "2026-08-26T18:00:00Z")
    # At 00:30 UTC it is 10:30 in Brisbane. An exchange at 23:30 UTC is today.
    monkeypatch.setenv("EVA_TIMEZONE", "Australia/Brisbane")
    state.now = NOW.replace(hour=0, minute=30) + timedelta(days=1)
    seed(state.case, "today", seconds=45000-86400)
    state.tick()
    assert state.run() == "silence"
    event = state.model.evaluate_sensory_event.call_args.args[0]
    assert event.payload["private_exchange_source"]["local_date"] == "2026-08-27"

def test_new_exchange_after_silence_gets_a_new_opportunity(opening):
    state = opening
    seed(state.case, "early", seconds=1200)
    state.tick()
    assert state.run() == "silence"
    state.now += timedelta(hours=3)
    state.tick()
    assert state.run() == "idle"  # the same conversation cannot wake Eva again
    seed(state.case, "new", seconds=1200-3*3600)
    state.now += timedelta(minutes=2)
    state.tick()
    assert state.run() == "silence"
    assert state.model.evaluate_sensory_event.call_count == 2
    latest = state.model.evaluate_sensory_event.call_args.kwargs["private_day_context"]
    assert latest["sources"][0]["reply_text"].startswith("Synthetic answer new")
    state.now += timedelta(hours=3)
    seed(state.case, "evening", seconds=1200-6*3600)
    state.tick()
    assert state.run() == "silence"
    assert state.model.evaluate_sensory_event.call_count == 3


@pytest.mark.parametrize("stage", ["dispatch", "delivery", "revisit", "restart"])
def test_private_context_includes_the_correction_and_expires_with_each_source(opening, stage):
    from eva.adapters.model.private_conversation_followup import prepare_followup
    from eva.contracts.canonical_json import canonical_json_bytes

    state = opening
    wish = seed(state.case, "wish", seconds=7200, content="Ik wil een verhaal over een draak.")
    correction = seed(state.case, "correction", seconds=3600, conversation="voice:private",
                      content="Toch liever over een muis.")
    seed(state.case, "other", seconds=2600, principal="person:other", content="Andere bewoner")
    latest = seed(state.case, "limit", seconds=1800, content="Voor het slapengaan, dus hou het rustig.")
    assert state.store.schedule_context_review(now=NOW) == "scheduled"
    if stage == "dispatch":
        erase(state, correction)
        state.tick()
        assert state.run() == "cancelled"
        state.model.evaluate_sensory_event.assert_not_called()
        return
    if stage == "delivery":
        state.model.evaluate_sensory_event.return_value = FreeWillDecision(
            "respond", "Opening", 1, "test", expression="De muis dekte de maan toe met een wolkje.")
    if stage == "revisit":
        state.model.evaluate_sensory_event.return_value = FreeWillDecision(
            "silence", "Wait", 0, "test", next_attention=NextAttention(NOW + timedelta(minutes=5), "Later"))
    state.tick()
    assert state.run() == ("respond" if stage == "delivery" else "silence")
    call = state.model.evaluate_sensory_event.call_args
    ctx = call.kwargs["private_day_context"]
    assert len(canonical_json_bytes(ctx)) <= 4096
    body = {}
    prepare_followup(body, "Eva", "Huisgenoot", True, ctx)
    review = json.loads(body["input"][0]["content"])
    assert review["private_day_context"]["text"] == latest.content
    assert [row["text"] for row in review["earlier"]] == [correction.content, wish.content]
    assert "Andere bewoner" not in str(body) and "source_ref" not in str(body)
    ref = call.args[0].payload["private_exchange_source"]
    assert len(ref["earlier_sha256"]) == 2 and correction.content not in str(ref)
    if stage == "delivery":
        message = state.store.claim_next_expression(now=NOW)
        state.store.authorize_private_expression(message, now=NOW)
        erase(state, correction)
        with pytest.raises(ValueError):
            state.store.authorize_private_expression(message, now=NOW)
        return
    erase(state, correction)
    restarted = followups(state.auth, state.old,
        private_exchange_reader=private_followup.PrivateExchangeSource(lambda: state.runtime))
    assert restarted.schedule_context_review(now=NOW + timedelta(minutes=10)) == "idle"
    state.model.evaluate_sensory_event.assert_called_once()


@pytest.mark.parametrize("barrier", ["truncated", "dismissed", "unanswered", "late_reply"])
def test_private_context_cannot_skip_a_missing_or_partial_correction(opening, barrier):
    state = opening
    seed(state.case, "past", seconds=7200)
    seed(state.case, "correction", seconds=3600,
         content={"truncated": "Lang. " * 120, "dismissed": "Hoeft niet meer."}.get(barrier, "Ik denk nog na."),
         reply_mode=None if barrier == "unanswered" else "reply", reply_delay=1900 if barrier == "late_reply" else 0)
    doc = seed(state.case, "latest", seconds=1800)
    state.tick()
    assert state.run() == "silence"
    call = state.model.evaluate_sensory_event.call_args
    source, = call.kwargs["private_day_context"]["sources"]
    assert source["text"] == doc.content
    assert "earlier_sha256" not in call.args[0].payload["private_exchange_source"]


def test_many_delivered_messages_on_one_day_are_chosen_by_eva(opening):
    state = opening
    for i in range(6):
        state.now = NOW + timedelta(minutes=26*i)
        seed(state.case, f"source-{i}", seconds=1200-26*60*i)
        state.model.evaluate_sensory_event.return_value = FreeWillDecision(
            "respond", "Useful", 1, "test", expression=f"New thought {i}")
        state.tick()
        assert state.run() == "respond"
        claim = state.store.claim_next_expression(now=state.now)
        assert claim is not None and claim.text == f"New thought {i}"
        state.store.authorize_private_expression(claim, now=state.now)
        state.store.acknowledge_expression(claim, channel="telegram",
            provider_message_id=f"telegram:fixture:{i}", now=state.now)
        state.now += timedelta(minutes=2)
        state.tick()
        assert state.run() == "idle"
        assert state.store.claim_next_expression(now=state.now) is None
    assert state.model.evaluate_sensory_event.call_count == 6


@pytest.mark.parametrize("change", ["due", "erased", "newer", "revoked"])
def test_chosen_return_is_scoped_to_the_same_exchange(opening, change):
    state = opening
    doc = seed(state.case, "waiting", seconds=1800)
    state.model.evaluate_sensory_event.return_value = FreeWillDecision(
        "silence", "Wait", 0, "test", next_attention=NextAttention(NOW + timedelta(minutes=12), "Later"))
    state.tick()
    assert state.run() == "silence"
    state.now += timedelta(minutes=10)
    state.tick()
    assert state.run() == "idle"
    if change == "erased":
        erase(state, doc)
    elif change == "newer":
        seed(state.case, "new", seconds=-300)
    elif change == "revoked":
        state.auth.revoke()
    state.now += timedelta(minutes=2)
    state.tick()
    if change != "due":
        assert state.run() == "idle"
        state.model.evaluate_sensory_event.assert_called_once()
        return
    state.model.evaluate_sensory_event.return_value = FreeWillDecision(
        "respond", "Now", 1, "test", expression="How did it go?")
    assert state.run() == "respond"
    call = state.model.evaluate_sensory_event.call_args
    assert call.args[0].payload["exchange_revisit"] is True
    assert "attention_origin" not in call.args[0].payload
    assert call.kwargs["private_day_context"]["sources"][0]["text"] == doc.content
    assert state.store.claim_next_expression(now=state.now).text == "How did it go?"
    state.memory.recall_for_presence.assert_not_called()


def test_later_general_attention_does_not_consume_a_private_return(opening):
    state = opening
    general = reviews(state.auth, state.old)
    before = NOW - timedelta(hours=2)
    assert general.schedule_context_review(now=before) == "scheduled"
    finish(general, before, choice=NextAttention(NOW + timedelta(minutes=25), "General"))
    seed(state.case, "meeting", seconds=1200)
    state.model.evaluate_sensory_event.return_value = FreeWillDecision(
        "silence", "Later", 0, "test", next_attention=NextAttention(NOW + timedelta(minutes=40), "Later"))
    state.tick()
    assert state.run() == "silence"
    first = state.model.evaluate_sensory_event.call_args.args[0]
    assert "private_exchange_source" in first.payload and "pending_attention" not in first.payload
    state.model.evaluate_sensory_event.return_value = FreeWillDecision("silence", "Quiet", 0, "test")
    state.now = NOW + timedelta(minutes=25)
    state.tick()
    assert state.run() == "silence"
    assert "attention_origin" in state.model.evaluate_sensory_event.call_args.args[0].payload
    state.now = NOW + timedelta(minutes=40)
    state.tick()
    assert state.run() == "silence"
    final = state.model.evaluate_sensory_event.call_args.args[0]
    assert final.payload["exchange_revisit"] is True
    assert final.payload["private_exchange_source"] == first.payload["private_exchange_source"]
    state.now += timedelta(minutes=2)
    state.tick()
    assert state.run() == "idle"
    assert state.model.evaluate_sensory_event.call_count == 3


def fixture_family(state):
    from eva.bootstrap.family_life import FamilyMoments
    from eva.contracts.canonical_json import canonical_sha256
    state.topic = "Practice"
    state.enabled = True
    state.reads = 0

    def observe(runtime, owner, now):
        state.reads += 1
        if not state.enabled:
            return ()
        return (({"episode": canonical_sha256(state.topic), "answers": getattr(state, "answers", []),
                  "topic_binding": canonical_sha256("binding"), "facts": canonical_sha256("facts"),
                  **({"response": "explicit", "deferred": True} if getattr(state, "deferred", False) else {}),
                  "until": "2026-08-26T13:00:00Z"}, {
            "contract": "EvaPrivateDayContext/v1", "available": True, "sources": [],
            "as_of": now.strftime("%Y-%m-%dT%H:%M:%SZ"), "is_execution_permission": False,
            "family_moment": {"kind": "study", "facts": {"plan": state.topic}}}),)

    state.store._family_reader = FamilyMoments(state.old.principal_id, lambda: state.runtime, read=observe)


@pytest.mark.parametrize("change", ["deliver", "corrected", "disabled", "revoked", "during", "restart"])
def test_family_moment_without_chat_rechecks_before_delivery(opening, change):
    state = opening
    fixture_family(state)
    state.model.evaluate_sensory_event.return_value = FreeWillDecision(
        "respond", "Useful", 1, "test", expression="Private note")
    state.tick()
    assert state.run() == "respond"
    call = state.model.evaluate_sensory_event.call_args
    event = call.args[0]
    assert event.payload["review_cause"] == "private_family_moment"
    assert "private_exchange_source" not in event.payload and "Practice" not in str(event.payload)
    assert call.kwargs["private_day_context"]["family_moment"]["kind"] == "study"
    assert call.kwargs["private_contact_allowed"] is True
    assert "private_context_search" not in call.kwargs
    state.memory.recall_for_presence.assert_not_called()
    if change == "restart":
        state.store._family_reader._snapshot = None
    claim = state.store.claim_next_expression(now=NOW)
    assert claim is not None
    if change == "during":
        observe = state.store._family_reader._read
        def revoke(runtime, owner, now):
            state.auth.revoke()
            return observe(runtime, owner, now)
        state.store._family_reader._read = revoke
    if change == "corrected":
        state.topic = "corrected"
    if change == "disabled":
        state.enabled = False
    if change == "revoked":
        state.auth.revoke()
    if change not in ("deliver", "restart"):
        with pytest.raises((ValueError, initiative_execution.InitiativeMandateDenied)):
            state.store.authorize_private_expression(claim, now=NOW)
        return
    state.store.authorize_private_expression(claim, now=NOW)
    state.store.acknowledge_expression(claim, channel="telegram",
        provider_message_id="telegram:fixture:1", now=NOW)
    assert state.store.delivered_contact("another", now=NOW) is None
    assert state.store.delivered_contact(state.old.principal_id, now=NOW)[:2] == (NOW, "Private note")
    state.now = NOW + timedelta(hours=2)
    state.tick()
    assert state.run() == "idle"
    restarted = followups(state.auth, state.old,
        private_exchange_reader=private_followup.PrivateExchangeSource(lambda: state.runtime),
        private_family_reader=state.store._family_reader)
    assert restarted.schedule_context_review(now=state.now) == "idle"
    state.model.evaluate_sensory_event.assert_called_once()


@pytest.mark.parametrize("reason", ["guest", "quiet", "foreground", "no_contact", "blocked", "no_change"])
def test_family_source_requires_contact_and_idle_authority(opening, reason):
    state = opening
    fixture_family(state)
    if reason == "guest":
        state.guest = True
    elif reason == "quiet":
        state.now = NOW.replace(hour=21)
    elif reason == "foreground":
        state.runtime._cold_path.foreground_active = True
    elif reason == "no_contact":
        del state.old.policy["private_contact"]
    elif reason == "blocked":
        state.model.autonomous_admission_blocker.return_value = "unverified_model_cost"
    elif reason == "no_change":
        state.enabled = False
    state.tick()
    assert state.run() == "idle"
    assert state.reads == int(reason == "no_change")
    state.model.evaluate_sensory_event.assert_not_called()


def test_family_review_cannot_consume_a_recent_exchange(opening):
    state = opening
    fixture_family(state)
    seed(state.case, "conversation", seconds=300)
    state.tick()
    assert state.run() == "silence"
    assert state.model.evaluate_sensory_event.call_args.args[0].payload["review_cause"] == "private_family_moment"
    state.now += timedelta(minutes=21)
    state.tick()
    assert state.run() == "silence"
    assert state.model.evaluate_sensory_event.call_args.args[0].payload["review_cause"] == "recent_private_exchange"


def test_family_same_opening_does_not_repeat(opening):
    state = opening
    fixture_family(state)
    state.tick()
    assert state.run() == "silence"
    state.now += timedelta(days=1)
    state.tick()
    assert state.run() == "idle"
    state.model.evaluate_sensory_event.assert_called_once()


@pytest.mark.parametrize("change", ["due", "answers", "revoked", "closed", "guest", "loop"])
def test_family_return_uses_evidence_and_never_grants_new_work(opening, change):
    state = opening
    fixture_family(state)
    state.model.evaluate_sensory_event.return_value = FreeWillDecision(
        "silence", "Wait", 0, "test", next_attention=NextAttention(NOW + timedelta(minutes=12), "Later"))
    state.tick()
    assert state.run() == "silence"
    state.now += timedelta(minutes=10)
    state.tick()
    assert state.run() == "idle"
    state.store._family_reader._snapshot = None
    state.now += timedelta(minutes=2)
    if change == "answers":
        state.answers = ["changed"]
    if change == "revoked":
        state.auth.revoke()
    if change == "closed":
        state.now = NOW + timedelta(hours=1)
    if change == "guest":
        state.guest = True
    state.tick()
    if change not in ("due", "loop"):
        assert state.run() == "idle"
        state.model.evaluate_sensory_event.assert_called_once()
        return
    if change == "due":
        state.model.evaluate_sensory_event.return_value = FreeWillDecision(
            "respond", "Useful", 1, "test", expression="Private note")
        assert state.run() == "respond"
        assert state.store.claim_next_expression(now=state.now).text == "Private note"
    else:
        state.model.evaluate_sensory_event.return_value = FreeWillDecision(
            "silence", "Wait", 0, "test", next_attention=NextAttention(state.now + timedelta(minutes=5), "Later"))
        assert state.run() == "silence"
        state.now += timedelta(minutes=6)
        state.tick()
        assert state.run() == "idle"
    call = state.model.evaluate_sensory_event.call_args
    event = call.args[0]
    assert event.payload["exchange_revisit"] is True and "attention_origin" not in event.payload
    assert "private_context_search" not in call.kwargs
    state.memory.recall_for_presence.assert_not_called()


@pytest.mark.parametrize("stage", ["admission", "model"])
def test_removed_family_context_is_rechecked_before_and_after_thinking(opening, monkeypatch, stage):
    state = opening
    fixture_family(state)
    if stage == "admission":
        admit = private_followup.admit_initiative_review

        def remove(*args, **kwargs):
            result = admit(*args, **kwargs)
            state.enabled = False
            return result
        monkeypatch.setattr(private_followup, "admit_initiative_review", remove)
    else:
        def change(*args, **kwargs):
            state.enabled = False
            return FreeWillDecision("respond", "Useful", 1, "test", expression="Private note")
        state.model.evaluate_sensory_event.side_effect = change
    state.tick()
    assert state.run() == ("cancelled" if stage == "admission" else "failed")
    assert state.model.evaluate_sensory_event.call_count == int(stage == "model")
    assert state.store.claim_next_expression(now=NOW) is None


def test_contact_control_requires_receipt_owner_scope_and_current_mandate(opening):
    from eva.application.conversation_reply import ConversationReplyContext
    from eva.application.telegram_ingress import TelegramInboundMessage
    from eva.adapters.postgres.telegram_ingress import PostgresTelegramIngressStore
    from eva.contracts.canonical_json import canonical_sha256
    state = opening
    fixture_family(state)
    state.model.evaluate_sensory_event.return_value = FreeWillDecision(
        "respond", "Useful", 1, "test", expression="Private note")
    state.tick()
    assert state.run() == "respond"
    claim = state.store.claim_next_expression(now=NOW)
    owner = state.old.principal_id
    target = canonical_sha256("binding")
    inbox = PostgresTelegramIngressStore(state.control._engine, tenant_id=state.old.tenant_id,
        installation_id=state.old.installation_id)

    def send(number, source, answer, principal=owner):
        quote = ConversationReplyContext("telegram:101:" + str(source), "Private note",
                                         "2026-08-26T12:00:00Z")
        message = TelegramInboundMessage(71000+number, "101", 500+number, 101,
            NOW+timedelta(seconds=number), answer, reply_context=quote)
        assert inbox.admit(message, principal_id=principal) is not None

    def responses(who=owner, alias="telegram:101", scopes=(target,)):
        return state.store.family_responses(who, alias, scopes, now=NOW+timedelta(minutes=1))

    send(1, 200, "Hoeft niet meer")
    assert not responses()
    state.store.authorize_private_expression(claim, now=NOW)
    state.store.acknowledge_expression(claim, channel="telegram",
        provider_message_id="telegram:101:201", now=NOW)
    send(2, 201, "Hoeft niet meer", "other")
    send(3, 201, "Later wil ik je wat vragen")
    assert not responses()
    send(4, 201, "Hoeft niet meer.")
    assert responses()[target][1] == "dismiss"
    assert not responses(who="other") and not responses(alias="telegram:102") and not responses(scopes=("different",))
    send(5, 201, "Begin hier niet meer over!")
    send(6, 201, "Nu niet")
    assert responses()[target][1] == "mute"
    send(7, 201, "Je mag hier weer over beginnen")
    assert responses()[target][1] == "resume"
    send(8, 201, "Liever later")
    assert responses()[target][1] == "later"
    state.auth.revoke()
    assert not responses()


def test_direct_later_keeps_time_across_chat_without_reusing_old_text_or_looping(opening):
    state = opening
    fixture_family(state)
    state.deferred = True
    state.model.evaluate_sensory_event.return_value = FreeWillDecision(
        "silence", "Wait", 0, "test", next_attention=NextAttention(NOW + timedelta(minutes=12), "Later"))
    state.tick()
    assert state.run() == "silence"
    state.answers = ["newer conversation"]
    state.now += timedelta(minutes=12)
    state.model.evaluate_sensory_event.return_value = FreeWillDecision("silence", "Done", 0, "test")
    state.tick()
    assert state.run() == "silence"
    payload = state.model.evaluate_sensory_event.call_args.args[0].payload
    assert payload["exchange_revisit"] is True
    assert payload["private_family_source"]["answers"] == state.answers
    state.answers = ["another conversation"]
    state.now += timedelta(minutes=10)
    state.tick()
    assert state.run() == "idle"
    assert state.model.evaluate_sensory_event.call_count == 2
