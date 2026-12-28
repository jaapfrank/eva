from __future__ import annotations

from datetime import UTC, datetime
from dataclasses import replace
from types import SimpleNamespace

import pytest

from eva.application.initiative_execution import NativeInitiativeDelegation
from eva.application.personal_interests import (
    CompletedPersonalExploration,
    PersonalInterestClaim,
    PersonalInterestExploration,
    PersonalInterestWorker,
)


NOW = datetime(2026, 8, 23, 14, 0, tzinfo=UTC)


def _claim() -> PersonalInterestClaim:
    return PersonalInterestClaim(
        tenant_id="tenant",
        installation_id="installation",
        principal_id="jaap",
        conversation_id="telegram:jaap",
        source_message_id="telegram:1",
        intent_id="personal-interest:income",
        thread_id="intent:personal-interest:income",
        title="Eigen inkomsten ontwikkelen",
        motivation="Ik wil zelf financieel bijdragen.",
        question="Welke kleine betaalde dienst past bij mijn sterke kanten?",
        occurred_at="2026-08-23T13:00:00Z",
        revision=2,
    )


def test_exploration_is_committed_before_hindsight_projection() -> None:
    order: list[str] = []
    documents = []
    claim = _claim()
    result = PersonalInterestExploration(
        "Ik toets eerst een compacte maaltijdhulp bij één afgebakende doelgroep.",
        "model",
    )

    class Store:
        def completed_unprojected(self, **kwargs):  # type: ignore[no-untyped-def]
            return None

        def claim_next(self, **kwargs):  # type: ignore[no-untyped-def]
            order.append("claimed")
            return claim

        def complete(self, claimed, exploration, **kwargs):  # type: ignore[no-untyped-def]
            assert claimed == claim and exploration == result
            order.append("committed")
            return CompletedPersonalExploration(claim, result, 3)

        def mark_projected(self, completed, **kwargs):  # type: ignore[no-untyped-def]
            order.append("projected")

        def record_failure(self, *args, **kwargs):  # type: ignore[no-untyped-def]
            raise AssertionError("happy exploration must not fail")

    class Model:
        def explore(self, claimed):  # type: ignore[no-untyped-def]
            assert claimed == claim
            order.append("model")
            return result

    class Memory:
        def retain_bounded(self, document, *, now):  # type: ignore[no-untyped-def]
            assert now == NOW
            order.append("retained")
            documents.append(document)

    worker = PersonalInterestWorker(Store(), Model(), Memory())
    assert (
        worker.run_once(tenant_id="tenant", installation_id="installation", now=NOW)
        == "completed"
    )
    assert order == ["claimed", "model", "committed", "retained", "projected"]
    assert documents[0].trust == "model_inference_unconfirmed"
    assert "geen extern geverifieerd feit" in documents[0].content


def test_crash_after_result_retries_projection_without_second_model_call() -> None:
    claim = _claim()
    result = PersonalInterestExploration("Eerste verkenning.", "model")
    completed = CompletedPersonalExploration(claim, result, 3)

    class Store:
        projected = False

        def completed_unprojected(self, **kwargs):  # type: ignore[no-untyped-def]
            return completed

        def claim_next(self, **kwargs):  # type: ignore[no-untyped-def]
            raise AssertionError("must resume the completed result")

        def complete(self, *args, **kwargs):  # type: ignore[no-untyped-def]
            raise AssertionError("must not complete twice")

        def mark_projected(self, value, **kwargs):  # type: ignore[no-untyped-def]
            assert value == completed
            self.projected = True

        def record_failure(self, *args, **kwargs):  # type: ignore[no-untyped-def]
            raise AssertionError("must not rewrite the call failure state")

    class Model:
        def explore(self, claimed):  # type: ignore[no-untyped-def]
            raise AssertionError("model must not run twice")

    class Memory:
        def retain_bounded(self, document, *, now):  # type: ignore[no-untyped-def]
            assert now == NOW
            return None

    store = Store()
    worker = PersonalInterestWorker(store, Model(), Memory())
    assert (
        worker.run_once(tenant_id="tenant", installation_id="installation", now=NOW)
        == "projected"
    )
    assert store.projected is True


