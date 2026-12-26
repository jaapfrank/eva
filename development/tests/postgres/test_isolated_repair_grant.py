"""One host profile, two disjoint grants, selected by the retained initiative source."""
from dataclasses import replace
import json

import pytest

from eva.adapters.postgres import initiative_adoption, initiative_execution
from eva.adapters.postgres.conversation_actions import PostgresConversationActions
from eva.adapters.postgres.initiative_execution import InitiativeMandateDenied
from eva.application.conversation import ConversationActionCall
from tests.postgres.test_autonomous_self_repair import (
    NOW, costless_native, database, native_digital, postgres_engine, prepare,
)
from tests.postgres.test_native_initiative_digital_work import admitted, started


_DRAFT = ("save_private_draft", "save_work_progress")
_REPAIR = ("manage_own_runtime_repair", "write_programming_file", "use_programming_tool",
           "list_programming_tools", "save_work_progress")


@pytest.fixture
def isolated(native_digital):
    f, repair, turn, journal, observation = prepare(native_digital)
    f.profile = replace(f.profile, capability_ids=tuple(dict.fromkeys(_DRAFT + _REPAIR)))
    f.service.digital_profile = f.profile
    release = f.profile.release.worker_profile_release_sha256
    f.original_capabilities = f.policy["capabilities"]
    f.policy.update(capabilities=[], digital_work={
        "worker_profile_release_sha256": release, "capability_ids": list(_DRAFT)})
    f.policy["self_repair"]["digital_work"] = {
        "worker_profile_release_sha256": release, "capability_ids": list(_REPAIR)}
    f.path.write_text(json.dumps(f.policy))
    return f, repair, turn, journal, observation


def test_repair_claim_uses_only_bound_tools_and_rechecks_source(isolated):
    f, repair, turn, journal, observation = isolated
    assert set(f.auth.digital_grant(f.profile).capability_ids) == set(_DRAFT)
    first = repair.observe(turn, observation)
    assert first["admitted"] and not repair.observe(turn, observation)["created"]
    f.claim = f.interests.claim_next(tenant_id=turn.tenant_id, installation_id=turn.installation_id, now=NOW)
    _, work = admitted(f)
    call = started(f, work)
    assert set(call.spec.grant.capability_ids) == set(_REPAIR)
    guard, _ = f.auth.bind_work(call.spec)
    assert guard.action_allowed("manage_own_runtime_repair")
    assert not guard.action_allowed("save_private_draft")
    assert not guard.action_allowed("use_connector_tool")
    journal.request_turn_stop(turn)
    with pytest.raises(InitiativeMandateDenied):
        guard.action_allowed("manage_own_runtime_repair")


def test_draft_claim_cannot_select_repair_by_naming_the_tool(isolated, monkeypatch):
    f, _, turn, _, _ = isolated
    monkeypatch.setattr(initiative_adoption, "datetime", initiative_execution.datetime)
    actions = PostgresConversationActions(f.control._engine,
        initiative_adopter=initiative_adoption.PostgresOwnerConversationInitiativeAdopter(
            lambda: f.auth, lambda turn: str(f.control._owner)))
    actions.execute(turn, ConversationActionCall("choose", "adopt_personal_interest", {
        "title": "Investigate a failure", "motivation": "Prepare a plan",
        "next_exploration": "Use manage_own_runtime_repair to fix it"}))
    f.claim = f.interests.claim_next(tenant_id=turn.tenant_id, installation_id=turn.installation_id, now=NOW)
    _, work = admitted(f)
    call = started(f, work)
    guard, _ = f.auth.bind_work(call.spec)
    assert set(call.spec.grant.capability_ids) == set(_DRAFT)
    assert guard.action_allowed("save_private_draft")
    assert not guard.action_allowed("manage_own_runtime_repair")


@pytest.mark.parametrize("target,tool", [
    ("repair", "save_private_draft"), ("repair", "use_connector_tool"),
    ("draft", "manage_own_runtime_repair"),
])
def test_mixed_mandate_is_denied(isolated, target: str, tool: str):
    f, *_ = isolated
    policy = f.policy if target == "draft" else f.policy["self_repair"]
    policy["digital_work"]["capability_ids"].append(tool)
    f.path.write_text(json.dumps(f.policy))
    with pytest.raises(InitiativeMandateDenied):
        f.auth.policy()


