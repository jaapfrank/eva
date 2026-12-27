from fastapi import FastAPI
from fastapi.testclient import TestClient
from eva.adapters.api.dashboard_access import DashboardAccess
from eva.adapters.api.dashboard_initiatives import install_dashboard_initiatives


def test_owner_routes_reject_browser_scope_and_return_exact_artifact():
    calls = []
    class Runtime:
        def dashboard_initiatives(self):
            calls.append("read")
            return {"contract": "EvaOwnerInitiatives/v1", "cards": [], "truncated": False}
        def dashboard_stop_initiative(self, intent):
            calls.append(intent)
            return {"contract": "EvaOwnerInitiativeStop/v1", "intent_id": intent, "status": "stopped"}
        def dashboard_initiative_artifact(self, intent):
            return {"filename": "gezin.md", "content": "# Gezinsplan", "sha256": "a"*64}
    app = FastAPI()
    install_dashboard_initiatives(app, access=DashboardAccess("t"*32), runtime=Runtime())
    client = TestClient(app)
    url = "/internal/v1/dashboard/initiatives"
    auth = {"authorization": "Bearer " + "t"*32}
    assert client.get(url).status_code == 401
    assert client.post(url + "/stop", json={"intent_id": "test"}).status_code == 401
    assert client.get(url + "?principal_id=other", headers=auth).status_code == 422
    assert client.post(url + "/stop", headers=auth, json={"intent_id": "test", "owner": "other"}).status_code == 422
    assert calls == []
    assert client.get(url, headers=auth).json()["cards"] == []
    result = client.post(url + "/stop", headers=auth, json={"intent_id": "test"})
    assert result.json()["status"] == "stopped"
    assert result.headers["cache-control"] == "no-store"
    artifact = client.get(url + "/test/artifact", headers=auth)
    assert artifact.text == "# Gezinsplan"
    assert artifact.headers["content-disposition"] == "attachment; filename*=UTF-8''gezin.md"


def test_private_review_recovery_is_authenticated_and_scope_closed():
    calls = []
    class Runtime:
        def dashboard_abandon_private_review(self, thread_id, revision):
            calls.append((thread_id, revision))
            return {"contract":"EvaPrivateReviewRecovery/v1", "disposition":"abandoned", "usage":"unknown", "replayed":False}
    app = FastAPI()
    install_dashboard_initiatives(app, access=DashboardAccess("t"*32), runtime=Runtime())
    client = TestClient(app)
    url = "/internal/v1/dashboard/initiatives/review/abandon"
    payload = {"thread_id":"review-fixture", "expected_revision":4}
    auth = {"authorization":"Bearer " + "t"*32}
    assert client.post(url, json=payload).status_code == 401
    assert client.post(url, json={**payload,"owner":"other"}, headers=auth).status_code == 422
    assert client.post(url + "?owner=other", json=payload, headers=auth).status_code == 422
    assert calls == []
    reply = client.post(url, json=payload, headers=auth)
    assert reply.status_code == 200 and reply.json()["usage"] == "unknown"
    assert calls == [("review-fixture", 4)]



