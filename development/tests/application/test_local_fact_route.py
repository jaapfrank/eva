"""Model-selected read codes have neither an address nor an answer of their own."""
from datetime import datetime
import hashlib
from types import SimpleNamespace

import pytest

from eva.application.cancellation import CancellationSignal, WorkInterrupted, cancellation_scope
from eva.application.conversation import ConversationActionCall
from eva.operations import spoken_facts
from eva.operations.spoken_fact_request import parse_fact
from eva.providers import local_fact_route as route
from eva.providers.home_assistant import HomeAssistantProviderSettings
from eva.providers.smart_home_fast_actions import SMART_HOME_LIVE, SmartHomeFastActions
from tests.application.test_contact_model import turn


@pytest.fixture
def local(monkeypatch):
    settings = HomeAssistantProviderSettings(
        endpoint_url="https://station.invalid", credential="fixture", effects_enabled=False,
        effect_allowlist=(), effect_principal_sha256_allowlist=(hashlib.sha256(b"tester").hexdigest(),),
        event_domains=("weather",))
    provider = SmartHomeFastActions(settings)
    station = {"entity_id": "weather.home", "state": "sunny", "attributes": {
        "friendly_name": "private", "temperature_unit": "°C", "temperature": 8,
        "precipitation_unit": "mm", "wind_speed_unit": "km/h", "wind_speed": 5}}
    rows = [{"datetime": "2027-01-02T23:15:00Z", "condition": "sunny", "temperature": 11},
            {"datetime": "2027-01-01T23:15:00Z", "condition": "cloudy", "temperature": 10,
             "wind_speed": 12, "precipitation": 3, "precipitation_probability": 70}]
    f = SimpleNamespace(provider=provider, station=station, rows=rows, reads=[],
                        now=datetime.fromisoformat("2026-12-31T23:05:00+00:00"))

    def fetch():
        f.reads.append("states")
        return [station]

    def forecast(url, token, entity):
        assert (url, token, entity) == (settings.endpoint_url, settings.credential, "weather.home")
        f.reads.append("daily")
        return {"service_response": {entity: {"forecast": rows}}}

    def ask(text, target, **extra):
        call = ConversationActionCall("chosen", SMART_HOME_LIVE.name,
            {"operation": "read_local_fact", "target": target, **extra})
        return route.read_fact(provider, turn(text=text, principal="tester"), call).output

    monkeypatch.setenv("EVA_CONVERSATION_TIMEZONE", "Europe/Amsterdam")
    monkeypatch.setattr(route, "datetime", SimpleNamespace(now=lambda zone: f.now.astimezone(zone)))
    monkeypatch.setattr(provider, "_fetch_states", fetch)
    monkeypatch.setattr(spoken_facts, "ha_daily_forecast", forecast)
    f.ask = ask
    return f


@pytest.mark.parametrize(("question", "target", "answer"), [
    ("Wat geeft de klok aan?", "clock", "Het is nu 00:05."),
    ("Welke datum staat er op de kalender?", "date", "Vandaag is het vrijdag 1 januari 2027."),
    ("Welke dag is het morgen?", "weekday", "Morgen is het zaterdag."),
    ("Welk weeknummer is het?", "week", "Vandaag is het week 53."),
])
def test_local_calendar_and_clock_never_call_the_weather_station(local, question, target, answer):
    assert local.ask(question, target) == {
        "status": "verified", "completeness": "complete", "operation": "read_local_fact", "answer": answer}
    assert not local.reads


def test_new_wording_keeps_only_the_day_slot_and_always_reads_live(local):
    first = "Wat voorspellen de weergoden voor morgen?"
    second = first.replace("morgen", "overmorgen")
    assert parse_fact(first, local.now.date()) is None
    assert route.question_key(first) is not None
    assert route.question_key(first) == route.question_key(second)
    assert route.question_key(first) != route.question_key("Wat voorspellen de weergoden?")
    assert local.ask(first, "weather")["answer"] == "Morgen wordt het bewolkt, met een maximum van 10 graden."
    assert local.ask(second, "weather")["answer"].startswith("Overmorgen wordt het zonnig")
    local.now = datetime.fromisoformat("2027-01-01T23:05:00+00:00")
    assert local.ask(first, "weather")["answer"].startswith("Morgen wordt het zonnig")
    assert local.reads == ["states", "daily"] * 3


