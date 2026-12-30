"""Controller-local state and classification, without a provider request."""
from types import SimpleNamespace

import pytest

from eva.adapters.model.contracts import (
    ConversationModelError,
    ConversationModelInputBudgetExceeded,
)
from eva.adapters.model.openai_codex_provider import CodexProviderError
from eva.application.task_runtime import engine
from eva.bootstrap.optional_model_providers import (
    OptionalConversationModel,
    _extract_retry_after_seconds,
    _is_failover_eligible_error,
)


def test_native_cooldowns_never_shorten_and_expire_in_insertion_order():
    state = engine().ProviderCooldowns()
    for i in range(64):
        state.mark(str(i), 4, "busy", 0)
    state.mark("0", 8, "busy", 0)
    state.mark("0", 1, "busy", 0)
    state.mark("other", 400, "busy", 1)
    assert state.remaining("0", 1) == 7
    assert state.remaining("1", 1) == 0
    assert state.remaining("2", 1) == 3
    assert state.remaining("other", 1) == 300
    assert state.remaining("0", 8) == 0
    assert state.remaining("0", 1) == 0
    assert engine().ProviderCooldowns().remaining("2", 1) == 0
    state.clear("other")
    assert state.remaining("other", 1) == 0


def test_only_admitted_connections_ordered_and_cooling_routes_last():
    delays = {"first": 0, "second": 0, "preferred": 0, "busy": 25}
    control = SimpleNamespace(
        budget_blocked=lambda row: row["blocked"], cooldown_remaining=delays.__getitem__,
    )
    model = OptionalConversationModel(None, control)
    rows = {name: {"blocked": False, "kind": "preferred" if name == "preferred" else "other",
                       "enabled": True, "check_state": "ready"} for name in delays}
    for key, value in (("blocked", True), ("enabled", False), ("check_state", "unknown")):
        rows[key] = {**rows["first"], key: value}
    rows["exclude"] = rows["first"]

    def order():
        return model._ready_cloud_failover_ids(
            {"connections": rows}, preferred_kind="preferred", exclude_id="exclude",
        )

    assert order() == ["preferred", "first", "second"]
    delays.update(first=20, second=20, preferred=22)
    assert order() == ["first", "second", "preferred", "busy"]


@pytest.mark.parametrize("value, expected", [(True, 60), (0, 5), (21.5, 21.5), (800, 300)])
def test_retry_delay_from_bounded_cause_chain(value, expected):
    err = CodexProviderError("rate_limited")
    err._diagnostic = {"retry_after_seconds": value}
    outer = ConversationModelError("429")
    outer.__cause__ = err
    err.__context__ = outer
    assert _extract_retry_after_seconds(outer, default=60) == expected
    for _ in range(5):
        newer = RuntimeError()
        newer.__cause__ = outer
        outer = newer
    assert _extract_retry_after_seconds(outer, default=60) == 60


def test_typed_failure_and_protocol_rejection_override_retry_words():
    assert not _is_failover_eligible_error(ConversationModelInputBudgetExceeded("429"))
    assert not _is_failover_eligible_error(ConversationModelError("GePAUZEERD bij 429"))
    assert not _is_failover_eligible_error(ConversationModelError("Archive binding: deadline"))
    assert _is_failover_eligible_error(ConversationModelError("HTTP 502"))
    error = ConversationModelError("timeout")
    error.__cause__ = CodexProviderError("protocol")
    assert not _is_failover_eligible_error(error)
    error.__cause__ = CodexProviderError("credentials_rejected")
    assert _is_failover_eligible_error(error)
