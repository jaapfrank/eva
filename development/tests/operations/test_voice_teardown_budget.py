"""Expired/capacity-evicted voice workers close without blocking session control."""
from queue import SimpleQueue
from subprocess import Popen
from tempfile import TemporaryDirectory
from threading import Event, Thread
from time import monotonic
from typing import cast
from unittest.mock import Mock

import pytest

from eva.operations import appliance_realtime_voice as voice


@pytest.mark.parametrize("reason", ["expired", "capacity", "failed-admission"])
def test_retired_voice_worker_does_not_hold_session_lock(tmp_path, monkeypatch, reason):
    hub = voice.RealtimeVoiceHub(runtime_root=tmp_path, delegated_turn_handler=lambda text: text)
    bridge = hub._delegation_bridge
    assert bridge is not None
    blocked, release, stopped = Event(), Event(), Event()
    errors, replies = [], []

    def fixture_process() -> Popen[str]:
        proc = Mock(spec=Popen)
        proc.poll.return_value = None
        return cast(Popen[str], proc)

    retired_process, surviving_process, new_process = (fixture_process() for _ in range(3))
    retired_lease, kept_lease, new_lease = (bridge.new_worker() for _ in range(3))

    class Worker:
        seq = 0
        thread_id = "fixture"
        inbox = SimpleQueue()
        proc = new_process
        temp_dir = TemporaryDirectory(dir=tmp_path)
        bridge_lease = new_lease

        def send_obj(self, _request):
            self.inbox.put({
                "method": "thread/realtime/sdp",
                "params": {"threadId": self.thread_id, "sdp": "v=0"},
            })

        def wait_for_rpc_id(self, *_args, **_kwargs):
            return {}

        def set_capturing(self, _enabled):
            pass

        def close(self):
            self.bridge_lease.revoke()
            self.temp_dir.cleanup()

    def hold_close(proc, **_kwargs):
        if proc is retired_process:
            assert bridge._current_call(retired_lease.secret) is None
            blocked.set()
            assert release.wait(5)

    if reason == "failed-admission":
        def reject(*_args, **_kwargs):
            raise RuntimeError("fixture refused admission")

        monkeypatch.setattr(new_lease, "activate", reject)
    monkeypatch.setattr(voice, "_terminate_process_tree", hold_close)
    monkeypatch.setattr(hub, "_read_codex_tokens", lambda *_args: ("fixture", "fixture"))
    monkeypatch.setattr(hub, "_spawn_warm_codex_worker", lambda **_kwargs: Worker())
    monkeypatch.setattr(hub, "_ensure_reaper_unlocked", lambda: None)
    monkeypatch.setattr(hub, "warm_standby_async", lambda *_args, **_kwargs: None)

    old = voice._CodexWebrtcProcessSession(
        session_id="retired", proc=retired_process, temp_dir=TemporaryDirectory(dir=tmp_path), bridge_lease=retired_lease,
    )
    surviving = voice._CodexWebrtcProcessSession(
        session_id="other", proc=surviving_process, temp_dir=TemporaryDirectory(dir=tmp_path), bridge_lease=kept_lease,
    )
    old.created_at = monotonic() - (hub._SESSION_MAX_AGE_SECONDS + 1 if reason == "expired" else 1)
    for session, lease in ((old, retired_lease), (surviving, kept_lease)):
        lease.activate(session.session_id, is_worker_alive=lambda: True, lifetime_seconds=60)
        hub._codex_sessions[session.session_id] = session

    def negotiate():
        try:
            replies.append(hub._negotiate_codex_oauth_webrtc(
                offer_sdp="v=0", requested_model="gpt-realtime-2.1", voice="juniper",
                instructions="", session_update_payload=None, codex_lease_path=tmp_path / "synthetic",
            ))
        except Exception as error:
            errors.append(error)

    def stop_other():
        try:
            assert hub.stop_session("other") == {"ok": True}
            stopped.set()
        except Exception as error:
            errors.append(error)

    new_call = Thread(target=negotiate)
    stop_call = Thread(target=stop_other)
    new_call.start()
    try:
        assert blocked.wait(2), repr(errors)
        assert bridge._current_call(retired_lease.secret) is None
        stop_call.start()
        assert stopped.wait(0.7), "another voice session is blocked by retiring the old worker"
        assert bridge._current_call(kept_lease.secret) is None
        assert set(hub._codex_sessions).isdisjoint({"retired", "other"})
        if reason == "failed-admission":
            assert not hub._codex_sessions and bridge._current_call(new_lease.secret) is None
        else:
            assert len(hub._codex_sessions) == 1
            assert bridge._current_call(new_lease.secret) is not None
    finally:
        release.set()
        new_call.join(5)
        if stop_call.ident is not None:
            stop_call.join(5)
        hub.close_all()
    if reason == "failed-admission":
        assert not replies and [str(e) for e in errors] == ["fixture refused admission"]
    else:
        assert not errors and replies[0]["answer_sdp"] == "v=0"
