"""Lookahead for the active turn must respect an explicit reply target."""
from dataclasses import replace
from types import SimpleNamespace

import pytest

from eva.application.conversation import ConversationReplyContext
from eva.application.memory_audience import MemoryAudience
from eva.application.telegram_ingress import TelegramIngressWorker, TelegramPrincipalBinding, TelegramPrincipalBindings
from tests.application.test_telegram_ingress import _message


@pytest.mark.parametrize("target,expected", [(101, []), (102, [102]), (None, [102])])
def test_stop_while_the_owner_is_asking_something_else(target, expected):
    current = _message(2, 101, "Wat is het weer?")
    stop = _message(3, 101, "Stop deze opdracht.")
    if target:
        quote = ConversationReplyContext(f"telegram:101:{target}", "Oud bericht", "2026-08-24T11:00:00Z")
        stop = replace(stop, reply_context=quote)
    stopped = []
    worker = TelegramIngressWorker(
        SimpleNamespace(poll=lambda **kw: (stop,)),
        SimpleNamespace(stop_pending=lambda message, **kw: stopped.append(message.message_id)),
        SimpleNamespace(next_offset=lambda: 2),
        TelegramPrincipalBindings((TelegramPrincipalBinding(101, "owner", ("101",)),)))
    worker._active_reply = current, "owner", MemoryAudience.private_person(principal_id="owner")
    worker._poll_pending_stop()
    worker._poll_pending_stop()
    assert stopped == expected


@pytest.mark.parametrize("redaction", ["secret", "attachment", "forward", "external"])
def test_hidden_quote_is_never_an_unqualified_stop(redaction):
    from eva.adapters.connectors.telegram import TelegramBotApiAdapter
    from eva.application.telegram_ingress import TelegramIngressJob
    from tests.connectors.test_telegram import _reply_update
    update = _reply_update()
    incoming = update["message"]
    incoming.pop("quote")
    incoming["text"] = "/stop"
    target = incoming["reply_to_message"]
    if redaction == "secret":
        target["text"] = "wachtwoord: privé"
    elif redaction == "attachment":
        target.pop("text")
        target["document"] = {}
    elif redaction == "forward":
        target["forward_date"] = target["date"]
    else:
        incoming["external_reply"] = incoming.pop("reply_to_message")
    message, = TelegramBotApiAdapter._parse_updates([update], bot_id="123456")
    assert message.reply_context is None and "privé" not in repr(message)
    sent, stopped = [], []
    def send_reply(message, text):
        sent.append(text)
        return "telegram:101:504"

    worker = TelegramIngressWorker(
        SimpleNamespace(poll=lambda **kw: (message,), send_reply=send_reply),
        SimpleNamespace(stop_pending=lambda *a, **kw: stopped.append(True),
                        respond=lambda *a, **kw: pytest.fail("no untargeted stop")),
        SimpleNamespace(next_offset=lambda: 1,
            admit=lambda msg, **kw: TelegramIngressJob(msg, "owner", "admitted", 1),
            prepare_reply=lambda job, reply, **kw: replace(job, reply=reply),
            claim_delivery=lambda job, **kw: job, acknowledge_delivery=lambda *a, **kw: None),
        TelegramPrincipalBindings((TelegramPrincipalBinding(101, "owner", ("101",)),)))
    worker._active_reply = _message(2, 101), "owner", MemoryAudience.private_person(principal_id="owner")
    worker._poll_pending_stop()
    assert not stopped
    worker._active_reply = None
    assert worker.run_once() == "processed"
    assert len(sent) == 1 and "Welke opdracht" in sent[0] and "privé" not in sent[0]
