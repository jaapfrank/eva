from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from uuid import uuid4
from unittest.mock import ANY, Mock
import json
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from eva.adapters.api.dashboard_access import DashboardAccess
from eva.adapters.api.dashboard_voice import DashboardVoice
from eva.adapters.api.voice_turns import install_voice_turns
from eva.application.conversation import GroundedReply, ConversationActionCall, ConversationModelUsage
from eva.application.household_observation import HouseholdObservationLedger
from eva.application.voice_context import current_voice_context, STOP_VOICE_WORK
from tests.api.test_dashboard_voice import Media, ORIGIN, session

TOKEN = "v" * 40
PATH = "/internal/v1/voice-session/respond"

def setup():
    class Config:
        valid = True
        def check(self, grant):
            if not self.valid: raise ValueError("revoked")
    class Runtime:
        _household_observation: HouseholdObservationLedger | Mock | None = None
        _dashboard_owner_principal_id: str | None = None
        private_work_return: Callable[..., Mapping[str, object]]
        turns = []
        stops = []
        def admit_voice_turn(self, turn): return turn
        def respond(self, turn):
            self.turns.append(turn)
            context = current_voice_context()
            assert context is not None
            self.context = context
            if self.context.active_work:
                self.context.stop_work(ConversationActionCall("call", STOP_VOICE_WORK, {"message_id": self.context.active_work[0][0]}))
            return GroundedReply(turn.conversation_id, turn.message_id, "In orde.", (), turn.occurred_at, "test")
        def after_response(self, turn, reply): pass
        def request_turn_stop(self, turn, **kwargs): self.stops.append(turn)
    app, config, runtime = FastAPI(), Config(), Runtime()
    media = Media()
    voice = DashboardVoice(ORIGIN, session, config.check, media, media,
                           clock=lambda: datetime(2026, 9, 8, 10, 30, tzinfo=UTC))
    install_voice_turns(app, access=DashboardAccess(TOKEN), runtime=runtime, config=voice)
    return TestClient(app), config, runtime

def payload():
    return {"session_id": str(uuid4()), "message_id": str(uuid4()), "text": "Stop het onderzoek",
            "recent": [{"role": "assistant", "text": "Alleen dit is afgespeeld.", "occurred_at": "2026-09-10T10:00:00Z", "interrupted": True}],
            "active_work": [{"message_id": str(uuid4()), "text": "Onderzoek"}]}

def test_authority_is_server_bound_and_stop_is_same_session():
    client, config, runtime = setup()
    data = payload()
    response = client.post(PATH, headers={"Authorization": "Bearer " + TOKEN}, json=data)
    assert response.status_code == 200
    rows = [json.loads(line) for line in response.text.splitlines()]
    assert [row["type"] for row in rows] == ["task_stop_requested", "final"]
    assert runtime.turns[-1].principal_id == "person:owner"
    assert runtime.context.recent[0].text == "Alleen dit is afgespeeld."
    assert runtime.context.recent[0].playback_status == "interrupted"
    assert runtime.stops[-1].conversation_id == runtime.turns[-1].conversation_id
    assert runtime.stops[-1].message_id.endswith(data["active_work"][0]["message_id"])
    assert current_voice_context() is None

def test_credentials_revocation_and_client_identity_rejected():
    client, config, runtime = setup()
    assert client.post(PATH, json=payload()).status_code == 401
    data = {**payload(), "principal_id": "person:other"}
    assert client.post(PATH, headers={"Authorization": "Bearer " + TOKEN}, json=data).status_code == 422
    config.valid = False
    assert client.post(PATH, headers={"Authorization": "Bearer " + TOKEN}, json=payload()).status_code == 403


@pytest.mark.parametrize("stream_deltas", [True, False])
def test_revocation_during_turn_discards_late_text_and_final(stream_deltas):
    from eva.application.conversation import publish_conversation_text
    client, config, runtime = setup()
    original = runtime.respond
    runtime._household_observation = ledger = Mock()
    def revoke_during_response(turn):
        result = original(turn)
        config.valid = False
        publish_conversation_text("Dit mag niet uitlekken.", tools_disabled=True)
        return result
    runtime.respond = revoke_during_response
    data = payload()
    data["active_work"] = []
    data["stream_deltas"] = stream_deltas
    response = client.post(PATH, headers={"Authorization": "Bearer " + TOKEN}, json=data)
    rows = [json.loads(line) for line in response.text.splitlines()]
    assert rows == [{"type": "error", "code": "voice_authority_changed"}]
    assert "uitlekken" not in response.text and "In orde" not in response.text
    ledger.record_turn.assert_not_called()


