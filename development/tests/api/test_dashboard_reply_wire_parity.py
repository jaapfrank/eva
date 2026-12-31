"""Preserve actual Core HTTP reply contracts while sharing their shape."""

from dataclasses import replace
import hashlib
import json
from threading import Event
from typing import cast

import pytest
from fastapi.testclient import TestClient

from eva.adapters.api.app import MemoryRecallRuntime, create_app
from eva.application.conversation import ConversationTurn, GroundedReply
from tests.api.test_dashboard_status import _ConversationRuntime


@pytest.mark.parametrize("room", [False, True])
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("silent", [False, True])
def test_dashboard_reply_wire_keeps_authority_and_transport(room, stream, silent):
    completed = Event()
    text = "Gecontroleerde Nederlandse testuitkomst."

    class Runtime(_ConversationRuntime):
        def dashboard_turn(self, message):
            turn, reply = super().dashboard_turn(message)
            return turn, replace(reply, text=text, response_mode="silent" if silent else "reply")

        def build_shared_room_turn(self, message, *, audience_mode, member_id=None):
            assert audience_mode == "guest" and member_id is None
            return ConversationTurn.private("tenant:dashboard", "installation:dashboard",
                "guest-room-visitor", "household:guest:fixture", "guest:m1", message, "2026-08-27T12:00:00Z")

        def respond(self, turn, recent=()):
            assert not recent
            return GroundedReply(turn.conversation_id, turn.message_id, text, (),
                "2026-08-27T12:00:01Z", "test-model", response_mode="silent" if silent else "reply")

        def after_response(self, turn, reply):
            super().after_response(turn, reply)
            completed.set()

    runtime = Runtime()
    token = "t" * 32
    client = TestClient(create_app(cast(MemoryRecallRuntime, runtime), dashboard_access_token=token))
    path = "/internal/v1/dashboard/conversation/" + ("room-respond" if room else "respond")
    payload = {"text": "Test."}
    if room:
        payload["audience_mode"] = "guest"
    assert client.post(path, json=payload).status_code == 401
    assert runtime.after == []

    headers = {"Authorization": f"Bearer {token}"}
    if stream:
        headers["Accept"] = "application/x-ndjson"
    response = client.post(path, headers=headers, json=payload)
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    if stream:
        assert response.headers["content-type"].startswith("application/x-ndjson")
        assert response.headers["x-accel-buffering"] == "no"
        terminal = [json.loads(line) for line in response.text.splitlines()]
        assert len(terminal) == 1
        data = terminal[0]
    else:
        assert response.headers["content-type"].startswith("application/json")
        data = response.json()
    expected = {
        "contract": "EvaInternalGroundedReply/v1" if stream else "EvaDashboardGroundedReply/v1",
        "conversation_id": "household:guest:fixture" if room else "dashboard:owner",
        "message_id": "guest:m1" if room else "dashboard:message",
        "evidence_memory_ids": [],
        "generated_at": "2026-08-27T12:00:01Z",
        "provider": "test-model",
        "text": text,
        "text_sha256": hashlib.sha256(text.encode()).hexdigest(),
    }
    if stream and silent:
        expected["response_mode"] = "silent"
    assert data == expected
    assert completed.wait(2) and len(runtime.after) == 1
    assert runtime.after[0][0].principal_id == ("guest-room-visitor" if room else "person:owner")


def _install_binding(tmp_path, monkeypatch):
    from eva.application import household_head_settings as settings

    settings_type = settings.HouseholdHeadSettings
    path = tmp_path / "household-head-state.json"
    path.write_text(json.dumps({"contract": "EvaHouseholdHeadState/v1", "members": [{
        "member_id": "family-test", "principal_id": "00000000-0000-0000-0000-000000000123",
        "status": "active", "role": "gezin",
    }]}))
    monkeypatch.setattr(settings, "HouseholdHeadSettings", lambda: settings_type(tmp_path))


def _build_room(self, message, *, audience_mode, member_id=None):
    from types import SimpleNamespace
    from eva.bootstrap.runtime import PostgresHindsightMemoryRuntime

    scope = SimpleNamespace(_runtime_tenant_id="tenant:dashboard", _runtime_installation_id="installation:dashboard")
    return PostgresHindsightMemoryRuntime.build_shared_room_turn(
        cast(PostgresHindsightMemoryRuntime, scope), message, audience_mode=audience_mode, member_id=member_id)


