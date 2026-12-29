"""Rust stage projections must not disclose private overlays or device routes."""
from datetime import UTC, datetime

import eva_text_rs as native

from eva.application.holostage import PRIVATE_STAGE_CARD_KINDS, VALID_STAGE_CARD_KINDS


def test_expiration_skips_stale_duplicates_and_fails_closed_for_bad_expiries():
    now = datetime(2026, 1, 1, tzinfo=UTC)
    fresh = {"card_kind": "household_today", "expires_at": "2026-01-01T01:00:01+01:00"}
    stale = dict(fresh, expires_at="2026-01-01T01:00:00+01:00")
    raw = {"spotlights": [stale, fresh], "conjured_cards": [stale, fresh, dict(fresh, extra=True)],
           "live_utterance": {}, "stage_animation": "invalid",
           "device_grants": [{"status": "revoked"}, {"status": "active", "expires_at": "?"}]}
    assert native.expire_stage(raw, now, datetime.fromisoformat, VALID_STAGE_CARD_KINDS)
    assert raw["spotlights"] == raw["conjured_cards"] == [fresh]
    assert raw["live_utterance"] is raw["stage_animation"] is None
    assert [g["status"] for g in raw["device_grants"]] == ["revoked", "expired"]
    assert not native.expire_stage(raw, now, datetime.fromisoformat, VALID_STAGE_CARD_KINDS)


def test_stage_privacy_redacts_private_edges_and_preserves_public_focus():
    private = {"privacy_level": "private_household", "speaker_text": "private", "token": "hidden"}
    raw = {"live_utterance": private, "stage_animation": private, "spotlights": [private],
           "conjured_cards": [{"card_kind": k} for k in ("visitors_review", "shopping_list", "invalid")]}
    def view(allowed):
        return native.stage_cards(raw, allowed, VALID_STAGE_CARD_KINDS, PRIVATE_STAGE_CARD_KINDS)
    assert view(False) == ([], ["shopping_list"], None, None, 1)
    spots, cards, text, animation, count = view(True)
    assert cards == ["custom_spotlight", "visitors_review", "shopping_list"]
    assert spots == [private] and animation == private and count == 0
    assert text["speaker_text"] == "private" and "token" not in text
    raw["spotlights"].append({"title": "Public"})
    assert view(False)[:2] == ([{"title": "Public"}], ["custom_spotlight", "shopping_list"])


def test_cast_metadata_is_owner_only_and_strips_routes():
    state = {"spatial_presence": {"rooms": [{"room_id": "a", "path": "hidden"}] * 9},
             "devices": [{"device_id": "b", "port": 8009, "ip": "hidden"},
                         {"device_id": "c", "protocols": ["CastV2"]},
                         {"device_id": "d", "port": 8009, "approved_port": 80}]}
    rooms, targets = native.stage_home(state, False)
    assert len(rooms) == 8 and "path" not in rooms[0] and not targets
    _, targets = native.stage_home(state, True)
    assert [t["label"] for t in targets] == ["b", "c"]
    assert all("ip" not in t and "port" not in t for t in targets)


def test_context_keeps_three_best_in_source_order_and_clips_by_character():
    items = {i: {"title": f"Serie {i}", "content": "é" * 421} for i in range(20)}
    result = native.camera_context(items, "Serie 9")
    assert result == [f"Gezins-Kennisbank (huisinfo · Serie {i}): " + "é" * 420 for i in (9, 0, 1)]
    listing, = native.camera_context(items, "Wat hebben wij?")
    assert listing.endswith(", ".join(f"Serie {i}" for i in range(12)))


