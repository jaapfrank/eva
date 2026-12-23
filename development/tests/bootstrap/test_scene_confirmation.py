"""Camera confirmation is opt-in. Simulate evidence without real photos or notifications."""
from datetime import UTC, datetime, timedelta

import pytest

from eva.bootstrap import scene_confirmation as scene
from eva.operations.scene_confirmation import confirms, fingerprint

NOW = datetime(2026, 12, 14, 19, 0, 15, tzinfo=UTC)
PATTERN = list(range(144))
RULE = {"entity": "automation.fixture", "id": "test", "controller": "local", "camera_id": "id", "camera": "Test", "times": ["20:00"],
        "zone": "Europe/Amsterdam", "size": [1920, 1080], "regions": [[0, 0, 144, 144]],
        "references": [[PATTERN]], "minimum": .76}


def active():
    return {"state": "on", "entity_id": RULE["entity"],
            "attributes": {"id": RULE["id"], "current": 1,
                           "last_triggered": NOW.replace(second=0).isoformat()}}


def test_requires_every_region_in_one_reference():
    other = PATTERN[::-1]
    assert confirms([PATTERN, other], [[[i+7 for i in PATTERN], other]], .8)
    assert not confirms([PATTERN, other], [[PATTERN, PATTERN], [other, other]], .8)
    assert not confirms([[10]*144], [[PATTERN]], .8)
    assert not confirms([], [[]], .8)
    with pytest.raises(ValueError):
        fingerprint(b"broken", (1920, 1080), RULE["regions"])


@pytest.mark.parametrize("reason", ["disabled", "ended", "expired", "wrong_id", "wrong_slot"])
def test_no_capture_outside_current_automation(reason):
    state = active()
    if reason == "disabled":
        state["state"] = "off"
    if reason == "ended":
        state["attributes"]["current"] = 0
    if reason == "wrong_id":
        state["attributes"]["id"] = "other"
    if reason == "wrong_slot":
        state["attributes"]["last_triggered"] = (NOW-timedelta(seconds=30)).isoformat()
    now = NOW if reason != "expired" else NOW+timedelta(minutes=5)
    assert scene.observe(RULE, lambda: state, pytest.fail, pytest.fail, lambda: now) == "idle"


@pytest.mark.parametrize("case", ["match", "obstructed", "retry", "stopped", "wrong_camera"])
def test_confirm_with_fresh_evidence_only(monkeypatch, case):
    state, sent, captures = active(), [], []
    def capture(**kw):
        assert kw["required_source"] == ("local", "id")
        captures.append(kw)
        if case == "stopped":
            state["state"] = "off"
        return b"fixture", "image/jpeg", "Other" if case == "wrong_camera" else RULE["camera"]

    def pixels(*args):
        return [PATTERN[::-1] if case in {"obstructed", "stopped"} or case == "retry" and len(captures)==1 else PATTERN]

    monkeypatch.setattr(scene, "fingerprint", pixels)
    scene.observe(RULE, lambda: state, capture, sent.append, lambda: NOW)
    if case in {"wrong_camera", "stopped"}:
        assert sent == [] and len(captures) == 1
    else:
        assert sent == [{"automation": "test", "confirmed": case != "obstructed",
                         "run": int(NOW.replace(second=0).timestamp())}]
        assert len(captures) == (2 if case in {"obstructed", "retry"} else 1)