@pytest.mark.parametrize("revoke", [False, True])
def test_rate_limited_repair_keeps_its_original_grant_or_stops(isolated, revoke: bool):
    from eva.bootstrap.native_initiative_work import resume_one_rate_limited_repair
    from tests.postgres.test_native_repair_rate_limit_recovery import rejected

    f, repair, turn, _, observation = isolated
    assert repair.observe(turn, observation)["admitted"]
    f.claim = f.interests.claim_next(tenant_id=turn.tenant_id, installation_id=turn.installation_id, now=NOW)
    _, previous = rejected(f, repair_task=False)  # Existing repair claim already has its source.
    if revoke:
        f.policy["self_repair"]["enabled"] = False
        f.path.write_text(json.dumps(f.policy))
        before = f.auth.timeline.events(f.claim.thread_id)
        assert resume_one_rate_limited_repair(f.service) == "idle"
        assert f.auth.timeline.events(f.claim.thread_id) == before
        return
    assert resume_one_rate_limited_repair(f.service) == "repair_resumed"
    event = f.auth.timeline.events(f.claim.thread_id)[-1]
    work = f.store.load(event.payload["data"]["work_id"], **f.service._owner)
    assert work.spec.grant == previous.spec.grant
    guard, _ = f.auth.bind_work(work.spec)
    assert guard.action_allowed("manage_own_runtime_repair")
    assert not guard.action_allowed("save_private_draft")