def test_native_worker_uses_general_executor_and_keeps_blocked_status():
    claim = replace(_claim(), execution_mode="autonomous_task")
    calls = []
    class Store:
        def completed_unprojected(self, **kwargs): return None
        def claim_next(self, **kwargs): return claim
        def complete_native(self, selected, result, **kwargs):
            calls.append((selected, result))
            return SimpleNamespace(phase="initiative_blocked")
    worker = PersonalInterestWorker(Store(), object(), object(),
        execute_native=lambda selected: "concrete blocked result")
    assert worker.run_once(tenant_id="tenant", installation_id="installation", now=NOW) == "blocked"
    assert calls == [(claim, "concrete blocked result")]


@pytest.mark.parametrize("stage,expected", [
    ("missing", "blocked"), ("denied", "blocked"), ("queued", "pending"),
    ("unknown", "blocked"), ("commit_error", "blocked"), ("done", "completed"),
])
def test_general_executor_records_a_single_outcome(stage, expected):
    claim = replace(_claim(), execution_mode="autonomous_task")
    calls = []

    def execute(selected):
        calls.append("execute")
        assert selected == claim
        if stage == "denied":
            raise PermissionError()
        if stage == "queued":
            return NativeInitiativeDelegation("work:synthetic")
        return "reply"

    def complete(selected, result, *, now):
        calls.append("complete")
        assert (selected, result, now) == (claim, "reply", NOW)
        if stage == "commit_error":
            raise RuntimeError("unconfirmed transaction")
        if stage == "unknown":
            return None
        return SimpleNamespace(phase="initiative_completed")

    def block(selected, error, *, now):
        assert selected == claim and now == NOW
        assert isinstance(error, PermissionError if stage == "denied" else RuntimeError)
        calls.append("block")

    store = SimpleNamespace(completed_unprojected=lambda **kw: None, claim_next=lambda **kw: claim,
                            complete_native=complete, block_native=block)
    worker = PersonalInterestWorker(store, object(), object(),
                                    execute_native=None if stage == "missing" else execute)
    assert worker.run_once(tenant_id="tenant", installation_id="installation", now=NOW) == expected
    assert calls == {
        "missing": ["block"], "denied": ["execute", "block"], "queued": ["execute"],
        "commit_error": ["execute", "complete", "block"], "unknown": ["execute", "complete"],
        "done": ["execute", "complete"],
    }[stage]


def test_projection_failure_then_restart_never_repeats_exploration():
    saved = []
    calls = []

    def explore(claim):
        calls.append("explore")
        return PersonalInterestExploration("Een idee", "fixture")

    def complete(claim, result, *, now):
        calls.append("commit")
        saved.append(CompletedPersonalExploration(claim, result, 3))
        return saved[0]

    def project(document, *, now):
        if "project" not in calls:
            calls.append("project")
            raise TimeoutError()
        calls.append("resume")

    store = SimpleNamespace(
        completed_unprojected=lambda **kw: saved[0] if saved else None,
        claim_next=lambda **kw: _claim(), complete=complete,
        mark_projected=lambda item, **kw: calls.append("saved"),
    )
    for status in ("projection_failed", "projected"):
        worker = PersonalInterestWorker(store, SimpleNamespace(explore=explore),
                                        SimpleNamespace(retain_bounded=project))
        assert worker.run_once(tenant_id="tenant", installation_id="installation", now=NOW) == status
    assert calls == ["explore", "commit", "project", "resume", "saved"]


def test_cancellation_does_not_turn_into_failure_or_replay():
    def cancel(selected):
        raise KeyboardInterrupt()

    store = SimpleNamespace(completed_unprojected=lambda **kw: None,
                            claim_next=lambda **kw: replace(_claim(), execution_mode="autonomous_task"),
                            block_native=lambda *args, **kw: pytest.fail("unexpected recovery"))
    worker = PersonalInterestWorker(store, None, None, execute_native=cancel)
    with pytest.raises(KeyboardInterrupt):
        worker.run_once(tenant_id="tenant", installation_id="installation", now=NOW)
