"""Only simulated Home Assistant states, never open a LAN connection."""
import pytest

from eva.operations.appliance_fastpath import ApplianceFastPathEngine


def light(eid, state="off", brightness=None):
    return {"entity_id": f"light.{eid}", "state": state, "attributes": {"brightness": brightness}}


@pytest.fixture
def home(tmp_path, monkeypatch):
    engine = ApplianceFastPathEngine(runtime_root=tmp_path, ha_config_loader=lambda: {})
    monkeypatch.setattr(engine, "_ha_connection_params", lambda: ("fake", "fake", True))
    posts = []
    before = [light("keuken_1"), light("woonkamer_1")]
    after = [light("keuken_1", "on"), light("woonkamer_1", "on")]
    response = {"post": 200}

    def request(url, token, method, path, body=None):
        if method == "POST":
            posts.append((path, body))
            if isinstance(response["post"], Exception):
                raise response["post"]
            return response["post"], []
        if posts and response.get("timeout"):
            raise TimeoutError
        if path == "/api/states":
            return 200, after if posts else before
        assert path.startswith("/api/states/light.")
        return (200, after[0]) if after else (404, None)

    monkeypatch.setattr(engine, "_ha_request", request)

    def turn(text):
        return engine._try_fast_home_assistant_turn(text, text.lower(), owner_name="test")

    return turn, posts, before, after, response, engine


@pytest.mark.parametrize("text", [
    "Zet de lampen in de keuken niet aan.",
    "Doe geen lampen in de keuken aan.",
    "Nee, zet de keuken aan",
    "Doe de lampen in de keuken aan, behalve die bij de eettafel",
    "Don't turn on the keuken lights.",
    "Als ik straks kom, zet het licht in de keuken aan",
    "Welke lampen staan er aan?",
    "Staan de lampen in de keuken aan?",
    "Kan je kijken of de lampen in de keuken aan staan?",
    "Is de keuken aan?",
    "Waarom zet je de lampen in de keuken aan?",
    "Zet je de lampen in de keuken aan?",
    "De lampen in de keuken zijn aan.",
    "Zet de keuken uit en woonkamer aan",
    "Zet de keuken aan, doe de woonkamer uit",
    "Dim de keuken naar 125%",
    "Dim de keuken naar 0%",
    "Dim de keuken naar -30%",
    "Dim de keuken naar 35,5%",
    "Zet de keuken en schuur aan",
    "Zet de keuken en zolder aan",
    "Zet de lamp bij de deur in de keuken aan",
    "Zet alleen de lampen op zolder aan",
])
def test_no_effect_without_unambiguous_complete_targets(home, text):
    turn, posts, *_ = home
    turn(text)
    assert not posts


def test_all_rooms_in_one_write_then_one_fresh_readback(home):
    turn, posts, before, after, *_ = home
    rooms = ("keuken", "woonkamer", "badkamer", "gang", "kantoor")
    names = [f"{room}_{i}" for room in rooms for i in range(13)]
    before[:] = [light(n) for n in names + ["schuur_1", "bijkeuken_1"]]
    after[:] = [light(n, "on", 102) for n in reversed(names)]
    result = turn("Dim de lampen in de keuken, woonkamer, badkamer, gang en kantoor naar 40%")
    assert result["verified"] and "40%" in result["reply_text"]
    assert posts == [("/api/services/light/turn_on", {
        "entity_id": [f"light.{n}" for n in names], "brightness_pct": 40,
    })]


@pytest.mark.parametrize("post", [0, 400, 503, TimeoutError()])
def test_post_failure_consumes_turn_without_retry_or_core_fallback(home, post):
    turn, posts, _, _, response, _ = home
    response["post"] = post
    result = turn("Zet de lampen in de keuken en woonkamer aan")
    assert len(posts) == 1
    assert not result["verified"] and "niet bevestigen" in result["reply_text"]


@pytest.mark.parametrize("kind", ["missing", "duplicate", "mismatch", "timeout", "wrong_id", "empty"])
def test_never_confirm_incomplete_group_readback(home, kind):
    turn, posts, before, after, response, _ = home
    before.extend(light(f"keuken_{i}") for i in range(2, 19))
    after.extend(light(f"keuken_{i}", "on") for i in range(2, 19))
    if kind == "missing":
        after.pop()
    elif kind == "duplicate":
        after[-1] = after[0]
    elif kind == "mismatch":
        after[-1]["state"] = "off"
    elif kind == "wrong_id":
        after[-1] = light("hal", "on")
    elif kind == "empty":
        after.clear()
    else:
        response["timeout"] = True
    result = turn("Zet de lampen in de keuken en woonkamer aan")
    assert len(posts) == 1 and len(posts[0][1]["entity_id"]) == len(before)
    assert not result["verified"] and "niet bevestigen" in result["reply_text"]


@pytest.mark.parametrize("value", [None, 42, 0, "102", True])
def test_readback_requires_actual_brightness(home, value):
    turn, posts, _, after, *_ = home
    after[0]["attributes"]["brightness"] = value
    result = turn("Dim de keuken naar 40%")
    assert len(posts) == 1
    assert not result["verified"] and "40%" not in result["reply_text"]


def test_unavailable_lamp_blocks_partial_effect(home):
    turn, posts, before, *_ = home
    before.append(light("keuken_2", "unavailable"))
    # The natural single-room command is handled by the registered Core path.
    assert turn("Kun je de lampen in de keuken aanzetten?") is None
    assert not posts
    result = turn("Kun je de lampen in de keuken en woonkamer aanzetten?")
    assert not posts and not result["verified"]


def test_explicit_target_exact_deduplicated_and_checked(home):
    _, posts, before, after, _, engine = home
    before.append(light("keuken_2"))
    after[0] = light("keuken_2", "on")
    result = engine.execute_fast_tool({
        "tool": "snel_huis_lezen_of_bedienen",
        "args": {"actie": "lampen_aan", "kamer_of_apparaat": "light.keuken_1 en light.keuken_1"},
    })
    assert posts[0][1]["entity_id"] == ["light.keuken_1"]
    assert not result["verified"] and not result["ok"]


@pytest.mark.parametrize("value", ["", "-10", "0", "1000%", "10 of 90"])
def test_explicit_bad_dim_never_turns_on_by_default(home, value):
    *_, engine = home
    result = engine._exec_fast_smart_home_tool({"actie": "dim_lampen", "kamer_of_apparaat": "keuken", "waarde": value})
    assert not result["ok"] and not home[1]


def test_legacy_multi_room_ignores_groups_and_configuration_lights(home):
    turn, posts, before, *_ = home
    before.extend([
        {**light("keuken"), "attributes": {"is_hue_group": True}},
        {**light("woonkamer_groep"), "attributes": {"entity_id": ["light.woonkamer_1"]}},
        light("keuken_led_ring"),
        {**light("keuken_status"), "attributes": {"friendly_name": "Led ring"}},
    ])
    result = turn("Zet de lampen in de keuken en woonkamer aan")
    assert result["verified"] and len(posts) == 1
    assert set(posts[0][1]["entity_id"]) == {"light.keuken_1", "light.woonkamer_1"}
