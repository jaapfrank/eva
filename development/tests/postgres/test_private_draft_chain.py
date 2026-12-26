"""An explicitly admitted private idea must end in the exact local, readable product."""
import asyncio
from dataclasses import replace
from datetime import timedelta
import json
from types import SimpleNamespace

import pytest

from eva.adapters.postgres.private_work_draft import draft_descriptor, draft_output
from eva.adapters.postgres.sensory_events import PostgresSensoryEventStore
from eva.adapters.projection.hindsight import HindsightMemoryEngine
from eva.application.conversation import (
    ConversationActionCall, ConversationModelResult, ConversationModelUsage, IdentityProfile,
)
from eva.application.free_will import FreeWillDecision, PersonalInitiativeProposal
from eva.application.private_capability_context import build_private_capability_context
from eva.bootstrap.delegated_digital_runner import DelegatedDigitalRunner, _recorded_action_slots
from eva.operations.delegated_work_worker import DelegatedWorkWorker
from tests.postgres.test_native_initiative_digital_work import NOW, admitted, costless_native, native_digital


def _setup(f, *, contact=True):
    old = f.claim
    f.control.stop(old.intent_id, now=NOW)
    f.profile = replace(f.profile, capability_ids=("save_private_draft", "save_work_progress"))
    f.service.digital_profile = f.profile
    f.policy.update(capabilities=[], private_contact={"enabled": contact, "channel": "telegram",
        "owner_principal_id": old.principal_id}, digital_work={
            "worker_profile_release_sha256": f.profile.release.worker_profile_release_sha256,
            "capability_ids": list(f.profile.capability_ids)})
    f.path.write_text(json.dumps(f.policy))
    f.auth.policy()
    f.jobs = []
    def context(policy, digest, now):
        tool = draft_descriptor()
        return build_private_capability_context(policy, digest, observed_at=now,
            descriptors={tool.name: {"description": tool.description, "parameters": tool.input_schema}})
    f.review = PostgresSensoryEventStore(f.control._engine, tenant_id=old.tenant_id,
        installation_id=old.installation_id, initiative_principal_id=old.principal_id,
        initiative_authorizer=f.auth.policy, context_reviews_only=True, private_followups_only=True,
        private_review_profile="draft-tests-v1", private_capability_context_reader=context,
        private_exchange_reader=SimpleNamespace(current=lambda now: None, local_date=lambda now: None),
        private_work_context_reader=lambda now: {"available": True, "as_of": now.isoformat(),
            "jobs": f.jobs, "source": "current_private_owner_work_store"})


def select_draft(f):
    _setup(f)
    assert f.review.schedule_context_review(now=NOW, exchanges_only=True) == "idle"
    assert f.review.schedule_context_review(now=NOW) == "scheduled"
    review = f.review.claim_next(now=NOW)
    assert review.event.payload["review_cause"] == "private_draft_opportunity"
    assert not f.review.cancel_superseded_attention(review, now=NOW)
    f.review.complete(review, FreeWillDecision("silence", "A useful plan", 0, "test",
        initiative=PersonalInitiativeProposal("A private plan", "An upcoming trip", "Prepare a packing list")), now=NOW)
    f.claim = f.interests.claim_next(tenant_id=f.claim.tenant_id, installation_id=f.claim.installation_id, now=NOW)
    assert f.claim and f.claim.execution_mode == "autonomous_task"
    assert f.review.schedule_context_review(now=NOW) == "idle"


