"""Home coordinates come only from the current authenticated HA stream."""
import pytest

from eva.adapters.connectors.home_assistant_context import HomeAssistantDeviceContext


def _context(*, state="0", latitude=51.25, longitude=5):
    context = HomeAssistantDeviceContext(scope_sha256="fixture", clock=lambda: 100.0)
    context._sender = lambda raw: pytest.fail("unexpected HA command")
    context._subscriptions = set(range(1, 7))
    context._registries = {"areas": [], "devices": [], "entities": [], "account": {}}
    context._last_pong = 99.0
    context._consume({"id": 2, "type": "event", "event": {"a": {
        "zone.other": {"s": "1", "lc": 10, "a": {"latitude": 10, "longitude": 20}},
        "zone.home": {"s": state, "lc": 10, "a": {
            "latitude": latitude, "longitude": longitude, "persons": ["person.example"],
            "friendly_name": "Home", "radius": 100}},
    }}})
    return context


def test_home_zone_projects_only_coordinates_and_follows_stream_changes():
    context = _context()
    zone = context.home_zone()
    assert zone is not None
    assert zone == {"entity_id": "zone.home", "state": "0",
                    "attributes": {"latitude": 51.25, "longitude": 5}}
    zone["attributes"]["longitude"] = 20
    context._consume({"id": 2, "type": "event", "event": {
        "c": {"zone.home": {"+": {"s": "1", "a": {"latitude": 0}}}}}})
    assert context.home_zone() == {"entity_id": "zone.home", "state": "1",
                                   "attributes": {"latitude": 0, "longitude": 5}}
    context._consume({"id": 2, "type": "event", "event": {
        "c": {"zone.home": {"-": {"a": ["longitude"]}}}}})
    assert context.home_zone() is None
    context._consume({"id": 2, "type": "event", "event": {"r": ["zone.home"]}})
    assert context.home_zone() is None


def test_home_zone_is_unavailable_during_refresh_after_timeout_or_disconnect():
    context = _context()
    context._pending = {23: "devices"}
    assert context.home_zone() is None
    context._pending.clear()
    context._last_pong = 91.9
    assert context.home_zone() is None
    context._last_pong = 99
    assert context.home_zone() is not None
    context.disconnect()
    assert context.home_zone() is None


@pytest.mark.parametrize("fields", [
    {"state": "unknown"}, {"state": "unavailable"}, {"state": " "},
    {"latitude": None}, {"latitude": True}, {"latitude": 91}, {"longitude": -181},
    {"longitude": float("nan")}, {"latitude": float("inf")}, {"longitude": "5"},
])
def test_home_zone_rejects_unusable_state_and_coordinates(fields):
    assert _context(**fields).home_zone() is None
