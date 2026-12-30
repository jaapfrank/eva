"""Lookahead for the active turn must respect an explicit reply target."""
from dataclasses import replace
from unittest.mock import create_autospec

import pytest

from eva.application.conversation import ConversationReplyContext
from eva.application.memory_audience import MemoryAudience
from eva.application.telegram_ingress import (
    TelegramCorePort, TelegramIngressStorePort, TelegramIngressWorker, TelegramPrincipalBinding,
    TelegramPrincipalBindings, TelegramProviderPort,
)
from tests.application.test_telegram_ingress import _message


@pytest.mark.parametrize("target,expected", [(101, []), (102, [102]), (None, [102])])
def test_stop_while_the_owner_is_asking_something_else(target, expected):
    current = _message(2, 101, "Wat is het weer?")
    stop = _message(3, 101, "Stop deze opdracht.")
    if target:
        quote = ConversationReplyContext(f"telegram:101:{target}", "Oud bericht", "2026-08-24T11:00:00Z")
        stop = replace(stop, reply_context=quote)
    stopped = []
    provider = create_autospec(TelegramProviderPort, instance=True)
    provider.poll.return_value = (stop,)
    core = create_autospec(TelegramCorePort, instance=True)
    core.stop_pending.side_effect = lambda message, **kw: stopped.append(message.message_id)
    store = create_autospec(TelegramIngressStorePort, instance=True)
    store.next_offset.return_value = 2
    worker = TelegramIngressWorker(provider, core, store,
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

    provider = create_autospec(TelegramProviderPort, instance=True)
    provider.poll.return_value = (message,)
    provider.send_reply.side_effect = send_reply
    core = create_autospec(TelegramCorePort, instance=True)
    core.stop_pending.side_effect = lambda *a, **kw: stopped.append(True)
    core.respond.side_effect = lambda *a, **kw: pytest.fail("no untargeted stop")
    store = create_autospec(TelegramIngressStorePort, instance=True)
    store.next_offset.return_value = 1
    store.admit.side_effect = lambda msg, **kw: TelegramIngressJob(msg, "owner", "admitted", 1)
    store.prepare_reply.side_effect = lambda job, reply, **kw: replace(job, reply=reply)
    store.claim_delivery.side_effect = lambda job, **kw: job
    worker = TelegramIngressWorker(provider, core, store,
        TelegramPrincipalBindings((TelegramPrincipalBinding(101, "owner", ("101",)),)))
    worker._active_reply = _message(2, 101), "owner", MemoryAudience.private_person(principal_id="owner")
    worker._poll_pending_stop()
    assert not stopped
    worker._active_reply = None
    assert worker.run_once() == "processed"
    assert len(sent) == 1 and "Welke opdracht" in sent[0] and "privé" not in sent[0]


def test_repeated_control_polls_keep_the_durable_gap_only_during_one_answer():
    from unittest.mock import call

    provider = create_autospec(TelegramProviderPort, instance=True)
    provider.poll.return_value = ()
    core = create_autospec(TelegramCorePort, instance=True)
    store = create_autospec(TelegramIngressStorePort, instance=True)
    store.next_offset.side_effect = [1, 4]
    worker = TelegramIngressWorker(provider, core, store,
        TelegramPrincipalBindings((TelegramPrincipalBinding(101, "owner", ("101",)),)))

    def respond(message, **kwargs):
        for _ in range(5):
            worker._poll_pending_stop()
        raise TimeoutError

    core.respond.side_effect = respond
    for number in (3, 5):
        with pytest.raises(TimeoutError):
            worker._core_reply_with_optional_draft(
                _message(number, 101), principal_id="owner", audience=MemoryAudience.private_person(principal_id="owner"))
        worker._poll_pending_stop()
    assert provider.poll.call_args_list == [call(offset=1)] * 5 + [call(offset=4)] * 5
    assert store.next_offset.call_count == 2