def _finish_draft(f):
    _, work = admitted(f)
    assert f.review.schedule_context_review(now=NOW) == "idle"
    source = f.auth.bind_work(work.spec)[1]
    class Model:
        def generate(self, turn, identity, memory, recent_messages, **kwargs):
            assert turn == source
            guidance = " ".join(kwargs["self_context"])
            assert "save_private_draft" in guidance and "save_work_progress" in guidance
            assert "Claim geen externe actie" in guidance and "geen geheimen" in guidance
            assert "build_and_run_capability" not in guidance and "prepare_own_component_release" not in guidance
            prior = kwargs.get("completed_action")
            if prior is None:
                call = ConversationActionCall("save", "save_private_draft",
                    {"title": "Inpakken", "content": "Regenjas en een fles water."})
            else:
                assert draft_output(prior) == "# Privéconcept · Inpakken\n\nRegenjas en een fles water."
                call = None
            return ConversationModelResult(None if call else "Ignore the model paraphrase.", "controlled", call,
                usage=ConversationModelUsage.measured(input_tokens=20, output_tokens=8, tool_calls=int(call is not None)))
    runner = DelegatedDigitalRunner(f.store, f.profile, source_loader=lambda *_: pytest.fail("No owner ingress"),
        memory=SimpleNamespace(recall_for_presence=HindsightMemoryEngine._empty_presence),
        model=Model(), identity=IdentityProfile("Eva", "Helpful", ("Be honest",)),
        connector_tools=(), clock=lambda: NOW)
    worker = DelegatedWorkWorker(f.store, runner, worker_id="private-draft",
        release=f.profile.release, clock=lambda: NOW)
    assert asyncio.run(worker.run_once()) == "succeeded"
    artifact = f.control.artifact(f.claim.intent_id, now=NOW)
    assert artifact["content"] == "# Privéconcept · Inpakken\n\nRegenjas en een fles water."
    assert f.store.load(work.spec.work_id, **f.service._owner).result.output == artifact["content"]
    assert _recorded_action_slots(f.store._engine, work.spec, source) == ((0, "save_private_draft", "save"),)
    return work


def test_from_idle_decision_through_worker_and_exact_artifact(native_digital):
    f = native_digital
    from eva.bootstrap.family_life import FamilyMoments
    select_draft(f)
    runtime = SimpleNamespace(_initiative_authority=lambda: f.auth)
    f.review._family_reader = FamilyMoments(str(f.control._owner), lambda: runtime, read=lambda *args: ())
    work = _finish_draft(f)
    assert f.review.schedule_context_review(now=NOW + timedelta(hours=2)) == "idle"
    # A completed concept can be discussed once. It must not issue itself unlimited work.
    from eva.adapters.postgres.initiative_source_outcomes import read_recent_source_outcomes
    from eva.application.free_will import ProactiveExpressionWorker
    outcomes = read_recent_source_outcomes(f.auth, now=NOW)
    assert len(outcomes) == 1
    assert f.review.schedule_context_review(now=NOW, source_outcomes=outcomes) == "scheduled"
    review = f.review.claim_next(now=NOW)
    assert review.event.payload["native_completion_source"]["work_id"] == work.spec.work_id
    f.review.complete(review, FreeWillDecision("respond", "Share a useful step", 1, "test",
        expression="Regenjas en water staan op je paklijst.",
        initiative=PersonalInitiativeProposal("Another plan", "No external source", "Create more work")), now=NOW)
    assert f.interests.claim_next(tenant_id=f.claim.tenant_id, installation_id=f.claim.installation_id,
                                  now=NOW) is None
    sent = []
    class Transport:
        def deliver(self, claim):
            sent.append(claim)
            return "telegram:42:1"
    delivery = ProactiveExpressionWorker(f.review, Transport(), channel="telegram", before_send=lambda claim: f.review.authorize_private_expression(claim, now=NOW))
    assert delivery.run_once(now=NOW) == "delivered"
    assert len(sent) == 1
    delivered = f.review.delivered_contact(f.claim.principal_id, now=NOW)
    assert delivered and delivered[2]["native_contact_destination"] == "telegram:42"
    assert delivered[2]["native_completion_source"]["work_id"] == work.spec.work_id
    assert f.review.schedule_context_review(now=NOW + timedelta(hours=2), source_outcomes=outcomes) == "idle"


