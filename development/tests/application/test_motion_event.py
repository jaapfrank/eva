from datetime import datetime, timezone

import pytest

from eva.application.free_will import _bounded_routine_decision
from eva.application.sensory import SensoryEvent


@pytest.mark.parametrize(("override", "local"), [
    ({}, True),
    ({"entity_id": "event.indoor_motion"}, True),
    ({"entity_id": "event.outdoor_motion"}, True),
    ({"entity_id": "event.doorbell_motion"}, False),
    ({"entity_id": "event.fire_alarm"}, False),
    ({"entity_id": "event.voordeur_ring"}, False),
    ({"entity_id": "event.camera_motion"}, False),
    ({"entity_id": "event.voordeur_person_detected"}, False),
    ({"entity_id": "event.driveway_package"}, False),
    ({"camera_observation": {}}, False),
    ({"device_class": "doorbell"}, False),
    ({"device_class": None}, False),
    ({"old_state": "unavailable"}, False),
    ({"new_state": "unknown"}, False),
    ({"new_state": "2026-01-01T10:11:12"}, False),
    ({"new_state": "2026-01-01T11:11:12+02:00"}, False),
])
def test_timestamp_motion_requires_confirmed_routine_change(override, local):
    data = {"entity_id": "event.hall", "device_class": "motion",
            "old_state": "2026-01-01T10:00:00Z", "new_state": "2026-01-01T10:11:12.123+00:00"}
    for source in ("home_assistant", "other"):
        event = SensoryEvent(source, "synthetic", "state_changed", datetime.now(timezone.utc), data | override)
        decision = _bounded_routine_decision(event)
        if local and source == "home_assistant":
            assert decision and decision.disposition == "silence" and decision.usage is None
        else:
            assert decision is None