def test_household_provision_routes_bind_scope_and_evidence_to_host():
    calls = []
    class Runtime:
        def dashboard_household_provisions(self):
            calls.append("read")
            return {"contract": "EvaHouseholdProvisions/v1", "cards": []}
        def dashboard_register_household_provision(self, request_id):
            calls.append(("register", request_id))
            return {"status": "proposed", "verification_sha256": None}
        def dashboard_household_provision_command(self, *args):
            calls.append(args)
            return {"status": "paused", "revision": 3}
    app = FastAPI()
    install_dashboard_initiatives(app, access=DashboardAccess("t" * 32), runtime=Runtime())
    client, auth = TestClient(app), {"authorization": "Bearer " + "t" * 32}
    url = "/internal/v1/dashboard/household-provisions"
    assert client.get(url).status_code == 401
    assert client.post(url + "/register", json={"request_id": "fixture"}).status_code == 401
    assert client.get(url + "?household_id=other", headers=auth).status_code == 422
    for extra in ({"owner": "other"}, {"evidence": {"verified": True}}, {"authorize": True}):
        assert client.post(url + "/register", headers=auth,
            json={"request_id": "fixture", **extra}).status_code == 422
    assert calls == []
    assert client.get(url, headers=auth).json()["cards"] == []
    proposed = client.post(url + "/register", headers=auth, json={"request_id": "fixture"})
    assert proposed.json() == {"status": "proposed", "verification_sha256": None}
    assert proposed.headers["cache-control"] == "no-store"
    command = {"provision_id": "fixture-provision", "action": "pause", "expected_revision": 2,
               "binding_sha256": "a" * 64, "request_id": "pause-fixture"}
    assert client.post(url + "/command", json=command).status_code == 401
    result = client.post(url + "/command", headers=auth, json=command)
    assert result.status_code == 200 and result.json()["status"] == "paused"
    assert result.headers["cache-control"] == "no-store"
    assert calls[-1] == ("fixture-provision", "pause", 2, "a" * 64, "pause-fixture")


def test_household_provision_commands_reject_scope_and_untyped_revision():
    calls = []
    class Runtime:
        def dashboard_household_provision_command(self, *args): calls.append(args); return {}
    app = FastAPI()
    install_dashboard_initiatives(app, access=DashboardAccess("t" * 32), runtime=Runtime())
    client, auth = TestClient(app), {"authorization": "Bearer " + "t" * 32}
    url = "/internal/v1/dashboard/household-provisions/command"
    command = {"provision_id": "fixture", "action": "pause", "expected_revision": 2,
               "binding_sha256": "a" * 64, "request_id": "fixture-request"}
    for change in ({"expected_revision": True}, {"expected_revision": 0}, {"expected_revision": "2"},
                   {"owner": "other"}, {"household_id": "other"}, {"action": "force_active"},
                   {"binding_sha256": "A" * 64}, {"request_id": ""}, {"provision_id": {"id": "fixture"}}):
        assert client.post(url, headers=auth, json={**command, **change}).status_code == 422
    assert client.post(url + "?installation=other", headers=auth, json=command).status_code == 422
    assert calls == []


def test_household_provision_routes_fail_closed_when_runtime_control_is_absent():
    app = FastAPI()
    install_dashboard_initiatives(app, access=DashboardAccess("t" * 32), runtime=object())
    client, auth = TestClient(app), {"authorization": "Bearer " + "t" * 32}
    url = "/internal/v1/dashboard/household-provisions"
    assert client.get(url, headers=auth).status_code == 503
    assert client.post(url + "/register", headers=auth,
                       json={"request_id": "fixture"}).status_code == 503