def test_private_screen_cannot_supply_a_recognized_identity_or_choose_the_room():
    from types import SimpleNamespace
    import pytest

    observed = []
    viewer = SimpleNamespace(kind="private_stage", grant_id="screen1", form_factor="pocket", room_id="hal")
    bio = SimpleNamespace(is_privacy_shield_active=lambda: (False, ""), observe_camera_frame=lambda **kw: observed.append(kw))
    manager = SimpleNamespace(biometrics=bio)

    def send(payload):
        return native.stage_dashboard(manager, viewer, payload, None, False, VALID_STAGE_CARD_KINDS, (), 32, None, "", "")

    with pytest.raises(PermissionError):
        send({"action": "set_device_owner_voice", "allow_owner_voice": True})
    face = {"status": "recognized", "person_label": "Alice", "similarity_ppm": 990000, "margin_ppm": 200000}
    _, extra = send({"action": "observe_camera_frame", "room_id": "tuin", "source_id": "fake", "faces": [face] * 10})
    assert extra == {}
    assert observed == [{"room_id": "hal", "source_id": "stage.screen1", "faces": [
        {"status": "unknown", "person_label": None, "similarity_ppm": 0, "margin_ppm": 0}
    ] * 8}]
    assert face["status"] == "recognized"


def test_named_screen_uses_room_assignment_approves_once_and_revokes_after_timeout():
    from types import SimpleNamespace
    from unittest.mock import Mock

    now = datetime(2026, 1, 1, tzinfo=UTC)
    devices = [
        {"device_id": "old_woonkamer", "port": 8009, "room_id": "schuur", "display_name": "Samsung"},
        {"device_id": "screen", "port": 8009, "room_id": "living", "display_name": "Samsung"},
    ]
    hp = SimpleNamespace(status=lambda **kw: {"devices": devices}, set_device_consent=Mock())
    mgr = SimpleNamespace(
        proprioception=hp, get_lan_stage_origin=lambda **kw: "http://192.168.10.1",
        biometrics=SimpleNamespace(is_privacy_shield_active=lambda **kw: (False, "")),
        trigger_stage_animation=lambda **kw: {}, revoke_device_grant=Mock(),
        issue_device_token=lambda **kw: {"grant": {"grant_id": "g1"}, "pair_path": "/pair"},
    )
    launch = Mock(side_effect=TimeoutError())
    out = native.stage_operation(mgr, {"target_device": "woonkamer Samsung"}, "cast_stage", now,
                                 VALID_STAGE_CARD_KINDS, PRIVATE_STAGE_CARD_KINDS, launch)
    assert out["status"] == "device_offline" and out["device_id"] == "screen"
    hp.set_device_consent.assert_called_once_with(device_id="screen", consent_status="approved", now=now)
    launch.assert_called_once_with(hp, device_id="screen", stage_url="http://192.168.10.1/pair")
    mgr.revoke_device_grant.assert_called_once_with("g1", now=now)


def test_private_turn_does_not_collect_admin_or_installation_status(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from eva.application.holostage import HoloStageManager
    from eva.bootstrap.holostage_runtime import HoloStageConversationActions

    manager = HoloStageManager(tmp_path)
    now = datetime(2026, 1, 1, tzinfo=UTC)
    manager.conjure_card("visitors_review", now=now)
    runtime = SimpleNamespace(_holostage_manager=manager, _dashboard_owner_principal_id="owner")
    actions = HoloStageConversationActions(lambda: runtime)
    turn = SimpleNamespace(principal_id="owner", audience=SimpleNamespace(kind="private_person"),
                           conversation_id="voice:private", occurred_at=now)

    def unexpected(*args, **kwargs):
        raise AssertionError("Full stage status is unnecessary for a voice turn")

    monkeypatch.setattr(HoloStageManager, "build_stage_state", unexpected)
    assert actions.active_context(turn) == ("Zichtbare hologramkaarten op Eva HoloStage: visitors_review.",)
    manager.biometrics.set_manual_privacy_shield(True)
    try:
        assert actions.active_context(turn) == ()
    finally:
        manager.biometrics.set_manual_privacy_shield(False)


def test_spoken_dismiss_requires_complete_words_and_no_intervening_punctuation():
    from unittest.mock import Mock

    manager = Mock()
    now = datetime(2026, 1, 1, tzinfo=UTC)
    for text in ("verhaal de gegevens weg", "doe, kaarten", "doe de kaartjes", "doe " + "x" * 36 + " weg"):
        assert native.stage_spoken(manager, text, "gezin", False, now) == []
    manager.dismiss_conjured_card.assert_not_called()
    assert native.stage_spoken(manager, "Doe de oude kaarten weg", "gezin", False, now) == ["~ kaarten verborgen"]
    manager.dismiss_conjured_card.assert_called_once_with("all", allow_private=False, now=now)
