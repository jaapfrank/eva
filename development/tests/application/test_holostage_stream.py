"""Both owner endpoints use the same event ordering and per-turn privacy boundary."""

import asyncio
import base64
import json
from threading import Event, current_thread
from types import SimpleNamespace
from unittest.mock import Mock

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from eva.adapters.api import dashboard_holostage as stage
from eva.adapters.api.dashboard_access import DashboardAccess
from eva.application.conversation import ConversationModelUsage, ConversationTurn, GroundedReply, publish_conversation_text
from eva.application.holostage import HoloStageManager


@pytest.fixture(params=["turn-stream", "vision-turn"])
def endpoint(request, tmp_path, monkeypatch):
    vision = request.param == "vision-turn"
    token = "local-holostage-stream-test-1234567890"
    mgr = HoloStageManager(tmp_path)
    receipt = SimpleNamespace(
        summary_nl="Een korte testwaarneming.", image_sha256="b" * 64, backend="test", latency_ms=7,
    )
    runtime = SimpleNamespace(
        _holostage_manager=mgr,
        _dashboard_owner_principal_id="owner-test",
        _holostage_vision=SimpleNamespace(available=True, analyze_frame=Mock(return_value=receipt)),
        _household_observation=Mock(),
        after_response=Mock(),
    )
    failure = Mock()
    monkeypatch.setattr(stage, "record_conversation_failure", failure)
    app = FastAPI()
    stage.install_dashboard_holostage(app, access=DashboardAccess(token), runtime=runtime)

    def send(generate, usage=None):
        def respond(prompt):
            text = generate()
            turn = ConversationTurn.private(
                "test", "home", "owner-test", "dashboard:owner", "stream-test",
                prompt, "2026-11-14T22:30:00Z",
            )
            return turn, GroundedReply(
                turn.conversation_id, turn.message_id, text, (), turn.occurred_at, "fixture",
                model_usage=usage or ConversationModelUsage.unmeasured(),
            )

        runtime.dashboard_turn = respond
        payload = {"image_b64": base64.b64encode(b"x" * 128).decode()} if vision else {"text": "Vertel iets."}
        with TestClient(app) as client:
            response = client.post(
                "/internal/v1/dashboard/holostage/" + request.param,
                headers={"Authorization": f"Bearer {token}", "X-HoloStage-Client": "1"},
                json=payload,
            )
        assert response.status_code == 200 and response.content.endswith(b"\n")
        assert response.headers["content-type"] == "application/x-ndjson"
        assert response.headers["cache-control"] == "no-store"
        assert response.headers["x-accel-buffering"] == "no"
        assert response.headers["x-content-type-options"] == "nosniff"
        events = [json.loads(row) for row in response.content.splitlines()]
        # A latched shield can suppress an ACK still waiting for delivery.
        if vision and not events[0].get("shield_interrupted"):
            ack = events.pop(0)
            assert ack["type"] == "vision_ack" and ack["vision_latency_ms"] == 7
            assert ack["stage"]["visual_copilot"]["observation_id"] == ack["observation_id"]
        return events

    return SimpleNamespace(send=send, runtime=runtime, mgr=mgr, vision=vision, failure=failure)


def emit(text):
    publish_conversation_text(text, tools_disabled=True, final_answer=True)


@pytest.mark.parametrize("attempts", [0, 2])
def test_stage_observes_only_final_usage_including_partial_vision_totals(endpoint, attempts, monkeypatch):
    ledger = endpoint.runtime._household_observation
    member = {"member_id": "owner-jaap", "role": "gezinshoofd", "display_name": "Test", "status": "active"}
    monkeypatch.setattr(endpoint.mgr.biometrics.speaker, "_active_household_map",
                        lambda now: {member["member_id"]: member})

    def generate():
        ledger.record_turn.assert_not_called()
        return "Klaar."

    usage = ConversationModelUsage.measured(model_attempts=attempts, tool_calls=0,
                                             input_tokens=attempts * 12, output_tokens=attempts * 2)
    assert endpoint.send(generate, usage)[-1]["type"] == "final"
    ledger.record_turn.assert_called_once()
    recorded = ledger.record_turn.call_args.kwargs
    assert (recorded["channel"], recorded["principal_id"]) == ("holostage", "owner-jaap")
    assert recorded["elapsed_ms"] >= 0
    assert recorded["used_model"] is (True if attempts else None if endpoint.vision else False)
    measured = recorded["model_usage"]
    if not endpoint.vision:
        assert measured == usage
    elif attempts:
        assert measured.measurement == "partial"
        assert (measured.model_attempts, measured.input_tokens, measured.output_tokens) == (2, 24, 4)
    else:
        assert measured == ConversationModelUsage.unmeasured()