@pytest.mark.parametrize(("text", "target", "part"), [
    ("Wat doet het weer buiten?", "weather", "nu zonnig"),
    ("Wat geeft de buitentemperatuur aan?", "temperature", "8 graden"),
    ("Hoe hard waait het zaterdag?", "wind", "12 kilometer per uur"),
    ("Hoe groot is de kans op regen morgen?", "chance", "70 procent"),
    ("Hoeveel neerslag valt er morgen?", "amount", "3 millimeter"),
    ("Regent het op dit moment?", "rain", "nu droog"),
])
def test_projection_has_no_station_metadata(local, text, target, part):
    output = local.ask(text, target)
    assert set(output) == {"status", "operation", "completeness", "answer"}
    assert output["status"] == "verified" and part in output["answer"]
    assert "private" not in repr(output) and "weather.home" not in repr(output)


@pytest.mark.parametrize("question", [
    "Hoe warm is het binnen?", "Hoe warm is het?", "Wat is de temperatuur?",
    "Hoe warm is het morgen binnen?", "Wat is de temperatuur in huis morgen?",
    "Wat doet het weer daar morgen?", "Hoeveel graden is het morgen in de schuur?",
    "Hoe is het weer overmorgen bij het strand?", "Wat wordt het weer thuis of in het park?",
    "Wat is de kans?", "Hoe was het weer?", "Is het weer aan?",
    "Wat is het weer in Amsterdam?", "Wat doet het weer daar?", "Hoe laat is het in London?",
    "Hoe wordt het weer voor Parijs?", "Wat is de temperatuur morgen Rotterdam?",
    "Wat wordt het weer vandaag en morgen?", "Wat is het weer? Doe de lamp aan.",
    "En overmorgen?", "Regent het dan?", "Wat doet het weer gisteren?", "Hoe laat is het morgen?",
    "Hoe laat gaat het morgen regenen?", "Wat is morgen om acht uur de temperatuur?",
    "Wat wordt het weer en zet de lamp aan", "Hoe warm wordt het morgen wat is de regenkans?",
    "Moet ik morgen een jas mee?", "Is het goed weer om te fietsen?", "Is het morgen niet koud?",
    "Vertel me het weer", "Zet een wekker", "Wat staat er op de agenda?", "Wat is de luchtvochtigheid?",
])
def test_other_turns_are_not_learnable_or_readable(local, question):
    assert route.question_key(question) is None
    assert local.ask(question, "weather")["action_admitted"] is False
    assert not local.reads


def test_model_cannot_redirect_the_source_or_override_the_date(local):
    for target, extra in (("weather.home", {}), ("temperature", {}), ("clock", {}),
                          ("weather", {"calendar_date": "2027-01-03"}),
                          ("weather", {"state": "on"}), ("weather", {"domain": "light"})):
        result = local.ask("Wat wordt het weer morgen?", target, **extra)
        assert result == {"status": "unavailable", "action_admitted": False, "operation": "read_local_fact"}
    assert not local.reads


def test_no_approximate_answer_for_missing_forecast_or_broken_source(local, monkeypatch):
    local.rows.clear()
    text = "Wat voorspellen de weergoden voor morgen?"
    assert local.ask(text, "weather")["status"] == "unavailable"
    def fail():
        raise TimeoutError("sensitive detail")
    monkeypatch.setattr(local.provider, "_fetch_states", fail)
    assert local.ask(text, "weather") == {
        "status": "unavailable", "action_admitted": False, "operation": "read_local_fact"}


def test_cancellation_between_reads_is_not_a_source_failure(local, monkeypatch):
    signal = CancellationSignal()
    def interrupted():
        signal.cancel()
        return [local.station]
    monkeypatch.setattr(local.provider, "_fetch_states", interrupted)
    with cancellation_scope(signal), pytest.raises(WorkInterrupted):
        local.ask("Wat wordt het weer morgen?", "weather")
    assert not local.reads


def test_unfamiliar_wording_is_bound_to_the_requested_quantity(local):
    for wrong in ("rain", "wind"):
        assert local.ask("Wat geeft de buitentemperatuur aan?", wrong)["status"] == "unavailable"
    assert local.ask("Wat doet de wind morgen?", "temperature")["status"] == "unavailable"
    assert local.ask("Wat voorspellen de weergoden voor morgen?", "rain")["status"] == "unavailable"
    assert not local.reads
    assert "12 kilometer" in local.ask("Wat doet de wind morgen?", "wind")["answer"]