def test_household_version_routes_use_server_choices_and_exact_revision_binding():
    calls = []
    class Runtime:
        def dashboard_household_provision_version_choices(self):
            calls.append(("choices",))
            return {"contract": "EvaHouseholdProvisionChoices/v1", "choices": []}
        def dashboard_household_provision_version_history(self, provision_id):
            calls.append(("history", provision_id))
            return {"contract": "EvaHouseholdProvisionHistory/v1", "entries": []}
        def dashboard_stage_household_provision_version(self, *args):
            calls.append(("stage", *args)); return {"contract": "EvaOwnerHouseholdProvisionVersion/v1"}
        def dashboard_change_household_provision_version(self, *args):
            calls.append(("change", *args)); return {"contract": "EvaOwnerHouseholdProvisionVersion/v1"}
        def dashboard_undo_household_provision_version(self, *args):
            calls.append(("undo", *args)); return {"contract": "EvaOwnerHouseholdProvisionVersion/v1"}
    app = FastAPI()
    install_dashboard_initiatives(app, access=DashboardAccess("t" * 32), runtime=Runtime())
    client, auth = TestClient(app), {"authorization": "Bearer " + "t" * 32}
    url = "/internal/v1/dashboard/household-provisions"
    assert client.get(url + "/versions").status_code == 401
    assert client.get(url + "/fixture/history").status_code == 401
    assert client.get(url + "/versions?owner=other", headers=auth).status_code == 422
    assert client.get(url + "/fixture/history?installation=other", headers=auth).status_code == 422
    assert calls == []
    assert client.get(url + "/versions", headers=auth).headers["cache-control"] == "no-store"
    assert client.get(url + "/fixture/history", headers=auth).json()["entries"] == []
    common = {"provision_id": "fixture", "expected_revision": 7,
              "binding_sha256": "a" * 64, "request_id": "version-change"}
    for action, selector in (("stage", "choice_id"), ("change", "version_id"), ("undo", None)):
        body = {**common, **({selector: "b" * 64} if selector else {})}
        assert client.post(url + "/versions/" + action, json=body).status_code == 401
        reply = client.post(url + "/versions/" + action, json=body, headers=auth)
        assert reply.status_code == 200 and reply.headers["cache-control"] == "no-store"
        assert calls[-1] == (action, "fixture", *(("b" * 64,) if selector else ()), 7, "a" * 64, "version-change")


def test_household_version_mutations_reject_caller_proof_scope_and_finish_actions():
    calls = []
    class Runtime:
        def dashboard_stage_household_provision_version(self, *args): calls.append(args); return {}
        def dashboard_change_household_provision_version(self, *args): calls.append(args); return {}
        def dashboard_undo_household_provision_version(self, *args): calls.append(args); return {}
    app = FastAPI()
    install_dashboard_initiatives(app, access=DashboardAccess("t" * 32), runtime=Runtime())
    client, auth = TestClient(app), {"authorization": "Bearer " + "t" * 32}
    url = "/internal/v1/dashboard/household-provisions/versions/"
    common = {"provision_id": "fixture", "expected_revision": 7,
              "binding_sha256": "a" * 64, "request_id": "version-change"}
    for action, selector in (("stage", "choice_id"), ("change", "version_id"), ("undo", None)):
        body = {**common, **({selector: "b" * 64} if selector else {})}
        for extra in ({"owner": "other"}, {"source": "caller code"}, {"proof": True},
                      {"review_id": "caller-reviewed"}, {"expected_revision": True},
                      {"expected_revision": 0}, {"binding_sha256": "A" * 64}, {"request_id": ""}):
            assert client.post(url + action, json={**body, **extra}, headers=auth).status_code == 422
        assert client.post(url + action + "?scope=other", json=body, headers=auth).status_code == 422
        if selector:
            assert client.post(url + action, json={**body, selector: {}}, headers=auth).status_code == 422
    assert client.post(url + "finish", json=common, headers=auth).status_code == 404
    assert calls == []


