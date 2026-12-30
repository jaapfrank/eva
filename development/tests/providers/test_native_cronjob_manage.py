"""Timer rules use a current roster and only release safe fields to the conversation."""
from datetime import datetime, UTC
from uuid import uuid4

import pytest

from eva.adapters.postgres.household_triggers import InMemoryHouseholdTriggerStore
from eva.application.conversation import ConversationActionCall, ConversationConflict, ConversationTurn
from eva.providers.cronjob_manage import (
    CronjobManageConversation, MAX_AGENT_TOKENS, _serialize_trigger, _validate_match_config,
)


NOW = datetime(2026, 10, 24, 12, tzinfo=UTC)


@pytest.fixture
def timers(monkeypatch):
    store = InMemoryHouseholdTriggerStore()
    rows = [{"principal_id": str(uuid4()), "display_name": label, "member_id": label.lower(),
             "status": "active", "role": role}
            for label, role in (("Ann", "gezinshoofd"), ("Bea", "gezin"), ("Cia", "familie_extern"))]
    tool = CronjobManageConversation(store, clock=lambda: NOW, agentmail_owner_principal_id=rows[0]["principal_id"])
    monkeypatch.setattr(tool, "_load_members", lambda: rows)
    monkeypatch.setenv("EVA_CONVERSATION_TIMEZONE", "Asia/Tokyo")

    def execute(index=0, **args):
        turn = ConversationTurn.private(store.scope.tenant_id, store.scope.installation_id,
            rows[index]["principal_id"], "dashboard:binding", "msg", "timer", "2026-10-24T12:00:00Z")
        return tool.execute(turn, ConversationActionCall("id", "cronjob_manage", args)).output

    return store, rows, execute


def test_update_preserves_recipient_pause_and_explicit_timezone(timers):
    store, rows, execute = timers
    item = execute(action="add", message="Tea", target_member=" BEA ", timezone_name="Europe/Amsterdam",
                   fire_at="2026-10-25T02:30:00+02:00", match_config={"_requested_by_recipient": "forged"})["trigger"]
    tid = item["trigger_id"]
    assert item["fire_at"] == "2026-10-25T00:30:00+00:00"
    execute(action="pause", trigger_id=tid)
    before = store.get_trigger(tid)
    assert before.principal_id == rows[1]["principal_id"] and before.match_config == {"_fires": []}
    for changes in ({"message": "Other"}, {"fire_at": "2026-10-25T02:30"}, {"target_member": "Cia"}):
        with pytest.raises(ConversationConflict):
            execute(**{"action": "update", "trigger_id": tid, "fire_at": "2026-10-25T02:30+01:00", **changes})
        assert store.get_trigger(tid) == before
    result = execute(action="update", trigger_id=tid, fire_at="2026-10-25T02:30+01:00", timezone_name=None,
                     cron_expr=None, message=None)["trigger"]
    assert result["timezone_name"] == "Europe/Amsterdam" and result["status"] == "paused"
    assert result["principal_id"] == before.principal_id and result["fire_at"] == "2026-10-25T01:30:00+00:00"
    assert store.get_trigger(tid).action_payload == before.action_payload


def test_cron_uses_installed_zone_and_rejects_bad_expression(timers):
    store, _, execute = timers
    with pytest.raises(ConversationConflict):
        execute(action="add", name="A", trigger_kind="cron", cron_expr="61 * * * *")
    assert not store.list_triggers()
    item = execute(action="add", name="A", trigger_kind=" CRON ", cron_expr="0 9 * * *")["trigger"]
    assert item["timezone_name"] == "Asia/Tokyo" and item["fire_at"] == "2026-10-25T00:00:00+00:00"
    moved = execute(action="update", trigger_id=item["trigger_id"], cron_expr=" 30 9 * * * ")["trigger"]
    assert moved["cron_expr"] == "30 9 * * *" and moved["fire_at"] == "2026-10-25T00:30:00+00:00"


def test_revalidate_role_and_reject_ambiguous_person_even_when_id_matches(timers):
    store, rows, execute = timers
    rows[2]["display_name"] = "Bea"
    with pytest.raises(ConversationConflict, match="Meer dan"):
        execute(action="add", trigger_kind="arrival", target_member="bea", name="bag")
    for index, target in [(1, "Ann"), (2, None), (0, "Cia")]:
        with pytest.raises(ConversationConflict):
            execute(index, action="add", trigger_kind="agentmail", name="Mail", target_member=target)
    rows[0]["role"] = " gezinshoofd "
    with pytest.raises(ConversationConflict):
        execute(action="list")
    rows[0].update(role="gezinshoofd", status="paused")
    with pytest.raises(ConversationConflict):
        execute(action="list")
    assert not store.list_triggers()


@pytest.mark.parametrize("config", [[], {"lead_minutes": True}, {"lead_minutes": 1.0}, {"lead_minutes": 0},
                                    {"lead_minutes": 1441}, {"for_seconds": False}, {"for_seconds": -1},
                                    {"for_seconds": 86401}, {"for_seconds": float("nan")}, {"bad": object()}])
def test_config_rejects_invalid_values(config):
    with pytest.raises(ConversationConflict):
        _validate_match_config(config)


def test_filters_private_fields_before_counting_utf8_bytes():
    exact = {"x": "ë"*1019 + "a"}
    assert _validate_match_config({**exact, "_fires": ["untrusted"]}) == exact
    with pytest.raises(ConversationConflict, match="te groot"):
        _validate_match_config({"x": exact["x"]+"a"})
    assert _validate_match_config({"for_seconds": 0.5, "lead_minutes": 1440}) == {
        "for_seconds": 0.5, "lead_minutes": 1440}


@pytest.mark.parametrize("state", ["claimed", "executing", "executed"])
def test_updates_never_race_claims_or_return_private_state(timers, state):
    store, rows, execute = timers
    row = store.add_trigger(principal_id=rows[0]["principal_id"], trigger_kind="cron", name="weekly",
        cron_expr="0 9 * * *", now=NOW, match_config={
            "_fires": [{"token": "private", "single": False, "state": state}],
            "_condition": {"status": "ok", "checked_at": NOW.isoformat(), "detail": "private"}})
    with pytest.raises(ConversationConflict, match="al verwerkt"):
        execute(action="update", trigger_id=row.trigger_id, cron_expr="30 9 * * *")
    assert row == store.get_trigger(row.trigger_id)
    view = _serialize_trigger(row, NOW)
    assert "private" not in repr(view) and view["last_outcome"] == state
    assert view["last_condition"] == {"status": "ok", "checked_at": NOW.isoformat()}


def test_payload_bounds_and_invalid_agent_request(timers):
    store, _, execute = timers
    refused = execute(action="add", execution_mode="agent", prompt="work")
    assert refused["action_admitted"] is False
    with pytest.raises(ConversationConflict):
        execute(action="add", name="test", trigger_kind="webhook", max_tokens=True)
    assert not store.list_triggers()
    result = execute(action="add", message="é"*810, trigger_kind="webhook", max_tokens=MAX_AGENT_TOKENS+1)
    item = store.get_trigger(result["trigger"]["trigger_id"])
    assert item.name == "é"*160
    assert item.action_payload == {"message": "é"*800, "max_tokens": MAX_AGENT_TOKENS}
