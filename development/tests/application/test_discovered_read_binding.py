"""Follow a catalog read through the real reply guard, then measure again."""
from dataclasses import replace

import pytest

from eva.adapters.postgres.conversation_actions import PostgresConversationActions
from eva.application.conversation import ConversationActionCall as Call, ConversationActionReceipt as Receipt
from eva.contracts.canonical_json import JsonValue, canonical_sha256
from eva.providers.smart_home_fast_actions import SMART_HOME_LIVE
from tests.application.test_adaptive_controls import command, home
from tests.application.test_reusable_bindings import AGAIN, FIRST, sensor


def discovery(*, source="mcp_gateway_read", ok=True):
    query = "sensor"
    result = {"ok": ok, "query": query, "count": 0, "tools": []}
    evidence = {"source": source, "observation": result, "observation_sha256": canonical_sha256(result)}
    return Receipt(Call("index", "discover_tools", {"query": query}), {
        "status": "verified", "durable": True, "transport": "mcp_gateway",
        "result": result, "proof": {"evidence": evidence},
    })


def test_catalog_then_measurement_learns_only_the_source(monkeypatch, tmp_path):
    flow, provider, model, posts, rows = sensor(monkeypatch, tmp_path)
    assert provider._ha is not None
    provider._ha = replace(provider._ha, effects_enabled=False)
    index = discovery()

    class Catalog:
        def execute(self, turn, call):
            assert call == index.call
            return index

    assert isinstance(flow._actions, PostgresConversationActions)
    monkeypatch.setitem(flow._actions._external_tool_by_action, index.call.name, Catalog())
    reading = Call("meter", SMART_HOME_LIVE.name, {"operation": "read_status", "target": "sensor.p7"})
    choices = iter((index.call, reading))
    monkeypatch.setattr(model, "choose", lambda *_: next(choices))
    assert "1,25 kPa" in flow.respond(command(text=FIRST)).text
    assert len(model.calls) == 2
    assert provider.explicit_action(command("two", AGAIN))
    rows[0]["state"] = "0.96"
    model.calls.clear()
    fresh = flow.respond(command("two", AGAIN))
    assert "0,96 kPa" in fresh.text and not model.calls and not posts
    assert fresh.provider == "eva:direct-command" and fresh.model_usage.model_attempts == 0
    monkeypatch.setattr(provider, "_principal_in_allowlist", lambda _: False)
    assert provider.explicit_action(command("three", AGAIN)) is None


@pytest.mark.parametrize("change", [
    "write", "other", "failed", "error", "digest", "invoke", "missing", "altered", "transient", "partial", "conflict", "denied",
])
def test_discovery_cannot_expand_permissions_or_hide_uncertainty(monkeypatch, tmp_path, change):
    args: dict[str, JsonValue]
    if change == "write":
        _, provider, _, _, _ = home(monkeypatch, tmp_path)
        turn = command()
        args = {"operation": "control_lights", "target": "light.desk", "state": "off"}
    else:
        _, provider, _, _, _ = sensor(monkeypatch, tmp_path)
        turn = command(text=FIRST)
        args = {"operation": "read_status", "target": "sensor.p7"}
    current = provider.execute(turn, Call("chosen", SMART_HOME_LIVE.name, args))
    assert current.output["status"] == "verified"
    index = discovery(ok=change != "error",
                      source="mcp_gateway_invocation_response" if change == "invoke" else "mcp_gateway_read")
    if change == "other":
        index = replace(index, call=replace(index.call, name="another_tool"))
    if change == "failed":
        index = replace(index, output={**index.output, "status": "failed"})
    if change in {"digest", "missing"}:
        proof = {} if change == "missing" else {"evidence": {"source": "mcp_gateway_read",
                 "observation": index.output["result"], "observation_sha256": "0" * 64}}
        index = replace(index, output={**index.output, "proof": proof})
    if change == "altered":
        index = replace(index, output={**index.output, "result": {"ok": True}})
    if change == "transient":
        index = replace(index, output={**index.output, "durable": False})
    if change == "conflict":
        index = replace(index, output={**index.output, "external_state_verified": False})
    if change == "denied":
        current = replace(current, output={**current.output, "action_admitted": False})
    if change == "partial":
        current = replace(current, output={**current.output, "completeness": "partial"})
    assert provider.discovered_read_result(turn, (index, current)) is None
    guard = provider.reply_guard(turn, (index, current))
    assert guard is not None
    guard("Antwoord.")
    assert not (tmp_path / "verified-controls-v1.json").exists()
