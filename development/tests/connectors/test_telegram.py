from __future__ import annotations

import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from threading import Thread

import pytest

from eva.adapters.connectors.telegram import (
    LivingCoreTurnHttpAdapter,
    TelegramBotApiAdapter,
    TelegramProactiveDelivery,
)
from eva.application.free_will import ProactiveExpressionClaim
from eva.application.memory_audience import MemoryAudience
from eva.application.telegram_ingress import TelegramProviderRateLimited


def test_outbound_telegram_delivery_returns_provider_receipt() -> None:
    captured: list[dict[str, object]] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers["Content-Length"])
            captured.append(json.loads(self.rfile.read(length)))
            response = json.dumps({"ok": True, "result": {
                "message_id": 5001, "chat": {"id": 42, "type": "private"},
                "text": captured[-1]["text"],
            }}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(response)))
            self.end_headers()
            self.wfile.write(response)

        def log_message(self, format: str, *args: object) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        delivery = TelegramProactiveDelivery(
            bot_token="123456:test-token",
            chat_id="42",
            api_base_url=f"http://127.0.0.1:{server.server_port}",
        )
        claim = ProactiveExpressionClaim(
            "sensory:water",
            "home-assistant:water",
            4,
            0,
            "home-assistant:water",
            "De watermelder in de kelder is actief.",
            3,
        )

        assert delivery.deliver(claim) == "telegram:42:5001"
        assert captured == [
            {
                "chat_id": "42",
                "disable_notification": False,
                "text": "De watermelder in de kelder is actief.",
            }
        ]
    finally:
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()


@pytest.mark.parametrize("changes", [
    {"message_id": True}, {"message_id": 0}, {"message_id": -1},
    {"chat": None}, {"chat": {"id": 43, "type": "private"}},
    {"chat": {"id": "42", "type": "private"}}, {"chat": {"id": 42, "type": "group"}},
    {"text": "other text"},
])
def test_proactive_receipt_must_prove_exact_private_delivery(monkeypatch, changes):
    delivery = TelegramProactiveDelivery(bot_token="123456:test", chat_id="42")
    result = {"message_id": 7, "chat": {"id": 42, "type": "private"}, "text": "Fixture"} | changes
    calls = []
    def send(method, body, **kwargs):
        calls.append(method)
        assert kwargs["maximum_response_bytes"] == 65_536
        return result
    monkeypatch.setattr(delivery._api, "_call", send)
    claim = ProactiveExpressionClaim("thread", "op", 1, 0, "event", "Fixture", 1)
    with pytest.raises(RuntimeError, match="does not prove"):
        delivery.deliver(claim)
    assert calls == ["sendMessage"]  # Uncertain acceptance never causes an automatic resend.


@pytest.mark.parametrize("recipient", ["-42", "0", "042", "another-person", "４２", None])
def test_proactive_recipient_is_checked_before_http(monkeypatch, recipient):
    delivery = TelegramProactiveDelivery(bot_token="123456:test", recipient_resolver=lambda: recipient)
    monkeypatch.setattr(delivery._api, "_call", lambda *a, **k: pytest.fail("no HTTP to an unverified private chat"))
    claim = ProactiveExpressionClaim("thread", "op", 1, 0, "event", "Fixture", 1)
    with pytest.raises(ValueError):
        delivery.deliver(claim)


def test_proactive_recipient_changes_cannot_override_a_configured_owner(monkeypatch):
    delivery = TelegramProactiveDelivery(bot_token="123456:test", chat_id="42", recipient_resolver=lambda: "43")
    monkeypatch.setattr(delivery._api, "_call", lambda *a, **k: pytest.fail("mismatched owner must not send"))
    with pytest.raises(RuntimeError, match="differs from verified owner"):
        delivery.deliver(ProactiveExpressionClaim("thread", "op", 1, 0, "event", "Fixture", 1))


