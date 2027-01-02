"""Offline place resolution through the actual provider projection, with fictional records."""
from types import SimpleNamespace
from unittest.mock import Mock
import hashlib

import pytest

from eva.application.household_head_settings import HouseholdHeadSettings
from eva.application.provider_context import collect_provider_context
from eva.operations.home_zone import zone_town
from eva.providers.home_assistant import HomeAssistantProviderSettings
from eva.providers.smart_home_fast_actions import SmartHomeFastActions
from tests.application.test_fast_smart_home_and_stage_show import _private_turn
from tools.update_home_towns import install


def place(name, start, status="Woonplaats aangewezen"):
    ring = [[start, 51], [start + 1, 51], [start + 1, 53], [start, 53], [start, 51]]
    return {"properties": {"woonplaats": name, "identificatie": name, "status": status},
            "geometry": {"type": "MultiPolygon", "coordinates": [[ring]]}}


def home(x):
    return {"entity_id": "zone.home", "state": "0", "attributes": {
        "latitude": 52.125, "longitude": x, "friendly_name": "Thuis", "persons": ["person.private"]}}


def test_offline_resolution_reacts_to_moves_and_atomic_refresh(tmp_path, monkeypatch):
    monkeypatch.setenv("EVA_DATA_DIR", str(tmp_path))
    directory = tmp_path / "geo"
    assert zone_town(home(4.5)) == ""
    assert install(directory, [place("West", 4), place("Oost", 5),
                               place("Oud", 4, "Woonplaats ingetrokken")], minimum=2) == 2
    assert zone_town(home(4.5)) == "West" and zone_town(home(5.5)) == "Oost"
    for row in (None, {}, home(False), home(5), {**home(4.5), "state": "unavailable"},
                {**home(4.5), "entity_id": "zone.school"}):
        assert zone_town(row) == ""
    with pytest.raises(ValueError):
        install(directory, [place("Fout", 4)], minimum=2)
    assert zone_town(home(4.5)) == "West"
    install(directory, [place("Nieuw", 4)], minimum=1)
    assert zone_town(home(4.5)) == "Nieuw"
    (directory / "towns.sqlite").unlink()
    assert zone_town(home(4.5)) == ""


def test_only_current_verified_resident_gets_town_without_sensor_data(tmp_path, monkeypatch):
    monkeypatch.setenv("EVA_DATA_DIR", str(tmp_path))
    install(tmp_path / "geo", [place("Testdorp", 4)], minimum=1)
    turn = _private_turn("Waar wonen we?")
    digest = hashlib.sha256(turn.principal_id.encode()).hexdigest()
    settings = HomeAssistantProviderSettings("http://fixture.invalid", "fixture", False, (), (digest,), ())
    reader = Mock(return_value=home(4.5))
    source = SmartHomeFastActions(settings, device_context=SimpleNamespace(home_zone=reader))
    resident = dict(allowed=True, speaker_role="gezin", member_id="resident", home_location="",
                    person_principal_id=turn.principal_id)
    profile = Mock(return_value=resident)
    monkeypatch.setattr(HouseholdHeadSettings, "build_turn_context", profile)
    for role in ("gezin", "gezinshoofd"):
        profile.return_value = dict(resident, speaker_role=role)
        note, = collect_provider_context([source], turn)
        assert "Testdorp" in note and "52.125" not in note and "person.private" not in note
    reader.reset_mock()
    for change in (dict(allowed=False), dict(member_id=""), dict(person_principal_id="other"), dict(home_location="Eigen"),
                   dict(speaker_role="gast"), dict(speaker_role="familie_extern"), dict(speaker_role="bekende")):
        profile.return_value = {**resident, **change}
        assert source.active_context(turn) == ()
    reader.assert_not_called()
    profile.return_value = resident
    reader.return_value = None
    assert source.active_context(turn) == ()


