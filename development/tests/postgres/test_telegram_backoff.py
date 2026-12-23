"""Synthetic Telegram replies and callbacks on disposable PostgreSQL."""
from datetime import timedelta
import hashlib
from unittest.mock import Mock

import pytest
from tests.postgres.test_operational_timeline import NOW, timeline_engine as timeline_engine

from eva.adapters.connectors.telegram import TelegramBotApiAdapter
from eva.adapters.postgres.telegram_ingress import PostgresTelegramIngressStore
from eva.application.telegram_ingress import (
    TelegramCoreReply, TelegramInboundMessage, TelegramIngressWorker,
    TelegramPrincipalBinding, TelegramPrincipalBindings, TelegramProviderRateLimited,
)


@pytest.mark.parametrize("recipient", ["test", "other", None])
def test_refused_private_reply_survives_restart_without_rerunning_core(timeline_engine, monkeypatch, recipient):
    msg = TelegramInboundMessage(91, "101", 41, 101, NOW, "Controleer dit")
    api, core = Mock(), Mock()
    api.poll.side_effect = lambda offset: (msg,) if offset <= msg.update_id else ()
    api.send_reply.side_effect = [TelegramProviderRateLimited(7), "telegram:101:501"]
    core.respond.return_value = TelegramCoreReply(
        "telegram:101", "telegram:101:41", "Klaar", hashlib.sha256(b"Klaar").hexdigest())

    def resume(seconds, principal="test"):
        store = PostgresTelegramIngressStore(timeline_engine, tenant_id="test", installation_id=f"retry-{recipient}")
        worker = TelegramIngressWorker(api, core, store, TelegramPrincipalBindings((
            TelegramPrincipalBinding(101, principal, ("101",)) if principal else TelegramPrincipalBinding(102, "new", ("102",)),)))
        monkeypatch.setattr(worker, "_now", lambda: NOW + timedelta(seconds=seconds))
        return worker.run_once()

    with pytest.raises(TelegramProviderRateLimited):
        resume(0)
    with pytest.raises(TelegramProviderRateLimited) as early:
        resume(3)
    assert early.value.retry_after_seconds == 4
    assert resume(7, recipient) == "processed"
    assert resume(8) == "idle"
    core.respond.assert_called_once()
    expected = 2 if recipient == "test" else 1
    assert [call.args for call in api.send_reply.call_args_list] == [(msg, "Klaar")] * expected


@pytest.mark.parametrize("failure", ["answerCallbackQuery", "editMessageReplyMarkup"])
def test_failed_button_feedback_does_not_repeat_action(timeline_engine, failure, monkeypatch):
    msg = TelegramInboundMessage(92, "101", 42, 101, NOW, None, "test-click", "test-data")
    store = PostgresTelegramIngressStore(timeline_engine, tenant_id="test", installation_id=failure)
    act = Mock(return_value="Geregeld")
    api = TelegramBotApiAdapter(bot_token="123456:synthetic", api_base_url="http://127.0.0.1:1", allow_callbacks=True)
    # Force duplicate delivery even after a successful checkpoint.
    monkeypatch.setattr(api, "poll", lambda offset: (msg,))

    def send(method, *args, **kwargs):
        if method == failure:
            raise TelegramProviderRateLimited(3)
        return True

    monkeypatch.setattr(api, "_call", send)
    worker = TelegramIngressWorker(api, Mock(), store, TelegramPrincipalBindings((
        TelegramPrincipalBinding(101, "test", ("101",)),)), callback_handler=act)
    with pytest.raises(TelegramProviderRateLimited):
        worker.run_once()
    assert worker.run_once() == "processed"
    act.assert_called_once_with("test", msg)
