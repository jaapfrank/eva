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