def test_household_trial_routes_accept_only_typed_owner_choices_and_exact_notice_receipt():
    calls = []
    class Runtime:
        def dashboard_authorize_household_provision_trial(self, *args): calls.append(("authorize", *args)); return {"contract": "EvaHouseholdProvisionReceipt/v1"}
        def dashboard_evaluate_household_provision_trial(self, *args): calls.append(("evaluate", *args)); return {"contract": "EvaHouseholdProvisionReceipt/v1"}
        def dashboard_acknowledge_household_provision_trial_notice(self, *args): calls.append(("acknowledge", *args)); return {"contract": "EvaHouseholdProvisionReceipt/v1"}
    app = FastAPI()
    install_dashboard_initiatives(app, access=DashboardAccess("t" * 32), runtime=Runtime())
    client, auth = TestClient(app), {"authorization": "Bearer " + "t" * 32}
    url = "/internal/v1/dashboard/household-provisions/trial/"
    common = {"provision_id": "fixture", "expected_revision": 9,
              "binding_sha256": "a" * 64, "request_id": "owner-trial"}
    for action, extra, invalid in (
        ("authorize", {"expires_at_epoch": 1792809000, "max_effects": 1},
         ({"expires_at_epoch": True}, {"max_effects": True}, {"max_effects": 0}, {"max_effects": 17})),
        ("evaluate", {"working": True, "useful": False, "feedback": "De melding kwam te laat."},
         ({"working": "true"}, {"useful": 1}, {"feedback": " "}, {"feedback": "a" * 1001})),
        ("acknowledge", {"notice_id": "b" * 64, "nonce": "c" * 64},
         ({"notice_id": {}}, {"nonce": "C" * 64}, {"nonce": ""})),
    ):
        body = {**common, **extra}
        before = len(calls)
        assert client.post(url + action, json=body).status_code == 401
        for bad in (*invalid, {"expected_revision": True}, {"proof": "caller-proof"},
                    {"owner": "another-owner"}, {"message": "Caller-authored notice"}):
            assert client.post(url + action, headers=auth, json={**body, **bad}).status_code == 422
        assert client.post(url + action + "?scope=other", headers=auth, json=body).status_code == 422
        assert len(calls) == before
        result = client.post(url + action, headers=auth, json=body)
        assert result.status_code == 200 and result.headers["cache-control"] == "no-store"
        assert calls[-1] == (action, "fixture", *extra.values(), 9, "a" * 64, "owner-trial")


def test_review_status_keeps_both_routes_without_private_explanations(monkeypatch):
    from types import SimpleNamespace
    from eva.bootstrap import dashboard_learning, private_followup

    at = private_followup._clock()
    store = SimpleNamespace(_last_private_check=("no_source", at))
    rejected = {"state": "rejected", "phase": "will_decision_rejected", "reason": "PrivateMarker",
                "blocker": None, "updated_at": "2026-12-23T12:00:00Z", "intent_id": None}
    attention = {**rejected, "state": "attention", "blocker": "PrivateMarker", "notes": "PrivateMarker"}
    page = {"cards": [], "latest_review": rejected, "review_lanes": {
        "private": {"latest_review": rejected, "unresolved_review": None},
        "household": {"latest_review": {**attention, "blocker": "background_budget"},
                      "unresolved_review": attention},
    }}

    class Runtime:
        _private_followup_store = store

        def dashboard_initiatives(self):
            return page

    monkeypatch.setattr(dashboard_learning, "initiative_history", lambda runtime: page)
    app = FastAPI()
    install_dashboard_initiatives(app, access=DashboardAccess("t"*32), runtime=Runtime())
    client = TestClient(app)
    for suffix in ("", "/history"):
        url = "/internal/v1/dashboard/initiatives" + suffix
        assert client.get(url).status_code == 401
        response = client.get(url, headers={"authorization": "Bearer " + "t"*32})
        assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
        assert "PrivateMarker" not in response.text
        result = response.json()
        assert result["private_check"] == {"state": "no_source", "at": at.isoformat()}
        store._last_private_check = ("PrivateMarker", at)
        invalid = client.get(url, headers={"authorization": "Bearer " + "t"*32})
        assert invalid.json()["private_check"] is None and "PrivateMarker" not in invalid.text
        store._last_private_check = ("no_source", at)
        assert result["latest_review"] == {**rejected, "reason": None}
        assert result["review_lanes"]["private"]["latest_review"] == result["latest_review"]
        shared = result["review_lanes"]["household"]
        assert shared["latest_review"]["blocker"] == "background_budget"
        assert shared["unresolved_review"]["blocker"] == "unavailable"
        assert rejected["reason"] == attention["blocker"] == "PrivateMarker"