@pytest.mark.parametrize("stream_deltas", [None, False])
def test_literal_client_can_omit_provisional_text_without_losing_spoken_updates(stream_deltas, monkeypatch):
    from eva.application.conversation import publish_conversation_text
    from eva.application.voice_context import SPEAK_AND_CONTINUE
    from eva.adapters.api import voice_turns
    original_stream = voice_turns.stream_conversation_text
    streams = []
    def track_stream(callback):
        streams.append(callback)
        return original_stream(callback)
    monkeypatch.setattr(voice_turns, "stream_conversation_text", track_stream)
    client, _, runtime = setup()
    original = runtime.respond
    def respond(turn):
        result = original(turn)
        publish_conversation_text("Voorlopige woorden.", tools_disabled=True)
        context = current_voice_context()
        assert context is not None
        context.speak_and_continue(ConversationActionCall(
            "thinking", SPEAK_AND_CONTINUE, {"text": "Even denken…"}))
        return result
    runtime.respond = respond
    data = payload()
    data["active_work"] = []
    if stream_deltas is not None:
        data["stream_deltas"] = stream_deltas
    response = client.post(PATH, headers={"Authorization": "Bearer " + TOKEN}, json=data)
    rows = [json.loads(line) for line in response.text.splitlines()]
    assert [row["type"] for row in rows] == (
        (["delta"] if stream_deltas is None else []) + ["spoken_update", "final"])
    assert len(streams) == (1 if stream_deltas is None else 0)
    assert rows[-2]["text"] == "Even denken…"
    assert rows[-1]["reply"]["text"] == "In orde."


def test_canonical_admitted_turn_reaches_stop_and_after_response():
    from dataclasses import replace
    from threading import Event
    client, _, runtime = setup()
    finished = Event()
    stamp = "2026-09-01T01:02:03Z"
    runtime.admit_voice_turn = lambda turn: replace(turn, occurred_at=stamp)
    retained = []
    def after(turn, reply):
        retained.append((turn, reply))
        finished.set()
    runtime.after_response = after
    response = client.post(PATH, headers={"Authorization": "Bearer " + TOKEN}, json=payload())
    assert json.loads(response.text.splitlines()[-1])["type"] == "final"
    assert finished.wait(3)
    assert runtime.turns[-1].occurred_at == runtime.stops[-1].occurred_at == stamp
    assert retained[0][0].occurred_at == retained[0][1].generated_at == stamp


def test_private_return_http_binds_owner_session_and_rechecks_after_read():
    client, config, runtime = setup()
    calls = []
    def read(turn, operation, **identity):
        calls.append((turn, operation, identity))
        return {'status': 'idle', 'result': None}
    runtime.private_work_return = read
    session = str(uuid4()); path = '/internal/v1/voice-session/work/poll'
    headers = {'Authorization': 'Bearer '+TOKEN}
    assert client.post(path, json={'session_id': session}).status_code == 401
    response = client.post(path, headers=headers, json={'session_id': session})
    assert response.json() == {'contract': 'EvaPrivateWorkReturn/v1', 'status': 'idle', 'result': None}
    turn = calls[-1][0]
    assert turn.principal_id == 'person:owner' and turn.audience.kind == 'private_person'
    assert turn.conversation_id == 'voice:'+session
    assert client.post(path, headers=headers, json={'session_id': session, 'audience': 'household'}).status_code == 422
    assert client.post(path, headers=headers, json={'session_id': session, 'work_results': []}).status_code == 422
    def revoke(*args, **kwargs):
        config.valid = False
        return {'status': 'claimed', 'result': {'output': 'PRIVATE MUST NOT APPEAR'}}
    runtime.private_work_return = revoke
    denied = client.post(path, headers=headers, json={'session_id': session})
    assert denied.status_code == 403 and 'PRIVATE' not in denied.text

def test_unconfirmed_audio_is_not_reported_as_interruption_or_completion():
    client, config, runtime = setup()
    data=payload();data['active_work']=[]
    data['recent'][0].update(interrupted=False,playback_status='unconfirmed')
    response=client.post(PATH,headers={'Authorization':'Bearer '+TOKEN},json=data)
    assert response.status_code==200
    assert runtime.context.recent[0].playback_status=='unconfirmed'


def test_voice_respond_records_voice_realtime_turn_while_work_open_does_not_double_count(tmp_path):
    client, config, runtime = setup()
    ledger = HouseholdObservationLedger(
        state_file=tmp_path / "obs" / "ledger-v1.json",
        release_id="rel-voice-single-core-test",
    )
    runtime._household_observation = ledger
    runtime._dashboard_owner_principal_id = "person:owner"
    runtime.private_work_return = lambda turn, op, **kw: {"status": "idle", "result": None}
    headers = {"Authorization": "Bearer " + TOKEN}
    session_id = str(uuid4())

    # 1. Opening/polling a voice session before any utterance is spoken must NOT record a phantom turn
    for op in ("open", "poll"):
        res_op = client.post(f"/internal/v1/voice-session/work/{op}", headers=headers, json={"session_id": session_id})
        assert res_op.status_code == 200
    assert ledger.snapshot(include_external_probe=False)["symbiotic_metrics"]["turns_jaap"] == 0

    # 2. Actual spoken utterance routed through Eva's Single Core (/respond) records 1 voice_realtime turn
    data = payload()
    data["session_id"] = session_id
    data["text"] = "Wie ben jij?"
    res_turn = client.post(PATH, headers=headers, json=data)
    assert res_turn.status_code == 200
    assert "final" in res_turn.text
    snap = ledger.snapshot(include_external_probe=False)["symbiotic_metrics"]
    assert snap["turns_jaap"] == 1
    assert snap["channel_turns"]["voice_realtime"] == 1

    # 3. Revoked grant on open must fail closed (403) without recording an observation
    config.valid = False
    res_denied = client.post("/internal/v1/voice-session/work/open", headers=headers, json={"session_id": str(uuid4())})
    assert res_denied.status_code == 403
    assert ledger.snapshot(include_external_probe=False)["symbiotic_metrics"]["turns_jaap"] == 1



