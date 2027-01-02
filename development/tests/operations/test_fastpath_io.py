"""Simulated Home Assistant only. Policy and readback are part of the operation."""

import pytest

from eva.operations import appliance_fastpath as fast


@pytest.fixture
def home(tmp_path, monkeypatch):
    engine = fast.ApplianceFastPathEngine(runtime_root=tmp_path, ha_config_loader=lambda: {})
    monkeypatch.setattr(engine, "_ha_connection_params", lambda: ("fake", "token", True))
    calls = []

    def request(url, token, method, path, body=None):
        calls.append((method, path, body))
        if path == "/api/states":
            return 200, [
                {"entity_id": "climate.bureau", "state": "heat"},
                {"entity_id": "scene.nacht", "state": "active"},
                {"entity_id": "sensor.other", "state": "unavailable"},
                {"entity_id": "light.keuken_1", "state": "off"},
                {"entity_id": "light.woonkamer_1", "state": "on"},
            ]
        if path == "/api/states/climate.bureau":
            return 200, {"entity_id": "climate.bureau", "attributes": {"temperature": 21.0}}
        if method == "POST":
            return 200, []
        raise AssertionError(path)

    monkeypatch.setattr(engine, "_ha_request", request)
    return engine, calls


def test_rejected_commands_do_not_read_inventory(home, monkeypatch):
    engine, calls = home
    for args in [
        {"actie": "unknown"}, {"actie": "lampen_aan"},
        {"actie": "stel_thermostaat_in", "waarde": "35"},
    ]:
        assert not engine._exec_fast_smart_home_tool(args)["ok"]
    monkeypatch.setattr(engine, "_ha_connection_params", lambda: ("fake", "token", False))
    for action in ("lampen_aan", "activeer_scene", "stel_thermostaat_in"):
        assert not engine._exec_fast_smart_home_tool({"actie": action, "kamer_of_apparaat": "keuken"})["ok"]
    assert calls == []


def test_cache_must_match_origin_and_credential(home):
    engine, calls = home
    for endpoint, secret in (("ha1", "a"), ("ha1", "a"), ("ha2", "a"), ("ha2", "b")):
        assert engine._fetch_ha_states(endpoint, secret)
    assert len(calls) == 3


def test_scene_invalidates_catalog_and_thermostat_requires_fresh_readback(home):
    engine, calls = home
    engine._fetch_ha_states("fake", "token")
    assert engine._exec_fast_smart_home_tool({"actie": "activeer_scene", "waarde": "scene.nacht"})["ok"]
    engine._fetch_ha_states("fake", "token")
    result = engine._exec_fast_smart_home_tool({
        "actie": "stel_thermostaat_in", "kamer_of_apparaat": "climate.bureau", "waarde": "21,0",
    })
    assert result["verified"]
    assert [path for _, path, _ in calls] == [
        "/api/states", "/api/states", "/api/services/scene/turn_on", "/api/states",
        "/api/states", "/api/services/climate/set_temperature", "/api/states/climate.bureau",
    ]


def test_disjoint_targets_only_check_each_light_once(home, monkeypatch):
    engine, _ = home
    visited = []
    monkeypatch.setattr(fast, "is_forbidden_ha_domain", lambda eid: visited.append(eid) or False)
    states = engine._fetch_ha_states("fake", "token")
    got = engine._resolve_ha_light_targets(states, "woonkamer en keuken, keuken")
    assert list(got) == ["light.woonkamer_1", "light.keuken_1"]
    assert visited == ["light.keuken_1", "light.woonkamer_1"]


def test_no_partial_or_ambiguous_light_name(home):
    engine, _ = home
    states = [
        {"entity_id": f"light.x{i}", "state": "on", "attributes": {"friendly_name": "Stehlampe Straße"}}
        for i in range(2)
    ]
    assert not engine._resolve_ha_light_targets(states, "stehlampe strasse")
    assert not engine._resolve_ha_light_targets(states, "light.x0 en alles")
    assert not engine._resolve_ha_light_targets(states, "light.x0 en licht")
    assert engine._resolve_ha_light_targets(states[:1], "stehlampe strasse") == {"light.x0": "Stehlampe Straße"}


def test_skill_keys_from_literal_ast_preserve_first_occurrence():
    keys = fast.ApplianceFastPathEngine._extract_expected_param_keys
    assert keys('params.get("x", 1); params["y"]; params["x"]; params.get("self_test")') == ["x", "y"]
    assert keys('params[other]; other.get("x"); params.get(3); "params[1]"') == []
    assert keys("params[") == []