def test_forecast_words_without_day_cannot_substitute_current_state(local):
    assert local.ask("Wat voorspellen de weergoden?", "weather")["status"] == "unavailable"
    assert local.reads == ["states", "daily"]


def test_provider_permission_checked_before_even_a_public_read(local, monkeypatch):
    monkeypatch.setattr(local.provider, "available_for", lambda _: False)
    assert local.ask("Wat doet het weer morgen?", "weather")["action_admitted"] is False
    assert not local.reads


def test_known_paraphrases_share_kind_focus_and_day_type():
    key = route.question_key("Hoe wordt het weer morgen?")
    assert key and key == route.question_key("Wat wordt het weer morgen?")
    assert key == route.question_key("Wat voor weer krijgen we zaterdag?")
    assert key != route.question_key("Hoe is het weer nu?")
    assert key != route.question_key("Gaat het morgen regenen?")
    assert key != route.question_key("Welke datum is het morgen?")
    assert route.question_key("Hoe laat is het?") == route.question_key("Wat is de tijd?")


def test_first_measurement_uses_only_an_exact_live_source(local, monkeypatch, tmp_path):
    from dataclasses import replace
    monkeypatch.setenv("EVA_MODEL_PROVIDER_DIRECTORY", str(tmp_path))
    provider = local.provider
    provider._ha = replace(provider._ha, api_enabled=True)
    row = {"entity_id": "sensor.example", "state": "18.5", "attributes": {
        "friendly_name": "Atelier sensor temperature", "unit_of_measurement": "°C", "device_class": "temperature"}}
    rows = [row]
    provider._device_context = SimpleNamespace(catalog=lambda *_a, **_kw: rows)
    user = turn(text="Hoe warm is het in het atelier?", principal="tester")
    call = provider.explicit_action(user)
    assert call and call.call_id.startswith("eva_source_")
    row["state"] = "19.5"
    receipt = provider.execute(user, call)
    answer = provider.explicit_command_result(user, receipt)
    assert "19,5 graden" in answer and not local.reads
    rows.append({**row, "entity_id": "sensor.second"})
    assert provider.explicit_action(user) is None
    assert provider.execute(user, call).output["action_admitted"] is False
    rows.pop()
    for other in (replace(user, conversation_id="telegram:-42"), replace(user, text="Hoe warm was het in het atelier?"),
                  replace(user, text="Hoe warm is het in het atelier en zet de lamp aan?"),
                  turn(text=user.text, principal="visitor")):
        assert provider.explicit_action(other) is None
    row["state"] = "unavailable"
    assert provider.explicit_action(user) is None
    for question in ("Hoe laat is het?", "Welke dag is het morgen?", "Hoe is het weer nu?"):
        request = turn(text=question, principal="tester")
        first = provider.explicit_action(request)
        assert first and first.arguments["operation"] == "read_local_fact"
        assert provider.explicit_command_result(request, provider.execute(request, first))


def test_dynamic_source_labels_and_same_name_status_are_read_only(local, monkeypatch, tmp_path):
    from dataclasses import replace
    monkeypatch.setenv("EVA_MODEL_PROVIDER_DIRECTORY", str(tmp_path))
    provider = local.provider
    provider._ha = replace(provider._ha, api_enabled=True)
    rows = [{"entity_id": "sensor.flux", "state": "52", "measurement_name": "Fluxwaarde",
             "attributes": {"friendly_name": "Kas sensor Flux", "device_class": "flux", "unit_of_measurement": "u"}}]
    provider._device_context = SimpleNamespace(catalog=lambda *_a, **_kw: rows)
    user = turn(text="Wat is de fluxwaarde in de kas?", principal="tester")
    call = provider.explicit_action(user)
    assert call and call.arguments == {"target": "sensor.flux", "operation": "read_status"}
    receipt = provider.execute(user, call)
    answer = provider.explicit_command_result(user, receipt)
    assert answer == "Kas Fluxwaarde is 52 u."
    assert provider.reply_guard(user, (receipt,))(answer) == answer
    assert not (tmp_path / "verified-controls-v1.json").exists()
    rows.append({**rows[0], "entity_id": "sensor.other"})
    assert provider.explicit_action(user) is None
    assert provider.execute(user, call).output["action_admitted"] is False
    rows.pop()
    rows[0]["measurement_name"] = "Fluxgetal"
    assert provider.explicit_action(user) is None
    assert provider.explicit_action(replace(user, text="Wat was de fluxwaarde in de kas?")) is None

    user = turn(text="Staat de werkbank aan?", principal="tester")
    rows[:] = [{"entity_id": "switch.a", "state": "on", "attributes": {"friendly_name": "Werkbank"}}]
    call = provider.explicit_action(user)
    assert call and call.arguments["operation"] == "read_status"
    single = provider.execute(user, call)
    assert provider.explicit_command_result(user, single) == "Werkbank staat aan."
    # A previous model-selected reading exists in the private binding store.
    old = replace(single, call=replace(call, call_id="previous"))
    provider.reply_guard(user, (old,))("ok")
    assert (tmp_path / "verified-controls-v1.json").is_file()
    rows.append({"entity_id": "light.b", "state": "unavailable", "attributes": {"friendly_name": "Werkbank"}})
    assert provider.execute(user, call).output["action_admitted"] is False
    pair = provider.explicit_action(user)
    assert pair and pair.arguments["operation"] == "read_status"
    receipt = provider.execute(user, pair)
    assert receipt.output["status"] == "partial"
    assert "Eén bron meldt aan, de andere is onbereikbaar" in provider.explicit_command_result(user, receipt)
    rows[1]["state"] = "off"
    assert "1 aan, 1 uit" in provider.explicit_command_result(user, provider.execute(user, pair))
    rows[1]["attributes"]["entity_id"] = ["light.c"]
    assert provider.explicit_action(user) is None and not local.reads


