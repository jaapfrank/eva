"""Voice decisions without live devices, credentials, or network access."""
from types import SimpleNamespace

from eva.adapters.local_tokenizer import native_text
from eva.operations.appliance_fastpath import ApplianceFastPathEngine, _fmt_nl_num


def test_skill_binds_units_before_positional_arguments():
    api = native_text()
    raw = "Bereken voor 4 dagen met 50 watt bij 0,29 euro per kWh"
    keys = ["vermogen", "prijs_kwh", "dagen"]
    values = api.voice_skill_inputs(raw, raw.lower(), keys)
    assert values == {"vermogen": 50, "prijs_kwh": 0.29, "dagen": 4}
    assert type(values["vermogen"]) is int
    assert api.voice_skill_inputs("50 watt", "50 watt", keys) is None
    assert api.voice_skill_inputs('{"eigen":false}', "", keys) == {"eigen": False}
    assert api.voice_skill_reply(
        "stroom", values, {"kosten_dag": .35, "kosten_jaar": 127}, _fmt_nl_num,
    ) == ("Volgens mijn stroom kost 50 watt bij € 0,29 per kWh ongeveer € 0,35 per dag "
          "en € 127,00 per jaar bij continu gebruik.")


def test_status_is_scoped_to_screen_and_ignores_non_queries():
    api = native_text()
    assert api.voice_status_query("zet de systeemcheck uit") is None
    assert api.voice_status_query("eva, waar ben je mee bezig?") == ("tasks", False)
    assert api.voice_status_query("toon alle opdrachten") == ("tasks", True)
    tasks = [{"status": "running", "steps": [{"label": "herlezen"}]}, {"status": "failed"}]
    assert api.voice_screen_reply(tasks, False, False, 0) == (
        "Op dit scherm loopt een opdracht (laatste stap: herlezen).", "opdrachten",
    )
    assert api.voice_screen_reply(tasks, False, True, 0)[0].endswith("1 bezig; 1 niet gelukt.")


def test_home_projection_uses_one_ranker_for_spoken_and_structured_answers():
    api = native_text()
    rows = [{"entity_id": "sensor.room", "state": "19.5", "attributes": {"unit_of_measurement": "°C"}}]
    args = ("lees_klimaat", "keuken", rows, ApplianceFastPathEngine._rank_entities, _fmt_nl_num, {})
    # Match the configured room, independently of the external entity cache.
    rows[0]["entity_id"] = "sensor.keuken"
    assert api.voice_home_read(*args, "Lola")["reply_text"] == "keuken meet nu 19,5 graden."
    assert api.voice_home_read(*args, None)["gevonden"] == [{"naam": "sensor.keuken", "temperatuur_c": "19.5"}]


def test_extension_preserves_negations_and_does_not_repeat_a_completed_prefix():
    api = native_text()
    heard = "Doe de lamp in de slaapkamer voor mij alsjeblieft niet uit"
    active = [SimpleNamespace(submitted=heard)]
    assert api.speech_can_extend(heard, "opdracht: " + heard)
    assert api.speech_chain(heard, active) == -2
    assert api.speech_chain(heard + " in de avond", active) == -1
    assert api.speech_chain(heard + ". Welke lampen staan er aan?", active) == 0


def test_sherpa_runtime_models_do_not_escape_to_other_profiles(tmp_path):
    api = native_text()
    root = tmp_path / "live"
    folder = root / "wakeword" / "sherpa"
    lib = folder / "lib"
    lib.mkdir(parents=True)
    (lib / "libsherpa-onnx-c-api.so").touch()
    (lib / "libonnxruntime.so").touch()
    model = folder / "silero_vad.onnx"
    model.touch()
    outside = tmp_path / "test-profile"
    assert api.sherpa_assets(False, "", "", outside, outside.resolve(), root.resolve()) is None
    inside = root / "profile"
    assert api.sherpa_assets(False, "", "", inside, inside.resolve(), root.resolve())
