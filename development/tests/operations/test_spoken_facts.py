from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import json
from types import SimpleNamespace
import time

import pytest

from eva.operations import appliance_fastpath, spoken_facts as facts
from eva.operations.appliance_realtime_voice import CodexVoiceCall, _LoopbackEvaVoiceBridge
from eva.operations.spoken_continuation import Superseded
from eva.operations.voice_speaker_routing import live_codex_reply

_NOW = datetime.fromisoformat("2026-03-28T15:00:00+00:00")
_ENTITY = "weather.forecast_thuis"


@pytest.fixture
def setup(monkeypatch):
    visits = []
    attrs = {"temperature": 7.5, "temperature_unit": "°C", "wind_speed_unit": "km/h",
             "friendly_name": "private", "precipitation_unit": "mm"}
    station = {"entity_id": _ENTITY, "state": "sunny", "attributes": attrs}
    rows = [
        {"condition": "rainy", "datetime": "2026-03-28T12:00:00+00:00", "temperature": 4},
        {"condition": "cloudy", "datetime": "2026-03-28T23:10:00+00:00", "temperature": 10.9,
         "wind_speed": 18.3, "wind_bearing": 222, "precipitation": 0.0},
        {"condition": "rainy", "datetime": "2026-03-30T00:00:00+02:00", "temperature": 8, "precipitation": 2.3},
    ]

    def request(url, token, method, path, *, body, **kwargs):
        assert (method, path) == ("POST", "/api/services/weather/get_forecasts?return_response")
        assert body == {"type": "daily", "entity_id": _ENTITY}
        visits.append(body)
        return 200, {}, json.dumps({"service_response": {_ENTITY: {"forecast": rows}}}).encode()

    monkeypatch.setattr(appliance_fastpath, "ha_http_request", request)
    engine = SimpleNamespace(_ha_connection_params=lambda: ("host", "token", False),
                             _fetch_ha_states=lambda *_: [station], _rank_entities=lambda states, *_: states)
    service = SimpleNamespace(_load_state=lambda: {"profile": {"time_zone": "Europe/Amsterdam"}},
                              _fastpath=engine, _voice_call_client_bindings={"s": "wall"})
    call = CodexVoiceCall("s", lambda: None)
    return SimpleNamespace(service=service, call=call, visits=visits, station=station, rows=rows,
                           ask=lambda q: facts.public_fact_reply(service, call, q, instant=_NOW))


def test_selects_local_date_not_first_row_and_reuses_result_within_one_call(setup):
    first = setup.ask("Wat wordt het weer morgen?")
    assert first == "Morgen wordt het bewolkt en droog, met een maximum van 11 graden."
    assert first == setup.ask("Wat wordt het weer morgen Ben je er nog")
    assert len(setup.visits) == 1
    assert "droog" in setup.ask("Regent het dan?")
    assert "zuidwesten" in setup.ask("En de wind?")
    assert "2,3 millimeter" in setup.ask("Hoeveel regen valt er overmorgen?")
    assert setup.ask("Hoe is het weer nu?") == "Buiten is het nu zonnig en 7,5 graden."


def test_calendar_and_scope(setup):
    assert setup.ask("Welke dag is het morgen?") == "Morgen is het zondag."
    assert setup.ask("En overmorgen?") == "Overmorgen is het maandag."
    assert "week 13" in setup.ask("Welke week is het?")
    assert setup.ask("Wat is de datum?") == "Vandaag is het zaterdag 28 maart 2026."
    assert setup.ask("Wat wordt het weer morgen?") is not None
    other = CodexVoiceCall("s", lambda: None)
    assert facts.public_fact_reply(setup.service, other, "En overmorgen?", instant=_NOW) is None
    assert setup.ask("Wat staat er in mijn agenda?") is None
    assert setup.ask("En overmorgen?") is None


def test_no_today_or_fabricated_answer_for_missing_forecast(setup):
    setup.rows.clear()
    assert setup.ask("Wat wordt het weer morgen?") is None
    setup.rows.append({"condition": "private", "datetime": "2026-03-29", "temperature": 3})
    assert setup.ask("Wat wordt het weer morgen?") is None
    setup.rows[0].update(condition="cloudy", temperature=float("nan"))
    assert setup.ask("Wat wordt het weer morgen?") is None
    setup.rows[0].update(temperature=15.0)
    assert "droog" not in setup.ask("Wat wordt het weer morgen?")