def test_ordered_deltas_and_tail_survive_after_response_failure(endpoint):
    parts = ("Één twee ", "drie vier. ", "Nog één 🚀")

    def generate():
        for part in parts:
            emit(part)
        return "".join(parts)

    endpoint.runtime.after_response.side_effect = RuntimeError("internal detail")
    events = endpoint.send(generate)
    assert [row["type"] for row in events] == [
        "stage_delta", "stage_delta", "speech_clause", "stage_delta", "speech_clause", "final",
    ]
    assert [row["text"] for row in events if row["type"] == "stage_delta"] == list(parts)
    assert [row["text"] for row in events if row["type"] == "speech_clause"] == [
        "Één twee drie vier.", "Nog één 🚀",
    ]
    final = events[-1]
    assert final["text"] == final["reply"]["text"] == "".join(parts)
    assert final["stage"]["live_utterance"]["speaker_text"] == (
        "[Camerabeeld getoond]" if endpoint.vision else "Vertel iets."
    )
    endpoint.runtime.after_response.assert_called_once()
    endpoint.runtime._household_observation.record_runtime_fault.assert_called_once_with(critical=False)
    assert endpoint.failure.call_args.args[2] == "after_response"


def test_released_shield_does_not_resume_a_private_turn_or_flush_buffer(endpoint):
    mgr = endpoint.mgr
    mgr.record_stage_utterance(eva_text="Vorige privézin.", speaker_text="Voorheen", privacy_level="private_household")
    first = "Nog niet uitgesproken"

    def generate():
        emit(first)
        mgr.biometrics.set_manual_privacy_shield(True)
        emit("Verborgen eerste zin.")
        mgr.biometrics.set_manual_privacy_shield(False)
        if endpoint.vision:
            assert mgr.get_ephemeral_visual_context() is None
        emit("Verborgen vervolg na vrijgave.")
        return "Verborgen antwoord."

    events = endpoint.send(generate)
    # A delta already delivered is allowed, but a buffered clause is not.
    assert events[:-1] in ([], [{"type": "stage_delta", "text": first}])
    final = events[-1]
    assert final["type"] == "final" and final["shield_interrupted"] is True
    assert "reply" not in final and "Verborgen" not in json.dumps(events)
    assert final["stage"]["live_utterance"] is None
    assert final["stage"]["viewer"]["private_cards_visible"] is False
    assert final["stage"]["visual_copilot"]["active"] is False
    assert ("cameracontext" in final["text"]) is endpoint.vision
    assert mgr.build_stage_state()["live_utterance"]["eva_text"] == "Vorige privézin."
    endpoint.runtime.after_response.assert_called_once()
    endpoint.failure.assert_not_called()
    # A subsequent turn receives its own buffer and privacy latch.
    assert endpoint.send(lambda: "Nieuw antwoord.")[-1]["text"] == "Nieuw antwoord."


def test_shield_before_final_without_delta_discards_reply(endpoint):
    def generate():
        endpoint.mgr.biometrics.set_manual_privacy_shield(True)
        return "Verborgen antwoord."

    events = endpoint.send(generate)
    assert len(events) == 1 and events[0]["shield_interrupted"]
    endpoint.runtime._household_observation.record_turn.assert_not_called()
    assert "Verborgen" not in json.dumps(events)
    endpoint.runtime.after_response.assert_called_once()
    endpoint.mgr.biometrics.set_manual_privacy_shield(False)
    assert endpoint.mgr.get_ephemeral_visual_context() is None


def test_response_failure_closes_stream_without_private_details(endpoint):
    def generate():
        raise ValueError("private diagnostic")

    events = endpoint.send(generate)
    code = "holostage_vision_turn_failed" if endpoint.vision else "holostage_turn_failed"
    assert events == [{"type": "error", "code": code}]
    endpoint.runtime.after_response.assert_not_called()
    endpoint.runtime._household_observation.record_runtime_fault.assert_called_once_with(critical=False)
    assert endpoint.failure.call_args.args[2] == "respond"
    endpoint.runtime._household_observation.record_turn.assert_not_called()


def _event(chunk: object) -> dict:
    assert isinstance(chunk, bytes) and chunk.endswith(b"\n")
    return json.loads(chunk)


