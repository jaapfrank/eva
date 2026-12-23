"""Synthetic Telegram replies and callbacks on disposable PostgreSQL."""
from datetime import timedelta
import hashlib
from unittest.mock import Mock
from typing import TypedDict


import pytest
from tests.postgres.test_operational_timeline import NOW, timeline_engine as timeline_engine

from eva.adapters.connectors.telegram import TelegramBotApiAdapter
from eva.adapters.postgres.telegram_ingress import PostgresTelegramIngressStore
from eva.application.telegram_ingress import (
    TelegramCoreReply, TelegramInboundMessage, TelegramIngressWorker,
    TelegramPrincipalBinding, TelegramPrincipalBindings, TelegramProviderRateLimited,
)


class _Scope(TypedDict):
    tenant_id: str
    installation_id: str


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

    scope = _Scope(tenant_id="test", installation_id=f"group-{consent}")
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


def test_refused_reply_does_not_block_another_person_or_replay_commands(timeline_engine, monkeypatch):
    from threading import Event

    first = TelegramInboundMessage(101, "101", 41, 101, NOW, "Controleer dit")
    command = TelegramInboundMessage(102, "102", 42, 102, NOW, "/eva regel - 1")
    stop = TelegramInboundMessage(103, "102", 43, 102, NOW, "/stop")
    api, core, directory = Mock(), Mock(), Mock()
    api.poll.side_effect = lambda offset: tuple(m for m in (first, command, stop) if m.update_id >= offset)
    core.respond.side_effect = lambda msg, **kwargs: TelegramCoreReply(
        "telegram:" + msg.chat_id, f"telegram:{msg.chat_id}:{msg.message_id}",
        "Klaar", hashlib.sha256(b"Klaar").hexdigest())
    directory.handle_command.side_effect = lambda msg, **kw: ("Verwijderd", None) if msg == command else None
    api.send_reply.side_effect = [TelegramProviderRateLimited(900), "telegram:102:51",
                                  "telegram:102:52", "telegram:101:53"]
    waits = []

    class Shutdown(Event):
        def wait(self, timeout=None):
            if timeout != 0.2:
                waits.append(timeout)
                return True
            return super().wait(timeout)

    def poll(seconds):
        store = PostgresTelegramIngressStore(timeline_engine, tenant_id="test", installation_id="two-chats")
        worker = TelegramIngressWorker(api, core, store, TelegramPrincipalBindings((
            TelegramPrincipalBinding(101, "first", ("101",)), TelegramPrincipalBinding(102, "other", ("102",)))),
            person_directory=directory)
        monkeypatch.setattr(worker, "_now", lambda: NOW + timedelta(seconds=seconds))
        worker.run_once_interruptible(Shutdown())
        return store.next_offset()

    assert poll(0) == 101
    assert [c.args[0] for c in api.send_reply.call_args_list] == [first, command, stop]
    assert poll(10) == 101
    assert max(waits) <= 3
    assert poll(900) == 104
    assert poll(901) == 104
    assert [c.args[0] for c in api.send_reply.call_args_list] == [first, command, stop, first]
    assert [c.args[0] for c in core.respond.call_args_list] == [first, stop]
    assert [c.args[0] for c in directory.handle_command.call_args_list] == [command, stop]


