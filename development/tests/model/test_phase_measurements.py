"""Exercise the diagnostic offline, including partial transport telemetry."""
import json

import pytest

from tests.support.measure_conversation import READ, WRITE, Lamp, cache_count, run
from eva.application.conversation import ConversationActionCall


def transport(value):
    return json.dumps({"event": "eva_model_transport", "cached_input_tokens": value})


def test_per_turn_measurement_is_offline_and_content_free(monkeypatch, tmp_path):
    monkeypatch.setenv("EVA_MODEL_PROVIDER_DIRECTORY", str(tmp_path))
    (tmp_path / "eva-character-live.json").write_text('{"tone_guidelines":"PRIVATE"}')
    reports = run()
    assert [item["case"] for item in reports] == ["contact", "read", "action"]
    assert [len(item["phases"]) for item in reports] == [1, 2, 3]
    assert [len(item["sources"]) for item in reports] == [0, 1, 2]
    for item in reports:
        assert item["provider"] == "simulated" and item["answer_matched"]
        assert item["total_ms"] >= sum(phase["phase_ms"] for phase in item["phases"])
        assert all(phase["cached"] is None for phase in item["phases"])
        assert item["phases"][0]["growth"] is None
        assert item["phases"][0]["common_instruction_tokens"] is None
    assert reports[-1]["phases"][-1]["common_instruction_tokens"] > 0
    assert "PRIVATE" not in json.dumps(reports)
    assert "Ha buur" not in json.dumps(reports)


@pytest.mark.parametrize("value", [True, -1, 1.5, None, "17"])
def test_missing_or_invalid_cache_is_not_zero(value):
    assert cache_count(transport(value), 1) is None
    assert cache_count(transport(0), 2) is None
    assert cache_count("noise\n" + transport(0), 1) == 0
    assert cache_count(transport(4) + "\n" + transport(2), 2) == 6


def test_write_without_read_and_duplicate_write_are_blocked(tmp_path):
    lamp = Lamp((READ, WRITE), tmp_path / "lamp")
    read = ConversationActionCall("read", READ, {})
    write = ConversationActionCall("write", WRITE, {})
    with pytest.raises(ValueError):
        lamp.execute(None, write)
    assert lamp.execute(None, read).output["state"] == "off"
    assert lamp.execute_step(None, write, step_index=1).output["state"] == "on"
    with pytest.raises(ValueError):
        lamp.execute_step(None, write, step_index=2)