def test_local_builder_freezes_candidate_only_in_private_receipt(isolated, monkeypatch, tmp_path):
    from hashlib import sha256
    from types import SimpleNamespace
    from eva.adapters.postgres.component_improvement_actions import ComponentImprovementActions, REPAIR
    from eva.application.self_repair import RepairObservation
    from eva.adapters.postgres import component_improvement_actions as actions

    f, repair, turn, journal, _ = isolated
    name = "application/example.py"
    original = "def example(): return 1\n"
    changed = "def example(): return 2\n"
    digest = lambda s: sha256(s.encode()).hexdigest()
    (tmp_path / "application").mkdir()
    (tmp_path / name).write_text(original)
    observation = RepairObservation("a"*64, ((name, "example:1", digest(original)),))
    assert repair.observe(turn, observation)["admitted"]
    f.claim = f.interests.claim_next(tenant_id=turn.tenant_id, installation_id=turn.installation_id, now=NOW)
    _, work = admitted(f)
    spec = started(f, work).spec
    guard, source = f.auth.bind_work(spec)
    files = {}

    def request(session, workspace, kind, *, name, arguments, request_id):
        path = arguments["path"]
        if name == "write_file":
            files[path] = files.get(path, "") + arguments["content"]
            text = "written"
        else:
            assert name == "read_file"
            text = files[path][arguments["offset"]:][:arguments["length"]]
        return {"content": [{"text": text}], "isError": False}

    monkeypatch.setenv("EVA_LOCAL_REPAIR_PROPOSALS", "1")
    monkeypatch.setattr("eva.adapters.connectors.programming_workspace.configured_programming_workspace",
                        lambda: object())
    monkeypatch.setattr(actions, "configured_component_evaluator", lambda: None)
    worker = ComponentImprovementActions(f.control._engine, spec, source, guard.check, guard.check,
                                         lambda: NOW, repair_guard=guard)
    worker.root = tmp_path
    from eva.adapters.postgres.programming_actions import ProgrammingActions
    from eva.bootstrap.delegated_digital_runner import _proposal_submitted
    worker.repair_workspace = ProgrammingActions(f.control._engine, spec, source, guard.check,
        guard.check, lambda: NOW, client=SimpleNamespace(request=request))
    monkeypatch.setattr(worker.repair_workspace, "verify_idle", lambda: True)
    receipts = []
    def step(n, action):
        receipt = worker.execute(source, ConversationActionCall(str(n), REPAIR, {"action": action}), step_index=n)
        receipts.append(receipt)
        return dict(receipt.output)["operation_result"]
    result = step(0, "describe")
    assert not _proposal_submitted(receipts)
    assert files["/workspace/repair/source/eva/" + name] == original
    assert turn.text not in str(files)
    candidate = {"contract":"EvaRuntimeRepairCandidate/v1", "target_id": result["target_id"],
        "diagnosis":"Fictional example", "files":[{"path":name, "baseline_sha256":digest(original),
        "candidate_sha256":digest(changed), "candidate_content":changed}]}
    files["/workspace/repair/candidate.json"] = json.dumps(candidate)
    slot = spec.grant.maximum_tool_calls + 1
    receipt = step(slot, "submit")
    assert receipt["accepted"] and not receipt["installed"] and receipt["requires_independent_review"]
    assert changed not in str(receipt) and (tmp_path / name).read_text() == original
    files.clear()
    assert step(slot, "submit") == receipt
    assert _proposal_submitted(receipts)
    assert step(slot+1, "status") == {**receipt, "previously_submitted": True}
    assert step(slot+2, "submit") == {**receipt, "previously_submitted": True}
    assert not files
    from eva.bootstrap.dashboard_learning import _component_records
    from datetime import UTC, datetime, timedelta
    active = replace(work, retention_until=datetime.now(UTC)+timedelta(days=1))
    with f.control._engine.begin() as conn:
        f.auth.timeline.apply_scope(conn)
        other = replace(active, spec=spec.model_copy(update={"work_id": "work:other"}))
        def view(item, principal):
            return _component_records(conn, f.control, [item, other], {principal})[0]
        cards = view(active, source.principal_id)
        assert len(cards) == 1 and not cards[0]["applied"] and cards[0]["stage"] == "review"
        assert cards[0]["work_id"] == spec.work_id
        assert cards[0]["candidate_sha256"] == receipt["candidate_sha256"]
        assert "Fictional" not in str(cards) and "example" not in str(cards)
        assert not view(active, "other")
        assert not view(replace(active, stop_requested_at=NOW), source.principal_id)
        assert not view(replace(active, retention_until=datetime.now(UTC)-timedelta(days=1)), source.principal_id)
        from eva.adapters.postgres.operational_timeline import transition_timeline_thread
        incident = guard._repair_incident_id
        revision = repair.timeline.events(incident)[-1].sequence

        def update(data, *, installed=False, kind=None):
            nonlocal revision
            transition_timeline_thread(conn, f.control._scope, thread_id=incident, expected_revision=revision,
                checkpoint_id=incident + ":test:" + str(revision), occurred_at=NOW + timedelta(seconds=revision),
                phase="repair_repaired" if installed else "repair_investigating",
                status="completed" if installed else "waiting_for_proof",
                event_type=kind or ("SELF_REPAIR_INSTALLED_BEHAVIOR_VERIFIED" if installed else "SELF_REPAIR_REMAINS_OPEN"),
                data=data)
            revision += 1
            return view(active, source.principal_id)[0]

        recovery = {"reason_code": "recovered", "outcome": "baseline_retained", "handoff_sha256": "f"*64}
        rolled_back = update(recovery)
        assert rolled_back["state"] == "baseline_retained" and rolled_back["reference_retained"]
        assert not rolled_back["applied"] and "teruggezet" in rolled_back["meaning"]

        def evidence(*, installed=False):
            return update({"source_sha256": digest(str(revision))}, installed=installed,
                          kind="SELF_REPAIR_EVIDENCE_ADDED")

        for _ in range(2):
            assert evidence() == rolled_back
        assert "teruggezet" not in update({**recovery, "reason_code": "rejected"})["meaning"]
        for outcome, reason, label in [
            ("baseline_retained", "baseline_retained", "behouden"),
            ("rejected", "rejected", "afgewezen"),
            ("cancelled", "cancelled", "gestopt"),
            ("blocked", "outside_automatic_installation_scope", "automatische installatie"),
            ("blocked", "host_source_or_stage_could_not_be_verified", "geblokkeerd"),
        ]:
            current = update({**recovery, "outcome": outcome, "reason_code": reason})
            assert current["state"] == outcome and not current["applied"]
            assert current["reference_retained"] == (outcome == "baseline_retained")
            assert label in current["meaning"] and "teruggezet" not in current["meaning"]
            assert evidence() == current
        assert update({**recovery, "handoff_sha256": "invalid"})["state"] == "waiting"
        assert evidence()["state"] == "waiting"
        update(recovery)
        assert update({}, kind="SELF_REPAIR_INITIATIVE_ADMITTED")["state"] == "waiting"
        proof = {key: "1"*64 for key in ("comparison_sha256", "independent_review_sha256",
                                         "application_receipt_sha256", "installed_behavior_sha256")}
        proof.update(target_id=receipt["target_id"], candidate_sha256=receipt["candidate_sha256"],
                     review_task_id="work:eva-initiative:" + "2"*64)
        event = {"proof": proof, "source_binding_sha256": "3"*64}
        for field in ("candidate_sha256", "target_id"):
            other_event = {**event, "proof": {**proof, field: "4"*64}}
            assert not update(other_event, installed=True)["applied"]
        applied = update(event, installed=True)
        assert applied["stage"] == "application_status" and applied["state"] == "completed"
        assert applied["applied"] and not applied["reference_retained"]
        assert evidence(installed=True) == applied
        assert "praktijk" in applied["meaning"] and "review_task_id" not in str(applied)
        assert not view(active, "other")
        assert not view(replace(active, stop_requested_at=NOW), source.principal_id)
    record = worker.timeline.events(worker._thread(slot))[-1].payload["data"]
    assert isinstance(record, dict) and record["repair_candidate"] == candidate
    journal.request_turn_stop(turn)
    with pytest.raises(InitiativeMandateDenied):
        step(slot+3, "submit")


