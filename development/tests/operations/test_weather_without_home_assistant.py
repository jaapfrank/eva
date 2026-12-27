"""Private weather requests without a smart-home installation."""
from datetime import UTC, datetime
import json
from time import time

import pytest

from eva.application.household_head_settings import HouseholdHeadSettings
from eva.operations.appliance_mcp_gateway import UniversalIntegrationHub
from eva.operations.personal_briefing_daemon import PersonalBriefingService
from eva.operations.personal_calendar_routes import TravelRouteProvider


@pytest.mark.parametrize("current", [{}, {"temperature_2m": None}, {"weather_code": True},
                                     {"temperature_2m": False}, {"temperature_2m": float("nan")},
                                     {"weather_code": 400}, {"weather_code": 1.5}])
def test_unusable_weather_is_not_sunshine_or_a_cached_measurement(tmp_path, current):
    readings = iter([current, {"temperature_2m": 0, "weather_code": 0}])
    provider = TravelRouteProvider(tmp_path, http_get_json=lambda _: {"current": next(readings)})
    provider.geocode = lambda query: {"lat": 52, "lon": 4}
    failed = provider.fetch_weather_for_location("Teststad")
    assert not failed["available"] and "zonnig" not in failed["summary_nl"]
    good = provider.fetch_weather_for_location("Teststad")
    assert good["available"] and good["temperature_c"] == 0 and good["condition_nl"] == "onbewolkt"
    assert provider.fetch_weather_for_location("Teststad") == good


@pytest.mark.parametrize("stamp", [time(), time() + 3600, "broken"])
def test_partial_observation_and_unverified_legacy_cache(tmp_path, stamp):
    (tmp_path / "travel-route-cache.json").write_text(json.dumps({"weather": {
        "teststad": {"available": True, "ts": stamp, "summary_nl": "onbewolkt en zonnig"}}}))
    provider = TravelRouteProvider(tmp_path, http_get_json=lambda _: {
        "current": {"temperature_2m": -1.5}, "daily": {"precipitation_probability_max": [101]}})
    provider.geocode = lambda query: {"lat": 52, "lon": 4}
    current = provider.fetch_weather_for_location("Teststad")
    assert current["available"] and current["summary_nl"] == "-1.5°C"
    assert current["rain_prob_pct"] is None and not current["condition_nl"]


def test_weather_request_never_reads_calendar_or_geocodes_a_meeting_place(tmp_path, monkeypatch):
    mp = tmp_path / "work" / "model-providers"
    household = HouseholdHeadSettings(mp, owner_telegram_id=10001)
    owner = next(m for m in household.status()["members"] if m["role"] == "gezinshoofd")
    household.set_home_location(target=owner["member_id"], home_location="Teststad")
    hub = UniversalIntegrationHub(tmp_path)
    hub.wall_dashboard.add_event({"title": "AgendaMarker", "date": "2026-12-07", "start_time": "12:00",
                                  "end_time": "13:00", "member_id": "gezin", "note": "LocatieMarker, Teststad"})
    urls = []

    def fixture(url):
        urls.append(url)
        if "nominatim" in url:
            return [{"lat": "52", "lon": "4", "name": "Teststad"}]
        return {"current": {"temperature_2m": 4, "weather_code": 61}}

    service = PersonalBriefingService(tmp_path, hub=hub, route_provider=TravelRouteProvider(mp, http_get_json=fixture),
        ha_states_fetcher=lambda: [], telegram_sender=lambda *_: pytest.fail("no delivery"))
    now = datetime(2026, 12, 7, 7, tzinfo=UTC)
    with monkeypatch.context() as patch:
        patch.setattr(service, "_ha_states_and_weather", lambda: pytest.fail("unnecessary HA read"))
        patch.setattr(service, "collect_member_events", lambda *a, **k: pytest.fail("calendar read"))
        report = service.build_and_deliver_briefing(kind="weer", deliver_telegram=False, now=now)
    assert report["weather"]["source"] == "open_meteo" and "lichte regen" in report["text_nl"]
    assert report["events_count"] == 0 and report["route"] is None and "Marker" not in json.dumps(report)
    week = service.build_and_deliver_briefing(kind="weekoverzicht", deliver_telegram=False, now=now)
    assert "AgendaMarker" in week["text_nl"] and week["route"] is None
    assert len(urls) == 2 and "LocatieMarker" not in repr(urls)


def test_external_relative_without_location_does_not_discover_home(tmp_path):
    mp = tmp_path / "work" / "model-providers"
    household = HouseholdHeadSettings(mp, owner_telegram_id=10001)
    household.update_member_or_invite(action="upsert_member", display_name="Testpersoon",
                                      role="familie_extern", telegram_user_id=10002)
    member = next(m for m in household.status()["members"] if m["role"] == "familie_extern")
    service = PersonalBriefingService(tmp_path, hub=UniversalIntegrationHub(tmp_path),
        route_provider=TravelRouteProvider(mp, http_get_json=lambda _: pytest.fail("location lookup")),
        ha_states_fetcher=lambda: pytest.fail("household read"))
    report = service.build_and_deliver_briefing(kind="weer", caller_member_id=member["member_id"],
                                               caller_role="familie_extern", deliver_telegram=False)
    assert not report["weather"]["available"] and report["route"] is None
