"""Private evidence belongs to current memory, never to a camera caption."""
from dataclasses import replace
import json
from types import SimpleNamespace

import pytest

from eva.adapters.projection.hindsight import HindsightMemoryEngine, HindsightProjectionConfig
from eva.application.conversation import LivingConversation
from eva.application.human_understanding import current_person_context
from eva.bootstrap.camera_photo_runtime import CameraPhotoConversationActions
from tests.application.test_contact_model import IDENTITY, Model, turn
from tests.application.test_current_person_context import source


def test_camera_does_not_restore_erased_owner_text(tmp_path, monkeypatch):
    monkeypatch.setenv("EVA_MODEL_PROVIDER_DIRECTORY", str(tmp_path))
    (tmp_path / "owner-person-card.json").write_text(json.dumps({
        "facts": ["obsolete-memory"], "style_mirror": "obsolete-style"}))
    runtime = SimpleNamespace(_dashboard_owner_principal_id=turn().principal_id)
    camera = CameraPhotoConversationActions(lambda: runtime)
    monkeypatch.setattr(camera, "_is_privacy_shield_active", lambda *args: False)
    monkeypatch.setattr(camera, "_buffer_factory", lambda: SimpleNamespace(list_recent=lambda **kw: []))
    assert camera.available_for(turn())
    assert "obsolete-" not in str(camera.active_context(turn()))


def test_current_card_keeps_only_scoped_revision_proof(tmp_path, monkeypatch):
    old = source("before", "2026-10-20T10:00:00Z", text="old interpretation")
    new = source("correction", "2026-10-20T10:01:00Z", previous=old, outcome="refuted", text="new interpretation")
    current = [old, new]
    path = tmp_path / "owner-person-card.json"
    host = HindsightMemoryEngine(HindsightProjectionConfig("http://127.0.0.1:1"),
        private_source_resolver=lambda q, refs: tuple(current), person_card_file=path,
        person_card_owner_principal_id=turn().principal_id,
        person_card_tenant_id="tenant", person_card_installation_id="installation")
    monkeypatch.setattr(host, "recall_for_presence", lambda q: pytest.fail("unnecessary semantic search"))
    monkeypatch.setattr(host, "read_style_context", lambda q: pytest.fail("unbound style"))
    assert host.refresh_owner_person_card(tenant_id="other") is None
    assert host.refresh_owner_person_card(installation_id="other") is None
    assert not path.exists()
    card = host.refresh_owner_person_card()
    assert card and json.loads(path.read_text()) == card
    assert card["contract"] == "EvaOwnerPersonCard/v2" and card["fact_count"] == 1
    entry, = card["entries"]
    assert entry["recorded_at"] == new["occurred_at"] and entry["outcome"] == "refuted"
    assert entry["epistemic_status"] == "model_inference_unconfirmed"
    assert len(entry["source_sha256"]) == 64 and path.stat().st_mode & 0o077 == 0
    assert "interpretation" not in path.read_text() and new["source_ref"] not in path.read_text()
    assert "style_mirror" not in card and "facts" not in card
    model = Model(lambda t, context: "Hoi")
    flow = LivingConversation(host, model, IDENTITY, contact_model=model)

    def entries(t):
        flow.respond(t)
        return current_person_context(model.calls[-1][0][2])["entries"]

    revised, = entries(turn("first"))
    assert revised["text"] == "new interpretation" and revised["uncertainty_reason"]
    assert entries(replace(turn("project"), project_id="other")) == []
    assert entries(turn("visitor", principal="guest-room-visitor")) == []
    assert entries(turn("member", principal="other")) == []
    current.clear()
    assert entries(turn("forgotten")) == []
    cleared = host.refresh_owner_person_card()
    assert cleared and cleared["entries"] == [] and entry["source_sha256"] not in path.read_text()


def test_upgrade_hides_legacy_before_refresh_and_rechecks_guest_during_read(tmp_path):
    from eva.bootstrap.private_conversation_resources import _prepare_owner_card
    from tests.application.test_current_person_context import query

    path = tmp_path / "work/model-providers/owner-person-card.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"contract": "EvaOwnerPersonCard/v1", "facts": ["obsolete-memory"]}))
    shield = _prepare_owner_card(path)
    assert not path.exists()
    switch = tmp_path / "wizard/appliance-state.json"
    switch.parent.mkdir()
    visits = []

    def resolve(q, refs):
        visits.append(q.query_purpose)
        if len(visits) == 1:
            switch.write_text(json.dumps({"living": {"guest_mode": True}}))
        return (source("before", "2026-10-20T10:00:00Z"),)

    host = HindsightMemoryEngine(HindsightProjectionConfig("http://127.0.0.1:1"),
        private_source_resolver=resolve, private_shield=shield)
    assert host.read_contact_context(query()).confirmed_facts == ()
    assert host.read_contact_context(query()).confirmed_facts == ()
    assert len(visits) == 1
    switch.write_text(json.dumps({"living": {"guest_mode": False}}))
    assert len(host.read_contact_context(query()).confirmed_facts) == 1


def test_correction_in_flight_requeues_card_without_plaintext(tmp_path, monkeypatch):
    from threading import Event
    from eva.bootstrap.private_conversation_resources import _prepare_owner_card

    path = tmp_path / "owner-person-card.json"
    path.write_text(json.dumps({"style_mirror": "stale"}))
    first, resume, saved = Event(), Event(), Event()
    calls = []

    def resolve(q, refs):
        calls.append(q)
        if len(calls) == 1:
            first.set()
            assert resume.wait(5)
            return (source("superseded", "2026-10-20T10:00:00Z"),)
        return ()

    host = HindsightMemoryEngine(HindsightProjectionConfig("http://127.0.0.1:1"),
        private_source_resolver=resolve, private_shield=_prepare_owner_card(path), person_card_file=path,
        person_card_owner_principal_id=turn().principal_id,
        person_card_tenant_id="tenant", person_card_installation_id="installation")
    refresh = host.refresh_owner_person_card

    def track(**kwargs):
        if refresh(**kwargs) is not None:
            saved.set()

    monkeypatch.setattr(host, "refresh_owner_person_card", track)
    host._maybe_schedule_person_card_refresh()
    try:
        assert first.wait(5) and not path.exists()
        with host._cache_lock:
            host._fast_presence_generation += 1
        host._maybe_schedule_person_card_refresh(force=True)
    finally:
        resume.set()
    assert saved.wait(5) and len(calls) == 2
    assert json.loads(path.read_text())["entries"] == []