def test_guest_switch_blocks_private_views_before_read_and_before_response(monkeypatch, tmp_path):
    from eva.bootstrap import dashboard_housemate, dashboard_learning

    root = tmp_path / "runtime"
    monkeypatch.setenv("EVA_DATA_DIR", str(root))
    monkeypatch.setenv("EVA_MODEL_PROVIDER_DIRECTORY", str(root / "work" / "model-providers"))
    state = root / "wizard" / "appliance-state.json"
    state.parent.mkdir(parents=True)
    state.write_text('{"guest_mode_active":true}', encoding="utf-8")
    calls = []

    enable_during_read = False

    def read(*args):
        calls.append(True)
        if enable_during_read:
            state.write_text('{"guest_mode_active":true}', encoding="utf-8")
        return {"cards": ["PrivateMarker"], "content": "PrivateMarker", "filename": "private.md", "sha256": "a"*64}

    class Runtime:
        dashboard_initiatives = read
        dashboard_initiative_artifact = read

    monkeypatch.setattr(dashboard_learning, "initiative_history", read)
    monkeypatch.setattr(dashboard_housemate, "housemate_state", read)
    app = FastAPI()
    install_dashboard_initiatives(app, access=DashboardAccess("t"*32), runtime=Runtime())
    client = TestClient(app, headers={"authorization": "Bearer " + "t"*32})
    urls = ["/internal/v1/dashboard/initiatives" + path for path in ("", "/history", "/state", "/fixture/artifact")]
    for url in urls:
        assert client.get(url).status_code == 403
    assert not calls
    state.write_text('{"guest_mode_active":false}', encoding="utf-8")
    assert client.get(urls[0]).status_code == 200
    calls.clear()
    enable_during_read = True
    for url in urls:
        state.write_text('{"guest_mode_active":false}', encoding="utf-8")
        response = client.get(url)
        assert response.status_code == 403 and response.headers["cache-control"] == "no-store"
        assert "PrivateMarker" not in response.text and "private.md" not in response.headers.get("content-disposition", "")
    assert len(calls) == len(urls)


def test_review_recovery_denied_without_owner_or_private_view(monkeypatch):
    from eva.bootstrap import private_followup

    class Runtime:
        calls = 0

        def dashboard_abandon_private_review(self, *args):
            self.calls += 1
            return {"disposition": "abandoned"}

    runtime = Runtime()
    url = "/internal/v1/dashboard/initiatives/review/abandon"
    payload = {"thread_id": "review", "expected_revision": 4}
    for owner, guest in ((False, False), (True, True), (True, None)):
        def active():
            if guest is None:
                raise OSError("state unavailable")
            return guest

        monkeypatch.setattr(private_followup, "guest_present", active)
        app = FastAPI()
        access = DashboardAccess("t"*32 if owner else None)
        install_dashboard_initiatives(app, access=access, runtime=runtime)
        client = TestClient(app, headers={"authorization": "Bearer " + "t"*32})
        response = client.post(url, json=payload)
        assert response.status_code == 403 and response.headers["cache-control"] == "no-store"
    assert runtime.calls == 0


def test_recovery_respects_persisted_guest_switch_and_invalid_wizard_state(tmp_path, monkeypatch):
    from unittest.mock import Mock

    root = tmp_path / "runtime"
    monkeypatch.setenv("EVA_DATA_DIR", str(root))
    monkeypatch.setenv("EVA_MODEL_PROVIDER_DIRECTORY", str(root / "work" / "model-providers"))
    state = root / "wizard" / "appliance-state.json"
    state.parent.mkdir(parents=True)
    runtime = Mock()
    runtime.dashboard_abandon_private_review.return_value = {"disposition": "abandoned"}
    app = FastAPI()
    install_dashboard_initiatives(app, access=DashboardAccess("t"*32), runtime=runtime)
    client = TestClient(app, headers={"authorization": "Bearer " + "t"*32})
    url = "/internal/v1/dashboard/initiatives/review/abandon"
    payload = {"thread_id": "review", "expected_revision": 4}
    for contents in ('{"guest_mode_active":true}', '{'):
        state.write_text(contents, encoding="utf-8")
        assert client.post(url, json=payload).status_code == 403
    state.write_text('{"guest_mode_active":false}', encoding="utf-8")
    assert client.post(url, json={**payload, "expected_revision": True}).status_code == 422
    runtime.dashboard_abandon_private_review.assert_not_called()
    assert client.post(url, json=payload).status_code == 200
    runtime.dashboard_abandon_private_review.assert_called_once_with("review", 4)