def test_live_zone_requires_a_unique_current_measurement(local, monkeypatch, tmp_path):
    from dataclasses import replace
    monkeypatch.setenv("EVA_MODEL_PROVIDER_DIRECTORY", str(tmp_path))
    provider = local.provider
    provider._ha = replace(provider._ha, api_enabled=True)
    attrs = {"friendly_name": "Atelier", "current_temperature": 18.5, "temperature_unit": "°C", "temperature": 23}
    zone = {"entity_id": "climate.studio", "state": "off", "attributes": attrs}
    sensors, zones = [], [zone]
    provider._device_context = SimpleNamespace(catalog=lambda dom, **kw: zones if dom == "climate" else sensors)
    user = turn(text="Hoe warm is het in het atelier?", principal="tester")
    call = provider.explicit_action(user)
    assert call and call.call_id.startswith("eva_source_live_")
    attrs["current_temperature"] = 19.5
    receipt = provider.execute(user, call)
    answer = provider.explicit_command_result(user, receipt)
    assert "19,5 graden" in answer and "23" not in answer and not local.reads
    assert provider.reply_guard(user, (receipt,))(answer) == answer
    assert not (tmp_path / "verified-controls-v1.json").exists()
    for change in ({"current_temperature": None}, {"temperature_unit": "°F"}, {"friendly_name": "Atelier 2"}):
        zones[:] = [{**zone, "attributes": {**attrs, **change}}]
        assert provider.explicit_action(user) is None
        assert provider.execute(user, call).output["action_admitted"] is False
    zones[:] = [{**zone, "state": "unavailable"}]
    assert provider.explicit_action(user) is None
    zones.append({**zone, "entity_id": "climate.other"})
    assert provider.explicit_action(user) is None
    zones[:] = [zone]
    assert provider.explicit_action(replace(user, conversation_id="telegram:-42")) is None
    sensors.append({"entity_id": "sensor.room", "state": "16", "attributes": {
        "friendly_name": "Atelier temperatuur", "device_class": "temperature", "unit_of_measurement": "°C"}})
    assert provider.explicit_action(user).arguments["target"] == "sensor.room"
    assert provider.execute(user, call).output["action_admitted"] is False


def test_exact_read_checks_one_row_and_falls_back_on_mismatch(local, monkeypatch):
    from dataclasses import replace
    provider = local.provider
    provider._ha = replace(provider._ha, api_enabled=True)
    user = turn(text="Status?", principal="tester")
    paths = []
    row = {"entity_id": "light.fixture", "state": "on", "attributes": {"friendly_name": "De lamp"}}
    def read(method, path):
        assert method == "GET"
        paths.append(path)
        return row
    monkeypatch.setattr(provider, "_ha_request", read)
    call = ConversationActionCall("read", SMART_HOME_LIVE.name, {"target": "light.fixture", "operation": "read_status"})
    assert provider.execute(user, call).output["entities"][0]["state"] == "on"
    assert paths == ["/api/states/light.fixture"] and not local.reads
    row["entity_id"] = "light.other"
    assert not provider.execute(user, call).output["entities"]
    assert local.reads == ["states"]
    assert len(paths) == 2
