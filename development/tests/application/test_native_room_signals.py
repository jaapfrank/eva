"""Public room snapshots and retained state under the existing manager lock."""
from datetime import datetime, timedelta, timezone

import pytest

from eva.application.home_proprioception import HomeProprioceptionManager


NOW = datetime(2026, 1, 1, 22, 10, 5, tzinfo=timezone(timedelta(hours=2)))
STAMP = "2026-01-01T20:10:05Z"


@pytest.fixture
def manager(tmp_path):
    return HomeProprioceptionManager(tmp_path)


def sample(manager, state, metric, value, *, room="test", source="src", now=NOW):
    return manager._ingest_signal_unlocked(
        state, room_id=room, source_id=source, metric_kind=metric, value=value, now=now,
    )


@pytest.mark.parametrize("seconds,motion,occupancy", [
    (-10, 1.0, 0.84), (0, 1.0, 0.84), (90, 0.3679, 0.5773), (240, 0.0695, 0.309),
    (86401, 0.0, 0.0),
])
def test_decay_does_not_change_source_metadata(manager, seconds, motion, occupancy):
    room = dict(updated_at=STAMP, motion_energy=1.0, occupancy_probability=0.84, extra=["retained"])
    original = room.copy()
    result = manager._decay_room_unlocked(room, NOW + timedelta(seconds=seconds))
    assert room == original
    assert result == dict(original, motion_energy=motion, occupancy_probability=occupancy)
    assert result is not room and result["extra"] is room["extra"]


def test_decay_rounds_before_threshold_and_handles_legacy_nonfinite_values(manager):
    room = dict(updated_at="broken", motion_energy="0.00996", occupancy_probability=0.00994)
    assert manager._decay_room_unlocked(room, NOW) == dict(room, motion_energy=0.01, occupancy_probability=0.0)
    room.update(motion_energy="NaN", occupancy_probability=2)
    assert manager._decay_room_unlocked(room, NOW) == dict(room, motion_energy=0.0, occupancy_probability=1.0)


@pytest.mark.parametrize("kind,value,motion,occupancy,ema,variance,last_motion", [
    ("zigbee_lqi", 4.499, 0.0, 0.0, 1.125, 5.0603, None),
    ("zigbee_lqi", 4.5, 0.25, 0.2625, 1.125, 5.0625, STAMP),
    ("zigbee_lqi", 100000.0, 0.88, 0.924, 25000.0, 250000.0, STAMP),
    ("wifi_rtt_ms", 3.5, 0.18, 0.189, 1.05, 3.0625, None),
    # Record the timestamp from the unrounded impulse, just below 0.2 at 4 ms.
    ("wifi_rtt_ms", 4.0, 0.2, 0.21, 1.2, 4.0, None),
    ("wifi_rtt_ms", 4.001, 0.2, 0.21, 1.2, 4.002, STAMP),
    ("wifi_rtt_ms", 100000.0, 0.65, 0.6825, 30000.0, 250000.0, STAMP),
    ("motion_binary", 0.5, 0.92, 0.966, 0.5, 0.0, STAMP),
    ("light_state", 0.499, 0.0, 0.0, 0.499, 0.0, None),
    ("light_state", 0.5, 0.78, 0.819, 0.5, 0.0, STAMP),
])
def test_signal_thresholds_and_caps(manager, kind, value, motion, occupancy, ema, variance, last_motion):
    state = {"rooms": {}}
    first = sample(manager, state, kind, 0.0)
    key = kind + ":src"
    result = sample(manager, state, kind, value)
    assert first["sources"][key]["last_value"] == 0.0
    assert result is state["rooms"]["test"]
    assert result == dict(
        room_id="test", motion_energy=motion, occupancy_probability=occupancy,
        sources={key: dict(last_value=value, ema=ema, var=variance, seen_at=STAMP)},
        active_modalities=[kind], last_motion_at=last_motion,
        signal_variance=variance, updated_at=STAMP,
    )


def test_first_radio_sample_retains_unrounded_variance_for_next_sample(manager):
    state = {"rooms": {"test": {"signal_variance": 1.2345, "last_motion_at": "previous"}}}
    first = sample(manager, state, "zigbee_lqi", 1.23456)
    assert first["sources"]["zigbee_lqi:src"]["var"] == 1.2345 * 0.85
    assert first["signal_variance"] == 1.0493
    second = sample(manager, state, "zigbee_lqi", 5.73456)
    assert second["signal_variance"] == 5.8485
    assert second["last_motion_at"] == "previous"
    assert second["motion_energy"] == 0.0


def test_history_limits_preserve_order_on_ties_and_keep_newer_rooms(manager):
    state = {"rooms": {}, "devices": {"other": 1}}
    for i in range(25):
        room = sample(manager, state, "light_state", 1, source=str(i))
    assert list(room["sources"]) == [f"light_state:{i}" for i in range(24)]
    room = sample(manager, state, "motion_binary", 1, now=NOW + timedelta(seconds=1))
    assert list(room["sources"]) == ["motion_binary:src"] + [f"light_state:{i}" for i in range(23)]
    assert room["active_modalities"] == ["light_state", "motion_binary"]
    for i in range(32):
        sample(manager, state, "wifi_rtt_ms", 12, room=str(i))
    assert list(state["rooms"]) == ["test"] + [str(i) for i in range(31)]
    assert state["devices"] == {"other": 1}


def test_mixed_voice_runtime_cannot_admit_background_work(monkeypatch):
    from eva.application import task_runtime

    task_runtime.require_runtime()
    text = task_runtime.import_module("eva_text_rs")
    for member in ("RENDER_PARTS_VERSION", "render_parts", "literal_parts", "WYOMING_VERSION",
                   "BIOMETRICS_VERSION", "SPEECH_PCM_VERSION", "speaker_score", "speaker_embedding", "pcm_peak",
                   "WyomingDecoder", "clean_spoken_dutch", "direct_tools"):
        with monkeypatch.context() as patch:
            patch.delattr(text, member)
            with pytest.raises(ImportError):
                task_runtime.require_runtime()


def test_mixed_control_and_database_runtime_is_rejected(monkeypatch):
    from eva.application import task_runtime

    dialogue = task_runtime.engine()
    for member in ("POLICY_VERSION", "policy_access", "private_text", "guest_turn",
                   "APPLIANCE_VERSION", "renew_session", "SCHEDULING_VERSION", "schedule_window",
                   "TIMELINE_VERSION", "timeline_restore", "timeline_group", "WORK_VERSION", "work_claim"):
        with monkeypatch.context() as patch:
            patch.delattr(dialogue, member)
            task_runtime.engine.cache_clear()
            with pytest.raises(ImportError):
                task_runtime.require_runtime()
    task_runtime.require_runtime()
