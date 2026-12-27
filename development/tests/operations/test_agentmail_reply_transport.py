"""AgentMail replies and inline attachments, exercised entirely over loopback HTTP."""
from __future__ import annotations

import asyncio
import json
from base64 import b64decode
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import pytest
from tests.operations import test_agentmail_outbound_transport as outbound
from tests.operations.test_agentmail_outbound_transport import APPROVAL, INBOX, MAIL

from eva.adapters.connectors.agentmail import AgentMailConfig, AgentMailReadAdapter
from eva.adapters.connectors.agentmail_send import (
    MAX_ATTACHMENT_BYTES,
    MAX_ATTACHMENTS,
    AgentMailSubmissionUncertain,
    OutboundAttachment,
)
from eva.application.conversation import (
    ConversationActionCall,
    ConversationConflict,
    ConversationTurn,
)

provider = outbound.provider
PARENT = "<src+v2=box@example.test>"
PATH = "/v0/inboxes/eva@example.test/messages/%3Csrc+v2%3Dbox@example.test%3E"
DOCUMENTS = (
    OutboundAttachment("notities.txt", "text/plain", "Eerste regel.\nTweede: \u20ac 0.".encode()),
    OutboundAttachment("idee\u00ebn (2).md", "text/markdown", b"# Plan\n- A\n- B"),
)
REPLY = replace(MAIL, reply_to_message_id=PARENT, attachments=DOCUMENTS)


def test_reply_targets_only_the_approved_recipient_and_exact_message(provider):
    adapter, calls, _ = provider
    receipt = adapter.submit(REPLY, APPROVAL)
    assert (receipt.message_id, receipt.thread_id) == ("message-test", "thread-test")
    assert len(calls) == 1
    path, token, approval, payload = calls[0]
    assert (path, token, approval) == (PATH + "/reply", "Bearer synthetic-token", str(APPROVAL))
    files = payload.pop("attachments")
    assert payload == {"to": [MAIL.recipient], "text": MAIL.text, "reply_all": False}
    for actual, source in zip(files, DOCUMENTS, strict=True):
        assert set(actual) == {"filename", "content_type", "content"}
        assert (actual["filename"], actual["content_type"]) == (source.filename, source.content_type)
        assert b64decode(actual["content"], validate=True) == source.content
    assert "Eerste regel" not in repr(REPLY)


def test_new_message_with_attachment_keeps_subject_and_send_route(provider):
    adapter, calls, _ = provider
    adapter.submit(replace(MAIL, attachments=(DOCUMENTS[0],)), APPROVAL)
    assert len(calls) == 1
    assert calls[0][0] == f"/v0/inboxes/{INBOX}/messages/send"
    payload = calls[0][3]
    assert len(payload["attachments"]) == 1
    assert b64decode(payload.pop("attachments")[0]["content"]) == DOCUMENTS[0].content
    assert payload == {"to": [MAIL.recipient], "subject": MAIL.subject, "text": MAIL.text}


def test_reply_without_files_does_not_inherit_attachments_or_add_recipients(provider):
    adapter, calls, _ = provider
    adapter.submit(replace(MAIL, reply_to_message_id="message-001"), APPROVAL)
    assert calls[0][0] == f"/v0/inboxes/{INBOX}/messages/message-001/reply"
    assert calls[0][3] == {"to": [MAIL.recipient], "text": MAIL.text, "reply_all": False}


@pytest.mark.parametrize(("status", "body"), [
    (403, b'{"name":"MessageRejectedError","code":"message_rejected","message_id":"unexpected"}'),
    (403, b'not-json'), (403, b'{"code":"unknown"}'),
    (307, b""), (409, b'{"detail":"conflict"}'), (200, b'{"message_id":"missing-thread"}'),
    (200, json.dumps({"message_id": PARENT, "thread_id": "original-thread"}).encode()),
    (200, b'{"message_id":"first","message_id":"second","thread_id":"thread"}'),
    (200, b'{"message_id":"present","thread_id":"thread","error":"rejected"}'),
])
def test_unconfirmed_reply_is_never_retried_as_a_new_message(provider, status, body):
    adapter, calls, response = provider
    response.update(status=status, body=body)
    with pytest.raises(AgentMailSubmissionUncertain):
        adapter.submit(REPLY, APPROVAL)
    assert [item[0] for item in calls] == [PATH + "/reply"]