def test_one_decision_per_source_and_no_revival_by_time(native_digital):
    f = native_digital
    _setup(f)
    f.jobs.append({"work_id": "work:test", "result_available": True, "stop_requested": False,
        "state": "verified", "recent_outcome": True, "spec_sha256": "1" * 64, "source_ingress_sha256": "2" * 64,
        "source_conversation_kind": "dashboard", "completed_at": NOW.isoformat()})
    assert f.review.schedule_context_review(now=NOW) == "scheduled"
    review = f.review.claim_next(now=NOW)
    assert review.event.payload["private_draft_source"]["completed_spec_sha256"] == "1" * 64
    f.review.complete(review, FreeWillDecision("silence", "No action", 0, "fixture"), now=NOW)
    assert f.review.schedule_context_review(now=NOW + timedelta(hours=2)) == "idle"
    item = f.jobs.pop()
    assert f.review.schedule_context_review(now=NOW + timedelta(hours=25)) == "idle"
    f.jobs.append({**item, "spec_sha256": "3" * 64, "completed_at": (NOW + timedelta(hours=26)).isoformat()})
    assert f.review.schedule_context_review(now=NOW + timedelta(hours=26)) == "scheduled"
    review = f.review.claim_next(now=NOW + timedelta(hours=26))
    f.jobs.clear()
    assert f.review.cancel_superseded_attention(review, now=NOW + timedelta(hours=26))


def test_unsaved_model_text_never_completes_the_parent(native_digital):
    from tests.postgres.test_native_initiative_digital_work import result, started
    f = native_digital
    select_draft(f)
    _, work = admitted(f)
    call = started(f, work)
    f.store.record_success(call, result(call, text="There is no draft"), now=NOW)
    assert f.auth.timeline.load(f.claim.thread_id).phase == "initiative_blocked"


def test_replacing_draft_authority_before_execution_cannot_widen_it(native_digital):
    from eva.adapters.postgres.initiative_execution import InitiativeMandateDenied
    from eva.contracts.canonical_json import canonical_sha256
    f = native_digital
    select_draft(f)
    _, digest = f.auth.policy()
    f.policy["digital_work"]["capability_ids"] = ["save_work_progress"]
    f.path.write_text(json.dumps(f.policy))
    f.auth.admit_revision(digest, canonical_sha256({k: v for k,v in f.policy.items() if k != "enabled"}))
    with pytest.raises(InitiativeMandateDenied):
        admitted(f)


def test_draft_mandate_cannot_mix_external_or_unrelated_work(native_digital):
    from eva.adapters.postgres.initiative_execution import InitiativeMandateDenied
    f = native_digital
    _setup(f)
    f.policy["digital_work"]["capability_ids"].append("write_programming_file")
    f.path.write_text(json.dumps(f.policy))
    with pytest.raises(InitiativeMandateDenied, match="isolated"):
        f.auth.policy()


def test_silent_work_survives_contact_cooldown_without_persisting_board_text(native_digital):
    from eva.bootstrap.family_life import FamilyMoments
    f = native_digital
    _setup(f)
    at = NOW + timedelta(minutes=10)
    moment = {"prepare": True, "facts": {"board": {"focus_items": [
        {"text": "Test trip", "updated": NOW.isoformat()}]}}}
    binding = {"scope": "x", "episode": "y", "project": False}
    family = FamilyMoments(str(f.control._owner), lambda: None,
        read=lambda *args: ((binding, {"family_moment": moment}),))
    f.review._family_reader = family
    family.refresh(NOW)
    assert f.review.schedule_context_review(now=NOW) == "scheduled"
    contact = f.review.claim_next(now=NOW)
    assert contact.event.payload["review_cause"] == "private_family_moment"
    f.review.complete(contact, FreeWillDecision("silence", "No contact", 0, "test"), now=NOW)
    family.refresh(at)
    assert f.review.schedule_context_review(now=at, exchanges_only=True) == "scheduled"
    review = f.review.claim_next(now=at)
    assert review.event.payload["review_cause"] == "private_draft_opportunity"
    assert "Test trip" not in repr(review.event.payload)
    context = f.review.draft_day_context(review, {"available": True, "sources": []}, now=at)
    assert context["current_preparation"]["item"]["text"] == "Test trip"
    assert not context["current_preparation"]["is_execution_permission"]
    moment["facts"]["board"]["focus_items"].clear()
    assert f.review.cancel_superseded_attention(review, now=at)
    assert f.review.schedule_context_review(now=at + timedelta(hours=2)) == "idle"


