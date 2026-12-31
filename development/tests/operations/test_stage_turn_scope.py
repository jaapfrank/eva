"""One authority and one shortcut policy for spoken and streamed turns."""

import json

import pytest

from eva.operations.stage_turns import dispatch_once, stage_audience
from eva.operations.voice_speaker_routing import voice_session_snapshot
from tests.api.test_appliance_wizard import _service


@pytest.fixture
def shared(tmp_path, monkeypatch):
    service = _service(tmp_path)
    monkeypatch.setenv("EVA_MODEL_PROVIDER_DIRECTORY", str(service._model_providers_dir()))
    members = [{"member_id": "owner-a", "role": "gezin", "status": "active", "principal_id": "child-a"}]
    observed = {"status": "household_voice_candidate", "member_id": "owner-a",
                "display_name": "Alex", "client_id": "wall_1"}
    monkeypatch.setattr(service, "_read_household_view", lambda: {"members": members})
    monkeypatch.setattr(service, "_recent_live_speaker_match", lambda **_: observed)
    return service, observed


def test_wall_cannot_borrow_another_device_or_promote_a_name(shared, monkeypatch):
    service, observed = shared
    payload = {"channel": "Wandscherm", "client_id": "wall_1"}
    assert stage_audience(service, payload).mode == "guest"
    hint = dict(observed, display_name="Owner", role="gezinshoofd")
    request = dict(payload, speaker_match=hint)
    scope = stage_audience(service, request)
    assert (scope.mode, scope.principal, scope.speaker) == ("household_member", "child-a", observed)
    assert stage_audience(service, dict(request, client_id="wall_2")).mode == "guest"
    monkeypatch.setattr(service, "_fast_realtime_stage_snapshot", lambda *_: pytest.fail("private snapshot"))
    assert voice_session_snapshot(service, {}, "wall_1")["household"]["guest_mode_active"]
    monkeypatch.setattr(service, "_recent_live_speaker_match", lambda **_: None)
    assert stage_audience(service, request).mode == "guest"
    assert stage_audience(service, dict(payload, channel="Live Spraak")).mode == "guest"


def test_new_observation_during_execution_withholds_the_old_reply(shared, monkeypatch):
    service, observed = shared
    payload = {"channel": "Live Spraak", "client_id": "wall_1", "speaker_match": observed}

    def change_observation(bound, audience):
        assert audience.principal == "child-a"
        monkeypatch.setattr(service, "_latest_live_speaker_started_at", 99.0, raising=False)
        return {"ok": True, "reply_text": "private"}

    out = dispatch_once(service, payload, "Lees dit voor", None, change_observation)
    assert not out["ok"] and "private" not in repr(out)


def test_model_owned_action_has_the_same_shortcut_policy_on_both_routes(tmp_path, monkeypatch):
    service = _service(tmp_path)
    service.dry_run_apply = False
    calls = []

    def shortcut(text, **flags):
        calls.append(flags)
        return {"reply_text": "Prima.", "verified": False}

    monkeypatch.setattr(service._fastpath, "try_fast_conversational_turn", shortcut)
    payload = {"text": "Lees dat voor", "_voice_fast_only": True, "defer_stage_snapshot": True}
    ordinary = service.handle_living_turn(payload)
    streamed = [json.loads(row) for row in service.stream_living_turn_ndjson(payload)][-1]
    assert ordinary["verified"] is streamed["verified"] is False
    assert len(calls) == 2 and calls[0] == calls[1] and not calls[0]["allow_home_assistant"]


def test_stream_arithmetic_does_not_open_integrations(tmp_path, monkeypatch):
    service = _service(tmp_path)
    service.dry_run_apply = False
    monkeypatch.setattr(service, "_integration_hub", lambda: pytest.fail("integration store"))
    payload = {"text": "Hoeveel is 7 + 8?", "defer_stage_snapshot": True}
    events = [json.loads(row) for row in service.stream_living_turn_ndjson(payload)]
    assert events[-1]["fastpath_kind"] == "local_number"
    assert "15" in events[-1]["reply_text"]


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("enroll", [False, True])
def test_first_spoken_turn_verifies_its_own_clip_before_dispatch(tmp_path, monkeypatch, stream, enroll):
    service = _service(tmp_path)
    owner = {"member_id": "alpha", "role": "gezinshoofd", "status": "active", "display_name": "A"}
    monkeypatch.setattr(service, "_read_household_view", lambda: {"members": [owner]})
    probes = []

    def observe(clip):
        probes.append(clip)
        return {"member_id": "alpha", "status": "household_voice_candidate", "display_name": "A"}

    def process(bound, **kwargs):
        assert bound["speaker_match"]["client_id"] == "scherm-A"
        assert bound["speaker_match"]["member_id"] == "alpha"
        assert bound["enroll_voice"] is enroll
        return {"ok": True, "reply_text": "Bevestigd."}

    monkeypatch.setattr(service, "_observe_speaker_pcm_if_valid", observe)
    monkeypatch.setattr(service, "_handle_living_turn_inner", process)
    payload = {"channel": "Spraak", "client_id": "scherm-A", "audio_pcm_b64": "synthetic",
               "text": "Lees dat voor", "enroll_voice": enroll}
    if stream:
        out = [json.loads(row) for row in service.stream_living_turn_ndjson(payload)][-1]
    else:
        out = service.handle_living_turn(payload)
    assert out["reply_text"] == "Bevestigd." and probes == ["synthetic"]
    assert stage_audience(service, dict(payload, client_id="scherm-B")).mode == "guest"


@pytest.mark.parametrize("sample", [None, {"status": "unknown_voice"},
                                   {"status": "household_voice_candidate", "member_id": "child"}])
def test_failed_or_non_owner_clip_never_borrows_a_prior_owner_for_enrollment(tmp_path, monkeypatch, sample):
    from time import monotonic

    from eva.operations.voice_speaker_routing import record_live_speaker_match

    service = _service(tmp_path)
    members = [{"member_id": "alpha", "role": "gezinshoofd", "status": "active"},
               {"member_id": "child", "role": "gezin", "status": "active"}]
    monkeypatch.setattr(service, "_read_household_view", lambda: {"members": members})
    old = {"member_id": "alpha", "status": "household_voice_candidate"}
    assert record_live_speaker_match(service, old, started_at=monotonic(), client_id="scherm-A")
    monkeypatch.setattr(service, "_observe_speaker_pcm_if_valid", lambda _: sample)
    monkeypatch.setattr(service, "_guest_stage_reply", lambda *_: {"guest": True})
    monkeypatch.setattr(service, "_handle_living_turn_inner", lambda *_a, **_kw: pytest.fail("private turn"))
    out = service.handle_living_turn({"channel": "Spraak", "client_id": "scherm-A", "audio_pcm_b64": "other",
                                      "text": "Registreer mijn stem", "enroll_voice": True})
    assert out == {"guest": True}


def test_only_uninterrupted_voice_redelivery_reuses_the_previous_receipt(shared, monkeypatch):
    service, _ = shared
    seen = []

    def process(bound, **kwargs):
        seen.append(bound["text"])
        return {"ok": True, "reply_text": str(len(seen))}

    monkeypatch.setattr(service, "_handle_living_turn_inner", process)
    payload = {"channel": "Spraak", "client_id": "wall_1"}
    results = [service.handle_living_turn(dict(payload, text=text))["reply_text"]
               for text in ("Zet uit", "Zet uit nu meteen", "Zet aan", "Zet uit", "Zet uit")]
    assert results == ["1", "1", "2", "3", "3"]
    assert seen == ["Zet uit", "Zet aan", "Zet uit"]
