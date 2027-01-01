"""Data-only regression checks for native journal decisions, without provider I/O."""
from datetime import UTC, datetime, timedelta
import json
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import UUID, uuid5

import pytest

from eva.adapters.postgres.action_chain_ledger import ActionChainCorrupt
from eva.application.conversation import (
    ConversationConflict, ConversationExecutionLimitReached, ConversationModelUsage,
    ConversationTurn, _bounded_reply_text,
)
from eva.application.task_runtime import engine
from eva.contracts.canonical_json import canonical_sha256


def event(name, **data):
    return SimpleNamespace(event_type=name, payload={"data": data})


def test_reloading_an_admitted_budget_preserves_the_original_limit():
    native = engine()
    assert native.journal_limit([{}, {"maximum_requests": 3}], 8) == 3
    with pytest.raises(ConversationExecutionLimitReached):
        native.journal_limit([{}, {"maximum_requests": 2}], 8)
    with pytest.raises(ConversationConflict, match="limit is invalid"):
        native.journal_limit([{"maximum_requests": True}], 8)


def test_unknown_usage_is_never_replaced_by_a_successful_replay():
    native = engine()
    identity = {"message_id": "original", "conversation_id": "topic", "principal_id": "owner"}
    first = event("CONVERSATION_MODEL_ADMITTED", **identity, request_id="one", maximum_requests=3)
    usage = ConversationModelUsage.unmeasured()
    expected = native.journal_result([first], identity, "one", usage, "succeeded", None)
    assert expected["usage"]["input_tokens"] is None
    del expected["outcome"]
    saved = [first, event("CONVERSATION_MODEL_RECORDED", **expected)]
    assert native.journal_result(saved, identity, "one", usage, "succeeded", None) is None
    measured = ConversationModelUsage.measured(tool_calls=0, input_tokens=0, output_tokens=0)
    with pytest.raises(ConversationConflict, match="result differs"):
        native.journal_result(saved, identity, "one", measured, "succeeded", None)


def test_completion_and_memory_digest_bind_the_same_model_admission():
    native = engine()
    turn = ConversationTurn.private("tenant", "home", "owner", "dashboard:one", "request", "Lees", "2026-04-04T06:00:00Z")
    first = event("CONVERSATION_MODEL_ADMITTED", principal_id=turn.principal_id,
                  conversation_id=turn.conversation_id, message_id=turn.message_id,
                  request_id="one", maximum_requests=3)
    usage = ConversationModelUsage.unmeasured()
    result = native.journal_result([first], turn, "one", usage, "succeeded", True)
    assert result["local_stream_closed"] is True
    assert native.journal_model_memory([first], turn, "one", "a" * 64) == {
        "principal_id": "owner", "conversation_id": "dashboard:one", "message_id": "request",
        "request_id": "one", "style_mirror_sha256": "a" * 64,
    }
    with pytest.raises(ConversationConflict, match="matching admission"):
        native.journal_model_memory([first], turn, "other", "a" * 64)
    with pytest.raises(ConversationConflict, match="admission differs"):
        native.journal_result([first], turn, "other", usage, "succeeded", True)
    assert first.payload["data"]["maximum_requests"] == 3


@pytest.mark.parametrize("reason", [None, "person_byte_limit_reached"])
def test_retention_replays_only_the_matching_receipt(reason):
    native = engine()
    turn = ConversationTurn.private("tenant", "home", "owner", "dashboard:one", "request", "Lees", "2026-04-04T06:00:00Z")
    data = native.journal_retention(turn, "source", reason)
    name = data["kind"].upper()
    events = [event(name, **data), event("UNRELATED")]
    assert native.journal_retained(events, data, name, False)
    different = {**data, "document_id": "other"}
    with pytest.raises(ConversationConflict, match="replay differs"):
        native.journal_retained(events, different, name, False)
    assert not native.journal_retained(events, different, name, True)


def test_pending_indexed_action_probes_only_one_shared_thread():
    native = engine()
    turn = ConversationTurn.private("tenant", "home", "owner", "dashboard:one", "request", "Lees", "2026-04-04T06:00:00Z")
    timeline = SimpleNamespace(events=Mock(return_value=()))
    host = SimpleNamespace(action_names=("one", "two", "three"), _thread_id=Mock(return_value="shared"),
                           _timeline=Mock(return_value=timeline))
    assert native.journal_pending(host, turn, 3) is None
    host._thread_id.assert_called_once_with(turn, "one", 3)
    timeline.events.assert_called_once_with("shared")