@pytest.mark.parametrize("usage, used", [
    (ConversationModelUsage.measured(model_attempts=0, tool_calls=0, input_tokens=0, output_tokens=0), False),
    (ConversationModelUsage.measured(model_attempts=2, tool_calls=1, input_tokens=21, output_tokens=8), True),
    (ConversationModelUsage.partial(model_attempts=2, tool_calls=1, input_tokens=8, output_tokens=3), True),
    (ConversationModelUsage.unmeasured(), None),
])
def test_voice_observes_completed_usage_once_even_on_journal_replay(usage, used, monkeypatch):
    from dataclasses import replace
    from eva.adapters.postgres.conversation_journal import PostgresConversationJournal

    client, _, runtime = setup()
    runtime._dashboard_owner_principal_id = "person:owner"
    runtime._household_observation = ledger = Mock()
    journal = object.__new__(PostgresConversationJournal)
    committed = None
    monkeypatch.setattr(journal, "_admission", lambda turn, *, replay: (None, committed))
    original = runtime.respond

    def respond(turn):
        nonlocal committed
        existing = journal.admit_or_replay(turn)
        if existing is not None:
            return existing
        ledger.record_turn.assert_not_called()
        committed = replace(original(turn), model_usage=usage)
        return committed

    runtime.respond = respond
    data = {**payload(), "active_work": []}
    for _ in range(2):
        response = client.post(PATH, headers={"Authorization": "Bearer " + TOKEN}, json=data)
        assert response.json()["type"] == "final" and "input_tokens" not in response.text
        ledger.record_turn.assert_called_once_with(principal_id="owner-jaap", channel="voice_realtime",
                                                   model_usage=usage, used_model=used, elapsed_ms=ANY)
        assert ledger.record_turn.call_args.kwargs["elapsed_ms"] >= 0


@pytest.mark.parametrize("outcome", ["failed", "crossed"])
def test_failed_or_unbound_voice_result_never_counts_as_a_turn(outcome):
    from dataclasses import replace

    client, _, runtime = setup()
    runtime._household_observation = ledger = Mock()
    original = runtime.respond

    def respond(turn):
        if outcome == "failed":
            raise RuntimeError("unavailable")
        return replace(original(turn), message_id="other")

    runtime.respond = respond
    response = client.post(PATH, headers={"Authorization": "Bearer " + TOKEN}, json={**payload(), "active_work": []})
    assert response.json()["type"] == "error"
    ledger.record_turn.assert_not_called()


@pytest.mark.parametrize("private_verified", [True, False])
def test_private_voice_effect_scope_needs_authenticated_connector_hook(private_verified):
    from eva.adapters.api.voice_turns import VoiceRequest, stream_voice_turn
    from eva.application.conversation import ConversationConflict, ConversationTurn
    from eva.application.private_voice_effects import require_current_private_voice_effect

    checked = []
    effects = []
    ledger = Mock()

    def authorize():
        checked.append(1)

    class Runtime:
        _household_observation = ledger
        _dashboard_owner_principal_id = "person:owner"

        def respond(self, turn):
            if private_verified:
                require_current_private_voice_effect(turn)
                effects.append(turn)
            else:
                with pytest.raises(ConversationConflict, match="verified private voice"):
                    require_current_private_voice_effect(turn)
            return GroundedReply(turn.conversation_id, turn.message_id, "In orde.", (),
                                 turn.occurred_at, "test")

        def after_response(self, turn, reply):
            pass

    app = FastAPI()

    @app.post("/stream-fixture")
    def fixture_route(payload: VoiceRequest):
        prefix = f"voice:{payload.session_id}"
        turn = ConversationTurn.private("tenant:001", "installation:001", "person:owner",
            prefix, f"{prefix}:{payload.message_id}", payload.text,
            datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"))
        return stream_voice_turn(runtime=Runtime(), payload=payload, turn=turn,
            message_id=lambda msg: f"{prefix}:{msg}", check=lambda: None, user_label="Lola",
            check_private_effect=authorize if private_verified else None)

    data = {**payload(), "active_work": []}
    response = TestClient(app).post("/stream-fixture", json=data)
    rows = [json.loads(line) for line in response.text.splitlines()]
    assert [row["type"] for row in rows] == ["final"]
    assert bool(checked) is private_verified
    assert bool(effects) is private_verified
    # The display label must never override the authenticated principal.
    ledger.record_turn.assert_called_once()
    assert ledger.record_turn.call_args.kwargs["principal_id"] == "owner-jaap"