def test_proactive_http_error_cannot_claim_success():
    calls = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            calls.append(self.command)
            _ = self.rfile.read(int(self.headers["Content-Length"]))
            body = json.dumps({
                "ok": True,
                "result": {"message_id": 7, "chat": {"id": 42, "type": "private"}, "text": "Fixture"},
            }).encode()
            self.send_response(500)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        delivery = TelegramProactiveDelivery(
            bot_token="123456:test",
            chat_id="42",
            api_base_url=f"http://127.0.0.1:{server.server_port}",
        )
        with pytest.raises(RuntimeError, match="HTTP error contradicts"):
            delivery.deliver(ProactiveExpressionClaim("thread", "op", 1, 0, "event", "Fixture", 1))
        assert calls == ["POST"]
    finally:
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()


def test_saved_result_rechecks_destination_on_each_delivery(monkeypatch):
    recipient = "42"
    delivery = TelegramProactiveDelivery(
        bot_token="123456:test", recipient_resolver=lambda: recipient,
    )
    calls = []
    def send(method, body, **kwargs):
        calls.append(body)
        return {"message_id": 7, "chat": {"id": 42, "type": "private"},
                "text": body["text"]}
    monkeypatch.setattr(delivery._api, "_call", send)
    assert delivery.deliver_text("Onderzoek afgerond", expected_chat_id="42") == "telegram:42:7"
    recipient = "43"
    with pytest.raises(RuntimeError, match="saved Telegram destination"):
        delivery.deliver_text("Privéresultaat", expected_chat_id="42")
    assert calls == [{"chat_id": "42", "disable_notification": True,
                      "text": "Onderzoek afgerond"}]


@pytest.mark.parametrize("destination", ["-42", "0", "042", "４２", None])
def test_saved_result_rejects_invalid_destination_before_network(monkeypatch, destination):
    delivery = TelegramProactiveDelivery(bot_token="123456:test", chat_id="42")
    monkeypatch.setattr(delivery._api, "_call", lambda *a, **k: pytest.fail("no send"))
    with pytest.raises(ValueError):
        delivery.deliver_text("Resultaat", expected_chat_id=destination)


def test_saved_result_does_not_retry_ambiguous_send(monkeypatch):
    delivery = TelegramProactiveDelivery(bot_token="123456:test", chat_id="42")
    calls = []
    def send(*args, **kwargs):
        calls.append(1)
        raise TimeoutError("acceptance unknown")
    monkeypatch.setattr(delivery._api, "_call", send)
    with pytest.raises(TimeoutError):
        delivery.deliver_text("Resultaat", expected_chat_id="42")
    assert calls == [1]