def test_waiting_goals_share_one_instruction_and_keep_each_current_source():
    turn = ConversationTurn.private("tenant", "home", "owner", "dashboard:one", "request", "Lees", "2026-04-04T06:00:00Z")
    observed = datetime(2026, 4, 4, 6, tzinfo=UTC)
    goals = [
        SimpleNamespace(owner_id="owner", description=f"Afspraak {i}\n‘één’", wake=SimpleNamespace(
            deadline=observed + timedelta(hours=i), provider="ha", resource=f"device:{i}",
            field="status", expected_value=f"waarde {i}",
        )) for i in range(1, 5)
    ]
    store = SimpleNamespace(waiting=Mock(return_value=(*goals, SimpleNamespace(owner_id="other"))))
    host = SimpleNamespace(
        _engine=None, _tool_scope=SimpleNamespace(get=lambda: None), _external_tools=(),
        _timeline=lambda _: SimpleNamespace(events=lambda _: (), list_checkpoints=lambda **_: ()),
        _document_episode_thread_id=lambda _: "thread", _current_document_task=lambda _: None,
        _timestamp=lambda _: observed, _durable_goal_provider="ha", _durable_goal_store=lambda _: store,
    )
    line, = engine().journal_context(host, turn)
    store.waiting.assert_called_once_with(observed_before=observed, limit=32)
    assert line.count("Beantwoord een losse tussenvraag normaal") == 1
    assert "afgerond of geannuleerd" in line
    assert json.loads(line[line.index("["):]) == [
        [f"Afspraak {i}\n‘één’", f"2026-04-04T{6 + i:02}:00:00Z", "ha", f"device:{i}", "status", f"waarde {i}"]
        for i in (2, 3, 4)
    ]
    store.waiting.return_value = (SimpleNamespace(owner_id="other"),)
    assert engine().journal_context(host, turn) == ()


def test_chain_read_must_be_released_and_have_the_matching_proof():
    native = engine()
    plan_id = UUID(int=1)
    definition = {"operation": "lamp.state"}
    plan = SimpleNamespace(generation=1)
    step = SimpleNamespace(step_id="read", kind="read", operation="lamp.state",
                           depends_on=("first",), model_dump=lambda **kw: definition)
    parent = SimpleNamespace(episode_id=UUID(int=2), retention_policy_id="one", retention_until=60, created_at=1)
    child = SimpleNamespace(**vars(parent), plan_step_id=uuid5(plan_id, "step:read"), state="succeeded",
        operation=step.operation, generation=1, revision=4, read_intent_id=UUID(int=3),
        effect_intent_id=None, updated_at=2, outcome_ref="read-observation:one", effect_class="read",
        step_definition=definition, step_definition_sha256=bytes.fromhex(canonical_sha256({"operation": "lamp.state"})),
        dependency_step_ids=[UUID(int=4)])
    args = (parent, plan, plan_id, "c" * 64, step, child, {"first": UUID(int=4)})
    assert native.journal_step(*args)[0] == "read"
    for field, altered in (("revision", 3), ("outcome_ref", "unverified"), ("dependency_step_ids", [])):
        original = getattr(child, field)
        setattr(child, field, altered)
        with pytest.raises(ActionChainCorrupt):
            native.journal_step(*args)
        setattr(child, field, original)


def test_bound_preserves_paragraph_and_closed_fence():
    prefix = "Start.\n\n~~~\nVeilig voorbeeld.\n~~~"
    text = prefix + "\n\n" + "lang " * 120
    assert _bounded_reply_text(text, 20).endswith("\n\n" + prefix)
    assert _bounded_reply_text(text, 160) == text
    assert "voorbeeld" not in _bounded_reply_text(text.replace("~~~\n\n", "\n\n"), 20)


def test_replayed_call_requires_an_exact_permit_and_unexpired_deadline():
    now = datetime(2026, 12, 1, tzinfo=UTC)
    created = now - timedelta(seconds=2)
    state = SimpleNamespace(cancelled_before_call=False, intent=SimpleNamespace(deadline="2026-12-01T00:00:01Z"))
    previous = event("ACTION_CHAIN_EFFECT_DISPATCH_AUTHORIZED", step_id="lamp")
    previous.occurred_at = created
    started = event("ACTION_CHAIN_EFFECT_PROVIDER_CALL_STARTED", step_id="lamp",
                    provider_call_started_at="2026-12-01T00:00:00Z")
    started.occurred_at = now
    point = SimpleNamespace(phase="action_chain_effect_provider_call_started", status="waiting_for_proof",
                            updated_at=now)
    check = engine().journal_effect_history
    args = (state, None, SimpleNamespace(created_at=created), {"step_id": "lamp"}, started, point)
    check(*args, previous, ActionChainCorrupt)
    with pytest.raises(ActionChainCorrupt, match="timeline binding"):
        check(*args, None, ActionChainCorrupt)
    state.intent.deadline = "2026-12-01T00:00:00Z"
    with pytest.raises(ActionChainCorrupt, match="timeline binding"):
        check(*args, previous, ActionChainCorrupt)