@pytest.mark.parametrize("timeout", [False, True])
def test_thermostat_fences_status_reads_during_post_and_in_flight(home, monkeypatch, timeout):
    engine, _ = home
    before = {"entity_id": "climate.bureau", "state": "heat", "attributes": {"temperature": 17}}
    after = {**before, "attributes": {"temperature": 21}}
    running = False
    written = False

    def request(url, token, method, path, body=None):
        nonlocal running, written
        if method == "POST":
            assert engine._fetch_ha_states(url, token) == [before]
            written = True
            if timeout:
                raise TimeoutError
            return 200, []
        if path == "/api/states/climate.bureau":
            return 200, after
        assert path == "/api/states"
        if running:
            return 200, [after if written else before]
        # Hold the first GET response until the write and readback have finished.
        running = True
        args = {"actie": "stel_thermostaat_in", "kamer_of_apparaat": "climate.bureau", "waarde": "21"}
        if timeout:
            with pytest.raises(TimeoutError):
                engine._exec_fast_smart_home_tool(args)
        else:
            assert engine._exec_fast_smart_home_tool(args)["verified"]
        assert engine._states_cache is None
        return 200, [before]

    monkeypatch.setattr(engine, "_ha_request", request)
    assert engine._fetch_ha_states("fake", "token") == [before]
    assert engine._fetch_ha_states("fake", "token") == [after]


_F = {"temperature_unit": "°F"}
_C = {"unit_of_measurement": "°C"}
_PRECISE = _F | {"temperature": 69.0, "target_temp_step": 0.1}


@pytest.mark.parametrize("source,wire,observed,value,verified,celsius", [
    (_C, 20.5, _C, 20.7, True, 20.7),
    (_F, 68.9, _F | {"target_temp_step": 1}, 69, True, 37 / 1.8),
    (_PRECISE, 68.9, _F, 69, False, 37 / 1.8),
    (_F, 68.9, _PRECISE, 69, False, 37 / 1.8),
    (_PRECISE, 68.9, _C, 20.5, True, 20.5),
    (_C, 20.5, _F, 68.9, True, 20.5),
    (_F, 68.9, _C | _F, 68.9, False, None),
    (_F, 68.9, {}, 20.5, False, None),
    (_F | _C, None, _F, 68.9, False, None),
])
def test_fast_thermostat_uses_device_units_and_independent_proof(
    home, monkeypatch, source, wire, observed, value, verified, celsius,
):
    engine, calls = home
    device = {"entity_id": "climate.bureau", "state": "heat"}

    def request(url, token, method, path, body=None):
        calls.append((method, path, body))
        if path == "/api/states":
            return 200, [device | {"attributes": source}]
        if method == "POST":
            return 200, []
        assert path == "/api/states/climate.bureau"
        return 200, device | {"attributes": observed | {"temperature": value}}

    monkeypatch.setattr(engine, "_ha_request", request)
    result = engine._exec_fast_smart_home_tool({
        "actie": "stel_thermostaat_in", "kamer_of_apparaat": "climate.bureau", "waarde": "20,5",
    })
    assert result["verified"] is verified
    if wire is None:
        assert not result["ok"] and calls == [("GET", "/api/states", None)]
        return
    assert calls == [
        ("GET", "/api/states", None),
        ("POST", "/api/services/climate/set_temperature", {"entity_id": "climate.bureau", "temperature": wire}),
        ("GET", "/api/states/climate.bureau", None),
    ]
    assert result["ingesteld_op_c"] == 20.5
    assert result["readback_target_c"] == (pytest.approx(celsius) if celsius is not None else None)


def test_verified_home_read_only_uses_fresh_unambiguous_states(home, monkeypatch):
    engine, calls = home
    assert "woonkamer" in engine.verified_home_read("Welke lampen staan er aan?")
    for text in ("Welke lampen staan aan en doe ze uit", "Hoe warm was het gisteren?",
                 "Hoe warm is het in huis en in de schuur?", "Hoe warm is het in huis? Zet het hoger."):
        assert engine.verified_home_read(text) is None
    assert calls == [("GET", "/api/states", None)]
    for words in ("Hoe warm is het in huis?", "Hoe warm is het in de woonkamer?", "Wat is de temperatuur?"):
        assert engine.verified_home_read(words) is None
        assert engine._try_fast_home_assistant_turn(words, words.lower(), owner_name="Test") is None
    assert calls == [("GET", "/api/states", None)]
    rows = [{"entity_id": "weather.buiten", "state": "sunny", "attributes": {"temperature": 17}}]
    monkeypatch.setattr(engine, "_ha_request", lambda *_: (200, rows))
    assert "17" in engine.verified_home_read("Hoe is het weer?")
    rows[:] = [{"entity_id": "light.woonkamer", "state": "unavailable"}]
    assert engine.verified_home_read("Welke lampen staan aan?") is None
    rows.append({"entity_id": "light.keuken", "state": "on"})
    assert "onbekend" in engine.verified_home_read("Welke lampen staan aan?")
