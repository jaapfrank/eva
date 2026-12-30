"""A personal briefing resolves its home town from its one local state snapshot."""
from unittest.mock import Mock

import pytest

from eva.operations import personal_briefing_daemon as briefing


def _service(tmp_path, monkeypatch, *, role="gezinshoofd", town="Voorbeeldstad", label="Thuis"):
    member = dict(member_id="test", display_name="Test", role=role, status="active")
    monkeypatch.setattr(briefing.HouseholdHeadSettings, "status", lambda *a, **k: {"members": [member]})
    home = {"entity_id": "zone.home", "attributes": {"friendly_name": label, "latitude": 52., "longitude": 5.}}
    fetch = Mock(return_value=[
        {"entity_id": "zone.school", "attributes": {"friendly_name": "School"}},
        home,
        {"entity_id": "weather.fixture", "state": "bewolkt", "attributes": {"temperature": 8}},
    ])
    resolve = Mock(return_value=town)
    monkeypatch.setattr(briefing, "zone_town", resolve)
    routes = briefing.TravelRouteProvider(tmp_path, http_get_json=lambda _: pytest.fail("unexpected network read"))
    service = briefing.PersonalBriefingService(tmp_path, ha_states_fetcher=fetch, route_provider=routes, hub=object())
    return service, fetch, resolve, member


@pytest.mark.parametrize("town,label,expected", [
    ("Voorbeeldstad", "Thuis", "Voorbeeldstad"),
    ("Voorbeeldstad", "Naam van het huis", "Voorbeeldstad"),
    ("", "Testdorp", "Testdorp"),
])
def test_weather_uses_the_existing_home_row_once(tmp_path, monkeypatch, town, label, expected):
    service, fetch, resolve, _ = _service(tmp_path, monkeypatch, town=town, label=label)
    report = service.build_and_deliver_briefing(kind="weer", deliver_telegram=False)
    assert report["weather"]["location"] == expected
    assert report["weather"]["source"] == "home_assistant"
    fetch.assert_called_once_with()
    resolve.assert_called_once_with(fetch.return_value[1])


def test_only_residents_inherit_a_place_and_explicit_locations_win(tmp_path, monkeypatch):
    service, fetch, resolve, head = _service(tmp_path, monkeypatch)
    head["home_location"] = "Eigen plaats"

    def location(role, own=""):
        return service.resolve_member_home_location({"role": role, "home_location": own}, [head],
                                                   zone_home_fallback="Voorbeeldstad")

    assert location("gezin", "Zelf ingesteld") == "Zelf ingesteld"
    assert location("gezin") == "Eigen plaats"
    assert location("familie_extern", "Elders") == "Elders"
    assert location("familie_extern") == location("gast") == ""
    fetch.assert_not_called()
    resolve.assert_not_called()


@pytest.mark.parametrize("kind", ["weer", "dagoverzicht", "weekoverzicht"])
def test_external_relative_without_address_never_inherits_home_weather(tmp_path, monkeypatch, kind):
    service, fetch, resolve, member = _service(tmp_path, monkeypatch, role="familie_extern")
    report = service.build_and_deliver_briefing(kind=kind, caller_role=member["role"],
        caller_member_id=member["member_id"], deliver_telegram=False)
    assert not report["weather"]["available"]
    assert "Voorbeeldstad" not in report["text_nl"]
    fetch.assert_not_called()
    resolve.assert_not_called()


def test_guest_refused_before_any_household_read(tmp_path, monkeypatch):
    service, fetch, resolve, _ = _service(tmp_path, monkeypatch)
    with pytest.raises(PermissionError):
        service.build_and_deliver_briefing(kind="weer", caller_role="gast", deliver_telegram=False)
    fetch.assert_not_called()
    resolve.assert_not_called()