def test_household_provision_not_configured_is_distinct_from_failed_read(monkeypatch):
    from unittest.mock import Mock
    from eva.bootstrap.runtime import PostgresHindsightMemoryRuntime
    from eva.bootstrap.household_provision_runtime import configured_household_provision_runtime

    runtime = object.__new__(PostgresHindsightMemoryRuntime)
    runtime._household_provision_runtime = configured_household_provision_runtime(
        None, owner_loader=Mock(), environ={})
    app = FastAPI()
    install_dashboard_initiatives(app, access=DashboardAccess("t"*32), runtime=runtime)
    client = TestClient(app, headers={"authorization": "Bearer " + "t"*32})
    url = "/internal/v1/dashboard/household-provisions"
    result = client.get(url)
    assert result.status_code == 200 and result.headers["cache-control"] == "no-store"
    assert result.json() == {"contract": "EvaOwnerHouseholdProvisions/v1", "availability": "not_configured"}
    assert client.post(url + "/register", json={"request_id": "test"}).status_code == 503
    controls = Mock()
    controls.overview.side_effect = RuntimeError("private detail")
    runtime._household_provision_runtime = controls
    failed = client.get(url)
    assert failed.status_code == 503 and "private detail" not in failed.text


def test_private_provision_controls_recheck_guest_state_without_blocking_owner_stop(monkeypatch):
    from unittest.mock import Mock
    from eva.bootstrap import private_followup

    runtime = Mock()
    runtime.dashboard_household_provisions.return_value = {"card": "private"}
    runtime.dashboard_household_provision_command.return_value = {
        "status": "paused", "revision": 2, "owner_principal_id": "private",
        "evidence": {"secret": "private"}, "trial": {"review": "private"}}
    app = FastAPI()
    install_dashboard_initiatives(app, access=DashboardAccess("t"*32), runtime=runtime)
    client = TestClient(app, headers={"authorization": "Bearer " + "t"*32})
    url = "/internal/v1/dashboard/household-provisions"
    checks = iter((False, True))
    monkeypatch.setattr(private_followup, "guest_present", lambda: next(checks, True))
    response = client.get(url)
    assert response.status_code == 403 and "card" not in response.text
    for route in ("", "/versions", "/fixture/history"):
        assert client.get(url + route).status_code == 403
    assert runtime.dashboard_household_provisions.call_count == 1
    assert client.post(url + "/register", json={"request_id": "test"}).status_code == 403
    command = {"provision_id": "fixture", "expected_revision": 1,
               "binding_sha256": "a" * 64, "request_id": "test"}
    assert client.post(url + "/command", json={**command, "action": "resume"}).status_code == 403
    runtime.dashboard_register_household_provision.assert_not_called()
    runtime.dashboard_household_provision_command.assert_not_called()
    for action in ("pause", "stop"):
        stopped = client.post(url + "/command", json={**command, "action": action})
        assert stopped.status_code == 200 and stopped.json() == {"status": "paused", "revision": 2}
    checks = iter((False, True))
    runtime.dashboard_register_household_provision.return_value = {"evidence": "private"}
    result = client.post(url + "/register", json={"request_id": "switch"})
    assert result.status_code == 403 and "evidence" not in result.text
    runtime.dashboard_register_household_provision.assert_called_once_with("switch")