def test_deferred_chat_gap_survives_crash_after_earlier_ack(timeline_engine, monkeypatch):
    scope = _Scope(tenant_id="test", installation_id="gap")
    messages = (TelegramInboundMessage(201, "101", 41, 101, NOW, "Controleer dit"),
                TelegramInboundMessage(202, "101", 42, 101, NOW, "Later"),
                TelegramInboundMessage(203, "102", 43, 102, NOW, "Ook dit"))
    api, core = Mock(), Mock()
    api.poll.side_effect = lambda offset: tuple(m for m in messages if m.update_id >= offset)
    core.respond.side_effect = lambda msg, **kwargs: TelegramCoreReply(
        "telegram:" + msg.chat_id, f"telegram:{msg.chat_id}:{msg.message_id}",
        "Klaar", hashlib.sha256(b"Klaar").hexdigest())
    api.send_reply.side_effect = [TelegramProviderRateLimited(5), "telegram:102:51",
                                  "telegram:101:52", "telegram:101:53"]

    def poll(seconds, crash=False):
        store = PostgresTelegramIngressStore(timeline_engine, **scope)
        if crash:
            ack = store.acknowledge_delivery

            def interrupt(*args, **kwargs):
                ack(*args, **kwargs)
                raise ConnectionError("after commit")

            monkeypatch.setattr(store, "acknowledge_delivery", interrupt)
        worker = TelegramIngressWorker(api, core, store, TelegramPrincipalBindings((
            TelegramPrincipalBinding(101, "first", ("101",)), TelegramPrincipalBinding(102, "other", ("102",)))))
        monkeypatch.setattr(worker, "_now", lambda: NOW + timedelta(seconds=seconds))
        return worker.run_once()

    with pytest.raises(TelegramProviderRateLimited):
        poll(0)
    with pytest.raises(ConnectionError):
        poll(5, crash=True)
    assert PostgresTelegramIngressStore(timeline_engine, **scope).next_offset() == 202
    assert poll(6) == "processed"
    assert poll(7) == "idle"
    assert [c.args[0].update_id for c in api.send_reply.call_args_list] == [201, 203, 201, 202]


def test_command_interruption_before_reply_cannot_repeat_a_mutation(timeline_engine, monkeypatch):
    msg = TelegramInboundMessage(301, "101", 41, 101, NOW, "/eva regel - 1")
    api, core, directory = Mock(), Mock(), Mock()
    api.poll.side_effect = lambda offset: (msg,) if offset <= 301 else ()
    api.send_reply.return_value = "telegram:101:42"
    rules = ["a", "b", "c"]

    def delete(*args, **kwargs):
        rules.pop(0)
        return ("Verwijderd", None)

    directory.handle_command.side_effect = delete

    def poll(seconds):
        store = PostgresTelegramIngressStore(timeline_engine, tenant_id="test", installation_id="command")
        if not seconds:
            monkeypatch.setattr(store, "prepare_reply", Mock(side_effect=ConnectionError("before commit")))
        worker = TelegramIngressWorker(api, core, store, TelegramPrincipalBindings((
            TelegramPrincipalBinding(101, "first", ("101",)),)), person_directory=directory)
        monkeypatch.setattr(worker, "_now", lambda: NOW + timedelta(seconds=seconds))
        return worker.run_once()

    with pytest.raises(ConnectionError):
        poll(0)
    assert rules == ["b", "c"]
    assert poll(121) == "processed"
    assert rules == ["b", "c"]
    assert poll(122) == "idle"
    core.respond.assert_not_called()
    directory.handle_command.assert_called_once()
    api.send_reply.assert_called_once()
    assert "niet opnieuw" in api.send_reply.call_args.args[1]


@pytest.mark.parametrize("recipient", ["other", None])
@pytest.mark.parametrize("stage", ["command", "prepared", "sending"])
def test_changed_recipient_retires_interrupted_command_without_resending(
        timeline_engine, recipient, stage):
    store = PostgresTelegramIngressStore(timeline_engine, tenant_id="test",
                                         installation_id=f"rebound-{recipient}-{stage}")
    msg = TelegramInboundMessage(401, "101", 41, 101, NOW, "/eva regel - 1")
    job = store.admit(msg, principal_id="first")
    assert job is not None
    job = store.claim_command(job, now=NOW)
    if stage != "command":
        job = store.prepare_reply(job, TelegramCoreReply(
            "telegram:101", "telegram:101:41", "Klaar", hashlib.sha256(b"Klaar").hexdigest()), now=NOW)
    if stage == "sending":
        assert store.claim_delivery(job, now=NOW) is not None
    api, core, directory = Mock(), Mock(), Mock()
    api.poll.return_value = (msg,)
    worker = TelegramIngressWorker(api, core, store, TelegramPrincipalBindings((
        TelegramPrincipalBinding(101, recipient, ("101",)) if recipient
        else TelegramPrincipalBinding(102, "other", ("102",)),)), person_directory=directory)
    assert worker.run_once() == worker.run_once() == "processed"
    assert store.next_offset() == 402
    assert store._timeline.load("telegram-inbound:401").status == (
        "completed" if stage == "prepared" else "needs_help")
    api.send_reply.assert_not_called()
    directory.handle_command.assert_not_called()
    core.respond.assert_not_called()