@pytest.mark.parametrize("room", [False, True])
@pytest.mark.parametrize("failed", [False, True])
def test_household_observation_counts_only_a_final_stream_reply(room, failed, tmp_path, monkeypatch):
    _install_binding(tmp_path, monkeypatch)
    from unittest.mock import ANY, Mock

    observation = Mock()

    class Runtime(_ConversationRuntime):
        _household_observation = observation

        def dashboard_turn(self, message):
            observation.record_turn.assert_not_called()
            if failed:
                raise RuntimeError("unavailable")
            return super().dashboard_turn(message)

        build_shared_room_turn = _build_room

        def respond(self, turn, recent=()):
            observation.record_turn.assert_not_called()
            if failed:
                raise RuntimeError("unavailable")
            return GroundedReply(turn.conversation_id, turn.message_id, "OK", (),
                "2026-08-27T12:00:01Z", "test-model")

    token = "t" * 32
    client = TestClient(create_app(cast(MemoryRecallRuntime, Runtime()), dashboard_access_token=token))
    response = client.post("/internal/v1/dashboard/conversation/" + ("room-respond" if room else "respond"),
        headers={"Authorization": f"Bearer {token}", "Accept": "application/x-ndjson"},
        json={"text": "Test.", **({"audience_mode": "household_member", "member_id": "family-test"} if room else {})})
    assert response.status_code == 200
    if failed:
        assert response.json()["contract"] == "EvaTextStreamError/v1"
        observation.record_turn.assert_not_called()
    else:
        assert response.json()["contract"] == "EvaInternalGroundedReply/v1"
        observation.record_turn.assert_called_once_with(principal_id="household-shared" if room else "owner-jaap",
            channel="room" if room else "cockpit", model_usage=ANY, elapsed_ms=ANY, used_model=None)
        assert observation.record_turn.call_args.kwargs["elapsed_ms"] >= 0


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("room", [False, True])
def test_dashboard_records_only_daily_totals_for_a_completed_reply(tmp_path, monkeypatch, stream, room):
    _install_binding(tmp_path, monkeypatch)
    from eva.application.conversation import ConversationModelUsage
    from eva.application.household_observation import HouseholdObservationLedger

    path = tmp_path / "ledger.json"
    ledger = HouseholdObservationLedger(state_file=path, release_id="sample")
    usage = ConversationModelUsage.measured(model_attempts=3, tool_calls=2, input_tokens=101, output_tokens=7)

    class Runtime(_ConversationRuntime):
        _household_observation = ledger

        def dashboard_turn(self, message):
            turn, reply = super().dashboard_turn(message)
            return turn, replace(reply, model_usage=usage)

        build_shared_room_turn = _build_room

        def respond(self, turn, recent=()):
            return GroundedReply(turn.conversation_id, turn.message_id, "OK", (),
                "2026-08-27T12:00:01Z", "test-model", model_usage=usage)

    token = "t" * 32
    client = TestClient(create_app(cast(MemoryRecallRuntime, Runtime()), dashboard_access_token=token))
    response = client.post("/internal/v1/dashboard/conversation/" + ("room-respond" if room else "respond"),
        headers={"Authorization": f"Bearer {token}", "Accept": "application/x-ndjson" if stream else "application/json"},
        json={"text": "MissingFromLedger", **({"audience_mode": "household_member", "member_id": "family-test"} if room else {})})
    assert response.status_code == 200 and "input_tokens" not in response.text
    snapshot = ledger.snapshot()
    day, = snapshot["daily_measurements"]
    assert day["mean_reply_ms"] >= 0 and day["complete"] is True
    assert (day["model_attempts"], day["input_tokens"], day["output_tokens"]) == (3, 101, 7)
    assert snapshot["symbiotic_metrics"]["channel_turns"]["room" if room else "cockpit"] == 1
    assert "MissingFromLedger" not in path.read_text()
    if room:
        for value in ("family test", "FAMILY-TEST", "family-test "):
            assert client.post("/internal/v1/dashboard/conversation/room-respond",
                headers={"Authorization": f"Bearer {token}", "Accept": "application/x-ndjson" if stream else "application/json"},
                json={"text": "Test.", "audience_mode": "household_member", "member_id": value}).status_code == 200
        assert ledger.snapshot()["symbiotic_metrics"]["channel_turns"]["room"] == 1