def test_late_verification_cannot_substitute_released_steps():
    expected = {"released_step_ids": ["proven"]}
    verified = event("STATE_VERIFIED", **expected)
    verified.occurred_at = 1
    point = SimpleNamespace(phase="action_chain_effect_state_verified", status="completed", updated_at=1)
    args = (verified, point, SimpleNamespace(updated_at=1), expected, ActionChainCorrupt)
    engine().journal_effect_verified(*args)
    verified.payload["data"]["released_step_ids"] = ["other"]
    with pytest.raises(ActionChainCorrupt, match="timeline binding"):
        engine().journal_effect_verified(*args)


def test_silent_completion_cannot_skip_a_changed_receipt_or_configuration():
    native = engine()
    receipt = SimpleNamespace(call=SimpleNamespace(name="read"))
    first = event("TOOL_REQUEST_ADMITTED", request_tool_configuration_sha256="one")
    timeline = SimpleNamespace(events=Mock(return_value=(first, event("STATE_VERIFIED"))))
    allowed = Mock(return_value=True)
    host = SimpleNamespace(_planner=SimpleNamespace(silent_completion_allowed=allowed), action_names=("read",),
                           _ensure_running=Mock(), _thread_id=Mock(return_value="thread"),
                           _timeline=Mock(return_value=timeline), _event_data=lambda row: row.payload["data"],
                           _configuration_sha256="changed", _receipt=Mock(return_value=None))
    with pytest.raises(ConversationConflict, match="configuration changed"):
        native.journal_permit(host, None, [receipt], True)
    host._configuration_sha256 = "one"
    with pytest.raises(ConversationConflict, match="receipt changed"):
        native.journal_permit(host, None, [receipt], True)
    allowed.assert_not_called()
    host._receipt.return_value = receipt
    assert native.journal_permit(host, None, [receipt], True)
    allowed.assert_called_once_with(None, receipt)


def test_progressed_dependency_must_have_a_release_from_either_kind_of_step():
    row = SimpleNamespace(plan_step_id=UUID(int=2), effect_class="effect", state="running",
                          revision=2, dependency_step_ids=[UUID(int=1)])
    proof = Mock()
    latest = Mock(return_value=event("ACTION_CHAIN_EFFECT_DEPENDENCIES_RELEASED"))
    args = ("read", UUID(int=3), None, "chain", [row], [], proof, latest, {})
    with pytest.raises(ActionChainCorrupt, match="dependent step progress"):
        engine().journal_advances(*args, set(), ActionChainCorrupt)
    assert engine().journal_advances(*args, {row.plan_step_id}, ActionChainCorrupt) == (None, {row.plan_step_id})
    latest.assert_called_once()
    proof.assert_not_called()


def test_terminal_read_requires_a_started_call_inside_the_grant():
    attempt = SimpleNamespace(state="observed", read_attempt_id="a", read_intent_id="i", request_sha256="q")
    now = datetime(2026, 12, 1, tzinfo=UTC)
    row = SimpleNamespace(created_at=now, deadline=now + timedelta(seconds=2))
    point = SimpleNamespace(updated_at=now + timedelta(seconds=4))
    data = {"provider_profile_revision": 1, "provider_call_started_at": "2026-12-01T00:00:02Z"}
    args = (attempt, row, {}, {"request": "one"}, data, event("ACTION_CHAIN_READ_OBSERVED"), point)
    check = engine().journal_read_stage
    with pytest.raises(ActionChainCorrupt, match="call-start time"):
        check(*args, True, ActionChainCorrupt)
    data["provider_call_started_at"] = "2026-12-01T00:00:01Z"
    result = check(*args, True, ActionChainCorrupt)
    assert result["provider_call_started_at"] == data["provider_call_started_at"]
    assert result["read_attempt_payload_sha256"] == canonical_sha256({"request": "one"})
    with pytest.raises(ActionChainCorrupt, match="cannot be terminal"):
        check(*args, False, ActionChainCorrupt)


def test_failed_read_cannot_have_a_durable_observation():
    check = engine().journal_read_observation
    check([], None, "policy", None, ActionChainCorrupt)
    with pytest.raises(ActionChainCorrupt, match="failed terminal read"):
        check([object()], None, "policy", None, ActionChainCorrupt)