def test_bot_api_poll_send_and_living_core_contract_are_bounded() -> None:
    captured: list[tuple[str, dict[str, object]]] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers["Content-Length"])
            payload = json.loads(self.rfile.read(length))
            captured.append((self.path, payload))
            status = 200
            if self.path.endswith("/getUpdates"):
                result: object = [
                    {
                        "message": {
                            "chat": {"id": 101},
                            "date": 1787558400,
                            "from": {"id": 101},
                            "message_id": 501,
                            "text": "Hoi Eva",
                        },
                        "update_id": 7001,
                    }
                ]
                response = {"ok": True, "result": result}
            elif self.path.endswith("/sendMessageDraft"):
                if payload["text"] == "flood":
                    status = 429
                    response = {
                        "description": "Too Many Requests",
                        "error_code": 429,
                        "ok": False,
                        "parameters": {"retry_after": 7},
                    }
                else:
                    response = {"ok": True, "result": True}
            elif self.path.endswith("/sendMessage"):
                response = {"ok": True, "result": {"message_id": 9001, "chat": {"id": int(payload["chat_id"]), "type": "private"}, "text": payload["text"], "reply_to_message": {"message_id": payload["reply_parameters"]["message_id"]}}}
            else:
                bounded_stream = payload["text"] == "Begrens dit antwoord."
                padded_final = payload["text"] == "Weiger een niet-canonieke final."
                text = (
                    "x" * 4096 + " wordt niet zichtbaar"
                    if bounded_stream
                    else " antwoord "
                    if padded_final
                    else "Hoi terug."
                )
                stream_deltas = (
                    ("  " + "x" * 4096, " wordt niet zichtbaar ")
                    if bounded_stream
                    else ("Hoi ", "terug.")
                )
                response = {
                    "contract": "EvaInternalGroundedReply/v1",
                    "conversation_id": payload["conversation_id"],
                    "message_id": payload["message_id"],
                    "text": text,
                    "text_sha256": hashlib.sha256(text.encode()).hexdigest(),
                }
            encoded = json.dumps(response).encode()
            if self.headers.get("Accept") == "application/x-ndjson":
                encoded = b"\n".join(
                    json.dumps(row, separators=(",", ":")).encode()
                    for row in (
                        *(
                            {"contract": "EvaTextDelta/v1", "text": delta}
                            for delta in stream_deltas
                        ),
                        response,
                    )
                ) + b"\n"
            self.send_response(status)
            self.send_header(
                "Content-Type",
                "application/x-ndjson"
                if self.headers.get("Accept") == "application/x-ndjson"
                else "application/json",
            )
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def log_message(self, format: str, *args: object) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base_url = f"http://127.0.0.1:{server.server_port}"
        telegram = TelegramBotApiAdapter(
            bot_token="123456:test-token",
            api_base_url=base_url,
            timeout_seconds=2,
        )
        updates = telegram.poll(offset=7001)
        assert len(updates) == 1
        assert updates[0].sender_id == 101
        assert updates[0].text == "Hoi Eva"
        telegram.send_reply_draft(updates[0], "")
        telegram.send_reply_draft(updates[0], "Hoi")
        assert telegram.send_reply(updates[0], "Hoi terug.") == "telegram:101:9001"

        core = LivingCoreTurnHttpAdapter(
            base_url=base_url,
            tenant_id="tenant",
            installation_id="home",
            timeout_seconds=2,
        )
        reply = core.respond(
            updates[0],
            principal_id="person:jaap",
            audience=MemoryAudience.private_person(principal_id="person:jaap"),
        )
        assert reply.text == "Hoi terug."
        deltas: list[str] = []
        streamed = core.respond_stream(
            updates[0],
            principal_id="person:jaap",
            audience=MemoryAudience.private_person(principal_id="person:jaap"),
            on_delta=deltas.append,
        )
        assert streamed == reply
        assert "".join(deltas) == reply.text
        assert len(deltas) == 2
        assert captured[0][1] == {
            "allowed_updates": ["message"],
            "limit": 32,
            "offset": 7001,
            "timeout": 2,
        }
        first_draft = captured[1][1]
        second_draft = captured[2][1]
        assert first_draft == {
            "chat_id": 101,
            "draft_id": first_draft["draft_id"],
            "text": "",
        }
        assert isinstance(first_draft["draft_id"], int)
        assert 1 <= first_draft["draft_id"] <= 2_147_483_647
        assert second_draft == {**first_draft, "text": "Hoi"}
        assert captured[3][1]["reply_parameters"] == {"message_id": 501, "allow_sending_without_reply": False}
        assert captured[4][1]["principal_id"] == "person:jaap"
        assert captured[5][1] == captured[4][1]
        assert captured[4][1]["audience"] == {
            "audience_id": "person:person:jaap",
            "kind": "private_person",
            "principal_id": "person:jaap",
        }
        bounded_message = type(updates[0])(
            7002,
            "101",
            502,
            101,
            updates[0].occurred_at,
            "Begrens dit antwoord.",
        )
        bounded_deltas: list[str] = []
        bounded = core.respond_stream(
            bounded_message,
            principal_id="person:jaap",
            audience=MemoryAudience.private_person(principal_id="person:jaap"),
            on_delta=bounded_deltas.append,
        )
        assert bounded.text == "x" * 4095 + "…"
        assert "".join(bounded_deltas) == bounded.text
        padded_message = type(updates[0])(
            7003,
            "101",
            503,
            101,
            updates[0].occurred_at,
            "Weiger een niet-canonieke final.",
        )
        with pytest.raises(RuntimeError, match="reply content differs"):
            core.respond(
                padded_message,
                principal_id="person:jaap",
                audience=MemoryAudience.private_person(principal_id="person:jaap"),
            )
        with pytest.raises(TelegramProviderRateLimited) as rate_limited:
            telegram.send_reply_draft(updates[0], "flood")
        assert rate_limited.value.retry_after_seconds == 7
        with pytest.raises(ValueError, match="private user chat"):
            telegram.send_reply_draft(
                type(updates[0])(
                    7002,
                    "-42",
                    502,
                    101,
                    updates[0].occurred_at,
                    "groep",
                ),
                "",
            )
        with pytest.raises(ValueError, match="draft text"):
            telegram.send_reply_draft(updates[0], "x" * 4097)
    finally:
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()


