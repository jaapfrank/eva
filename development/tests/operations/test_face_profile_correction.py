"""Owner-authorized corrections on synthetic vectors in temporary local stores only."""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from math import sqrt
import sqlite3
import struct
from unittest.mock import Mock

import pytest

from eva.adapters.connectors.local_face_identity import read_enrolled_profiles
from eva.application.household_head_settings import HouseholdHeadSettings
from eva.operations import local_face_enrollment as local

PHOTO = b"the exact synthetic snapshot"


def vector(index=0):
    return [float(i == index) for i in range(512)]


def detection(index=0, **changes):
    return {"bbox": [20, 20, 120, 120], "oppervlak": 10000, "det_score": 0.94,
            "sharpness": 0.8, "frontal_pose": 0.9, "embedding": vector(index)} | changes


def person(mid, name, role="gezin", status="active"):
    return {"member_id": mid, "display_name": name, "status": status, "role": role,
            "principal_id": "principal-" + mid, "principal_binding_id": "binding-" + mid}


@pytest.fixture
def local_store(tmp_path, monkeypatch):
    people = [person("m1", "Alex"), person("m2", "Roos", role="bekende")]
    monkeypatch.setattr(HouseholdHeadSettings, "status", lambda *a, **k: {"members": deepcopy(people)})
    monkeypatch.setattr(HouseholdHeadSettings, "update_member_or_invite",
                        lambda *a, **k: pytest.fail("correction must never create a person"))
    engine = Mock()
    engine.extract_faces.return_value = [detection()]
    monkeypatch.setattr(local, "get_shared_arcface_engine", lambda root: engine)
    store = local.LocalFaceEnrollmentStore(tmp_path, model_root=tmp_path)
    return store, people, engine


def records(store):
    with sqlite3.connect(store.db_path) as db:
        return db.execute("SELECT id, member_id, person, vec, quality, active, created_at FROM faces ORDER BY id").fetchall()


def test_reassigns_exact_wrong_copy_once_and_preserves_every_other_example(local_store):
    store, _, engine = local_store
    store.enroll_embedding(person_or_member_id="m1", embedding=vector(0))
    store.enroll_embedding(person_or_member_id="m1", embedding=vector(1))
    store.enroll_embedding(person_or_member_id="m2", embedding=vector(2))
    before = records(store)
    assert store.match_detections([detection()])[0]["member_id"] == "m1"
    result = store.enroll_correction(PHOTO, person_or_member_id="Roos")
    engine.extract_faces.assert_called_once_with(PHOTO, det_thresh=0.50, max_faces=8)
    assert result["ok"] and result["display_name"] == "Roos" and result["member_id"] == "m2"
    assert result["samples"] == 2 and result["cloud_storage"] is False
    assert "embedding" not in result and "vec" not in result
    after = records(store)
    assert after[1:] == before[1:] and after[0][3] == before[0][3]
    assert [r["member_id"] for r in store.match_detections([detection(i) for i in range(3)])] == ["m2", "m1", "m2"]
    assert store.enroll_correction(PHOTO, person_or_member_id="m2")["samples"] == 2
    assert records(store) == after
    assert len(read_enrolled_profiles(store.db_path)[0]) == 3
    assert store.db_path.stat().st_mode & 0o777 == 0o600


def test_only_confirmed_correction_can_resolve_conflicting_exact_labels(local_store):
    store, _, _ = local_store
    store.enroll_embedding(person_or_member_id="m1", embedding=vector())
    assert store.enroll_embedding(person_or_member_id="m1", embedding=vector())["samples"] == 1
    with pytest.raises(ValueError):
        store.enroll_embedding(person_or_member_id="m2", embedding=vector())
    with sqlite3.connect(store.db_path) as db:
        db.execute("INSERT INTO faces(person, member_id, vec, quality) SELECT 'Roos','m2',vec,0.3 FROM faces")
    before = records(store)
    assert store.match_detections([detection()])[0]["status"] == "unknown"
    assert store.analyze_image_bytes(PHOTO)["faces"][0]["status"] == "unknown"
    assert records(store) == before
    assert store.enroll_correction(PHOTO, person_or_member_id="m2")["samples"] == 1
    assert len(records(store)) == 1 and store.match_detections([detection()])[0]["member_id"] == "m2"


