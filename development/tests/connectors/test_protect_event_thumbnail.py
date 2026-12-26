"""Private Protect evidence via the existing worker. No live camera, network or identity data."""
import asyncio
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime
import hashlib
import json
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
import sqlalchemy as sa

from eva.adapters.connectors.home_assistant_api import HomeAssistantApiTool
from eva.adapters.postgres.external_conversation_tools import PostgresExternalConversationTools
from eva.adapters.postgres.operational_timeline import TimelineEvent
from eva.application.conversation import (
    ConversationActionCall, ConversationActionInputRejected, ConversationConflict, ConversationStopped,
)
from eva.application.orchestration import OperationalTimelinePort, ToolRequest, VerifiedToolOrchestrator
from eva.bootstrap.delegated_digital_runner import BackgroundConnectorActions, _has_completed_tool_evidence
from eva.contracts.canonical_json import canonical_sha256
from eva.operations import local_arcface_onnx as face
from tests.application.test_orchestration import Timeline
from tests.connectors.test_home_assistant_api import args
from tests.connectors.test_mcp_discovery import TURN


_EVENT = "/api/unifiprotect/thumbnail/" + "a" * 24 + "/12345678-1000-4000-8000-0123456789ab"
_CLIP = ("/api/unifiprotect/video/" + "a" * 24 + "/" + "f" * 24
         + "/2026-01-02T03:04:05+01:00/2026-01-02T03:04:09+01:00")
_RAW = b"\xff\xd8\xffsynthetic-photo-bytes"


def _transport(monkeypatch, *, status=200, raw=_RAW, mime="image/jpeg", error=None):
    requests = []

    class Client:
        def __init__(self, **kw):
            assert not kw["follow_redirects"] and not kw["trust_env"]

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            pass

        @contextmanager
        def stream(self, method, url, **kw):
            assert method == "GET" and url.startswith("http://fixture.invalid/api/")
            requests.append(url)
            if error is not None:
                raise error
            yield SimpleNamespace(status_code=status, headers={"content-type": mime}, iter_bytes=lambda: [raw])

    monkeypatch.setattr("eva.adapters.connectors.home_assistant_api.httpx.Client", Client)
    return requests


def _api(counter):
    def forbidden(*args, **kwargs):
        pytest.fail("No scene model, live camera or identity lookup for retained thumbnails")

    return HomeAssistantApiTool(base_url="http://fixture.invalid", token="fake-secret",
        event_face_counter=counter, vision=SimpleNamespace(analyze=forbidden), faces=SimpleNamespace(analyze=forbidden))


def _receipt(api, path, *, recovery_failure=False):
    call = ConversationActionCall("read", "home_assistant_request", args(path=path, limit=5))
    prep = asyncio.run(api.prepare(TURN, call))
    timeline = Timeline()
    request = ToolRequest("thread:1", "operation", "cp", prep.tool_name, prep.arguments, prep.expected_proof)
    journal = Mock(spec_set=OperationalTimelinePort, wraps=timeline)
    result = asyncio.run(VerifiedToolOrchestrator(journal, api).run(request))
    if recovery_failure:
        journal.record_recovery_failure.assert_called_once()
        assert prep.tool_name == "home_assistant.api.protect_thumbnail"
    else:
        journal.record_recovery_failure.assert_not_called()
    admission = {"conversation_id": TURN.conversation_id, "principal_id": TURN.principal_id,
                 "source_message_id": TURN.message_id, "action_call_id": call.call_id,
                 "action_name": call.name, "action_arguments": call.arguments,
                 "request_tool_name": prep.tool_name, "request_arguments": prep.arguments,
                 "request_expected_proof": prep.expected_proof, "request_tool_configuration_sha256": "a" * 64,
                 "receipt_output": prep.receipt_output, "observation_output_key": prep.observation_output_key}
    events = [("TOOL_REQUEST_ADMITTED", {"data": admission}),
              *[(event.event_type, event.payload or {"data": {}}) for event in timeline.recorded]]
    rows = tuple(TimelineEvent(uuid4(), "thread:1", i, f"cp:{i}", "operation", kind,
                               payload, canonical_sha256(payload), datetime.now(UTC))
                 for i, (kind, payload) in enumerate(events, 1))
    engine = sa.create_engine("sqlite://")
    try:
        receipt = PostgresExternalConversationTools(engine, api, api)._receipt(TURN, rows)
    finally:
        engine.dispose()
    assert result.status == receipt.output["status"]
    return receipt


