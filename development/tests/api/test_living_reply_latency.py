"""Presentation and observation work must not hold up an ordinary reply."""

import asyncio
import json
from unittest.mock import Mock

import pytest

from eva.adapters.api.dashboard_conversation import conversation_stream_response, dashboard_stream_response
from tests.api.test_appliance_wizard import _paired_client, _service
from tests.api.test_dashboard_status import _ConversationRuntime
from tests.operations.test_voice_turn_delivery import STAGE, WALL, run_js


@pytest.mark.parametrize("fast", [False, True])
def test_deferred_reply_skips_only_the_full_stage(tmp_path, monkeypatch, fast):
    service = _service(tmp_path)
    client = _paired_client(service)
    snapshots = []
    original = service.living_stage_snapshot

    def snapshot(**kwargs):
        view = kwargs.get("_turn_context")
        snapshots.append(view)
        return original(**kwargs) if view else {"contract": "EvaLivingStage/v1"}

    monkeypatch.setattr(service, "living_stage_snapshot", snapshot)
    monkeypatch.setattr(service, "_runtime_health", lambda: {"core_ready": True})
    monkeypatch.setattr(service, "_try_core_conversation_turn", lambda *a, **k: ("Prima.", None))
    monkeypatch.setattr(service._fastpath, "try_fast_conversational_turn",
                        lambda *a, **k: {"reply_text": "Prima."} if fast else None)
    path = "/internal/v1/appliance/living/turn"
    question = {"text": "Zeg alleen even hallo."}
    response = client.post(path, json={**question, "defer_stage_snapshot": True})
    assert response.status_code == 200
    assert response.json()["reply_text"] == "Prima."
    assert response.json()["stage"] is None and response.json()["stage_deferred"] is True
    assert snapshots == ([] if fast else ["speaker", "reply"])
    legacy = client.post(path, json=question).json()
    assert legacy["reply_text"] == "Prima." and legacy["stage"]["contract"] == "EvaLivingStage/v1"
    assert snapshots.count(None) == 1


def test_change_keeps_its_snapshot_and_unknown_speaker_cannot_request_one(tmp_path, monkeypatch):
    service = _service(tmp_path)
    client = _paired_client(service)
    snapshot = Mock(return_value={"updated": True})
    monkeypatch.setattr(service, "living_stage_snapshot", snapshot)
    monkeypatch.setattr(service._fastpath, "try_fast_conversational_turn", lambda *a, **k: {
        "reply_text": "Aangepast.", "applied_changes": [{"kind": "test"}]})
    path = "/internal/v1/appliance/living/turn"
    question = {"text": "Werk het scherm bij", "defer_stage_snapshot": True}
    changed = client.post(path, json=question).json()
    assert changed["stage"] == {"updated": True} and not changed.get("stage_deferred")
    guest = client.post(path, json={**question, "speaker_match": {"status": "unknown_voice"}}).json()
    assert guest["stage"] is None and not guest.get("stage_deferred") and not guest["applied_changes"]
    snapshot.assert_called_once()


@pytest.mark.parametrize("room", [False, True])
def test_observation_runs_after_terminal_bytes(room, monkeypatch):
    runtime = _ConversationRuntime()
    ledger = Mock()
    monkeypatch.setattr(runtime, "_household_observation", ledger, raising=False)
    turn, reply = runtime.dashboard_turn("Hallo")
    monkeypatch.setattr(runtime, "respond", lambda *_: reply, raising=False)

    async def read():
        response = (conversation_stream_response(runtime, turn, (), observe_room=lambda: "household-shared")
                    if room else dashboard_stream_response(runtime, "Hallo"))
        data = bytearray()
        async for part in response.body_iterator:
            assert isinstance(part, bytes)
            data.extend(part)
        assert json.loads(data)["contract"] == "EvaInternalGroundedReply/v1"
        ledger.record_turn.assert_not_called()
        assert response.background is not None
        await response.background()

    asyncio.run(read())
    ledger.record_turn.assert_called_once()
    assert ledger.record_turn.call_args.kwargs["channel"] == ("room" if room else "cockpit")


