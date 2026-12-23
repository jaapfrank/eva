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


@pytest.mark.parametrize("consent", ["same", "revoked", "renewed", "expired", "claimed"])
def test_group_reply_requires_original_consent_at_delivery(timeline_engine, monkeypatch, consent):
    from eva.application.telegram_group_consent import TelegramGroupConsent, TelegramGroupConsentResponder
    from eva.adapters.postgres.telegram_group_consent import PostgresTelegramGroupConsentStore

    scope = dict(tenant_id="test", installation_id=f"group-{consent}")
    source = PostgresTelegramGroupConsentStore(timeline_engine, **scope)
    grant = TelegramGroupConsent("-109", "person:test", NOW, NOW + timedelta(seconds=10))
    source.grant(grant, operation_id="telegram-group-consent:1")
    msg = TelegramInboundMessage(95, "-109", 41, 101, NOW, "Controleer dit")
    api, core = Mock(), Mock()
    api.poll.return_value = (msg,)
    api.send_reply.return_value = "telegram:-109:501"
    core.respond.return_value = TelegramCoreReply(
        "telegram:-109", "telegram:-109:41", "Klaar", hashlib.sha256(b"Klaar").hexdigest())

    def worker_at(seconds):
        store = PostgresTelegramIngressStore(timeline_engine, **scope)
        worker = TelegramIngressWorker(api, core, store, TelegramPrincipalBindings((
            TelegramPrincipalBinding(101, "person:test", ("-109",)),)),
            group_consent=TelegramGroupConsentResponder(source))
        monkeypatch.setattr(worker, "_now", lambda: NOW + timedelta(seconds=seconds))
        return worker, store

    first, store = worker_at(0)
    original = store.claim_delivery

    def interrupt(job, *, now):
        if consent == "claimed":
            assert original(job, now=now) is not None
        raise ConnectionError("interrupted")

    monkeypatch.setattr(store, "claim_delivery", interrupt)
    with pytest.raises(ConnectionError):
        first.run_once()
    if consent in {"revoked", "renewed", "claimed"}:
        assert source.revoke(principal_id="person:test", group_chat_id="-109",
                             operation_id="telegram-group-consent:2", now=NOW + timedelta(seconds=1))
    if consent == "renewed":
        source.grant(TelegramGroupConsent("-109", "person:test", NOW + timedelta(seconds=2),
                                          NOW + timedelta(days=1)), operation_id="telegram-group-consent:3")

    resumed, restarted = worker_at(40 if consent == "claimed" else 11 if consent == "expired" else 3)
    assert resumed.run_once() == "processed"
    assert restarted.next_offset() == 96
    core.respond.assert_called_once()
    if consent == "same":
        api.send_reply.assert_called_once_with(msg, "Klaar")
    else:
        api.send_reply.assert_not_called()
        last = restarted._timeline.events("telegram-inbound:95")[-1]
        assert last.event_type == ("TELEGRAM_DELIVERY_AMBIGUOUS" if consent == "claimed"
                                  else "TELEGRAM_INGRESS_REJECTED_AFTER_ADMISSION")