def test_competing_nonidentical_example_rolls_back_correction_without_weakening_margin(local_store):
    store, _, _ = local_store
    store.enroll_embedding(person_or_member_id="m1", embedding=vector())
    competitor = vector()
    competitor[0], competitor[1] = 0.98, sqrt(1 - 0.98**2)
    store.enroll_embedding(person_or_member_id="m1", embedding=competitor)
    before = records(store)
    with pytest.raises(ValueError, match="onderscheiden"):
        store.enroll_correction(PHOTO, person_or_member_id="m2")
    assert records(store) == before
    assert store.match_detections([detection()])[0]["member_id"] == "m1"


def test_rename_reused_display_name_and_deactivation_cannot_redirect_identity(local_store):
    store, people, _ = local_store
    store.enroll_correction(PHOTO, person_or_member_id="m1")
    people[0]["display_name"] = "Lex"
    people[1]["display_name"] = "Alex"
    result = store.match_detections([detection()])[0]
    assert (result["member_id"], result["person_label"], result["role"]) == ("m1", "Lex", "gezin")
    assert [p["sample_count"] for p in store.status_summary()["people"]] == [1, 0]
    assert store.delete_person_faces("Alex") == 0
    for changes in ({"status": "paused"}, {"status": "active", "role": "gast"}):
        people[0].update(changes)
        assert store.match_detections([detection()])[0]["status"] == "unknown"
        assert not store.analyze_image_bytes_with_embeddings(PHOTO)["profiles_ready"]
    people.pop(0)
    assert store.match_detections([detection()])[0]["status"] == "unknown"


def test_ambiguous_names_do_not_enroll_delete_or_merge_samples(local_store):
    store, people, engine = local_store
    people[1]["display_name"] = "Alex"
    with pytest.raises(ValueError):
        store.enroll_correction(PHOTO, person_or_member_id="Alex")
    engine.extract_faces.assert_not_called()
    store.enroll_correction(PHOTO, person_or_member_id="m1")
    store.enroll_embedding(person_or_member_id="m2", embedding=vector(1))
    assert [p["sample_count"] for p in store.status_summary()["people"]] == [1, 1]
    assert store.delete_person_faces("Alex") == 0
    assert store.delete_person_faces("m2") == 1
    assert store.match_detections([detection()])[0]["member_id"] == "m1"


@pytest.mark.parametrize("who", ["missing", "guest", "inactive", ""])
def test_correction_never_creates_enrolls_or_scans_an_ineligible_target(local_store, who):
    store, people, engine = local_store
    people.extend([person("guest", "Visitor", "gast"), person("inactive", "Former", status="paused")])
    with pytest.raises((ValueError, PermissionError)):
        store.enroll_correction(PHOTO, person_or_member_id=who)
    assert not store.db_path.exists()
    engine.extract_faces.assert_not_called()


@pytest.mark.parametrize("faces", [
    [], [detection(), detection(1, oppervlak=100, det_score=0.51)],
    [detection(sharpness=0.1)], [detection(frontal_pose=0.1)], [detection(det_score=0.51)],
    [detection(oppervlak=90)], [detection(bbox=[10, 10, 14, 14])],
    [detection(det_score=float("nan"))], [detection(embedding=[0.0] * 512)],
    [detection(embedding=[float("nan")] * 512)],
], ids=["missing", "bystander", "blur", "side", "uncertain", "small", "box", "score", "empty", "nan"])
def test_uncertain_photo_never_changes_a_profile(local_store, faces):
    store, _, engine = local_store
    store.enroll_embedding(person_or_member_id="m1", embedding=vector())
    before = records(store)
    engine.extract_faces.return_value = faces
    with pytest.raises(ValueError):
        store.enroll_correction(PHOTO, person_or_member_id="m2")
    assert records(store) == before


def test_binding_changed_during_extraction_is_checked_before_writing(local_store):
    store, people, engine = local_store
    store.enroll_embedding(person_or_member_id="m1", embedding=vector())
    before = records(store)

    def switch(*a, **k):
        people[1]["principal_binding_id"] = "changed"
        return [detection()]

    engine.extract_faces.side_effect = switch
    with pytest.raises(PermissionError):
        store.enroll_correction(PHOTO, person_or_member_id="m2")
    assert records(store) == before