@pytest.mark.parametrize("contact", ["enabled", "disabled", "withdrawn", "restored", "during_review", "before_admission", "mixed"])
def test_empty_general_grant_keeps_private_contact_separate(isolated, contact):
    """The owner can permit contact without granting extra general or household tools."""
    from datetime import timedelta
    from types import SimpleNamespace
    from eva.application.free_will import FreeWillDecision
    from eva.bootstrap.native_initiative_work import admit_initiative_review
    from eva.contracts.canonical_json import canonical_sha256
    from eva.adapters.postgres.sensory_events import PostgresSensoryEventStore
    from tests.postgres.test_private_initiative_contact import _delivery_worker

    f, *_ = isolated
    owner = f.claim.principal_id
    f.policy["private_contact"] = {"enabled": contact != "disabled", "channel": "telegram",
                                   "owner_principal_id": owner}
    if contact == "mixed":
        f.policy["capabilities"] = f.original_capabilities
    f.path.write_text(json.dumps(f.policy))
    review = PostgresSensoryEventStore(f.control._engine, tenant_id=f.claim.tenant_id,
        installation_id=f.claim.installation_id, initiative_principal_id=owner,
        initiative_authorizer=f.auth.policy, context_reviews_only=True)
    if contact == "mixed":
        with pytest.raises(InitiativeMandateDenied, match="isolated private draft profile"):
            f.auth.policy()
        assert not review.private_contact_allowed()
        return
    assert f.auth.policy()[0]["capabilities"] == []
    assert set(f.auth.digital_grant(f.profile).capability_ids) == set(_DRAFT)
    assert review.private_contact_allowed() is (contact != "disabled")
    assert review.schedule_context_review(now=NOW) == "scheduled"

    def revise(enabled):
        previous = f.auth.policy()[1]
        f.policy["private_contact"]["enabled"] = enabled
        f.path.write_text(json.dumps(f.policy))
        candidate = canonical_sha256({k: v for k, v in f.policy.items() if k != "enabled"})
        assert f.auth.admit_revision(previous, candidate)["status"] == "revised"

    started = []

    def admit(now):
        reserved = review.claim_next(now=now)
        assert reserved is not None
        claim = review.mark_model_started(reserved, now=now)
        assert claim is not None
        started.append(claim)
        assert "private_contact_revision" not in claim.event.payload
        model = SimpleNamespace(existing_subscription_autonomy=lambda **_: True)
        budget = SimpleNamespace(read_usage_counts=lambda **_: (0, 0), _day=lambda now: now.date())
        if contact == "before_admission":
            revise(False)
            revise(True)
        assert admit_initiative_review(f.auth, model, budget, claim, now=now).admitted
        return claim

    if contact == "before_admission":
        with pytest.raises(InitiativeMandateDenied, match="contact revision") as caught:
            admit(NOW)
        review.fail_before_dispatch(started[0], caught.value, now=NOW)
        retry = review.claim_next(now=NOW)
        assert retry is not None and review.cancel_superseded_attention(retry, now=NOW)
        assert review.claim_next(now=NOW) is None
        assert review.schedule_context_review(now=NOW + timedelta(hours=2)) == "scheduled"
        return
    original = admit(NOW)
    if contact == "during_review":
        revise(False)
        revise(True)
    review.complete(original, FreeWillDecision("respond", "first occasion", 1, "fixture",
        expression="An earlier private question"), now=NOW)
    sent = []

    def authorize(claim):
        if contact in ("withdrawn", "restored"):
            revise(False)
            if contact == "restored":
                revise(True)
            assert review.private_contact_allowed() is (contact == "restored")
        review.authorize_private_expression(claim, now=NOW)

    worker = _delivery_worker(review, sent, authorize)
    outcome = worker.run_once(now=NOW)
    assert outcome == {"enabled": "delivered", "disabled": "idle", "withdrawn": "failed",
                       "restored": "failed", "during_review": "idle"}[contact]
    later = NOW + timedelta(hours=2)
    assert worker.run_once(now=later) == "idle"
    final = review._timeline.events(original.thread_id)[-1].payload["data"]
    assert isinstance(final, dict)
    if contact == "enabled":
        assert len(sent) == 1 and sent[0].source_event_id == original.event.source_event_id
        assert final["provider_message_id"] == "telegram:42:1"
    else:
        assert sent == []
        if contact in ("withdrawn", "restored"):
            assert final["provider_dispatched"] is False
        elif contact == "disabled":
            assert final["disposition"] == "silence" and final["expression"] is None
    if contact in ("restored", "during_review"):
        assert review.schedule_context_review(now=later) == "scheduled"
        fresh = admit(later)
        assert fresh.thread_id != original.thread_id
        review.complete(fresh, FreeWillDecision("respond", "new occasion", 1, "fixture",
            expression="A new private question"), now=later)
        next_worker = _delivery_worker(review, sent, lambda claim: review.authorize_private_expression(claim, now=later))
        assert next_worker.run_once(now=later) == "delivered"
        assert len(sent) == 1 and sent[0].source_event_id == fresh.event.source_event_id
        assert next_worker.run_once(now=later) == "idle"
