"""Round-trip verified reads, cockpit approvals and a synthetic loopback mail server."""

import asyncio
from base64 import b64decode
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from threading import Thread
from types import SimpleNamespace
from uuid import UUID, uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from eva.adapters.api import dashboard_agentmail
from eva.adapters.connectors.agentmail import AgentMailConfig, AgentMailReadAdapter
from eva.application.conversation import (
    ConversationActionCall, ConversationActionReceipt, ConversationConflict, ConversationTurn,
)
from eva.application.orchestration import ToolRequest
from eva.application.schema_validation import validate_schema_value
from eva.providers.agentmail import AgentMailProviderSettings
from eva.providers.agentmail_drafts import (
    AgentMailDraftConversation, DRAFT_ACTION, DRAFT_DESCRIPTOR, OwnerAgentMailReview,
)


INBOX = "eva@example.test"
SENDER = "sender@example.test"
SOURCE = "<source@example.test>"
REQUEST = "Beantwoord het bericht en stuur een tekstbestand als bijlage."
TURN = ConversationTurn.private("tenant", "installation", "owner", "dashboard:test", "dashboard:one",
                                REQUEST, "2026-07-12T12:00:00Z")
FILES = [{"filename": "lijst.md", "text": "één <script>letterlijk</script>"}]
ARGS = {"request_quote": REQUEST, "subject": "Model subject", "text": "Reactie",
        "reply_to_read_message": True, "attachments": FILES}


class Ledger:
    """The test has no database, production owner, or credential."""
    owner = "fixture"
    row: dict[str, object] | None = None

    def stage(self, **args):
        if self.row is None:
            self.row = dict(args, expires_at=datetime.now(timezone.utc) + timedelta(minutes=5), state="draft", recipient=None, review_id=None)
        return self.row.copy()

    def current(self, key):
        return self.row.copy() if self.row and self.row["draft_id"] == key else None

    def select_recipient(self, key, address, binding):
        assert self.row is not None and self.row["draft_id"] == key
        assert self.row["binding_sha256"] == binding
        self.row.update(recipient=address, review_id=uuid4())
        return self.row.copy()

    def claim(self, key, review, binding):
        if self.row is None or self.row["state"] != "draft" or self.row["review_id"] != review:
            return None
        assert self.row["draft_id"] == key and self.row["binding_sha256"] == binding
        self.row["state"] = "submitting"
        return self.row.copy()

    def release_unsent(self, key, review, binding):
        assert self.row and self.row["draft_id"] == key and self.row["state"] == "submitting"
        assert self.row["review_id"] == review and self.row["binding_sha256"] == binding
        self.row.update(state="draft", recipient=None, review_id=None)

    def finish(self, key, identifier, *, rejected=False):
        assert self.row is not None and self.row["draft_id"] == key and self.row["state"] == "submitting"
        self.row.update(state="cancelled" if rejected else "accepted" if identifier else "uncertain", provider_message_id=identifier,
                        subject=None, recipient=None, body_text=None, review_id=None)


