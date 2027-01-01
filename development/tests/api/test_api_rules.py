"""Contract checks for the Core HTTP adapter, using only synthetic inputs."""
from __future__ import annotations

import hashlib
import json
from types import SimpleNamespace
from typing import cast
from unittest.mock import patch

from fastapi.testclient import TestClient
import pytest

from eva.adapters.api.app import MemoryRecallRuntime, create_app
from eva.adapters.local_tokenizer import native_text
from eva.application import soul_markdown
from eva.application.conversation import GroundedReply
from eva.adapters.objects.identity_verifier import load_current_identity_pack
from tests.api.test_dashboard_status import _ConversationRuntime


def _line(payload):
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode() + b"\n"


def test_terminal_reply_uses_only_the_first_final_record_and_closes_the_stream():
    from io import BytesIO

    from eva.operations.appliance_core_reply import read_core_reply

    stream = BytesIO(b'{"contract":"EvaTextDelta/v1","text":"concept"}\n'
                     b'{"contract":"EvaInternalGroundedReply/v1","text":"  ok \\ud800  "}\n'
                     b'{"contract":"EvaTextStreamError/v1"}\n')
    assert read_core_reply(200, stream).text == "ok \ud800"
    assert stream.closed


def test_ndjson_is_byte_identical_and_excludes_internal_usage():
    native = native_text()
    text = 'Eva, "zó" 😃\t\\\n\x00\x1f\u2028e\u0301' * 40
    reply = GroundedReply("dashboard:owner", "synthetic", text, ("bewijs\n1", '2"'),
                          "2026-10-15T12:00:00Z", "fixture", response_mode="silent")
    expected = {
        "contract": "EvaInternalGroundedReply/v1", "conversation_id": "dashboard:owner",
        "evidence_memory_ids": ["bewijs\n1", '2"'], "generated_at": reply.generated_at,
        "message_id": "synthetic", "provider": "fixture", "text": text,
        "text_sha256": hashlib.sha256(text.encode()).hexdigest(), "response_mode": "silent",
    }
    assert native.api_stream_line("delta", text) == _line({"contract": "EvaTextDelta/v1", "text": text})
    assert native.api_reply(reply, False) == expected
    assert native.api_stream_line("final", reply) == _line(expected)
    assert native.api_stream_line("error", None) == _line({"contract": "EvaTextStreamError/v1"})
    assert native.api_stream_line("error", "provider_rate_limited") == _line(
        {"contract": "EvaTextStreamError/v1", "code": "provider_rate_limited"})
    expected.pop("response_mode")
    expected["contract"] = "EvaDashboardGroundedReply/v1"
    assert native.api_reply(reply, True) == expected


def test_owner_room_and_vault_keep_distinct_authority():
    runtime = _ConversationRuntime()
    token = "z" * 32
    client = TestClient(create_app(cast(MemoryRecallRuntime, runtime), dashboard_access_token=token))
    base = "/internal/v1/dashboard/conversation/"
    headers = {"Authorization": f"Bearer {token}"}
    for path, data, status in (
        ("respond", {"text": "a", "member_id": "x"}, 422),
        ("room-respond", {"text": "a", "audience_mode": []}, 422),
        ("room-respond", {"text": "a", "audience_mode": "guest", "member_id": 1}, 422),
        ("room-respond", {"text": "/Kluis@Bót id synthetic", "audience_mode": "guest"}, 403),
    ):
        assert client.post(base + path, json=data).status_code == 401
        result = client.post(base + path, headers=headers, json=data)
        assert result.status_code == status and "synthetic" not in result.text
    assert runtime.after == []


def test_request_parameters_preserve_unicode_bounds_and_types():
    parse = native_text().api_request
    uid = 10**30
    invite = {"token": "synthetic", "telegram_user_id": uid, "first_name": "🎻" * 130}
    assert parse("invite", invite) == ("synthetic", uid, "🎻" * 128, None)
    vault = {"telegram_user_id": 123, "chat_id": 123, "device_id": "  demo  ", "secret_value": " AB  CD "}
    assert parse("vault", vault) == (123, "123", "demo", " AB  CD ", True)
    assert parse("media", {"chat_id": " 123 ", "message_id": uid}) == ("123", uid)
    assert parse("erase", {"message_id": " \u001cabc  "}) == "abc"
    for op, bad in (
        ("invite", {**invite, "telegram_user_id": True}),
        ("invite", {**invite, "tenant_id": "injected"}),
        ("vault", {**vault, "message_deleted": 1}),
        ("vault", {**vault, "telegram_user_id": False}),
        ("vault", {**vault, "secret_value": "  \t"}),
        ("media", {"chat_id": 123, "message_id": True}),
        ("turn_stop", {"stop_request_message_id": ""}),
        ("erase", {"message_id": "🎻" * 241}),
        ("effect", {"effect_intent_id": "x", "principal_id": "extra"}),
    ):
        with pytest.raises(ValueError):
            parse(op, bad)
    payload = {"text": "test", "recent_messages": []}
    assert parse("turn_stop", payload)[0] is payload
    request = dict(payload, stop_request_message_id="🎻" * 240)
    clean, identifier = parse("turn_stop", request)
    assert clean == payload and identifier == request["stop_request_message_id"]
    assert clean["recent_messages"] is payload["recent_messages"]


def test_invalid_effect_receipt_never_crosses_intents():
    native = native_text()
    for ident, readback in [("other", True), ("expected", 1)]:
        result = SimpleNamespace(effect_intent_id=ident, disposition="ok", message="done", readback_required=readback)
        with pytest.raises(ValueError):
            native.api_effect_receipt(result, "expected")


def test_soul_preview_uses_the_verified_diff_once():
    client = TestClient(create_app(cast(MemoryRecallRuntime, _ConversationRuntime()),
                                   dashboard_identity_loader=load_current_identity_pack))
    with patch.object(soul_markdown, "identity_presentation_diff", wraps=soul_markdown.identity_presentation_diff) as diff:
        result = client.post("/internal/v1/dashboard/identity/soul-import/diff", json={
            "draft_id": "identity-draft:soul:dashboard:001", "soul_markdown": "# Eva\n\n## Naam\nEvi\n",
        })
    assert result.status_code == 200 and result.json()["changes"][0]["after"] == "Evi"
    diff.assert_called_once()