def test_same_live_call_no_model_or_biometric_for_public_facts(setup):
    def ask(_):
        return live_codex_reply(setup.service, setup.call, "Hoe is het weer buiten?", pytest.fail, timeout=1)
    assert ask(None) == "Buiten is het nu zonnig en 7,5 graden."
    setup.service._voice_call_client_bindings.clear()
    assert "niet actief" in ask(None)


def test_concurrent_retries_share_one_read(setup, monkeypatch):
    original = appliance_fastpath.ha_http_request
    def slow(*args, **kwargs):
        time.sleep(0.03)
        return original(*args, **kwargs)
    monkeypatch.setattr(appliance_fastpath, "ha_http_request", slow)
    with ThreadPoolExecutor(max_workers=5) as pool:
        results = list(pool.map(setup.ask, ["Hoe wordt het weer morgen?"] * 5))
    assert len(set(results)) == 1 and len(setup.visits) == 1


@pytest.mark.parametrize("text,answer", [
    ("hoeveel is 12 keer 5?", "Dat is 60."),
    ("wat is 30 procent van 100", "Dat is 30."),
    ("hoeveel minuten zitten er in 3 uur", "Dat is 180 minuten."),
    ("hoeveel is 2,5 kilometer in meter", "Dat is 2500 meter."),
    ("wat is 10 gedeeld door 0", None),
    ("hoeveel is 3 meter in liter", None),
    ("hoeveel is 2 plus 2 en bel hem", None),
    ("is morgen het weer in Madrid mooi", None),
    ("wat is 17.30 min 20 minuten", None),
    ("Zet het licht uit en vertel het weer morgen", None),
    ("Hoe laat is het in Londen", None),
    ("zet de wekker om 7 uur", None),
])
def test_short_questions_are_bounded(setup, text, answer):
    assert setup.ask(text) == answer
    assert not setup.visits


def test_transport_flush_is_not_a_new_request():
    def unpack(source):
        return _LoopbackEvaVoiceBridge._extract_delegation_text({"input": [
            {"role": "user", "content": "<realtime_delegation>" + source +
             "<input>Testvraag</input></realtime_delegation>"}]})
    assert isinstance(unpack("<source>transcript_tail_flush</source>"), Superseded)
    assert unpack("") == "Testvraag"
    assert unpack("<invalid>") == ""


def test_forecast_not_current_when_asking_about_the_future(setup):
    assert "regenachtig" in setup.ask("Wat wordt het weer?")
    assert "regenachtig" in setup.ask("Gaat het nog regenen?")
    assert "droog" in setup.ask("Regent het nu?")
    setup.rows[1].update(precipitation_probability=15, precipitation=0.4)
    assert "0,4 millimeter" in setup.ask("Hoeveel regen valt er morgen?")
    assert "15 procent" in setup.ask("Hoe groot is de kans op regen morgen?")


def test_another_station_cannot_stand_in_for_an_unavailable_home(setup):
    other = dict(setup.station, entity_id="weather.second")
    setup.station["state"] = "unavailable"
    setup.service._fastpath._fetch_ha_states = lambda *_: [other, setup.station]
    assert setup.ask("Hoe is het weer nu?") is None
    assert setup.ask("Wat wordt het weer morgen?") is None
    assert not setup.visits


def test_private_content_and_actions_never_enter_fact_history(setup):
    assert setup.ask("Hoe laat is het en doe de verlichting uit?") is None
    assert setup.ask("Hoe laat is het in Brussel?") is None
    assert setup.ask("Wat staat er privé in mijn agenda morgen?") is None
    assert setup.ask("En morgen?") is None
    assert not setup.visits


def test_stop_during_lookup_revokes_delivery(setup):
    def states(*_):
        setup.service._voice_call_client_bindings.clear()
        return [setup.station]
    setup.service._fastpath._fetch_ha_states = states
    with pytest.raises(RuntimeError, match="no live microphone"):
        live_codex_reply(setup.service, setup.call, "Hoe is het weer?", pytest.fail, timeout=1)


def test_daily_rain_reply_requires_some_precipitation_evidence():
    request = facts.FactRequest("weather", _NOW.date(), "rain")
    assert facts._weather_line(request, _NOW, {"condition": "sunny"}, {}) is None
    assert facts._weather_line(request, _NOW, {"condition": "cloudy", "precipitation_probability": False}, {}) is None
    line = facts._weather_line(request, _NOW, {"condition": "sunny", "precipitation": 0}, {})
    assert line is not None and "droog" in line