@pytest.fixture
def mail():
    peer = SimpleNamespace(
        source={"message_id": SOURCE, "thread_id": "thread1", "timestamp": "2026-07-11T12:00:00Z",
                "from": f"Test <{SENDER}>", "to": [INBOX, "other@example.test"], "cc": ["copy@example.test"],
                "subject": "Origineel", "preview": "Kort", "text": "Brontekst", "labels": ["received"]},
        response={"message_id": "new-1", "thread_id": "thread1"}, posts=[], reads=[], ledger=Ledger())

    class Handler(BaseHTTPRequestHandler):
        def answer(self, data):
            self.send_response(getattr(peer, 'status', 200) if self.command == 'POST' else 200)
            self.end_headers()
            self.wfile.write(json.dumps(data).encode())

        def do_GET(self):
            peer.reads.append(self.path)
            self.answer(peer.source)

        def do_POST(self):
            peer.posts.append((self.path, self.headers["Idempotency-Key"],
                               json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
            self.answer(peer.response)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": .01}, daemon=True)
        thread.start()
        config = AgentMailConfig(INBOX, "synthetic-token", f"http://127.0.0.1:{server.server_port}/v0")
        peer.review = OwnerAgentMailReview(peer.ledger, config)
        settings = AgentMailProviderSettings(INBOX, config.api_key, "tenant", "installation", "owner")

        def prior(turn, *, step_index):
            assert turn is TURN and step_index == 1
            return peer.receipt

        peer.tool = AgentMailDraftConversation(peer.ledger, config, settings.authorize_turn, read_receipt=prior)
        peer.receipt = asyncio.run(read_receipt(config))
        try:
            yield peer
        finally:
            server.shutdown()
            thread.join(2)


async def read_receipt(config):
    reader = AgentMailReadAdapter(config)
    call = ConversationActionCall("read", "read_email_message", {"message_id": SOURCE})
    plan = await reader.conversation_read_planner().prepare(TURN, call)
    request = ToolRequest("thread", "operation", "checkpoint", plan.tool_name, plan.arguments, plan.expected_proof)
    observation = await reader.observe(request=request, dispatch=await reader.execute(request=request))
    return ConversationActionReceipt(call, {
        "contract": "EvaConversationActionReceipt/v1", "durable": True, "status": observation.disposition,
        **plan.receipt_output, "message": observation.evidence["observation"],
        "proof": {"expected": plan.expected_proof, "observed": observation.observed,
                  "evidence": observation.evidence},
    })


def prepare(mail, args=ARGS, turn=TURN, step=2):
    call = ConversationActionCall("draft", DRAFT_ACTION, args)
    receipt = mail.tool.execute(turn, call, step_index=step)
    assert receipt.output["status"] == "draft_ready" and not receipt.output["sent"]
    return UUID(receipt.output["review_path"].split("review-")[1])


def test_reply_has_one_explicit_recipient_and_visible_literal_attachment(mail, monkeypatch):
    validate_schema_value(ARGS, DRAFT_DESCRIPTOR.input_schema, "draft")
    key = prepare(mail)
    assert "Brontekst" not in mail.ledger.row["body_text"]
    app = FastAPI()
    dashboard_agentmail.install_dashboard_agentmail(
        app, access=SimpleNamespace(require_local_work=lambda request: None),
        runtime=SimpleNamespace(_dashboard_principal_binding_id="binding"))
    monkeypatch.setattr(dashboard_agentmail, "_current_owner_review", lambda runtime: mail.review)

    with TestClient(app) as client:
        def review(operation, code=200, **args):
            response = client.post("/internal/v1/dashboard/work/mail_review",
                headers={"origin": "http://testserver", "sec-fetch-site": "same-origin"},
                json={"operation": operation, "draft_id": str(key), **args})
            assert response.status_code == code
            return response.json()

        preview = review("status")
        assert preview["subject"] == "Origineel" and preview["reply"]["sender"] == SENDER
        assert preview["attachments"] == [{**FILES[0], "size": len(FILES[0]["text"].encode()),
                                           "content_type": "text/markdown"}]
        review("select", 422, recipient="other@example.test")
        selected = review("select", recipient=SENDER)
        review("approve", 422, review_id=selected["review_id"], cc=["other@example.test"])
        assert mail.posts == []
        assert review("approve", review_id=selected["review_id"])["state"] == "accepted"
        assert review("approve", review_id=selected["review_id"])["state"] == "accepted"
    (path, token, body), = mail.posts
    assert path == f"/v0/inboxes/{INBOX}/messages/%3Csource@example.test%3E/reply" and token == str(key)
    assert mail.reads == [path.removesuffix("/reply")] * 2
    attachment, = body.pop("attachments")
    assert attachment["filename"] == "lijst.md" and b64decode(attachment["content"]).decode() == FILES[0]["text"]
    assert body == {"to": [SENDER], "reply_all": False, "text": "Reactie"}


@pytest.mark.parametrize("change", ["wrong_inbox", "digest", "missing", "not_read", "unverified", "id", "cc", "path"])
def test_failed_or_unbound_read_and_model_selected_fields_never_create_a_draft(mail, change):
    args = ARGS.copy()
    if change == "wrong_inbox":
        mail.receipt.output["proof"]["expected"]["inbox_id_sha256"] = "0" * 64
    elif change == "digest":
        mail.receipt.output["proof"]["evidence"]["observation_sha256"] = "0" * 64
    elif change == "missing":
        mail.receipt = None
    elif change == "not_read":
        mail.receipt = replace(mail.receipt, call=ConversationActionCall("list", "list_email_messages", {"limit": 1}))
    elif change == "unverified":
        mail.receipt.output["status"] = "failed"
    elif change == "id":
        args["reply_to_message_id"] = SOURCE
    elif change == "cc":
        args["cc"] = [SENDER]
    elif change == "path":
        args["attachments"] = [{"filename": "../x.txt", "text": "x"}]
    with pytest.raises(ConversationConflict):
        prepare(mail, args)
    assert not mail.posts and mail.ledger.row is None


@pytest.mark.parametrize("change", ["source", "message", "sender", "revoked", "thread", "bad_receipt"])
def test_refuse_source_or_authority_changes_and_never_repeat_uncertain_submission(mail, change):
    key = prepare(mail)
    review = UUID(mail.review.select_recipient(key, SENDER)["review_id"])
    if change == "thread":
        mail.response.update(thread_id="another")
    elif change == "bad_receipt":
        mail.response.clear()
    elif change != "revoked":
        mail.source[{"sender": "from", "message": "message_id", "source": "text"}[change]] = "changed"
    for _ in range(2):
        result = mail.review.approve(key, review, still_authorized=lambda: change != "revoked")
        expected = "uncertain" if change in {"thread", "bad_receipt"} else (
            "unavailable" if change == "revoked" else "source_unverified")
        assert result["state"] == expected
        assert len(mail.posts) == int(expected == "uncertain")


@pytest.mark.parametrize("request_text", [
    "Mail het verslag.", "Mail het verslag zonder bijlage.",
    "Lees de bijlage en mail mij je reactie.", "Mail alleen een samenvatting van de bijlage.",
    'Mail de woorden "stuur een tekstbestand".', "Stuur het verslag niet als bijlage.",
])
def test_no_implicit_attachment(mail, request_text):
    with pytest.raises(ConversationConflict):
        prepare(mail, dict(ARGS, request_quote=request_text, reply_to_read_message=False),
                replace(TURN, text=request_text), step=0)
    assert mail.ledger.row is None


@pytest.mark.parametrize(("detail", "expected"), [
    ("Recipient blocked (suppressed by AgentMail: private details)", "recipient_suppressed"),
    ("Other rejection", "rejected"),
])
def test_definitive_provider_denial_stops_draft_without_private_error(mail, detail, expected):
    key = prepare(mail)
    review = UUID(mail.review.select_recipient(key, SENDER)["review_id"])
    mail.status = 403
    mail.response = {"name": "MessageRejectedError", "code": "message_rejected", "message": detail}
    assert mail.review.approve(key, review) == {"state": expected, "draft_id": str(key)}
    assert mail.review.approve(key, review)["state"] == "cancelled"
    assert len(mail.posts) == 1


def test_original_draft_prefix_stays_literal_and_mixed_replay_is_rejected(mail):
    key = prepare(mail)
    body = mail.ledger.row["body_text"]
    mail.ledger.row = None
    plain = {"text": body, "subject": "Onderwerp", "request_quote": REQUEST}
    legacy = prepare(mail, plain, step=0)
    assert key != legacy
    assert mail.review.status(legacy)["text"] == body and not mail.review.status(legacy)["reply"]
    with pytest.raises(ConversationConflict):
        prepare(mail)
    selected = mail.review.select_recipient(legacy, "chosen@example.test")
    assert mail.review.approve(legacy, UUID(selected["review_id"]))["state"] == "accepted"
    assert mail.posts[0][2] == {"subject": "Onderwerp", "text": body, "to": ["chosen@example.test"]}


def test_standalone_attachment_and_no_silent_change_during_review(mail):
    text = "Mail mij het overzicht met een bijlage."
    key = prepare(mail, dict(ARGS, request_quote=text, reply_to_read_message=False),
                  replace(TURN, text=text), step=0)
    assert mail.review.status(key)["reply"] is None
    review = UUID(mail.review.select_recipient(key, SENDER)["review_id"])
    old = mail.ledger.row["body_text"]
    mail.ledger.row["body_text"] = old.replace("lijst.md", "ander.md")
    with pytest.raises(ValueError):
        mail.review.approve(key, review)
    assert not mail.posts
    mail.ledger.row["body_text"] = old
    assert mail.review.approve(key, review)["state"] == "accepted"
    path, token, body = mail.posts[0]
    assert path.endswith("/messages/send") and token == str(key)
    assert body["to"] == [SENDER] and body["attachments"][0]["filename"] == "lijst.md"


@pytest.mark.parametrize("sender", ["two@example.test, another@example.test", INBOX, "nobody"])
def test_unusable_source_sender_is_not_a_reply_destination(mail, sender):
    mail.source["from"] = sender
    mail.receipt = asyncio.run(read_receipt(mail.review.config))
    with pytest.raises(ConversationConflict):
        prepare(mail)
    assert not mail.posts and mail.ledger.row is None

@pytest.mark.parametrize("operation", ["latest", "status", "select", "approve", "cancel", "privacy"])
def test_guest_protects_mail_and_permits_blind_cancellation(mail, monkeypatch, operation):
    from eva.bootstrap import private_followup

    key = prepare(mail)
    selected = mail.review.select_recipient(key, SENDER)
    calls = []
    app = FastAPI()
    dashboard_agentmail.install_dashboard_agentmail(
        app, access=SimpleNamespace(require_local_work=lambda request: None),
        runtime=SimpleNamespace(_dashboard_principal_binding_id="binding"))
    monkeypatch.setattr(private_followup, "guest_present", lambda: True)
    monkeypatch.setattr(dashboard_agentmail, "_current_owner_review", lambda runtime: calls.append(1) or mail.review)
    monkeypatch.setattr(mail.ledger, "cancel", lambda draft, review: calls.append((draft, review)), raising=False)
    payload = {"operation": operation}
    if operation != "latest":
        payload["draft_id"] = str(key)
    if operation == "select":
        payload["recipient"] = SENDER
    if operation in {"approve", "cancel"}:
        payload["review_id"] = selected["review_id"]
    with TestClient(app) as client:
        reply = client.post("/internal/v1/dashboard/work/mail_review",
            headers={"origin": "http://testserver", "sec-fetch-site": "same-origin"}, json=payload)
    assert not mail.posts and reply.headers["cache-control"] == "no-store"
    if operation == "cancel":
        assert calls == [1, (key, UUID(selected["review_id"]))]
        assert reply.status_code == 200 and reply.json() == {"state": "unavailable"}
    else:
        assert reply.status_code == 403 and not calls
    assert SENDER not in reply.text and "Origineel" not in reply.text


@pytest.mark.parametrize("stage", ["preview", "source", "submit"])
def test_guest_transition_while_reviewing_mail(mail, monkeypatch, stage):
    from eva.bootstrap import private_followup

    key = prepare(mail)
    selected = mail.review.select_recipient(key, SENDER)
    app = FastAPI()
    dashboard_agentmail.install_dashboard_agentmail(
        app, access=SimpleNamespace(require_local_work=lambda request: None),
        runtime=SimpleNamespace(_dashboard_principal_binding_id="binding"))
    calls = []
    monkeypatch.setattr(dashboard_agentmail, "_current_owner_review", lambda runtime: calls.append(1) or mail.review)
    monkeypatch.setattr(private_followup, "guest_present", lambda: bool(
        calls if stage == "preview" else len(mail.reads) > 1 if stage == "source" else mail.posts))
    data = {"operation": "status", "draft_id": str(key)}
    if stage != "preview":
        data.update(operation="approve", review_id=selected["review_id"])
    with TestClient(app) as client:
        reply = client.post("/internal/v1/dashboard/work/mail_review",
            headers={"origin": "http://testserver", "sec-fetch-site": "same-origin"}, json=data)
    assert reply.status_code == 403 and "Origineel" not in reply.text and "new-1" not in reply.text
    assert len(mail.posts) == (1 if stage == "submit" else 0)
    assert mail.ledger.row["state"] == ("accepted" if stage == "submit" else "draft")


def test_mail_expired_while_claiming_never_reaches_provider(mail):
    key = prepare(mail)
    selected = mail.review.select_recipient(key, SENDER)
    mail.ledger.row["expires_at"] = datetime.now(timezone.utc) - timedelta(seconds=1)
    assert mail.review.approve(key, UUID(selected["review_id"])) == {"state": "unavailable"}
    assert not mail.posts and mail.ledger.row["review_id"] is None


@pytest.mark.parametrize("text", [
    "Lees wat er in de bijlage staat en mail mij je conclusie.",
    "De offerte is bijgevoegd. Mail mij de samenvatting.",
    "Lees de mail met een bijlage en mail mij je conclusie.",
    "Mail mij wat er in het bestand staat.",
    "Mail mij de inhoud van de mail met een bijlage.",
    "Mail mij de samenvatting. De afzender schreef: ‘stuur een tekstbestand’.",
    "Mail mij de tekst 'stuur een bijlage'.",
    "Mail mij je conclusie over de offerte die je als bijlage kreeg.",
    "Mail mij je conclusie over de offerte die je kreeg als bijlage.",
    "Mail mij je conclusie. De afzender schreef:\nstuur een bijlage.",
    "Read the email with an attachment and send me your summary.",
    "Mail me the summary of the message with an attachment.",
])
def test_incoming_file_does_not_authorize_an_outgoing_file(mail, text):
    with pytest.raises(ConversationConflict):
        prepare(mail, dict(ARGS, request_quote=text, reply_to_read_message=False),
                replace(TURN, text=text), step=0)
    assert mail.ledger.row is None and not mail.posts


@pytest.mark.parametrize("text", [
    "Mail mij het overzicht met een bijlage.",
    "Stuur het overzicht als tekstbestand.",
    "Voeg ook een bijlage toe aan de mail.",
    "Mail mij het overzicht in een tekstbestand.",
    "Send me the list as an attachment.",
    "Attach a text file to my email.",
    "Stuur mij een tekstbestand.",
    "Kun je mij het verslag als bijlage sturen?",
    "Mail mij de notities van de collega's als bijlage.",
])
def test_explicit_outgoing_file_stays_a_reviewable_draft(mail, text):
    key = prepare(mail, dict(ARGS, request_quote=text, reply_to_read_message=False),
                  replace(TURN, text=text), step=0)
    assert mail.review.status(key)["attachments"][0]["text"] == FILES[0]["text"]
    assert not mail.posts