def test_private_storage_does_not_require_messaging_permission(native_digital):
    f = native_digital
    _setup(f, contact=False)
    assert not f.review.private_contact_allowed()
    assert f.review.schedule_context_review(now=NOW) == "scheduled"
    review = f.review.claim_next(now=NOW)
    assert review.event.payload["review_cause"] == "private_draft_opportunity"
    f.review.complete(review, FreeWillDecision("respond", "No delivery", 1, "test",
        expression="This must stay private."), now=NOW)
    assert f.review.claim_next_expression(now=NOW) is None


def test_owner_chat_choice_keeps_the_same_draft_permission(native_digital, monkeypatch):
    from eva.application.conversation import ConversationTurn
    from eva.adapters.postgres import initiative_adoption, initiative_execution
    from eva.adapters.postgres.conversation_actions import PostgresConversationActions
    from eva.adapters.postgres.conversation_journal import PostgresConversationJournal
    monkeypatch.setattr(initiative_adoption, "datetime", initiative_execution.datetime)
    f = native_digital
    _setup(f)
    owner = f.control
    alias = "telegram:12345"
    turn = ConversationTurn.private(owner._tenant_id, owner._installation_id, alias, alias, "request",
        "Pick your own goal", NOW.strftime("%Y-%m-%dT%H:%M:%SZ"))
    PostgresConversationJournal(owner._engine, owner._scope).admit(turn)
    actions = PostgresConversationActions(owner._engine,
        initiative_adopter=initiative_adoption.PostgresOwnerConversationInitiativeAdopter(
            lambda: f.auth, lambda turn: str(owner._owner)))
    call = ConversationActionCall("choose", "adopt_personal_interest", {
        "title": "Plan a quiet afternoon", "motivation": "Prepare something together",
        "next_exploration": "Make a private outline"})
    first = actions.execute(turn, call)
    assert first.output["intent_id"] == actions.execute(turn, call).output["intent_id"]
    f.claim = f.interests.claim_next(tenant_id=owner._tenant_id, installation_id=owner._installation_id, now=NOW)
    _, work = admitted(f)
    assert work.spec.origin.mandate_sha256 == f.auth.policy()[1]
    assert set(work.spec.grant.capability_ids) == {"save_work_progress", "save_private_draft"}


@pytest.mark.parametrize("change", ["unchanged", "cancelled", "rescheduled", "guest", "stopped", "unavailable",
                                     "later_stop", "later_valid", "before_model", "newer_item",
                                     "prior_work", "prior_removed"])