@pytest.mark.parametrize("with_vision", [False, True])
def test_slow_consumer_drops_already_queued_owner_events(tmp_path, with_vision):
    mgr = HoloStageManager(tmp_path)
    finished = Event()
    ledger = Mock()
    text = "Een twee drie vier. "

    def respond(prompt):
        emit(text)
        emit("Verborgen.")
        turn = ConversationTurn.private("test", "home", "owner", "dashboard", "slow",
                                        prompt, "2026-11-14T22:30:00Z")
        return turn, GroundedReply("dashboard", "slow", text + "Verborgen.", (), turn.occurred_at, "fixture")

    if with_vision:
        mgr.record_ephemeral_visual_context(
            summary_nl="Verborgen context.", source_label="Camera", image_sha256="b" * 64,
        )
    response = stage._owner_stage_stream(
        SimpleNamespace(dashboard_turn=respond, after_response=lambda *_: finished.set()),
        mgr, stage._StageViewer("owner", "Test", "cockpit", False), "cockpit",
        prompt="Test", speaker_text="Test", effects=[], obs_ledger=ledger, member="owner-jaap", observed_from=0,
        vision_ack={"type": "vision_ack", "stage": mgr.build_stage_state()} if with_vision else None,
    )

    async def consume():
        stream = response.body_iterator.__aiter__()
        if with_vision:
            assert _event(await anext(stream))["type"] == "vision_ack"
        assert _event(await anext(stream)) == {"type": "stage_delta", "text": text}
        assert finished.wait(2)
        mgr.biometrics.set_manual_privacy_shield(True)
        return [_event(row) async for row in stream]

    remaining = asyncio.run(consume())
    ledger.record_turn.assert_not_called()
    assert len(remaining) == 1
    final = remaining[0]
    assert final["type"] == "final" and final["shield_interrupted"]
    assert "reply" not in final and "Verborgen" not in json.dumps(final)
    assert final["stage"]["live_utterance"] is None
    assert final["stage"]["privacy_shield"]["active"]
    mgr.biometrics.set_manual_privacy_shield(False)
    assert mgr.get_ephemeral_visual_context() is None


def test_prepared_vision_ack_is_checked_before_delivery(tmp_path, monkeypatch):
    mgr = HoloStageManager(tmp_path)
    ack = {"type": "vision_ack", "stage": mgr.build_stage_state(), "observation_id": "private"}
    check = mgr.biometrics.is_privacy_shield_active

    def shield_on_first_delivery(**kwargs):
        if not current_thread().name.startswith("eva-holostage-"):
            return True, "manual_owner_lock"
        return check(**kwargs)

    def respond(prompt):
        turn = ConversationTurn.private("test", "home", "owner", "dashboard", "ack",
                                        prompt, "2026-11-14T22:30:00Z")
        return turn, GroundedReply("dashboard", "ack", "Verborgen.", (), turn.occurred_at, "fixture")

    monkeypatch.setattr(mgr.biometrics, "is_privacy_shield_active", shield_on_first_delivery)
    response = stage._owner_stage_stream(
        SimpleNamespace(dashboard_turn=respond, after_response=lambda *_: None),
        mgr, stage._StageViewer("owner", "Test", "cockpit", False), "cockpit",
        prompt="Test", speaker_text="Test", effects=[], obs_ledger=None, vision_ack=ack,
    )

    async def consume():
        return [_event(row) async for row in response.body_iterator]

    events = asyncio.run(consume())
    assert len(events) == 1 and events[0]["shield_interrupted"]
    assert "observation_id" not in events[0] and "reply" not in events[0]


def test_owner_prompt_never_becomes_a_shared_transcript_under_shield(tmp_path):
    mgr = HoloStageManager(tmp_path)
    mgr.biometrics.set_manual_privacy_shield(True)
    token = "local-holostage-shared-1234567890"
    app = FastAPI()
    runtime = SimpleNamespace(_holostage_manager=mgr, dashboard_turn=Mock())
    stage.install_dashboard_holostage(app, access=DashboardAccess(token), runtime=runtime)
    with TestClient(app) as client:
        response = client.post(
            "/internal/v1/dashboard/holostage/turn-stream", json={"text": "Eigen privévraag"},
            headers={"Authorization": f"Bearer {token}", "X-HoloStage-Client": "1"},
        )
    assert response.status_code == 200 and "Eigen privévraag" not in response.text
    assert mgr.build_stage_state(viewer_kind="ambient_stage")["live_utterance"]["speaker_text"] == ""
    runtime.dashboard_turn.assert_not_called()


def test_context_only_rechecks_shield_after_stage_snapshot(tmp_path, monkeypatch):
    mgr = HoloStageManager(tmp_path)
    build = mgr.build_stage_state

    def build_and_lock(**kwargs):
        initial = build(**kwargs)
        mgr.biometrics.set_manual_privacy_shield(True)
        return initial

    monkeypatch.setattr(mgr, "build_stage_state", build_and_lock)
    token = "local-holostage-context-1234567890"
    receipt = SimpleNamespace(
        summary_nl="Testwaarneming.", image_sha256="b" * 64, backend="test", latency_ms=7,
    )
    runtime = SimpleNamespace(
        _holostage_manager=mgr,
        _holostage_vision=SimpleNamespace(available=True, analyze_frame=Mock(return_value=receipt)),
    )
    app = FastAPI()
    stage.install_dashboard_holostage(app, access=DashboardAccess(token), runtime=runtime)
    with TestClient(app) as client:
        response = client.post(
            "/internal/v1/dashboard/holostage/vision-turn",
            json={"image_b64": base64.b64encode(b"x" * 128).decode(), "context_only": True},
            headers={"Authorization": f"Bearer {token}", "X-HoloStage-Client": "1"},
        )
    assert response.status_code == 403
    assert "observation_id" not in response.text
    mgr.biometrics.set_manual_privacy_shield(False)
    assert mgr.get_ephemeral_visual_context() is None
