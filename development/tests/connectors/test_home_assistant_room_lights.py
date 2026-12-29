"""Room-light resolution and frozen multi-target receipts without physical effects."""
import asyncio
import hashlib
from types import SimpleNamespace

import pytest
from eva.adapters.connectors import home_assistant as module
from eva.adapters.connectors.home_assistant import HomeAssistantConfig, HomeAssistantToolAdapter
from eva.application.conversation import ConversationActionCall, ConversationClarificationRequired
from eva.application.orchestration import ToolRequest


def fixture(monkeypatch, *, grouped=False):
    states = [{"entity_id": "light." + name, "state": "off", "attributes": {"friendly_name": label}}
              for name, label in [("a", "Ceiling"), ("b", "Wall"), ("ring", "LED ring")]]
    if grouped:
        states.append({"entity_id": "light.woonkamer", "state": "off", "attributes": {"friendly_name": "Woonkamer"}})
    inventory = {"areas": [{"area_id": "terrace", "name": "Overkapping"}], "entities": [
        {"entity_id": row["entity_id"], "domain": "light", "area_id": "terrace", "disabled": False,
         "entity_category": "config" if row["entity_id"] == "light.ring" else None}
        for row in states]}
    async def read_inventory():return inventory
    adapter = HomeAssistantToolAdapter(HomeAssistantConfig("http://ha.test", "synthetic"), household_inventory=read_inventory)
    monkeypatch.setattr(adapter, "_light_catalog_sync", lambda: states)
    return adapter, states, inventory


def prepare(adapter, target, *, allowed=None):
    allowed = frozenset((name, "turn_on") for name in ("light.a", "light.b", "light.ring", "light.woonkamer")) if allowed is None else allowed
    planner = adapter.conversation_effect_planner(allowlist=allowed,
        principal_sha256_allowlist=frozenset({hashlib.sha256(b"owner").hexdigest()}))
    return asyncio.run(planner.prepare(SimpleNamespace(principal_id="owner"),
        ConversationActionCall("call", "set_home_assistant_light", {"target": target, "state": "on"})))


def test_natural_plural_uses_existing_named_group_without_changing_single_contract(monkeypatch):
    adapter, _, _ = fixture(monkeypatch, grouped=True)
    result = prepare(adapter, "lampen in de woonkamer")
    assert result.tool_name == "home_assistant.light.turn_on"
    assert result.arguments["entity_id"] == "light.woonkamer"


def test_room_uses_registry_members_and_preserves_explicit_diagnostic_control(monkeypatch):
    adapter, _, _ = fixture(monkeypatch)
    result = prepare(adapter, "lampen in de overkapping")
    assert result.arguments["entity_ids"] == ["light.a", "light.b"]
    assert result.expected_proof == {"entity_ids": ["light.a", "light.b"], "state": "on"}
    assert prepare(adapter, "LED ring").arguments["entity_id"] == "light.ring"
    with pytest.raises(ConversationClarificationRequired):
        prepare(adapter, "overkapping", allowed=frozenset({("light.a", "turn_on")}))


@pytest.mark.parametrize("area", [True, False])
def test_unavailable_room_or_named_member_never_becomes_partial_success(monkeypatch, area):
    adapter, states, inventory = fixture(monkeypatch)
    states[1]["state"] = "unavailable"
    if not area:
        inventory["areas"] = []
        for row in states[:2]:row["attributes"]["friendly_name"] = "Overkapping " + row["entity_id"]
    with pytest.raises(ConversationClarificationRequired):prepare(adapter, "overkapping")


@pytest.mark.parametrize("partial", [False, True])
def test_group_dispatch_and_readback_freeze_ids_without_repeating_failed_effects(monkeypatch, partial):
    adapter, _, _ = fixture(monkeypatch)
    prepared = prepare(adapter, "overkapping")
    command = ToolRequest("thread", "operation", "checkpoint", prepared.tool_name,
                          prepared.arguments, prepared.expected_proof)
    sent = []
    def send(**kwargs):
        identifier = kwargs["entity_id"]; sent.append(identifier)
        if partial and identifier == "light.b":raise module.HomeAssistantMcpError("synthetic uncertain response")
        return {}
    monkeypatch.setattr(module, "call_assist_effect", send)
    async def state(*, entity_id):return {"entity_id": entity_id, "state": "on"}
    monkeypatch.setattr(adapter, "state", state)
    dispatch = asyncio.run(adapter.execute(command))
    result = asyncio.run(adapter.observe(command, dispatch))
    assert result.disposition == ("conflict" if partial else "verified")
    assert asyncio.run(adapter.observe(command, None)).disposition == "conflict"
    assert sorted(sent) == ["light.a", "light.b"]


def test_native_room_vocabulary_stable_ties_and_availability():
    from eva.adapters.connectors.home_assistant_rooms import (
        detect_room_in_text, normalize_room_tokens, rank_ha_entities, score_entity_match,
    )

    assert detect_room_in_text("Kantoorhoek en HAL") == "gang"
    assert detect_room_in_text("wc_licht") == ""
    raw, room, tokens = normalize_room_tokens("Lamp in de huiskamer")
    assert room == "woonkamer" and tokens[:2] == (raw, "huiskamer")
    assert len(set(tokens)) == len(tokens)
    assert score_entity_match({"attributes": {"friendly_name": "Woonkamer"}}, raw, tokens,
                              canonical_room=room) == 100
    rows = [{"entity_id": "climate." + name, "state": state, "attributes": {"friendly_name": "Straße"}}
            for name, state in (("home", "heat"), ("z", "heat"), ("a", "heat"),
                                ("x", "unknown"), ("y", "unavailable"))]
    ranked = rank_ha_entities(rows, "climate.", "STRASSE", exclude_unknown=True,
                              exclude_unavailable=True, deprioritize_climate_home=True)
    assert ranked == [rows[1], rows[2], rows[0]]
    assert ranked[0] is rows[1]
    assert rank_ha_entities(rows, "climate.", "alles") == rows


