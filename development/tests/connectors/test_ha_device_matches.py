"""Registry discovery has no write route. All data is synthetic."""
import pytest

from eva.adapters.local_tokenizer import native_text
from tests.connectors.test_home_assistant_device_context import connected


def inventory():
    areas = [
        {"area_id": "a", "name": "Atelier", "aliases": ["Studio"]},
        {"area_id": "b", "name": "Zolder"},
    ]
    first = {"id": "not-public-1", "area_id": "a", "name": "Audio",
             "name_by_user": "Muziek", "model": "DX-520", "manufacturer": "Fictief",
             "serial_number": "private-serial", "connections": [["mac", "private-mac"]]}
    second = {**first, "id": "not-public-2"}
    base = {"name": "Muziek", "device_id": first["id"], "platform": "example",
            "unique_id": "private-unique", "config_entry_id": "private-config"}
    entities = [
        {**base, "entity_id": "media_player.one", "aliases": ["Stéréo"]},
        {**base, "entity_id": "media_player.two", "device_id": second["id"]},
        {**base, "entity_id": "media_player.other", "platform": "bridge", "area_id": "b"},
        {**base, "entity_id": "switch.power", "original_device_class": "outlet"},
        {"entity_id": "media_player.virtual", "name": "Muziek", "platform": "custom"},
    ]
    states = {
        "media_player.one": {"entity_id": "media_player.one", "state": "playing",
                             "attributes": {"device_class": "receiver", "media_title": "private-title"}},
        "media_player.other": {"entity_id": "media_player.other", "state": "paused",
                               "attributes": {"device_class": "speaker", "friendly_name": "Muziek"}},
        "media_player.unlinked": {"entity_id": "media_player.unlinked", "state": "off",
                                  "attributes": {"friendly_name": "Muziek"}},
    }
    return {"areas": areas, "devices": [first, second], "entities": entities}, states


def test_registry_identity_is_not_inferred_from_names_rooms_or_models():
    reg, states = inventory()
    rows = native_text().ha_device_matches(reg, states, ["muziek"], [])
    by_id = {row["entity_id"]: row for row in rows}
    assert len(rows) == len(by_id) == 6
    first = by_id["media_player.one"]
    second = by_id["media_player.two"]
    assert first["device_ref"] is not None and second["device_ref"] != first["device_ref"]
    assert first["device_ref"] == by_id["media_player.other"]["device_ref"] == by_id["switch.power"]["device_ref"]
    assert first["has_state"] and not second["has_state"]
    assert first["room"] == "Atelier" and by_id["media_player.other"]["room"] == "Zolder"
    assert first["platform"] == "example" and by_id["media_player.other"]["platform"] == "bridge"
    assert first["device_class"] == "receiver" and by_id["switch.power"]["device_class"] == "outlet"
    assert by_id["media_player.virtual"]["device_ref"] is None
    assert by_id["media_player.unlinked"]["device_ref"] is None
    assert not any(token in repr(rows) for token in ("not-public", "private-", "playing", "paused"))
    assert set(first) == {"entity_id", "domain", "name", "room", "model", "manufacturer",
                          "platform", "device_class", "device_name", "has_state", "device_ref"}


def test_terms_are_bound_to_one_role_and_never_blend_devices():
    reg, states = inventory()
    search = native_text().ha_device_matches
    row, = search(reg, states, ["FICTIEF", "dx 520", "stereo", "studio"], ["media_player"])
    assert (row["manufacturer"], row["model"]) == ("Fictief", "DX-520")
    assert search(reg, states, ["bridge", "receiver"], []) == []
    assert search(reg, states, ["Fictief", "5200"], []) == []
    assert search(reg, states, ["speaker", "atelier"], []) == []
    assert search(reg, states, ["muziek"], ["switch"])[0]["entity_id"] == "switch.power"
    assert search(reg, states, ["muziek"], ["lock"]) is None
    assert search(reg, states, [], []) is None
    assert search(reg, states, ["!"], []) is None
    assert search(reg, states, ["private-serial"], []) == []


@pytest.mark.parametrize("flag", [
    {"disabled_by": "user"}, {"hidden_by": "user"}, {"entity_category": "config"},
])
def test_filtered_registry_row_cannot_reappear_through_state(flag):
    registry, states = inventory()
    registry["entities"][0].update(flag)
    assert native_text().ha_device_matches(registry, states, ["receiver"], []) == []


def test_duplicate_registration_and_overflow_cannot_look_like_unique_answers():
    reg, states = inventory()
    reg["entities"].append(dict(reg["entities"][0]))
    search = native_text().ha_device_matches
    assert search(reg, states, ["receiver"], []) is None
    reg["entities"] = [{"entity_id": f"sensor.example_{n}"} for n in range(25)]
    assert search(reg, {}, [], ["sensor"]) is None
    assert len(search({**reg, "entities": reg["entities"][:24]}, {}, [], ["sensor"])) == 24


def test_device_search_fences_queued_changes_once_without_full_inventory(monkeypatch):
    with connected() as (context, socket, errors):
        calls = []
        send = context._send

        def observe(kind, **fields):
            calls.append(kind)
            return send(kind, **fields)

        monkeypatch.setattr(context, "_send", observe)
        monkeypatch.setattr(context, "_inventory", lambda: pytest.fail("unnecessary household inventory"))
        socket.delta({"a": {"media_player.sample": {"s": "off", "lc": 101.0,
                      "a": {"friendly_name": "Receiver", "device_class": "speaker"}}}})
        matches = context.device_matches(["receiver"], ["media_player"])
        assert matches is not None
        row, = matches
        assert calls == ["ping"]
        assert row["entity_id"] == "media_player.sample" and row["device_class"] == "speaker"
        row["name"] = "mutated by caller"
        matches = context.device_matches(["speaker"], ["media_player"])
        assert matches is not None
        fresh, = matches
        assert fresh["name"] == "Receiver"
        monkeypatch.setattr(context, "_stream_current", lambda: False)
        assert context.device_matches(["receiver"], []) is None
    assert not errors and context.device_matches(["receiver"], []) is None
