"""Scoped chain writes with a synthetic locked row and no provider I/O."""

from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
from sqlalchemy.dialects import postgresql

from eva.adapters.postgres import action_chain_leases as leases
from eva.adapters.postgres import action_chain_ledger as ledger
from eva.adapters.postgres.operational_timeline import TimelineScope

NOW = datetime(2026, 12, 1, 10, tzinfo=UTC)
END = "2026-12-01T10:01:00Z"


def store():
    engine = Mock()
    engine.url.get_backend_name.return_value = "postgresql"
    return leases.PostgresActionChainLeases(engine, TimelineScope(uuid4(), uuid4()))


def test_claim_uses_one_locked_row_and_keeps_scope_and_deadline(monkeypatch):
    worker, connection = store(), Mock()
    monkeypatch.setattr(worker._engine, "begin", Mock(return_value=nullcontext(connection)))
    monkeypatch.setattr(worker, "_scope", Mock())
    row = SimpleNamespace(current_plan_id=uuid4(), attention_id=uuid4(), state="pending", not_before=NOW)
    connection.execute.return_value.one_or_none.return_value = row
    step = ledger.StoredActionChainStep("step", uuid4(), (), "ready", None)
    chain = SimpleNamespace(steps=(step,), attention=SimpleNamespace(deadline=END))
    monkeypatch.setattr(worker._ledger, "load_in_transaction", Mock(return_value=chain))
    append = Mock(return_value=4)
    monkeypatch.setattr(leases, "write_action_chain_attention", append)
    claim = worker.claim_next(worker_id="worker-1", now=NOW, lease_seconds=120)
    assert claim == leases.ActionChainClaim(row.attention_id, row.current_plan_id, step.plan_step_id,
                                          "step", 4, "worker-1", NOW + timedelta(minutes=1))
    connection.execute.assert_called_once()
    query = connection.execute.call_args.args[0].compile(dialect=postgresql.dialect())
    assert "FOR UPDATE OF attention_items SKIP LOCKED" in str(query)
    assert {worker._scope_value.tenant_id, worker._scope_value.installation_id} <= set(query.params.values())
    assert append.call_args.args[-1] is row


@pytest.mark.parametrize("state,revision", [("ready", 1), ("ready", 2), ("running", 3)])
def test_step_transition_retains_exact_scope_revision_and_explicit_predicates(state, revision):
    worker, step, intent = store(), uuid4(), uuid4()
    c = ledger.plan_steps.c
    statement = worker._step_update(step, state, revision, NOW)
    if state == "running":
        statement = statement.where(c.effect_intent_id == intent).values(state="cancelled")
    else:
        statement = statement.where(c.effect_intent_id.is_(None)).values(state="running", effect_intent_id=intent)
    query = statement.compile(dialect=postgresql.dialect())
    params = query.params
    assert {worker._scope_value.tenant_id, worker._scope_value.installation_id, step, intent, state,
            revision, NOW} <= set(params.values())
    assert params["revision"] == revision + 1
    assert "effect_intent_id" in str(query).split("WHERE")[1]


def test_child_event_uses_the_locked_revision_and_original_plan_deadline(monkeypatch):
    worker, connection = store(), Mock()
    checkpoint = Mock(thread_id="chain-step:fixture", revision=6)
    append = Mock()
    monkeypatch.setattr(ledger, "transition_timeline_thread", append)
    worker._record_step(connection, Mock(plan=SimpleNamespace(deadline=END)), checkpoint,
                        "retry:2", NOW, phase="action_chain_step_admitted", status="failed",
                        event_type="ACTION_CHAIN_STEP_RETRY_FAILED", data={}, retry_count=2,
                        last_error_fingerprint="e" * 64)
    append.assert_called_once_with(connection, worker._scope_value,
        thread_id=checkpoint.thread_id, operation_id=checkpoint.thread_id, expected_revision=6,
        checkpoint_id="checkpoint:chain-step:fixture:retry:2", deadline=NOW + timedelta(minutes=1),
        occurred_at=NOW, phase="action_chain_step_admitted", status="failed",
        event_type="ACTION_CHAIN_STEP_RETRY_FAILED", data={}, retry_count=2, last_error_fingerprint="e" * 64)