def test_native_matching_protects_ring_and_keeps_ambiguous_calendars():
    from eva.adapters.local_tokenizer import native_text

    native = native_text()
    rows = [{"entity_id": key} for key in ("light.desk", "switch.desk_led_ring", "sensor.desk")]
    assert native.ha_matches(rows, "desk", (), domains={"switch", "light"}, lights=True) == [(60, rows[0])]
    calendars = [("calendar.one", "Jan Werkt"), ("calendar.two", "Jan Werk"), ("calendar.three", "Jan")]
    assert native.ha_calendar(calendars, "calendar.two") == [calendars[1]]
    assert native.ha_calendar(calendars, "jan") == [calendars[2]]
    assert native.ha_calendar(calendars[:2], "jan") == calendars[:2]
    assert native.ha_calendar(calendars, "werk") == [calendars[1]]
    assert native.ha_calendar(calendars, "!") == []


def test_short_room_codes_require_boundaries_or_dutch_compounds():
    from eva.adapters.connectors.home_assistant_rooms import (
        AmbiguousHomeTarget, normalize_room_tokens, rank_ha_entities,
    )

    for target, canonical in (("halogeen", "halogeen"), ("combimagnetron", "combimagnetron"),
                              ("hallamp", "gang"), ("lamp_mb", "slaapkamer"),
                              ("tuinverlichting", "buiten"), ("woonkamerlamp", "woonkamer")):
        assert normalize_room_tokens(target)[1] == canonical
    rows = [{"entity_id": "light.halogeen"}, {"entity_id": "light.combimagnetron"}]
    for room in ("gang", "slaapkamer"):
        assert not rank_ha_entities(rows, "light.", room)
    assert rank_ha_entities(rows, "light.", "light.halogeen", unique=True) == rows[:1]
    assert not rank_ha_entities(rows, "light.", "light.missing")
    rows[0]["state"] = "unavailable"
    assert not rank_ha_entities(rows, "light.", "light.halogeen", exclude_unavailable=True)
    with pytest.raises(AmbiguousHomeTarget):
        rank_ha_entities(rows, "light.", "alle", unique=True)


def test_native_target_precedence_uses_full_casefold_and_rejects_ties(monkeypatch):
    adapter, rows, _ = fixture(monkeypatch)
    rows[0]["attributes"]["friendly_name"] = "Straße"
    rows[1]["attributes"]["friendly_name"] = "Straße lampje"
    assert asyncio.run(adapter.resolve_light_targets("STRASSElamp"))[0]["entity_id"] == "light.a"
    rows[1]["attributes"]["friendly_name"] = "StraßeLamp"
    assert asyncio.run(adapter.resolve_light_targets("STRASSElamp"))[0]["entity_id"] == "light.b"
    rows[0]["attributes"]["friendly_name"] = "Strásselamp"
    with pytest.raises(ValueError, match="ambiguous"):
        asyncio.run(adapter.resolve_light_targets("STRASSElamp"))


def test_native_automation_batch_shares_snapshot_but_keeps_per_request_domains(monkeypatch):
    adapter, rows, _ = fixture(monkeypatch)
    rows.extend([
        {"entity_id": "switch.terras", "attributes": {"friendly_name": "Terras kachel"}, "state": "on"},
        {"entity_id": "sensor.terras", "attributes": {"friendly_name": "Terras heater"}, "state": "18"},
        {"entity_id": "switch.terras2", "attributes": {"friendly_name": "Terras heater tweede"}, "state": "off"},
    ])
    monkeypatch.setattr(adapter, "_state_catalog_sync", lambda: rows)
    first, second = asyncio.run(adapter.resolve_entities((
        ("terras verwarming", ("sensor",)), ("terras verwarming", ("switch",)),
    )))
    assert first["entity_id"] == "sensor.terras" and first["state"] == "18"
    assert second["entity_id"] == "switch.terras"
    with pytest.raises(ValueError, match="ambiguous"):
        asyncio.run(adapter.resolve_entities((("terras verwarming", ("switch", "sensor")),)))


def test_native_group_proof_is_bound_to_order_and_service():
    from eva.adapters.local_tokenizer import native_text

    args = {"domain": "light", "service": "turn_on", "entity_ids": ["light.a", "light.b"]}
    proof = {"entity_ids": ["light.a", "light.b"], "state": "on"}
    command = SimpleNamespace(arguments=args, expected_proof=proof, tool_name="home_assistant.light_group.turn_on")
    assert native_text().ha_light_group(command) == ("turn_on", args["entity_ids"])
    for changed in ({"state": "off"}, {"entity_ids": ["light.b", "light.a"]}, {"extra": True}):
        command.expected_proof = {**proof, **changed}
        with pytest.raises(ValueError, match="binding differs"):
            native_text().ha_light_group(command)


def test_native_recorder_reorders_series_without_copying_rows():
    from eva.adapters.local_tokenizer import native_text

    a, b = [{"entity_id": "light.a"}], [{"entity_id": "light.b"}]
    ids = ("light.a", "light.b")
    ordered = native_text().ha_partition_history([b, a], ids)
    assert ordered[0][0] is a and ordered[1][0] is b
    with pytest.raises(RuntimeError, match="unique admitted entity"):
        native_text().ha_partition_history([a, a], ids)
