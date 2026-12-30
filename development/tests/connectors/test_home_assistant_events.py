"""Check HA message binding before any sensor is retained or speech is sent."""

import json
from types import SimpleNamespace

import pytest

from eva.adapters.connectors.home_assistant_events import HomeAssistantEventStream
from eva.adapters.connectors.home_assistant_voice import VoiceMediaError
from eva.application.task_runtime import engine
from eva.contracts.base import JsonValue
from eva.contracts.canonical_json import canonical_sha256


@pytest.mark.parametrize("side", ["new_state", "old_state"])
def test_state_change_uses_only_the_named_entity(side):
    stream = HomeAssistantEventStream(base_url="http://ha.test", token="test")
    data: dict = {"entity_id": "light.office",
            "old_state": {"entity_id": "light.office", "state": "off"},
            "new_state": {"entity_id": "light.office", "state": "on"}}
    event: dict = {"event_type": "state_changed", "data": data, "time_fired": "2026-02-01T10:00:00Z"}
    frame = {"type": "event", "id": 1, "event": event}
    assert stream._event_from_frame(json.dumps(frame)) is not None
    data[side]["entity_id"] = "light.garden"
    assert stream._event_from_frame(json.dumps(frame)) is None
    data[side]["entity_id"] = "light.office"
    event["event_type"] = "unrelated"
    assert stream._event_from_frame(json.dumps(frame)) is None


@pytest.mark.parametrize("bad_id", [True, 1.0, "1"])
def test_speech_requires_exact_subscription_id(bad_id):
    run = engine().HaSpeechRun()
    with pytest.raises(VoiceMediaError, match="binding differs"):
        run.tts({"id": bad_id, "type": "result", "success": True})
    assert run.tts({"id": 1, "type": "result", "success": True}) is None
    with pytest.raises(VoiceMediaError, match="invalid event"):
        run.tts({"id": 1, "type": "event", "event": {"type": "ack"}})


def test_inbox_promotion_binds_thread_and_both_hashes():
    data: dict[str, JsonValue] = {"source_event_id": "a", "event_type": "state_changed", "source": "home_assistant"}
    payload: dict[str, JsonValue] = {"data": data}
    digest = canonical_sha256(payload)
    row = SimpleNamespace(payload=payload, payload_sha256=bytes.fromhex(digest))
    native = engine()
    assert native.ha_inbox_source(row, "sensory:a", digest) == ("a", data)
    with pytest.raises(ValueError, match="source differs"):
        native.ha_inbox_source(row, "sensory:b", digest)
    row.payload_sha256 = bytes(32)
    with pytest.raises(ValueError, match="source differs"):
        native.ha_inbox_source(row, "sensory:a", digest)
    row.payload_sha256 = bytes.fromhex(digest)
    data["event_type"] = "other"
    with pytest.raises(ValueError, match="source differs"):
        native.ha_inbox_source(row, "sensory:a", digest)


def test_same_result_is_one_review_even_with_different_unverified_text():
    identity: dict[str, JsonValue] = {"work_id": "work:eva-initiative:" + "a" * 64, "spec_sha256": "b" * 64,
                "result_sha256": "c" * 64}
    done = {**identity, "work_outcome": {"state": "verified"},
            "reported_output": {"text": "first", "output_sha256": "d" * 64}}
    other = {**done, "reported_output": {"text": "other", "output_sha256": "e" * 64}}
    queued = {**done, "work_outcome": {"state": "queued"}, "verified_reads": ["sample"]}
    native = engine()
    assert native.ha_completion_candidates((queued,), True) == []
    assert native.ha_completion_candidates((queued, done, other), True) == [
        (str(int(canonical_sha256(identity), 16)), identity)
    ]


def test_repeated_group_proof_cannot_become_a_single_light():
    from eva.adapters.local_tokenizer import native_text

    expected = {"entity_id": "light.office", "state": "on"}
    state = {**expected, "attributes": {}}
    proof = engine().ha_state_proof(native_text(), state, "light.office", expected,
                                    frozenset({"light.lamp"}))
    assert proof.disposition == "conflict"