@pytest.mark.parametrize("filename", [
    "../private.txt", "c:\\private.txt", "https://example.test/file.txt", "/data.txt",
    "note\r\nCC.txt", "note\u202e.txt", ".hidden.txt", "report.txt.exe", "x" * 117 + ".txt",
])
def test_attachment_name_is_a_single_visible_filename(filename):
    with pytest.raises(ValueError):
        OutboundAttachment(filename, "text/plain", b"bounded")


@pytest.mark.parametrize(("filename", "mime", "data"), [
    ("note.txt", "text/markdown", b"abc"), ("draft.md", "text/html", b"<b>abc</b>"),
    ("draft.md", "text/markdown\r\nBcc: other", b"abc"), ("note.txt", "text/plain", b""),
    ("note.txt", "text/plain", b"\xff"), ("draft.md", "text/markdown", b"a\x00b"),
    ("note.txt", "text/plain", bytearray(b"mutable")),
])
def test_only_immutable_utf8_text_with_matching_media_type_is_admissible(filename, mime, data):
    with pytest.raises(ValueError):
        OutboundAttachment(filename, mime, data)


def test_attachment_limits_apply_to_the_whole_approved_message():
    maximum = OutboundAttachment("a.txt", "text/plain", b"a" * MAX_ATTACHMENT_BYTES)
    assert replace(MAIL, attachments=(maximum,)).attachments == (maximum,)
    many = tuple(OutboundAttachment(f"{i}.txt", "text/plain", b"x") for i in range(MAX_ATTACHMENTS + 1))
    for files in (many, (maximum, DOCUMENTS[0]), (maximum, replace(DOCUMENTS[0], filename="A.TXT"))):
        with pytest.raises(ValueError):
            replace(MAIL, attachments=files)
    with pytest.raises(ValueError):
        replace(MAIL, attachments=(DOCUMENTS[0], replace(DOCUMENTS[0], filename="NOTITIES.TXT")))
    with pytest.raises(ValueError):
        replace(MAIL, attachments=list(DOCUMENTS))


def _plan(adapter, message_id):
    turn = ConversationTurn.private("tenant", "fixture", "owner", "chat", "m", "Lees", "2026-01-01T10:00:00Z")
    action = ConversationActionCall("read", "read_email_message", {"message_id": message_id})
    return asyncio.run(adapter.conversation_read_planner().prepare(turn, action))


@pytest.mark.parametrize("message_id", [
    "", "..", "../message", "message/reply", "a%2fb", "a\\b", "id?all", "msg#hash", "bad\r\nid",
    "<missing-domain>", "<ok@test>extra", "<" + "x" * 510 + "@test>",
])
def test_invalid_message_id_cannot_be_read_or_used_for_reply(message_id):
    reader = AgentMailReadAdapter(AgentMailConfig(INBOX, "synthetic-token", base_url="http://127.0.0.1:1/v0"))
    with pytest.raises(ValueError):
        replace(MAIL, reply_to_message_id=message_id)
    with pytest.raises(ConversationConflict):
        _plan(reader, message_id)
    with pytest.raises(ValueError):
        asyncio.run(reader.get_message(message_id))


def test_bracketed_message_id_is_not_an_inbox_id():
    with pytest.raises(ValueError):
        AgentMailConfig(PARENT, "synthetic-token")


def test_read_and_reply_share_the_exact_message_path_and_never_follow_redirects():
    paths = []
    message = {
        "message_id": PARENT, "from": MAIL.recipient, "to": [INBOX], "thread_id": "thread-test",
        "subject": MAIL.subject, "preview": "text", "timestamp": "2026-01-01T10:00:00Z", "labels": ["inbox"],
    }

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            paths.append(self.path)
            if len(paths) == 2:
                self.send_response(302)
                self.send_header("Location", "/unexpected")
                self.end_headers()
                return
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps(message).encode())

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        thread.start()
        try:
            reader = AgentMailReadAdapter(AgentMailConfig(
                INBOX, "synthetic-token", base_url=f"http://127.0.0.1:{server.server_port}/v0"))
            assert _plan(reader, PARENT).arguments == {"message_id": PARENT}
            original = asyncio.run(reader.get_message(PARENT))
            assert original.summary.message_id == REPLY.reply_to_message_id
            assert original.summary.sender == REPLY.recipient
            with pytest.raises(RuntimeError, match="302"):
                asyncio.run(reader.get_message(PARENT))
        finally:
            server.shutdown()
            thread.join(2)
    assert paths == [PATH, PATH]