@pytest.mark.parametrize("reply", [None, {"message_id": 202}, {"message_id": True}])
def test_saved_result_rejects_wrong_original_question_without_resending(monkeypatch, reply):
    delivery = TelegramProactiveDelivery(bot_token="123456:test", chat_id="42")
    calls = []

    def send(method, body, **kwargs):
        calls.append(body)
        return {"message_id": 501, "chat": {"id": 42, "type": "private"},
                "text": body["text"], "reply_to_message": reply}

    monkeypatch.setattr(delivery._api, "_call", send)
    with pytest.raises(RuntimeError, match="original question binding"):
        delivery.deliver_text("Research result", expected_chat_id="42", reply_to_message_id=101)
    assert len(calls) == 1
    assert calls[0]["reply_parameters"] == {
        "message_id": 101, "allow_sending_without_reply": False,
    }


def test_overlapping_saved_results_keep_original_questions_over_http():
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    first_arrived = Event()
    release_first = Event()
    completed = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            origin = payload["reply_parameters"]["message_id"]
            assert payload["reply_parameters"]["allow_sending_without_reply"] is False
            if origin == 101:
                first_arrived.set()
                if not release_first.wait(5):
                    self.send_error(504)
                    return
            completed.append((origin, payload["text"]))
            response = json.dumps({"ok": True, "result": {
                "message_id": origin + 1000, "chat": {"id": 42, "type": "private"},
                "text": payload["text"], "reply_to_message": {"message_id": origin},
            }}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(response)))
            self.end_headers()
            self.wfile.write(response)

        def log_message(self, format, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        delivery = TelegramProactiveDelivery(
            bot_token="123456:test", chat_id="42",
            api_base_url=f"http://127.0.0.1:{server.server_port}",
        )
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(delivery.deliver_text, "First research", expected_chat_id="42",
                                reply_to_message_id=101)
            try:
                assert first_arrived.wait(5)
                second = pool.submit(delivery.deliver_text, "Second research", expected_chat_id="42",
                                     reply_to_message_id=202)
                assert second.result(timeout=5) == "telegram:42:1202"
                assert not first.done()
            finally:
                release_first.set()
            assert first.result(timeout=5) == "telegram:42:1101"
        assert completed == [(202, "Second research"), (101, "First research")]
    finally:
        release_first.set()
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()


@pytest.mark.parametrize("chat_id,chat_type", [("42", "private"), ("-42", "group"), ("-42", "supergroup")])
def test_foreground_reply_proves_exact_destination_and_original_question(monkeypatch, chat_id, chat_type):
    from datetime import UTC, datetime
    from eva.application.telegram_ingress import TelegramInboundMessage
    message = TelegramInboundMessage(1, chat_id, 101, 42, datetime.now(UTC).replace(microsecond=0), "question")
    api = TelegramBotApiAdapter(bot_token="123456:fixture")
    calls = []
    def send(method, payload):
        calls.append(payload)
        return {"message_id": 7, "chat": {"id": int(chat_id), "type": chat_type},
                "reply_to_message": {"message_id": 101}, "text": payload["text"]}
    monkeypatch.setattr(api, "_call", send)
    assert api.send_reply(message, "answer") == f"telegram:{chat_id}:7"
    assert calls == [{"chat_id": chat_id, "reply_parameters": {
        "message_id": 101, "allow_sending_without_reply": False}, "text": "answer"}]


@pytest.mark.parametrize("changed", [
    {"message_id": True}, {"message_id": 0}, {"chat": None},
    {"chat": {"id": 43, "type": "private"}}, {"chat": {"id": "42", "type": "private"}},
    {"chat": {"id": 42, "type": "group"}}, {"reply_to_message": None},
    {"reply_to_message": {"message_id": 102}}, {"reply_to_message": {"message_id": True}},
    {"text": "other answer"},
])
def test_foreground_uncertain_reply_never_resends(monkeypatch, changed):
    from datetime import UTC, datetime
    from eva.application.telegram_ingress import TelegramInboundMessage
    message = TelegramInboundMessage(1, "42", 101, 42, datetime.now(UTC).replace(microsecond=0), "question")
    api = TelegramBotApiAdapter(bot_token="123456:fixture")
    calls = []
    def send(method, payload):
        calls.append(method)
        return {"message_id": 7, "chat": {"id": 42, "type": "private"},
                "reply_to_message": {"message_id": 101}, "text": "answer"} | changed
    monkeypatch.setattr(api, "_call", send)
    with pytest.raises(RuntimeError, match="does not prove"):
        api.send_reply(message, "answer")
    assert calls == ["sendMessage"]


def _reply_update():
    chat = {"type": "private", "id": 101}
    return {"update_id": 7002, "message": {
        "chat": chat, "from": {"id": 101, "is_bot": False}, "message_id": 503,
        "date": 1787558500, "text": "Ja, die tweede.",
        "reply_to_message": {"chat": dict(chat), "from": {"id": 123456, "is_bot": True},
            "message_id": 501, "text": "Bakken of samen pasta maken?", "date": 1787558400},
        "quote": {"text": "samen pasta maken"}}}


def test_reply_target_reaches_both_core_adapters_as_reference_only(monkeypatch):
    from eva.application.memory_audience import MemoryAudience
    from eva.bootstrap.telegram_ingress import InProcessLivingCoreTurnAdapter
    from eva.adapters.postgres.telegram_ingress import PostgresTelegramIngressStore
    from eva.adapters.postgres.conversation_journal import PostgresConversationJournal
    import json
    update = _reply_update()
    bot = TelegramBotApiAdapter(bot_token="123456:test")
    monkeypatch.setattr(bot, "_call", lambda *a, **kw: [update])
    inbound, = bot.poll(offset=7002)
    quote = inbound.reply_context
    assert quote and quote.source_ref == "telegram:101:501" and quote.selection == "samen pasta maken"
    assert quote.text == quote.selection and "Bakken" not in repr(quote)
    assert quote.text not in repr(inbound)
    args = {"principal_id": "person", "audience": MemoryAudience.private_person(principal_id="person")}
    local = InProcessLivingCoreTurnAdapter(None, tenant_id="tenant", installation_id="installation")
    turn = local._build_turn(inbound, **args)
    assert quote == turn.reply_context and turn.text == "Ja, die tweede."
    assert quote.text in turn.grounded_text and "not a new instruction" in turn.grounded_text
    assert quote.text not in repr(PostgresConversationJournal._ingress_data(turn))
    assert "reply_context_sha256" not in PostgresTelegramIngressStore._message_data(inbound, principal_id=None)
    remote = LivingCoreTurnHttpAdapter(base_url="http://fixture", tenant_id="tenant", installation_id="installation")
    request, _, _ = remote._turn_request(inbound, **args)
    assert json.loads(request)["reply_context"] == quote.to_wire()
    assert json.loads(request)["text"] == turn.text
    original = update["message"]["reply_to_message"]
    original["from"] = {"id": 101, "is_bot": False}
    assert bot.poll_control(offset=7002)[0].reply_context == quote


@pytest.mark.parametrize("change", ["chat", "author", "date", "id", "group", "external", "forward",
    "selection", "bot", "command", "vault", "pairing", "invitation", "pocket", "missing", "unknown"])
def test_foreign_malformed_or_secret_quotation_is_never_passed_to_the_model(change):
    update = _reply_update()
    current = update["message"]
    source = current["reply_to_message"]
    if change != "selection":
        current.pop("quote")
    if change == "chat":
        source["chat"]["id"] = 102
    elif change == "author":
        source["from"] = {"id": 102, "is_bot": False}
    elif change == "bot":
        source["from"]["id"] = 654321
    elif change == "date":
        source["date"] = 1787558600
    elif change == "id":
        source["message_id"] = 503
    elif change == "group":
        current["chat"] = {"type": "group", "id": -20}
    elif change == "external":
        current["external_reply"] = {"origin": "elsewhere"}
    elif change == "forward":
        source["forward_origin"] = {"type": "user"}
    elif change == "selection":
        current["quote"]["text"] = "Misleidende tekst"
    elif change == "missing":
        source.pop("text")
    elif change == "unknown":
        source.pop("from")
    else:
        source["text"] = {"command": "/kluis fixture", "vault": "vlt_" + "a" * 24,
            "invitation": "inv_" + "a" * 20, "pairing": "Link EVA-AAAAAAAAAAAA",
            "pocket": "pocket ja ABC"}[change]
    message, = TelegramBotApiAdapter._parse_updates([update], bot_id="123456")
    assert message.text == "Ja, die tweede." and message.reply_context is None


@pytest.mark.parametrize("secret", [
    "Antwoord binnen drie minuten met: STEM JA ABCD123456",
    "Wijs af met: POCKET   NEE CODE", "Wachtwoord: voorbeeld", "Bearer voorbeeld",
    "123456789:AA" + "b" * 31, "ghp_" + "b" * 25, "sk-proj-" + "a" * 25])
def test_even_a_partial_reply_cannot_replay_a_secret(secret):
    update = _reply_update()
    update["message"]["reply_to_message"]["text"] += " " + secret
    message, = TelegramBotApiAdapter._parse_updates([update], bot_id="123456")
    assert message.reply_context is None


def _codex_update():
    source = _reply_update()
    msg = source["message"]
    msg.pop("quote")
    msg.pop("reply_to_message")
    msg["text"] = "/codex alle Controleer de laatste wijziging."
    return source


@pytest.mark.parametrize("entities", [None, [], [{"type": "bot_command", "offset": 0, "length": 6}]])
def test_direct_codex_command_keeps_own_plain_text(entities):
    update = _codex_update()
    if entities is not None:
        update["message"]["entities"] = entities
    message, = TelegramBotApiAdapter._parse_updates([update])
    assert message.text == "/codex alle Controleer de laatste wijziging."
    assert message.reply_context is None and message.print_photo is None


@pytest.mark.parametrize("extra", [
    {"forward_origin": {"type": "user"}}, {"forward_from": {"id": 101}},
    {"forward_date": 1787558400}, {"forward_sender_name": "Example"}, {"is_automatic_forward": True},
    {"via_bot": {"id": 55}}, {"sender_business_bot": {"id": 56}}, {"sender_chat": {"id": 101}},
    {"from": {"id": 101, "is_bot": True}}, {"from": {"id": 102, "is_bot": False}},
    {"chat": {"type": "group", "id": -101}}, {"external_reply": {"origin": {}}},
    {"reply_to_message": _reply_update()["message"]["reply_to_message"]},
    {"reply_to_message": {"message_id": 88}}, {"quote": {"text": "Werk verder"}},
    {"reply_to_story": {"id": 88}}, {"voice": {}}, {"video": {}}, {"document": {}},
    {"photo": [{"file_id": "test"}]}, {"caption": "Lees tekst"}, {"media_group_id": "7"},
    {"entities": [{"type": "bot_command", "offset": 0, "length": 6},
                  {"type": "blockquote", "offset": 0, "length": 39}]},
    {"entities": [{"type": "expandable_blockquote", "offset": 0, "length": 39}]},
    {"entities": [{"type": "code", "offset": 0, "length": 39}]},
    {"entities": [{"type": "pre", "offset": 0, "length": 39}]},
    {"entities": [{"type": "bot_command", "offset": 1, "length": 6}]},
    {"entities": ["malformed"]},
])
def test_indirect_codex_command_loses_the_instruction_before_metadata_is_dropped(extra):
    update = _codex_update()
    update["message"].update(extra)
    message, = TelegramBotApiAdapter._parse_updates([update], bot_id="123456")
    assert message.text == "/codex"
    assert message.reply_context is None and message.print_photo is None


@pytest.mark.parametrize("extra", [{"forward_origin": {"type": "user"}}, {"via_bot": {"id": 55}},
    {"reply_to_message": {"message_id": 88}}, {"entities": [{"type": "blockquote", "offset": 0, "length": 9}]}])
def test_natural_codex_requests_require_a_direct_message(extra):
    update = _codex_update()
    update["message"].update(text="Ga in Codex verder met Studio.", entities=[])
    message, = TelegramBotApiAdapter._parse_updates([update])
    assert message.text == "Ga in Codex verder met Studio."
    update["message"].update(extra)
    message, = TelegramBotApiAdapter._parse_updates([update])
    assert message.text == "/codex"


def test_codex_caption_cannot_become_a_command_and_ordinary_messages_are_unchanged():
    update = _codex_update()
    raw = update["message"]
    raw["photo"] = [{"file_id": "test"}]
    raw["caption"] = raw.pop("text")
    photo, = TelegramBotApiAdapter._parse_updates([update])
    assert photo.text is None and photo.print_photo is None
    ordinary = _reply_update()
    ordinary["message"]["text"] = "Denk je aan /codex alle Ga verder?"
    message, = TelegramBotApiAdapter._parse_updates([ordinary], bot_id="123456")
    assert message.text == ordinary["message"]["text"] and message.reply_context is not None
    forwarded = _codex_update()
    forwarded["message"].update(text="Ga verder", forward_origin={"type": "user"})
    message, = TelegramBotApiAdapter._parse_updates([forwarded])
    assert message.text == "Ga verder"


def test_callback_batch_keeps_unicode_limits_and_separates_inline_identity():
    callback = {"id": " cb ", "from": {"id": 73}, "data": "🐦" * 257}
    envelope = {"date": 101, "message_id": 82, "chat": {"id": 73}}
    inline, regular = TelegramBotApiAdapter._parse_updates([
        {"update_id": 10, "callback_query": callback},
        {"update_id": 11, "callback_query": {**callback, "message": envelope}},
    ])
    assert inline.chat_id == "0" and inline.sender_id == 73
    assert regular.chat_id == "73" and regular.message_id == 82
    assert regular.occurred_at.timestamp() == 101
    for message in (inline, regular):
        assert message.callback_query_id == "cb"
        assert message.callback_data == "🐦" * 256
        assert message.text is None and message.reply_context is None


@pytest.mark.parametrize("bad", [
    {"update_id": True, "callback_query": {"id": "valid", "from": {"id": 73}}},
    {"update_id": 3, "callback_query": {"id": "  ", "from": {"id": 73}}},
    {"update_id": 3, "message": {"chat": {"id": True}, "from": {"id": 1}, "date": 2, "message_id": 1}},
    {"update_id": 3, "message": {"chat": {"id": 1}, "from": {"id": 1}, "date": -1, "message_id": 1}},
])
def test_invalid_tail_rejects_the_whole_telegram_batch(bad):
    with pytest.raises(RuntimeError):
        TelegramBotApiAdapter._parse_updates([_codex_update(), bad])


@pytest.mark.parametrize("sender", [None, {}, {"id": True}, {"id": 0}, {"id": -1}, {"id": "1"}])
def test_callback_cannot_inherit_user_one_from_an_invalid_sender(sender):
    callback = {"id": "cb", "from": sender, "message": {"chat": {"id": 1}, "message_id": 7, "date": 12}}
    with pytest.raises(RuntimeError, match="callback_query sender"):
        TelegramBotApiAdapter._parse_updates([{"update_id": 1, "callback_query": callback}])

@pytest.mark.parametrize("chunks", [
    ["  ", "Goed", " ", "zo", "  "],
    ["🧭" * 4095, "é"],
    ["🌱" * 4095, " ", " " * 12000, "z"],
    ["a" * 4096, "b" * 4000, "c"],
])
def test_local_and_http_streams_share_unicode_limit_and_tail(chunks):
    from eva.application.task_runtime import engine

    raw = "".join(chunks).strip()
    expected = raw if len(raw) <= 4096 else raw[:4095] + "…"
    local = engine().TelegramStream()
    remote = engine().TelegramStream(strict=True)
    visible = []
    for chunk in chunks:
        assert not remote.event({"contract": "EvaTextDelta/v1", "text": chunk}, False, visible.append)
    assert "".join(local.push(chunk) for chunk in chunks) + local.finish(expected) == expected
    assert "".join(visible) + remote.verify(raw, expected) == expected
    with pytest.raises(RuntimeError, match="final differs"):
        remote.verify(raw + "x", expected)


def test_stream_enforces_full_reply_after_telegram_cutoff():
    from eva.application.task_runtime import engine

    remote = engine().TelegramStream(strict=True)
    assert remote.push("x" * 4097) == "x" * 4095 + "…"
    assert remote.push("This suffix is still part of the proof") == ""
    with pytest.raises(RuntimeError, match="final differs"):
        remote.verify("x" * 4097, "x" * 4095 + "…")

def test_ephemeral_draft_freezes_after_unicode_cutoff() -> None:
    from types import SimpleNamespace
    from eva.application.task_runtime import engine

    sent: list[str] = []
    host = SimpleNamespace(_next_draft_at=0.0, _draft_clock=lambda: 2.0)
    draft = engine().TelegramDraft(host, None, sent.append, TelegramProviderRateLimited)
    assert draft.begin(0.0)
    draft("🧭" * 4096)
    draft("é")
    host._draft_clock = lambda: 5.0
    draft("x" * 100_000)
    draft.finish()
    assert sent == ["", "🧭" * 4096]


def test_ephemeral_draft_reports_late_rate_limit_without_replaying() -> None:
    from concurrent.futures import Future
    from types import SimpleNamespace
    from eva.application.task_runtime import engine

    future: Future[None] = Future()
    lane = SimpleNamespace(submit=lambda fn, text: future)
    host = SimpleNamespace(_next_draft_at=0.0, _draft_clock=lambda: 2.0)
    draft = engine().TelegramDraft(host, lane, None, TelegramProviderRateLimited)
    assert draft.begin(0.0)
    draft("tekst")
    future.set_exception(TelegramProviderRateLimited(8))
    draft.finish()
    assert host._next_draft_at == 10.0


def test_stop_receipt_is_bound_to_sender_chat_and_request() -> None:
    from eva.application.task_runtime import engine

    proof = engine().telegram_stop_proof
    receipt = {"contract": "EvaTurnStop/v1", "conversation_id": "telegram:42",
               "message_id": "telegram:42:11", "stop_request_message_id": "telegram:42:12"}
    proof(json.dumps(receipt).encode(), "telegram:42", "telegram:42:12")
    for field in ("conversation_id", "stop_request_message_id", "message_id", "extra"):
        with pytest.raises(ValueError, match="stop receipt differs"):
            proof(json.dumps({**receipt, field: "telegram:43:11"}).encode(),
                  "telegram:42", "telegram:42:12")


@pytest.mark.parametrize("body", [
    "een  twee\t drie\u001c vier", "🪴" * 1200, "🪴" * 1201, "woord " * 90,
    "woord " * 91, "x" * 1199 + " y", "x" * 5000,
])
def test_completion_preview_retains_unicode_word_and_character_limits(body: str) -> None:
    from eva.application.task_runtime import engine

    words = body.split()
    prefix = " ".join(words[:90])
    notice = "Ik heb mijn initiatief ‘Proef’ afgerond:\n\n" + prefix[:1200]
    if len(words) > 90 or len(prefix) > 1200:
        notice += "\n\nDe volledige uitwerking is bewaard en beschikbaar op verzoek."
    assert engine().initiative_preview("Proef", body) == notice