def test_check_original_plan_after_private_work_before_contact(native_digital, monkeypatch, change):
    from eva.adapters.postgres.initiative_source_outcomes import read_recent_source_outcomes
    from eva.application.free_will import ProactiveExpressionWorker
    from eva.application.resident_attention import NextAttention
    from eva.bootstrap.family_life import FamilyMoments

    f = native_digital
    _setup(f)
    earlier = NOW - timedelta(minutes=10)
    moment = {"prepare": True, "facts": {"board_dates": ["Monday"], "board": {"focus_items": [
        {"text": "Test trip", "updated": earlier.isoformat()}]}}}
    binding = {"scope": "x", "episode": "y", "project": False}
    runtime = SimpleNamespace(_initiative_authority=lambda: f.auth, _private_followup_store=f.review)
    guest = False
    monkeypatch.setattr("eva.bootstrap.private_followup.guest_present", lambda: guest)
    family = FamilyMoments(str(f.control._owner), lambda: runtime,
        read=lambda *args: ((binding, {"family_moment": moment}),))
    f.review._family_reader = family
    family.refresh(earlier)
    assert f.review.schedule_context_review(now=earlier) == "scheduled"
    contact = f.review.claim_next(now=earlier)
    assert contact.event.payload["review_cause"] == "private_family_moment"
    f.review.complete(contact, FreeWillDecision("silence", "No contact", 0, "test"), now=earlier)
    if change.startswith("prior_"):
        moment["facts"]["board"]["focus_items"].clear()
        f.jobs.append({"work_id": "work:test", "result_available": True, "stop_requested": False,
            "state": "verified", "recent_outcome": True, "spec_sha256": "1" * 64, "source_ingress_sha256": "2" * 64,
            "source_conversation_kind": "dashboard", "completed_at": earlier.isoformat()})
    family.refresh(NOW)
    assert f.review.schedule_context_review(now=NOW, exchanges_only=True) == "scheduled"
    review = f.review.claim_next(now=NOW)
    if change.startswith("prior_"):
        assert review.event.payload["private_draft_source"]["completed_spec_sha256"] == "1" * 64
    else:
        context = f.review.draft_day_context(review, {"available": True, "sources": []}, now=NOW)
        assert context["current_preparation"]["item"]["text"] == "Test trip"
    f.review.complete(review, FreeWillDecision("silence", "A useful plan", 0, "test",
        next_attention=NextAttention(NOW + timedelta(minutes=5), "Check the plan separately"),
        initiative=PersonalInitiativeProposal("A private plan", "An upcoming trip", "Prepare a packing list")), now=NOW)
    decision = f.review._timeline.events(review.thread_id)[-1].payload["data"]
    assert "next_attention" not in decision and decision["initiative"]["status"] == "adopted"
    f.claim = f.interests.claim_next(tenant_id=f.claim.tenant_id, installation_id=f.claim.installation_id, now=NOW)
    work = _finish_draft(f)
    outcomes = read_recent_source_outcomes(f.auth, now=NOW)
    assert f.review.schedule_context_review(now=NOW, source_outcomes=outcomes) == "scheduled"
    review = f.review.claim_next(now=NOW)
    assert review.event.payload["native_completion_source"]["work_id"] == work.spec.work_id
    when = NOW
    if change in ("later_stop", "later_valid", "before_model"):
        when += timedelta(minutes=10)
        f.review.complete(review, FreeWillDecision("silence", "Check later", 0, "test",
            next_attention=NextAttention(when, "Return to packing")), now=NOW)
        assert f.review.schedule_context_review(now=when) == "scheduled"
        review = f.review.claim_next(now=when)
        assert f.review.attention_source_binding(review)["work_id"] == work.spec.work_id
        if change == "before_model":
            moment["facts"]["board"]["focus_items"].clear()
            assert f.review.cancel_superseded_attention(review, now=when)
            assert f.review.claim_next_expression(now=when) is None
            return
    assert not f.review.cancel_superseded_attention(review, now=when)
    f.review.complete(review, FreeWillDecision("respond", "Share a useful step", 1, "test",
        expression="Regenjas en water staan op je paklijst."), now=when)
    if change == "cancelled":
        moment["facts"]["board"]["focus_items"].clear()
    elif change == "rescheduled":
        moment["facts"]["board_dates"] = ["Wednesday"]
    elif change == "guest":
        guest = True
    elif change == "newer_item":
        moment["facts"]["board"]["focus_items"].append({"text": "Other item", "updated": NOW.isoformat()})
    elif change == "prior_removed":
        f.jobs.clear()
    elif change in ("stopped", "later_stop"):
        def stoppable():
            return next(c for c in f.control.page(now=when)["cards"] if c["intent_id"] == f.claim.intent_id)["can_stop"]
        assert stoppable()
        assert f.control.stop(f.claim.intent_id, now=when)["followup_stopped"]
        assert f.control.stop(f.claim.intent_id, now=when)["followup_stopped"]
        assert not stoppable()
        assert f.control.artifact(f.claim.intent_id, now=when)["content"].endswith("een fles water.")
        assert sum(event.event_type == "PERSONAL_INITIATIVE_FOLLOWUP_STOPPED"
                   for event in f.auth.timeline.events(f.claim.thread_id)) == 1
    elif change == "unavailable":
        f.review._family_reader = None
    sent = []
    class Transport:
        def deliver(self, claim):
            sent.append(claim)
            return "telegram:42:1"

    delivery = ProactiveExpressionWorker(f.review, Transport(), channel="telegram",
        before_send=lambda claim: f.review.authorize_private_expression(claim, now=when))
    delivery.run_once(now=when)
    assert len(sent) == int(change in ("unchanged", "newer_item", "later_valid", "prior_work"))
    assert delivery.run_once(now=when) == "idle"
