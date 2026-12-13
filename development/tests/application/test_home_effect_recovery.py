"""Model-facing provider checks. Separate simulated paths, no network."""
from copy import deepcopy
import hashlib
from email.message import Message
from urllib.error import HTTPError

import pytest

from eva.application.conversation import ConversationActionCall as Call
from eva.providers.home_assistant import HomeAssistantProviderSettings
from eva.providers.smart_home_fast_actions import SMART_HOME_LIVE, SmartHomeFastActions
from tests.application.test_fast_smart_home_and_stage_show import _private_turn


@pytest.fixture
def home():
    settings = HomeAssistantProviderSettings(
        endpoint_url="http://127.0.0.1:8123", credential="fixture", effects_enabled=True, effect_allowlist=(),
        effect_principal_sha256_allowlist=(hashlib.sha256(b"owner-jaap").hexdigest(),),
        event_domains=("light",), api_enabled=True,
    )
    return SmartHomeFastActions(settings)


def _row(key, state="off", **attributes):
    return {"entity_id": key, "state": state, "attributes": attributes}


def _run(home, **args):
    return home.execute(_private_turn("test"), Call("test", SMART_HOME_LIVE.name, args))


@pytest.mark.parametrize("fail_at", ["read", "post", "wrong_id", "state", "level", "color"])
def test_failed_single_read_or_lost_post_response_switches_to_fresh_inventory(home, monkeypatch, fail_at):
    calls = []
    before = _row("light.study")
    desired = _row("light.study", "on", brightness=128, color_temp_kelvin=2700)

    def fake(method, path, body=None):
        calls.append(method)
        if len(calls) == 1:
            return [before]
        if method == "POST":
            if fail_at == "post":
                raise TimeoutError
            return []
        if path.endswith("light.study"):
            if fail_at == "read":
                raise TimeoutError
            item = deepcopy(desired)
            if fail_at == "wrong_id":
                item["entity_id"] = "light.other"
            elif fail_at == "level":
                item["attributes"]["brightness"] = 25
            elif fail_at == "color":
                item["attributes"]["color_temp_kelvin"] = 4500
            else:
                item["state"] = "off"
            return item
        return [desired, _row("sensor.secret", "private")]

    monkeypatch.setattr(home, "_ha_request", fake)
    result = _run(home, operation="control_lights", target="light.study", state="on",
                  brightness_pct=50, color_temp_kelvin=2700)
    assert result.output["status"] == "verified" and "secret" not in repr(result)
    assert calls == ["GET", "POST", "GET", "GET"]


@pytest.mark.parametrize(("key", "args"), [
    ("light.study", {"operation": "control_lights", "state": "on"}),
    ("climate.study", {"operation": "set_climate", "temperature_c": "20,5"}),
    ("scene.study", {"operation": "activate_scene"}),
    ("automation.study", {"operation": "list_or_toggle_automation", "automation_action": "trigger"}),
    ("media_player.study", {"operation": "control_media", "media_action": "play"}),
])
def test_no_stale_success_and_no_second_mutation_when_neither_route_confirms(home, monkeypatch, key, args):
    calls = []

    def fake(method, path, body=None):
        calls.append(method)
        if path.endswith("states"):
            return [_row(key)]
        return None

    monkeypatch.setattr(home, "_ha_request", fake)
    result = _run(home, target=key, **args)
    assert calls == ["GET", "POST", "GET", "GET"]
    assert result.output["status"] == "effect_unconfirmed"
    turn = _private_turn("Test")
    assert not home.can_continue_after(turn, result)
    guard = home.reply_guard(turn, (result,))
    assert guard and "niet bevestigd" in guard("Het is gelukt.")


def test_all_targets_must_match_and_only_missing_evidence_is_read_again(home, monkeypatch):
    old = [_row(f"light.study_{n}") for n in range(8)]
    new = [_row(r["entity_id"], "on") for r in old]
    calls = []

    def fake(method, path, body=None):
        calls.append(method)
        if len(calls) == 1:
            return old
        if method == "POST":
            assert body is not None and len(body["entity_id"]) == 8
            return []
        if path.endswith("states"):
            return new[:7]
        number = int(path[-1])
        return old[number] if number == 7 else new[number]

    monkeypatch.setattr(home, "_ha_request", fake)
    result = _run(home, operation="control_lights", target="study", state="on")
    assert result.output["status"] == "effect_unconfirmed" and calls == ["GET", "POST", "GET", "GET"]


def test_access_denial_does_not_trigger_a_second_request(home, monkeypatch):
    seen = []

    def fake(method, path, body=None):
        seen.append(method)
        if len(seen) == 1:
            return [_row("light.study")]
        raise HTTPError("http://fixture", 403, "denied", Message(), None)

    monkeypatch.setattr(home, "_ha_request", fake)
    result = _run(home, operation="control_lights", target="light.study", state="on")
    assert seen == ["GET", "POST"] and result.output["status"] == "effect_unconfirmed"


@pytest.mark.parametrize("reason", ["denied", "bad_attributes"])
def test_failed_confirmation_after_write_cannot_allow_another_write(home, monkeypatch, reason):
    calls = []

    def fake(method, path, body=None):
        calls.append(method)
        if len(calls) == 1:
            return [_row("light.study")]
        if method == "POST":
            return []
        if reason == "denied":
            raise HTTPError("http://fixture", 403, "denied", Message(), None)
        bad = {"entity_id": "light.study", "state": "on", "attributes": "bad"}
        return [bad] if path.endswith("states") else bad

    monkeypatch.setattr(home, "_ha_request", fake)
    result = _run(home, operation="control_lights", target="light.study", state="on")
    turn = _private_turn("test")
    assert result.output["status"] == "effect_unconfirmed" and not home.can_continue_after(turn, result)
    assert calls.count("POST") == 1
    assert len(calls) == (3 if reason == "denied" else 4)


@pytest.mark.parametrize("args", [
    {"operation": "other", "automation_action": "trigger"},
    {"operation": "control_media", "volume_pct": 35},
    {"operation": "control_media", "media_action": "unknown"},
])
def test_unrecognized_action_is_rejected_before_io(home, monkeypatch, args):
    from eva.application.conversation import ConversationActionInputRejected
    monkeypatch.setattr(home, "_ha_request", lambda *a: pytest.fail("unexpected request"))
    with pytest.raises(ConversationActionInputRejected):
        _run(home, target="study", **args)
