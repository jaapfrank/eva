"""Use an actual loopback HTTP server instead of a patched AgentMail client."""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from threading import Thread
from uuid import UUID

import pytest

from eva.adapters.connectors.agentmail import AgentMailConfig
from eva.adapters.connectors.agentmail_send import (
    AgentMailSendAdapter,
    AgentMailSubmissionUncertain,
    OutboundEmail,
)


APPROVAL = UUID("3f32a7de-616b-46c1-8fcb-4ea6ab4e1660")
MAIL = OutboundEmail("owner@example.test", "Proef", "Fictieve tekst")
INBOX = "eva@example.test"


@pytest.fixture
def provider():
    calls = []
    response = {"status": 200, "body": b'{"message_id":"message-test","thread_id":"thread-test"}'}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            raw = self.rfile.read(int(self.headers["Content-Length"]))
            calls.append((
                self.path,
                self.headers.get("Authorization"),
                self.headers.get("Idempotency-Key"),
                json.loads(raw),
            ))
            self.send_response(response["status"])
            self.send_header("Location", "/unexpected")
            self.end_headers()
            self.wfile.write(response["body"])

        def do_GET(self):
            calls.append(("unexpected_get", self.path, None, None))
            self.send_response(400)
            self.end_headers()

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        adapter = AgentMailSendAdapter(AgentMailConfig(INBOX, "synthetic-token",
            base_url=f"http://127.0.0.1:{server.server_port}/v0"))
        try:
            yield adapter, calls, response
        finally:
            server.shutdown()
            thread.join(2)


def test_submission_uses_evas_inbox_and_explicit_recipient(provider):
    adapter, calls, _ = provider
    receipt = adapter.submit(MAIL, APPROVAL)
    assert (receipt.message_id, receipt.thread_id) == ("message-test", "thread-test")
    assert calls == [(
        "/v0/inboxes/eva@example.test/messages/send",
        "Bearer synthetic-token",
        str(APPROVAL),
        {"to": ["owner@example.test"], "subject": "Proef", "text": "Fictieve tekst"},
    )]


@pytest.mark.parametrize(("status", "body"), [
    (302, b""), (307, b""), (409, b'{"error":"conflict"}'), (500, b"secret upstream details"),
    (200, b""), (200, b'{"message_id":"present","thread_id":null}'),
])
def test_unconfirmed_submission_never_claims_success_or_retries(provider, status, body):
    adapter, calls, response = provider
    response.update(status=status, body=body)
    with pytest.raises(AgentMailSubmissionUncertain, match="AgentMail receipt"):
        adapter.submit(MAIL, APPROVAL)
    assert len(calls) == 1


@pytest.mark.parametrize("recipient", ["a@example.test,b@example.test", "not-an-email", "x@example.test\nCc: y@example.test"])
def test_accepts_one_exact_recipient(recipient):
    with pytest.raises(ValueError):
        OutboundEmail(recipient, "Subject", "Body")