def test_private_command_reads_only_zone_and_rechecks_membership(tmp_path, monkeypatch):
    from datetime import UTC, datetime
    import json
    from eva.adapters.connectors import home_assistant_service_query
    from eva.operations import wall_dashboard_boards
    monkeypatch.setenv("EVA_DATA_DIR", str(tmp_path))
    install(tmp_path / "geo", [place("Testdorp", 4)], minimum=1)
    hh = HouseholdHeadSettings(tmp_path / "work/model-providers", owner_telegram_id=101)
    state = {"members": [{"member_id": "id", "status": "active", "role": "gezinshoofd",
                          "telegram_user_id": 101, "home_location": ""}]}
    current = Mock(return_value=state)
    monkeypatch.setattr(hh, "_read_readonly", current)
    monkeypatch.setattr(wall_dashboard_boards, "resolve_runtime_ha_credentials", lambda _: ("http://example.invalid", "test"))
    request = Mock(return_value=(200, {}, json.dumps(home(4.5)).encode()))
    monkeypatch.setattr(home_assistant_service_query, "ha_http_request", request)

    def lookup(chat="101"):
        return hh.handle_member_telegram_command(telegram_user_id=101, chat_id=chat, text="/woonplaats",
                                                 now=datetime.now(UTC))

    assert lookup("-101") is None
    assert "Testdorp" in (lookup() or "")
    request.assert_called_once()
    assert request.call_args.args[2:] == ("GET", "/api/states/zone.home")
    request.reset_mock()
    row = state["members"][0]
    row["home_location"] = "Eigen"
    assert "Eigen" in (lookup() or "")
    row.update(home_location="", role="familie_extern")
    assert "Testdorp" not in (lookup() or "")
    request.assert_not_called()
    row.update(role="gezin")
    current.side_effect = [state, {"members": []}]
    assert lookup() is None
    request.assert_called_once()


def test_home_point_preserves_mapping_contract_and_rejects_unknown_source():
    from types import MappingProxyType
    from eva.operations.home_zone import home_point

    row = home(5)
    row["attributes"] = MappingProxyType(row["attributes"])
    assert home_point(MappingProxyType(row)) == (52.125, 5)
    for change in ({"state": " Unknown "}, {"state": "UNAVAILABLE"}, {"state": 1},
                   {"attributes": None}, {"entity_id": "zone.home "}):
        assert home_point(row | change) is None


def test_exact_source_is_never_rewritten_or_replaced_across_transports(monkeypatch):
    from eva.adapters.connectors import home_assistant_service_query as query

    other = {"entity_id": "climate.other", "state": "off", "attributes": {}}
    stream = Mock(return_value=other)
    api = Mock(return_value=other)
    http = Mock(return_value=(200, {}, b'{"entity_id":"climate.other"}'))
    provider = SmartHomeFastActions(None, device_context=SimpleNamespace(read_entity=stream))
    monkeypatch.setattr(provider, "_ha_request", api)
    monkeypatch.setattr(query, "ha_http_request", http)
    for entity in ("climate.ROOM", "climate.ro-om", "climate.room/1", "climate.room.x", "climate.room\n",
                   "climate.", ".room", "climate.room"):
        assert query.read_ha_entity_state("fixture", "token", entity) is None
        assert provider._fetch_entity_state(entity) is None
        assert provider._stream_states("read_climate", None, entity) is None
    stream.assert_called_once_with("climate.room")
    api.assert_called_once_with("GET", "/api/states/climate.room")
    http.assert_called_once_with("fixture", "token", "GET", "/api/states/climate.room",
                                 timeout=2.0, max_bytes=16384)


def test_town_lookup_propagates_stop_and_conflict_before_fallback(tmp_path, monkeypatch):
    from eva.adapters.connectors import home_assistant_service_query as query
    from eva.application.cancellation import CancellationSignal, WorkInterrupted, cancellation_scope
    from eva.application.conversation import ConversationConflict
    from eva.operations import home_zone, wall_dashboard_boards

    monkeypatch.setattr(wall_dashboard_boards, "resolve_runtime_ha_credentials", lambda _: ("fixture", "token"))
    http = Mock(side_effect=ConversationConflict("changed"))
    monkeypatch.setattr(query, "ha_http_request", http)
    signal = CancellationSignal()
    signal.cancel()
    with cancellation_scope(signal), pytest.raises(WorkInterrupted):
        home_zone.configured_home_town(tmp_path)
    http.assert_not_called()
    with pytest.raises(ConversationConflict):
        home_zone.configured_home_town(tmp_path)
    http.assert_called_once()