def test_legacy_rows_match_only_unambiguous_active_members_without_migrating_on_read(local_store):
    store, people, _ = local_store
    with sqlite3.connect(store.db_path) as db:
        db.execute("CREATE TABLE faces(id INTEGER PRIMARY KEY,person TEXT,vec BLOB,quality REAL,backend TEXT,active INT)")
        db.execute("INSERT INTO faces VALUES(1,'Alex',?,0.8,'arcface',1)", (struct.pack("<512f", *vector()),))
    assert store.match_detections([detection()])[0]["member_id"] == "m1"
    people[1]["display_name"] = "Alex"
    assert store.match_detections([detection()])[0]["status"] == "unknown"
    with sqlite3.connect(store.db_path) as db:
        assert "member_id" not in {r[1] for r in db.execute("PRAGMA table_info(faces)")}


def test_parallel_corrected_deliveries_are_idempotent_across_store_instances(local_store):
    store, _, _ = local_store
    store.enroll_embedding(person_or_member_id="m1", embedding=vector(0))
    other = local.LocalFaceEnrollmentStore(store.directory, model_root=store.directory)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda s: s.enroll_correction(PHOTO, person_or_member_id="m2"), (store, other)))
    assert [r["samples"] for r in results] == [1, 1]
    assert len(records(store)) == 1


@pytest.mark.parametrize("metric", ["sharpness", "frontal_pose", "det_score"])
@pytest.mark.parametrize("state", ["zero", "missing", "nan", "empty"])
def test_camera_uses_no_optimistic_substitute_for_invalid_measurements(local_store, metric, state):
    store, _, engine = local_store
    store.enroll_embedding(person_or_member_id="m1", embedding=vector())
    frame = detection()
    if state == "missing":
        del frame[metric]
    else:
        frame[metric] = {"zero": 0.0, "nan": float("nan"), "empty": None}[state]
        assert store.match_detections([frame])[0]["status"] == "unknown"
    engine.extract_faces.return_value = [frame]
    for analyze in (store.analyze_image_bytes, store.analyze_image_bytes_with_embeddings):
        face = analyze(PHOTO)["faces"][0]
        assert face[metric] == 0 and face["status"] == "unknown"
        assert not {"member_id", "person_label", "role"}.intersection(face)


def test_close_candidate_below_single_frame_confirmation_margin_rolls_back(local_store):
    store, _, _ = local_store
    competitor = vector()
    competitor[0], competitor[1] = 0.92, sqrt(1 - 0.92**2)
    store.enroll_embedding(person_or_member_id="m1", embedding=competitor)
    before = records(store)
    with pytest.raises(ValueError, match="onderscheiden"):
        store.enroll_correction(PHOTO, person_or_member_id="m2")
    assert records(store) == before


def test_new_visitor_with_real_local_settings_and_distinct_synthetic_observation(tmp_path, monkeypatch):
    settings = HouseholdHeadSettings(tmp_path, owner_telegram_id=101)
    engine = Mock()
    engine.extract_faces.return_value = [detection()]
    monkeypatch.setattr(local, "get_shared_arcface_engine", lambda root: engine)
    store = local.LocalFaceEnrollmentStore(tmp_path, household_settings=settings)
    later = detection(embedding=[.8, .6] + [0.] * 510)
    assert store.match_detections([later])[0]["status"] == "unknown"
    result = store.enroll_new_visitor(PHOTO, display_name="Testbezoek")
    assert result["role"] == "bekende" and result["samples"] == 1
    assert not result["member_id"].startswith("pending-")
    reopened = local.LocalFaceEnrollmentStore(tmp_path, household_settings=settings)
    assert reopened.match_detections([later])[0]["member_id"] == result["member_id"]
    assert reopened.match_detections([detection(2)])[0]["status"] == "unknown"
    before = settings.state_file.read_bytes()
    with pytest.raises(ValueError, match="in gebruik"):
        settings.update_member_or_invite(action="upsert_member", display_name="TESTBEZOEK", role="bekende",
                                         require_new=True)
    assert before == settings.state_file.read_bytes()
    assert [row[1] for row in records(store)] == [result["member_id"]]
