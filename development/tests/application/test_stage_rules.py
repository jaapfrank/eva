"""Privacy, timing and transport contracts shared by all stage viewers."""
from base64 import b64encode
from datetime import UTC, datetime
from unittest.mock import patch

import pytest

from eva.application.holostage import HoloStageManager
from eva.application.task_runtime import engine


def test_owner_projection_reads_one_revision_and_keeps_origin_precedence(tmp_path, monkeypatch):
    stage = HoloStageManager(tmp_path)
    now = datetime(2026, 12, 28, 12, tzinfo=UTC)
    for scope in ("LAN", "PUBLIC"):
        monkeypatch.delenv(f"EVA_HOLOSTAGE_{scope}_ORIGIN", raising=False)
    stage.set_lan_stage_origin("http://192.168.10.3:8765", now=now)
    stage.set_public_stage_origin("https://old.example.org", now=now)
    (tmp_path / "holostage_lan_origin.txt").write_text("http://192.168.10.4:8765")
    (tmp_path / "holostage_public_origin.txt").write_text("https://new.example.org")
    with patch.object(stage, "_read_readonly", wraps=stage._read_readonly) as reads:
        view = stage.build_stage_state(now=now)
        reads.assert_called_once_with(now)
    assert view["lan_stage_origin"] == "http://192.168.10.3:8765"
    assert view["public_stage_origin"] == "https://new.example.org"
    assert view["cards"]["household_today"]["weekday_nl"] == "maandag"
    monkeypatch.setenv("EVA_HOLOSTAGE_LAN_ORIGIN", "http://127.0.0.1:8765")
    assert stage.get_lan_stage_origin(now=now) == view["lan_stage_origin"]
    with pytest.raises(ValueError):
        stage.validate_public_stage_origin("https://@new.example.org")


def test_ephemeral_entries_are_copies_with_a_hard_limit_and_monitor_clock_changes():
    cache = engine().StageVisuals()
    for i in range(17):
        entry = cache.put(str(i), str(i), "note", " room ", "", "begin", "end", 100, 10)
        entry["summary_nl"] = "modified"
    assert cache.get("0", 100) is None
    assert cache.get("16", 97) is None
    active = cache.get("16", 109)
    assert active["summary_nl"] == "note" and active["source_label"] == "room"
    assert active["remaining_seconds"] == 1
    assert cache.get("16", 110) is None
    assert cache.clear("16") is False


def test_ambiguous_spoken_alias_does_not_replace_a_member_id():
    members = {key: {"display_name": "Sam"} for key in ("owner-1", "family-2")}
    speaker = {"status": "household_voice_candidate", "member_id": "sam"}
    select = engine().stage_select_member
    assert select(members, speaker, True, False) is None
    speaker["member_id"] = "family-2"
    assert select(members, speaker, True, False) == "family-2"


def test_audio_is_optional_and_invalid_images_never_reach_the_model():
    native = engine()
    audio = bytes(6400)
    payload = {"text": " Hallo ", "audio_pcm_b64": b64encode(audio).decode()}
    assert native.stage_turn_request(payload, True, len(audio)) == ("Hallo", audio)
    assert native.stage_turn_request(payload, False, len(audio)) == ("Hallo", None)
    payload["audio_pcm_b64"] = "!"
    assert native.stage_turn_request(payload, True, len(audio)) == ("Hallo", None)
    with pytest.raises(ValueError):
        native.stage_frame_request({"image_b64": "!" * 90})
    with pytest.raises(ValueError):
        native.stage_turn_request({"text": " "}, True, len(audio))
