"""A delayed household speaker must not block other authorized destinations."""

from types import SimpleNamespace

import pytest

from tests.bootstrap.test_native_work_delivery_sessions import fixture


def speaker_scenario(monkeypatch, reason, explicit):
    delivery, sent, _, _, _ = fixture(monkeypatch, [])
    server = delivery.server
    rooms = ("study", "hall") if reason == "stopped" else ("study", "study-2", "hall")
    def device(room):
        return "assist_satellite." + room.split("-")[0]

    actions = []
    probes = []
    stopped = set()

    def idle(client, satellite):
        room = satellite.split(".")[1]
        probes.append(room)
        if room == "study" and reason == "unreachable":
            raise TimeoutError("synthetic")
        if room == "study" and probes.count(room) == 2:
            if reason == "probe_timeout":
                raise TimeoutError("synthetic")
            if reason == "busy":
                return False
            stopped.add(room)
        return True

    def session(room):
        def apply(turn, operation, *, work_id, **kwargs):
            assert turn == work_id == room
            actions.append((room, operation, kwargs.get("disposition")))
            if operation == "claim":
                return {"work_id": room, "result_sha256": room, "result": {"text": "Result " + room}}
            assert kwargs["result_sha256"] == room
            if operation == "authorize" and room in stopped:
                return None
            return {"authorized": True}

        return SimpleNamespace(
            control_turn=lambda: room, origin=lambda turn: room, current=lambda: None,
            result_delivery=apply, store=server.store,
            _load=lambda work_id, origin: SimpleNamespace(title=room, spec=room, state="succeeded"),
            poll=lambda turn: apply(turn, "claim", work_id=room))

    delivery._idle = idle
    if explicit:
        from eva.adapters.postgres import household_work_destination as route
        delivery._explicit_tasks = lambda: rooms
        delivery._sessions = lambda: (row for row in ())
        server.explicit_delivery_session = session
        monkeypatch.setattr(route, "read_destination", lambda conn, scope, work: work)
        monkeypatch.setattr(route, "validate_destination", lambda conn, scope, authority, spec, work:
            {"satellite_id": device(work)})
    else:
        delivery._sessions = lambda: (
            {"satellite_id": device(room), "device_id": room, "session_id": room}
            for room in rooms)
        server.delivery_session = lambda **kwargs: session(kwargs["session_id"])

    return delivery, sent, actions, probes, stopped


@pytest.mark.parametrize("reason", ["busy", "probe_timeout", "stopped", "unreachable"])
@pytest.mark.parametrize("explicit", [False, True])
def test_pre_send_block_does_not_starve_another_device(monkeypatch, reason, explicit):
    delivery, sent, actions, probes, _ = speaker_scenario(monkeypatch, reason, explicit)
    delivery.run_once()
    assert [content["entity_id"] for _, content in sent] == ["assist_satellite.hall"]
    if reason == "unreachable":
        assert probes == ["study", "hall", "hall"]
        assert ("study", "claim", None) not in actions
        assert ("study-2", "claim", None) not in actions
        return
    assert probes == ["study", "study", "hall", "hall"]
    assert ("hall", "ack", "offered") in actions
    assert ("study", "ack", "offered") not in actions
    if reason != "stopped":
        assert ("study", "defer", None) in actions
    assert actions.count(("study", "claim", None)) == 1
