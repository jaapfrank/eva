"""Tests for the unknown-face ledger ("Wie is dit?"), enrollment of newcomers and root-safe private writes (#191)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
import json
import os
from pathlib import Path
import stat
from typing import Any

import pytest

from eva.application.household_head_settings import HouseholdHeadSettings
from eva.operations.doorbell_reflex import DoorbellReflexController
from eva.operations.unknown_face_ledger import (
    GLOBAL_ASK_COOLDOWN_S,
    MAX_ASKS_PER_CLUSTER,
    UnknownFaceLedger,
    clean_camera_label,
    split_unknown_embeddings,
    unknown_scene_marker,
    who_is_this_text,
)


def _one_hot(idx: int, *, noise: float = 0.0) -> list[float]:
    vals = [0.0] * 512
    vals[idx % 512] = 1.0
    if noise:
        vals[(idx + 1) % 512] = noise
    return vals


def _sharp_unknown(idx: int, *, noise: float = 0.0) -> dict[str, Any]:
    return {
        "status": "unknown",
        "bbox": [100, 80, 260, 260],
        "det_score": 0.93,
        "sharpness": 0.8,
        "frontal_pose": 0.8,
        "_embedding": _one_hot(idx, noise=noise),
    }


def _make_jpeg(width: int, height: int) -> bytes:
    sof0_payload = b"\x08" + height.to_bytes(2, "big") + width.to_bytes(2, "big") + b"\x03\x01\x11\x00\x02\x11\x01\x03\x11\x01"
    sof0 = b"\xff\xc0" + (len(sof0_payload) + 2).to_bytes(2, "big") + sof0_payload
    app0 = b"\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
    return b"\xff\xd8" + app0 + sof0 + b"\xff\xd9" + (b"\x00" * 600)


def test_split_unknown_embeddings_strips_private_vectors_and_filters_weak_faces() -> None:
    blurry = _sharp_unknown(1)
    blurry["sharpness"] = 0.1
    tiny = _sharp_unknown(2)
    tiny["bbox"] = [0, 0, 20, 20]
    known = _sharp_unknown(3)
    known["status"] = "known_candidate"
    good = _sharp_unknown(4)
    faces = [blurry, tiny, known, good]
    cands = split_unknown_embeddings(faces)
    assert len(cands) == 1 and cands[0][1] is good
    assert all("_embedding" not in f for f in faces)


def test_ledger_asks_once_merges_same_person_and_enforces_cooldowns(tmp_path: Path) -> None:
    ledger = UnknownFaceLedger(tmp_path)
    t0 = datetime(2026, 12, 10, 18, 0, tzinfo=UTC)

    def sight(idx: int, at: datetime, noise: float = 0.0, snap: str = "snap_a") -> list[dict[str, Any]]:
        cands = split_unknown_embeddings([_sharp_unknown(idx, noise=noise)])
        return ledger.observe(cands, snapshot_id=snap, camera_label="G5 tuin", now=at)

    first = sight(10, t0)
    assert len(first) == 1 and first[0]["snapshot_id"] == "snap_a"
    # Same person seen again a minute later (slightly different embedding): merged, not asked twice
    assert sight(10, t0 + timedelta(minutes=1), noise=0.2, snap="snap_b") == []
    doc = json.loads(ledger.path.read_text(encoding="utf-8"))
    assert len(doc["clusters"]) == 1 and doc["clusters"][0]["sightings"] == 2
    assert stat.S_IMODE(ledger.path.stat().st_mode) == 0o600
    assert "jpg" not in ledger.path.read_text(encoding="utf-8").lower()

    # A different person inside the global cooldown is stored but not asked yet...
    assert sight(200, t0 + timedelta(minutes=2)) == []
    # ...and is asked on the next sighting once the cooldown has passed
    later = t0 + timedelta(seconds=GLOBAL_ASK_COOLDOWN_S + 150)
    again = sight(200, later, snap="snap_c")
    assert len(again) == 1 and again[0]["snapshot_id"] == "snap_c"

    # Re-asking the first person is limited to once per 24h and MAX_ASKS_PER_CLUSTER overall
    asked = 1
    cur = t0
    for _ in range(6):
        cur += timedelta(hours=25)
        if sight(10, cur):
            asked += 1
    assert asked == MAX_ASKS_PER_CLUSTER


def test_ledger_expires_old_clusters(tmp_path: Path) -> None:
    ledger = UnknownFaceLedger(tmp_path)
    t0 = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
    ledger.observe(split_unknown_embeddings([_sharp_unknown(7)]), snapshot_id="snap_x", camera_label="Tuin", now=t0)
    ledger.observe(
        split_unknown_embeddings([_sharp_unknown(300)]), snapshot_id="snap_y", camera_label="Tuin", now=t0 + timedelta(days=15)
    )
    doc = json.loads(ledger.path.read_text(encoding="utf-8"))
    assert [c["snapshot_id"] for c in doc["clusters"]] == ["snap_y"]


def test_labels_and_question_text_are_clean() -> None:
    assert clean_camera_label("G5 tuin High resolution channel") == "G5 tuin"
    assert clean_camera_label("G4 Doorbell Pro PoE High resolution channel 2") == "G4 Doorbell Pro PoE"
    assert who_is_this_text("G5 tuin High resolution channel", "snap_1") == "Wie is dat in de tuin?"
    assert "enroll_face" in unknown_scene_marker("G5 tuin")


def test_camera_reflex_asks_who_is_this_once_and_marks_snapshot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from eva.operations import doorbell_reflex

    ha_states = [
        {"entity_id": "person.alex", "state": "home", "attributes": {"friendly_name": "Alex"}},
        {"entity_id": "camera.yard_high_resolution_channel", "state": "recording", "attributes": {"friendly_name": "Yard Cam High resolution channel"}},
    ]
    monkeypatch.setattr(doorbell_reflex, "ha_list_all_states", lambda url, tok: ha_states)
    high_jpg = _make_jpeg(3840, 2160)

    class _Store:
        def analyze_image_bytes(self, raw: bytes) -> dict[str, Any]:  # pragma: no cover - ledger path must be used
            raise AssertionError("embedding-aware analysis expected")

        def analyze_image_bytes_with_embeddings(self, raw: bytes) -> dict[str, Any]:
            return {"models_ready": True, "faces": [_sharp_unknown(42)]}

    class _Bio:
        def observe_camera_frame(self, **kw: Any) -> None:
            raise AssertionError("an unknown outdoor face must never reach the indoor shield")

    sent: list[tuple[str, int]] = []
    ctrl = DoorbellReflexController(
        ha_url="http://ha.local:8123",
        ha_token="tok",
        mp_dir=tmp_path / "mp",
        face_store=_Store(),  # type: ignore[arg-type]
        biometrics=_Bio(),  # type: ignore[arg-type]
        highres_capturer=lambda *, camera_hint, camera_entity_id, runtime_root=None: (high_jpg, "image/jpeg", "Yard Cam High resolution channel"),
    )
    monkeypatch.setattr(ctrl, "_notify_household_telegram", lambda text, *, image_bytes=None, owner_only=False: sent.append((text, len(image_bytes or b"")) if owner_only else ("NOT-OWNER-ONLY", 0)) or 1)

    res = ctrl.handle_camera_person_trigger(entity_id="binary_sensor.yard_person_detected", friendly_name="Yard Cam Person detected")
    assert res["status"] == "camera_quiet_person_observed"
    assert sent == [("Wie is dat in de tuin?", len(high_jpg))]

    inbox = json.loads((tmp_path / "mp" / "proactive-inbox.json").read_text(encoding="utf-8"))
    card = [i for i in inbox if i["kind"] == "escalation_card"]
    assert len(card) == 1 and card[0]["tier"] == 2 and card[0]["title"] == "Wie is dit?"

    index = json.loads((tmp_path / "mp" / "camera-snapshots" / "index.json").read_text(encoding="utf-8"))
    item = index["items"][-1] if index["items"][-1]["source_kind"] == "camera_person_reflex" else index["items"][0]
    assert "enroll_face" in str(item["scene_description"])
    assert item["snapshot_id"] and item["snapshot_id"] not in sent[0][0] and card[0]["text"] == sent[0][0]

    # Same person again after the per-sensor debounce: remembered, never re-asked within 24h
    ctrl._last_camera_person_mono.clear()
    res2 = ctrl.handle_camera_person_trigger(entity_id="binary_sensor.yard_person_detected", friendly_name="Yard Cam Person detected")
    assert res2["status"] == "camera_quiet_person_observed"
    assert len(sent) == 1


def test_camera_reflex_never_asks_for_multiple_unknown_faces_or_without_profiles(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from eva.operations import doorbell_reflex

    ha_states = [
        {"entity_id": "person.alex", "state": "home", "attributes": {"friendly_name": "Alex"}},
        {"entity_id": "camera.yard_high_resolution_channel", "state": "recording", "attributes": {"friendly_name": "Yard Cam High resolution channel"}},
    ]
    monkeypatch.setattr(doorbell_reflex, "ha_list_all_states", lambda url, tok: ha_states)
    high_jpg = _make_jpeg(3840, 2160)
    scenarios = {
        "two_unknown": {"models_ready": True, "profiles_ready": True, "faces": [_sharp_unknown(1), _sharp_unknown(2)]},
        "no_profiles": {"models_ready": True, "profiles_ready": False, "faces": [_sharp_unknown(3)]},
    }
    for name, payload in scenarios.items():
        class _Store:
            def analyze_image_bytes_with_embeddings(self, raw: bytes, _p: dict[str, Any] = payload) -> dict[str, Any]:
                return {**_p, "faces": [dict(f) for f in _p["faces"]]}

        sent: list[str] = []
        ctrl = DoorbellReflexController(
            ha_url="http://ha.local:8123",
            ha_token="tok",
            mp_dir=tmp_path / name,
            face_store=_Store(),  # type: ignore[arg-type]
            biometrics=object(),  # type: ignore[arg-type]
            highres_capturer=lambda *, camera_hint, camera_entity_id, runtime_root=None: (high_jpg, "image/jpeg", "Yard Cam"),
        )
        monkeypatch.setattr(ctrl, "_notify_household_telegram", lambda text, *, image_bytes=None, owner_only=False, _s=sent: _s.append(text) or 1)
        ctrl.handle_camera_person_trigger(entity_id="binary_sensor.yard_person_detected", friendly_name="Yard Cam Person detected")
        assert sent == [], name
        assert not (tmp_path / name / "unknown-faces.json").exists(), name


def test_enroll_photo_picks_the_unnamed_face_next_to_a_known_resident(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from eva.operations import local_face_enrollment as lfe

    store = lfe.LocalFaceEnrollmentStore(tmp_path, household_settings=HouseholdHeadSettings(tmp_path))
    store.enroll_embedding(person_or_member_id="owner-jaap", embedding=_one_hot(0), quality=0.9)

    def _det(idx: int, area: int) -> dict[str, Any]:
        return {
            "bbox": [10, 10, 110, 110],
            "oppervlak": area,
            "det_score": 0.93,
            "sharpness": 0.8,
            "frontal_pose": 0.8,
            "embedding": _one_hot(idx),
        }

    class _Engine:
        def extract_faces(self, image_bytes: bytes, *, det_thresh: float = 0.5, max_faces: int = 8) -> list[dict[str, Any]]:
            return [_det(0, 9000), _det(5, 8000)]

    monkeypatch.setattr(lfe, "get_shared_arcface_engine", lambda root=None: _Engine())
    res = store.enroll_photo(person_or_member_id="Piet", image_bytes=b"x", default_role="bekende")
    assert res["display_name"] == "Piet" and res["role"] == "bekende"
    matched = store.match_detections([_det(5, 8000)])
    assert matched[0]["status"] == "known_candidate" and matched[0]["person_label"] == "Piet"
    # Re-enrolling an already recognised resident must never relabel the other face in the photo
    with pytest.raises(ValueError, match="Meerdere gezichten"):
        store.enroll_photo(person_or_member_id="Jaap", image_bytes=b"x", default_role="bekende")


def test_root_rewrite_keeps_service_owner_on_private_json(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from eva.operations.mcp_plugins import common

    target = tmp_path / "vault-services.json"
    target.write_text("{}", encoding="utf-8")
    seen: list[tuple[str, int, int]] = []
    monkeypatch.setattr(os, "geteuid", lambda: 0, raising=False)
    monkeypatch.setattr(os, "chown", lambda p, uid, gid: seen.append((str(p), uid, gid)), raising=False)
    common.write_private_json(target, {"services": {}})
    ref = target.stat()
    assert seen and seen[-1][1:] == (ref.st_uid, ref.st_gid)
    assert json.loads(target.read_text(encoding="utf-8")) == {"services": {}}


@pytest.mark.parametrize("fallback", ["", "7001", "7002", "9999"])
def test_who_is_this_goes_only_to_the_owner_on_telegram(monkeypatch: pytest.MonkeyPatch, fallback: str) -> None:
    from eva.operations import doorbell_tts_ring

    sent_to: list[str] = []

    class _FakeTelegram:
        def __init__(self, *, bot_token: str, timeout_seconds: int = 8) -> None:
            pass

        def send_photo_bytes(self, cid: str, *, filename: str, raw_bytes: bytes, caption: str | None = None, **kw: Any) -> str:
            sent_to.append(cid)
            return "ok"

        def call_envelope(self, method: str, payload: dict[str, Any]) -> None:
            sent_to.append(str(payload["chat_id"]))

    monkeypatch.setattr(doorbell_tts_ring, "TelegramBotApiAdapter", _FakeTelegram)
    monkeypatch.setenv("EVA_TELEGRAM_PROACTIVE_CHAT_ID", fallback)
    status = {
        "members": [
            {"status": "active", "role": "gezinshoofd", "telegram_user_id": 7001},
            {"status": "active", "role": "gezin", "telegram_user_id": 7002},
        ]
    }
    image = b"\xff\xd8" + b"x" * 400
    doorbell_tts_ring.notify_household_telegram(bot_token="t", household_status=status, text="Wie is dit?", image_bytes=image,
                                                roles=frozenset({"gezinshoofd"}))
    assert sent_to == ["7001"]
    sent_to.clear()
    doorbell_tts_ring.notify_household_telegram(bot_token="t", household_status=status, text="Hoi", image_bytes=image)
    assert sent_to == ["7001", "7002"] + (["9999"] if fallback == "9999" else [])


def test_native_cluster_matching_skips_invalid_records_and_keeps_first_tie():
    from eva.operations.camera_identity import nearest_cluster, unit

    query = unit(_one_hot(7))
    first = {"embedding": [str(v) for v in _one_hot(7)]}
    duplicate = {"embedding": _one_hot(7)}
    invalid = [{}, {"embedding": [0] * 512}, {"embedding": [float("nan")] * 512}]
    assert nearest_cluster(query, invalid + [first, duplicate], .36) is first
    assert nearest_cluster(query, invalid + [{"embedding": _one_hot(8)}], .36) is None
    assert unit([1e-9] + [0.] * 511) is None