def test_screens_defer_the_stage_and_a_late_refresh_cannot_undo_a_newer_screen():
    for html in (WALL, STAGE):
        body = html.split("fetch('/internal/v1/appliance/living/turn',", 1)[1].split("});", 1)[0]
        assert "defer_stage_snapshot: true" in body
    start = STAGE.index("let pendingStage = null;")
    run_js("""
    const assert = require('node:assert/strict');
    let stage = null, stageRevision = 0, activeDrawer = null;
    const pending = [], fetch = () => new Promise(resolve => pending.push(resolve));
    const applyStageState = data => { stage = data; stageRevision++; };
    """ + STAGE[start:STAGE.index("// Live server notifications", start)] + """
    (async () => {
      const first = refreshStage(), shared = pollStage(), second = refreshStage(), latest = pollStage();
      assert.equal(pending.length, 2);
      pending[1]({ok:true, json:async () => ({guest:true})});
      await Promise.all([second, latest]);
      pending[0]({ok:true, json:async () => ({guest:false})});
      await Promise.all([first, shared]);
      assert.deepEqual(stage, {guest:true});
      const failed = pollStage();
      pending[2]({ok:false});
      await failed;
      const next = pollStage();
      pending[3]({ok:true, json:async () => ({guest:false})});
      await next;
      assert.deepEqual(stage, {guest:false});
    })().catch(error => { console.error(error); process.exitCode = 1; });
    """)


def test_wall_timer_skips_busy_reads_but_a_new_control_always_refreshes():
    start = WALL.index("let passiveSnapshotPending")
    run_js("""
    const assert = require('node:assert/strict');
    const queue = [], window = {}, wakeNodes = null, activeBoardQuery = '', calendarFrom = '';
    const fetch = () => new Promise(resolve => queue.push(resolve));
    """ + WALL[start:WALL.index("function renderPendingVaultModal", start)] + """
    (async () => {
      const first = fetchSnapshot(true), timer = fetchSnapshot(true, true);
      assert.equal(queue.length, 1);
      const action = fetchSnapshot(true);
      assert.equal(queue.length, 2);
      queue[0]({ok:false});
      await Promise.all([first, timer]);
      const again = fetchSnapshot(true, true);
      assert.equal(queue.length, 2);
      queue[1]({ok:false});
      await Promise.all([again, action]);
      const next = fetchSnapshot(true, true);
      assert.equal(queue.length, 3);
      queue[2]({ok:false});
      await next;
    })().catch(error => { console.error(error); process.exitCode = 1; });
    """)


def test_device_list_keeps_expiry_revocation_and_redaction_without_an_admin_view(tmp_path, monkeypatch):
    from datetime import UTC, datetime, timedelta
    pytest.importorskip("fcntl")
    from eva.application.holostage import HoloStageManager

    service = _service(tmp_path)
    manager = HoloStageManager(service._model_providers_dir())
    now = datetime.now(UTC)
    expired = manager.issue_device_token(label="Old", form_factor="pocket", ttl_hours=1, now=now - timedelta(hours=2))
    revoked = manager.issue_device_token(label="Removed", form_factor="pocket")
    manager.revoke_device_grant(revoked["grant"]["grant_id"])
    valid = manager.issue_device_token(label="Current", form_factor="pocket")
    expected = [row for row in manager.build_stage_state()["device_grants"] if row["status"] == "active"]
    assert expected == [valid["grant"]]
    monkeypatch.setattr(HoloStageManager, "build_stage_state", lambda *a, **k: pytest.fail("extra admin view"))
    monkeypatch.setattr(manager.biometrics, "snapshot", lambda **k: pytest.fail("extra biometric admin view"))
    manager.record_ephemeral_visual_context(summary_nl="Fixture.")
    with monkeypatch.context() as shield:
        shield.setattr(manager.biometrics, "is_privacy_shield_active", lambda **k: (True, "test"))
        grants = service._holostage_grants_list()
    assert manager.get_ephemeral_visual_context() is None
    assert grants == expected
    assert "token_sha256" not in repr(grants)
    for result in (expired, revoked, valid):
        assert result["raw_token"] not in repr(grants)