def test_dashboard_privacy_only_reports_current_access(monkeypatch):
    from eva.bootstrap import private_followup
    app = FastAPI()
    install_dashboard_initiatives(app, access=DashboardAccess("t"*32), runtime=object())
    client = TestClient(app)
    url = "/internal/v1/dashboard/privacy"
    auth = {"authorization": "Bearer " + "t"*32}
    monkeypatch.setattr(private_followup, "guest_present", lambda: False)
    assert client.get(url).status_code == 401
    assert client.get(url + "?owner=other", headers=auth).status_code == 422
    reply = client.get(url, headers=auth)
    assert reply.json() == {"state": "private"}
    assert reply.headers["cache-control"] == "no-store"
    monkeypatch.setattr(private_followup, "guest_present", lambda: True)
    denied = client.get(url, headers=auth)
    assert denied.status_code == 403
    assert denied.headers["cache-control"] == "no-store"

    def unreadable():
        raise OSError("private detail")

    monkeypatch.setattr(private_followup, "guest_present", unreadable)
    failed = client.get(url, headers=auth)
    assert failed.status_code == 403 and "private detail" not in failed.text


def test_guest_cannot_submit_feedback_or_change_mandate_but_owner_can_halt(monkeypatch):
    from eva.bootstrap import private_followup
    calls = []

    class Runtime:
        def change(self, *args):
            calls.append(args)
            return {"status": "recorded", "detail": "private receipt"}

        dashboard_initiative_feedback = dashboard_revise_initiative_mandate = change

        def dashboard_stop_initiative(self, intent):
            return {"status": "stopped", "intent_id": intent}

        def dashboard_revoke_initiative_mandate(self):
            return {"status": "revoked", "new_actions_allowed": False}

    def client(token):
        app = FastAPI()
        install_dashboard_initiatives(app, access=DashboardAccess(token), runtime=Runtime())
        return TestClient(app)

    base = "/internal/v1/dashboard/initiatives/"
    auth = {"authorization": "Bearer " + "t"*32}
    owner, readonly = client("t"*32), client(None)
    for route, payload in (
        ("feedback", {"intent_id": "test", "feedback": "useful"}),
        ("mandate/revise", {"expected_sha256": "a"*64, "candidate_sha256": "b"*64}),
    ):
        calls.clear()
        monkeypatch.setattr(private_followup, "guest_present", lambda: False)
        assert readonly.post(base + route, json=payload).status_code == 403
        assert owner.post(base + route, json=payload).status_code == 401
        monkeypatch.setattr(private_followup, "guest_present", lambda: True)
        assert owner.post(base + route, headers=auth, json=payload).status_code == 403
        assert not calls
        checks = iter([False, True])
        monkeypatch.setattr(private_followup, "guest_present", lambda: next(checks, True))
        reply = owner.post(base + route, headers=auth, json=payload)
        assert reply.status_code == 403 and "private receipt" not in reply.text
        assert calls == [tuple(payload.values())]
        monkeypatch.setattr(private_followup, "guest_present", lambda: False)
        assert owner.post(base + route, headers=auth, json=payload).json()["status"] == "recorded"

    monkeypatch.setattr(private_followup, "guest_present", lambda: True)
    for route, payload, expected in (("stop", {"intent_id": "test"}, "stopped"), ("revoke", {}, "revoked")):
        assert readonly.post(base + route, json=payload).status_code == 403
        assert owner.post(base + route, json=payload, headers=auth).json()["status"] == expected


def test_silence_cause_never_copies_model_text_or_unknown_codes():
    from eva.adapters.api.dashboard_initiatives import _public_review_status

    review: dict[str, str | None] = {"state": "silence", "phase": "will_decided", "source_at": "2026-10-16T12:00:00Z",
              "reason": "PrivateMarker", "silence_cause": "private_unchanged"}
    page = {"review_lanes": {"private": {"latest_review": review}}}
    for code in ("private_unchanged", "PrivateMarker", None):
        review["silence_cause"] = code
        status = _public_review_status(page, object())["review_lanes"]["private"]["latest_review"]
        assert status["source_at"] == review["source_at"] and status["reason"] is None
        assert status.get("silence_cause") == (code if code == "private_unchanged" else None)
        assert "PrivateMarker" not in repr(status)