@pytest.mark.parametrize("count,query", [(0, ""), (1, "?width=800&height=600"), (8, "?height=240")])
def test_failure_of_clip_can_continue_with_a_private_local_count(monkeypatch, count, query):
    requests = _transport(monkeypatch)
    detections = []

    def detect(raw, media):
        detections.append((raw, media))
        return count

    api = _api(detect)
    failed = _receipt(api, _CLIP)
    assert not requests and failed.output["status"] == "failed"
    assert failed.output["recoverable_read_error"] is True
    assert "thumbnail" in str(failed.output["tool_error"])
    assert BackgroundConnectorActions.can_continue_after(TURN, failed)
    assert not _has_completed_tool_evidence([failed])
    read = _receipt(api, _EVENT + query)
    assert read.output["status"] == "verified"
    assert _has_completed_tool_evidence([failed, read])
    assert len(requests) == 1 and detections == [(_RAW, "image/jpeg")]
    result = read.output["result"]
    assert isinstance(result, dict) and result["success"] is True
    assert result["external_state_verified"] is False
    observed = json.loads(str(result["response_json"]))
    assert observed["image_sha256"] == hashlib.sha256(_RAW).hexdigest()
    assert observed["detected_faces"] == count and observed["recognition_performed"] is False
    assert "niet dat niemand aanwezig was" in observed["limitations"]
    assert observed["source"] == {"kind": "unifiprotect_event_thumbnail", "live": False,
        "event_sha256": canonical_sha256(_EVENT), "captured_at": None, "camera_entity_id": None}
    assert all(secret not in json.dumps(read.output) for secret in (_EVENT, "synthetic-photo-bytes", "fake-secret"))


@pytest.mark.parametrize("status,media,raw,count", [
    (200, "image/jpeg", _RAW, None), (200, "image/jpeg", _RAW, True),
    (200, "image/jpeg", _RAW, -1), (200, "image/jpeg", _RAW, 9),
    (200, "image/jpeg", b"x" * 2_097_153, 1), (206, "image/jpeg", _RAW, 1),
    (403, "image/jpeg", _RAW, 1), (200, "video/mp4", b"private-clip", 1),
    (200, "application/octet-stream", b"private-clip", 1)])
def test_no_success_for_non_image_partial_or_unavailable_analysis(monkeypatch, status, media, raw, count):
    _transport(monkeypatch, status=status, raw=raw, mime=media)
    failed = _receipt(_api(lambda *_: count), _EVENT)
    assert failed.output["status"] == "failed" and failed.output["recoverable_read_error"] is True
    assert "result" not in failed.output and "private-clip" not in json.dumps(failed.output)
    assert not _has_completed_tool_evidence([failed])


@pytest.mark.parametrize("changes", [
    {"method": "POST"}, {"body_json": "{}"}, {"path": _EVENT + "?access_token=forbidden"},
    {"path": _EVENT + "?width=1&width=2"}, {"path": _EVENT + "?height=9000"},
    {"path": _EVENT + "/extra"}, {"path": _EVENT.replace("12345678", "other")}])
def test_model_cannot_expand_event_route(changes):
    call = ConversationActionCall("read", "home_assistant_request", args(**{"path": _EVENT, **changes}))
    with pytest.raises(ConversationActionInputRejected):
        asyncio.run(_api(None).prepare(TURN, call))


def test_turn_scope_and_legacy_admission_cannot_grant_analysis(monkeypatch):
    requests = _transport(monkeypatch)
    api = _api(None)
    call = ConversationActionCall("read", "home_assistant_request", args(path=_EVENT))
    with pytest.raises(ConversationConflict):
        asyncio.run(api.prepare(replace(TURN, conversation_id="initiative-task:fake"), call))
    old = ToolRequest("thread", "op", "ck", "home_assistant.api.request", call.arguments, {})
    observed = asyncio.run(api.observe(old, asyncio.run(api.execute(old))))
    assert observed.disposition == "conflict" and not requests


def test_corrupt_thumbnail_does_not_reach_scene_or_identity_routes(monkeypatch):
    _transport(monkeypatch, raw=b"not an image")
    monkeypatch.setattr(face, "get_shared_arcface_engine", lambda: pytest.fail("invalid frame"))
    failed = _receipt(_api(face.count_visible_faces), _EVENT)
    assert failed.output["status"] == "failed"
    assert failed.output["recoverable_read_error"] is True
    assert "not an image" not in json.dumps(failed.output)


def test_rechecks_authority_before_local_detection(monkeypatch):
    _transport(monkeypatch)
    calls = []

    def guard():
        calls.append(True)
        if len(calls) == 2:
            raise ConversationStopped("stop")

    monkeypatch.setattr("eva.adapters.postgres.connector_results.check_capture_authority", guard)
    with pytest.raises(ConversationStopped):
        _api(lambda *_: pytest.fail("stopped"))._request(args(path=_EVENT), event_photo=True)


