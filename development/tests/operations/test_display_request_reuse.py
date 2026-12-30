"""One display action at a time, with synthetic speakers and a simulated inventory."""

from concurrent.futures import Future, ThreadPoolExecutor
import json
from threading import Event
from unittest.mock import Mock

import pytest

from eva.operations import appliance_fastpath as fast, appliance_setup as setup
from tests.api.test_appliance_wizard import _service


def test_screen_reuses_network_and_public_service_projection_per_refresh(tmp_path, monkeypatch):
    service = _service(tmp_path)
    state = service._load_state()
    state["modules"]["mail"]["enabled"] = True
    service._save_state(state)
    hub = service._integration_hub()
    addresses = Mock(side_effect=[["192.168.10.1"], ["192.168.10.2"]])
    listing = Mock(side_effect=[[], [{"service_kind": "email", "has_credential": True}]])
    monkeypatch.setattr(setup, "_detect_lan_ipv4s", addresses)
    monkeypatch.setattr(hub, "list_services", listing)
    first = service.living_stage_snapshot()
    second = service.living_stage_snapshot()
    assert addresses.call_count == listing.call_count == 2
    assert "192.168.10.1" in first["primary_origin"]
    assert "192.168.10.2" in second["primary_origin"]
    assert first["integrations"]["services"] == []
    assert second["integrations"]["services"][0]["has_credential"] is True


def test_missed_shortcut_is_attempted_once_per_message(tmp_path, monkeypatch):
    service = _service(tmp_path)
    monkeypatch.setattr(service, "_runtime_health", lambda: {"core_ready": True})
    shortcut = Mock(return_value=None)
    monkeypatch.setattr(service._fastpath, "try_fast_conversational_turn", shortcut)
    sent = []

    def core(**request):
        sent.append((request["path"], json.loads(request["body"])))
        return 200, {}, iter([b'{"contract":"EvaInternalGroundedReply/v1","text":"Prima."}\n'])

    monkeypatch.setattr(service, "open_dashboard_stream", core)
    text = "Zeg alleen even hallo."
    for _ in range(2):
        result = service.handle_living_turn({"text": text, "defer_stage_snapshot": True})
        assert result["reply_text"] == "Prima."
    assert shortcut.call_count == 2
    assert sent == [("/internal/v1/dashboard/conversation/respond", {"text": text})] * 2


@pytest.mark.parametrize("audience", ("owner", "household_member", "guest"))
def test_spoken_body_is_built_once_and_checked_after_prefix(tmp_path, monkeypatch, audience):
    service = _service(tmp_path)
    speaker = {"status": "household_voice_candidate", "display_name": "Alex", "similarity_pct": 96}
    member = "member-2" if audience == "household_member" else None
    sent = []

    def core(**request):
        assert request["owner_authenticated"] is True
        sent.append((request["path"], json.loads(request["body"])))
        return 200, {}, iter([b'{"contract":"EvaInternalGroundedReply/v1","text":"Prima."}\n'])

    monkeypatch.setattr(service, "open_dashboard_stream", core)

    def send(text):
        return service._try_core_conversation_turn(
            text, audience_mode=audience, member_id=member, speaker_match=speaker,
        )

    assert send("Hoe gaat het?") == ("Prima.", None)
    if audience != "guest":
        assert send("a" * 4090)[1] == "message_too_long"
    assert len(sent) == 1
    path, body = sent[0]
    if audience == "owner":
        assert path.endswith("/conversation/respond") and set(body) == {"text"}
    else:
        assert path.endswith("/conversation/room-respond") and body["audience_mode"] == audience
        assert body.get("member_id") == member
    if audience == "guest":
        assert body["text"] == "Hoe gaat het?"
    else:
        assert body["text"].count("Alex") == 1 and body["text"].endswith("Hoe gaat het?")


@pytest.mark.parametrize("failure", (False, True))
def test_parallel_inventory_is_scoped_and_never_used_for_readback(tmp_path, monkeypatch, failure):
    engine = fast.ApplianceFastPathEngine(runtime_root=tmp_path, ha_config_loader=lambda: {})
    entered, joined, release = Event(), Event(), Event()
    calls = []

    class Reader(Future):
        def result(self, timeout=None):
            joined.set()
            return super().result(timeout=timeout)

    def request(url, token, method, path):
        calls.append((url, token))
        if len(calls) == 1:
            entered.set()
            assert release.wait(5)
            if failure:
                raise TimeoutError
            return 200, [{"entity_id": "sensor.fixture", "state": "old"}]
        return 200, [{"entity_id": "sensor.fixture", "state": "new"}]

    monkeypatch.setattr(fast, "Future", Reader)
    monkeypatch.setattr(engine, "_ha_request", request)
    read = engine._fetch_ha_states
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(read, "a", "key")
        try:
            assert entered.wait(5)
            second = pool.submit(read, "a", "key")
            assert joined.wait(5)
            assert read("a", "key", force_fresh=True)[0]["state"] == "new"
            assert read("a", "other")[0]["state"] == "new"
            assert read("b", "key")[0]["state"] == "new"
            engine._invalidate_states()
            assert read("a", "key")[0]["state"] == "new"
        finally:
            release.set()
        if failure:
            for task in first, second:
                with pytest.raises(TimeoutError):
                    task.result()
        else:
            assert first.result() is second.result()
            assert first.result()[0]["state"] == "old"
    assert not engine._states_readers
    assert read("a", "key")[0]["state"] == "new"
    assert calls == [("a", "key"), ("a", "key"), ("a", "other"), ("b", "key"), ("a", "key")]
