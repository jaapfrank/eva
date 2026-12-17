"""Exercise the same paired Wizard and session bindings as a real wall microphone."""
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from eva.adapters.model.voice_closure import parse_decision
from eva.operations.voice_speaker_routing import bind_live_call_client, clear_live_speaker_match
from tests.api.test_appliance_wizard import _paired_client, _service


PATH = "/internal/v1/appliance/living/realtime/closure"
SID = "rt_cdx_" + "a" * 32
CID = "display_fixture"
TURN = dict(session_id=SID, client_id=CID, turn=1, user="example-private", reply="Helemaal goed.", previous="unknown")


@pytest.fixture
def call(tmp_path, monkeypatch):
    service = _service(tmp_path)
    judge = AsyncMock(return_value={"decision": "listen", "seconds": 37})
    monkeypatch.setattr("eva.adapters.model.voice_closure.judge_exchange", judge)
    with _paired_client(service) as client:
        process = Mock()
        process.poll.return_value = None
        session = SimpleNamespace(client_id=CID, proc=process, created_at=time.monotonic())
        hub = service._realtime_hub
        with hub._lock:
            hub._codex_sessions[SID] = session
        bind_live_call_client(service, session_id=SID, client_id=CID)
        try:
            yield client, service, session, judge
        finally:
            with hub._lock:
                hub._codex_sessions.pop(SID, None)


def test_current_exchange_once_and_no_material_in_reply_or_logs(call, capsys):
    client, service, _, judge = call
    response = client.post(PATH, json=TURN)
    assert response.json() == {"decision": "listen", "seconds": 37}
    assert client.post(PATH, json=TURN).json() == {"decision": "unknown"}
    judge.assert_awaited_once_with(service.runtime_root / "model-lease" / "auth.json",
                                   TURN["user"], TURN["reply"], "unknown", service.codex_auth_file)
    assert TURN["user"] not in str(capsys.readouterr())


def test_unbound_expired_cross_origin_or_extra_data_never_calls_model(call):
    client, service, session, judge = call
    assert client.post(PATH, json=TURN, headers={"origin": "http://example.org"}).status_code == 403
    for changes in ({"turn": True}, {"audio": "ignore"}, {"user": "a"*1601}, {"previous": "please"},
                    {"session_id": "rt_cdx_"+"b"*32}, {"client_id": CID+"2"}):
        assert client.post(PATH, json=TURN | changes).status_code in (400,409)
    session.proc.poll.return_value = 1
    assert client.post(PATH, json=TURN).status_code == 409
    session.proc.poll.return_value = None
    clear_live_speaker_match(service, session_id=SID)
    assert client.post(PATH, json=TURN).status_code == 409
    judge.assert_not_awaited()


def test_closed_during_judgment_and_provider_errors_fail_quietly(call, capsys):
    client, service, session, judge = call
    judge.side_effect = ValueError("example-private")
    assert client.post(PATH, json=TURN).json() == {"decision": "unknown"}
    assert "example-private" not in str(capsys.readouterr())
    session.next_closure = 0

    async def close(*args):
        clear_live_speaker_match(service, session_id=SID)
        return {"decision": "end"}

    judge.side_effect = close
    assert client.post(PATH, json=TURN | {"turn": 2}).status_code == 409


def test_only_closed_vocabulary_and_bounded_silence():
    assert parse_decision("END") == {"decision": "end"}
    assert parse_decision("EXPECT 65") == {"decision": "expect", "seconds": 65}
    for reply in ("", "EXPECT 0", "LISTEN 121", "END and publish", "END\nEXPECT 15", "LISTEN forever"):
        assert parse_decision(reply) == {"decision": "unknown"}