def test_count_uses_only_detector_and_releases_engine(monkeypatch):
    engine = SimpleNamespace(busy=0, last_used=0)
    monkeypatch.setattr(face, "get_shared_arcface_engine", lambda: engine)
    monkeypatch.setattr(face.LocalArcFaceEngine, "_decode",
                        lambda *a, **k: (SimpleNamespace(width=100, height=70), None, None))

    def candidates(*a, **kw):
        assert engine.busy == 1 and kw["max_faces"] == 8
        return [(0.92, [1, 1, 40, 35], None), (0.25, [2, 2, 45, 37], None),
                (float("nan"), [10, 4, 33, 25], None), (0.93, [10, 9, 33, 90], None)]

    engine._detect_on_pil = candidates
    assert face.count_visible_faces(_RAW, "image/jpeg") == 1
    assert engine.busy == 0 and engine.last_used > 0


@pytest.mark.parametrize("path", [
    _CLIP + "?download=true", _CLIP.replace("+01:00", ".123Z"), _CLIP.replace("video/", "%76ideo%2F"),
    "/api/unifiprotect/video/other", "/api/unifiprotect//VIDEO/another?raw=1",
])
def test_all_protect_clip_variants_are_refused_before_transport(monkeypatch, path):
    requests = _transport(monkeypatch)
    failed = _receipt(_api(None), path)
    assert not requests and failed.output["status"] == "failed"
    assert BackgroundConnectorActions.can_continue_after(TURN, failed)
    assert not _has_completed_tool_evidence([failed])


@pytest.mark.parametrize("path", [_EVENT.replace("thumbnail/", "%74humbnail%2F"),
                                 _EVENT.replace("thumbnail/", "thumbnail//")])
def test_noncanonical_thumbnail_never_falls_through_to_generic_rest(monkeypatch, path):
    requests = _transport(monkeypatch)
    api = _api(None)
    with pytest.raises(ConversationActionInputRejected):
        asyncio.run(api.prepare(TURN, ConversationActionCall("read", "home_assistant_request", args(path=path))))
    assert api._request(args(path=path))["request_sent"] is False
    assert not requests


@pytest.mark.parametrize("status,mime,raw", [
    (200, "video/mp4", b"private-clip"), (206, "Video/Webm; codecs=vp9", b"private-clip"),
    (206, "application/octet-stream", b"private-clip"), (200, "audio/mpeg", b"private-clip"),
    (200, "", b"\x00\x00\x00\x18ftypisomprivate-clip"), (200, "text/plain", b"\xffprivate-clip"),
])
def test_unexpected_binary_body_is_not_a_verified_observation(monkeypatch, status, mime, raw):
    requests = _transport(monkeypatch, status=status, raw=raw, mime=mime)
    failed = _receipt(_api(None), "/api/other")
    assert len(requests) == 1 and failed.output["status"] == "failed"
    assert "private-clip" not in json.dumps(failed.output) and "result" not in failed.output


@pytest.mark.parametrize("where", ["transport", "detector"])
def test_failed_photo_preserves_exact_recoverable_read_admission(monkeypatch, where):
    import httpx2 as httpx

    requests = _transport(monkeypatch, error=httpx.ReadTimeout("private") if where == "transport" else None)

    def broken_detector(*_):
        raise RuntimeError("private")

    failed = _receipt(_api(broken_detector), _EVENT + "?width=800", recovery_failure=True)
    assert len(requests) == 1 and failed.output["status"] == "failed"
    assert BackgroundConnectorActions.can_continue_after(TURN, failed)
    assert not _has_completed_tool_evidence([failed])
    assert "private" not in json.dumps(failed.output)


def test_thumbnail_tool_name_alone_cannot_enable_recovery():
    from eva.providers.home_assistant_receipts import historical_read_error_proof

    for path in ("/api/states/sensor.fixture", _CLIP, _EVENT + "?token=bad"):
        request = args(path=path)
        admission = {"action_name": "home_assistant_request", "action_arguments": request,
            "request_tool_name": "home_assistant.api.protect_thumbnail", "request_arguments": request,
            "request_expected_proof": {}, "request_tool_configuration_sha256": "a" * 64,
            "observation_output_key": "result",
            "receipt_output": {"operation_kind": "invoke", "external_state_verified": False}}
        assert historical_read_error_proof(admission, "RECOVERY_FAILED") is None


def test_unrelated_json_endpoint_remains_available(monkeypatch):
    requests = _transport(monkeypatch, mime="application/json", raw=b'{"name":"demo"}')
    read = _receipt(_api(None), "/api/unifiprotect/video_metadata/events")
    assert len(requests) == 1 and read.output["status"] == "verified"
    body = read.output["result"]
    assert isinstance(body, dict) and json.loads(str(body["response_json"])) == {"name": "demo"}
