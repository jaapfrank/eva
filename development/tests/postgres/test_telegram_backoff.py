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


_PRIVATE_BINDING = "11111111-1111-4111-8111-111111111111"
_RENEWED_BINDING = "22222222-2222-4222-8222-222222222222"


def _private_bindings(binding_id: str | None = _PRIVATE_BINDING, *, principal: str = "first"):
    return TelegramPrincipalBindings((TelegramPrincipalBinding(101, principal, ("101",), binding_id),))


@pytest.mark.parametrize("change", ["revoked", "dynamic_only", "reassigned", "renewed", "unchanged"])
def test_private_reply_rechecks_recipient_after_slow_core(timeline_engine, change):
    msg = TelegramInboundMessage(93, "101", 41, 101, NOW, "Controleer dit")
    store = PostgresTelegramIngressStore(timeline_engine, tenant_id="test", installation_id=f"slow-{change}")
    api, core, observed = Mock(), Mock(), Mock()
    api.poll.return_value = (msg,)  # Telegram may repeat a completed update.
    api.send_reply.return_value = "telegram:101:501"
    current = _private_bindings()
    dynamic = Mock()
    dynamic.resolve.return_value = "first" if change == "dynamic_only" else None

    def respond(message, *, principal_id, audience):
        nonlocal current
        assert message == msg and principal_id == "first"
        # Change the source during the call, independently of how often the worker reads it.
        if change in {"revoked", "dynamic_only"}:
            current = TelegramPrincipalBindings((TelegramPrincipalBinding(102, "other", ("102",)),))
        elif change == "reassigned":
            current = _private_bindings(_RENEWED_BINDING, principal="other")
        elif change == "renewed":
            current = _private_bindings(_RENEWED_BINDING)
        else:
            current = _private_bindings()
        return TelegramCoreReply("telegram:101", "telegram:101:41", "Klaar", hashlib.sha256(b"Klaar").hexdigest())

    core.respond.side_effect = respond
    worker = TelegramIngressWorker(api, core, store, current, bindings_reader=lambda: current,
                                   dynamic_bindings=dynamic, on_private_delivery=observed)
    assert worker.run_once() == "processed"
    assert store.next_offset() == msg.update_id + 1
    current = _private_bindings()
    assert worker.run_once() == "processed"
    core.respond.assert_called_once()
    if change == "unchanged":
        api.send_reply.assert_called_once_with(msg, "Klaar")
        observed.assert_called_once_with("first", "101")
    else:
        api.send_reply.assert_not_called()
        observed.assert_not_called()
        assert store._timeline.events("telegram-inbound:93")[-1].event_type == "TELEGRAM_INGRESS_REJECTED_AFTER_ADMISSION"


@pytest.mark.parametrize(("original_id", "binding_id"), [
    pytest.param(_PRIVATE_BINDING, _PRIVATE_BINDING, id="unchanged"),
    pytest.param(_PRIVATE_BINDING, _RENEWED_BINDING, id="new-grant"),
    pytest.param(_PRIVATE_BINDING, None, id="missing-id"),
    pytest.param(None, _RENEWED_BINDING, id="legacy-to-v2"),
])
def test_429_restart_requires_original_private_binding_even_for_same_person(
        timeline_engine, monkeypatch, original_id, binding_id):
    scope = _Scope(tenant_id="test", installation_id=f"retry-binding-{original_id}-{binding_id}")
    msg = TelegramInboundMessage(94, "101", 41, 101, NOW, "Controleer dit")
    api, core, observed = Mock(), Mock(), Mock()
    api.poll.side_effect = lambda offset: (msg,) if offset <= msg.update_id else ()
    api.send_reply.side_effect = [TelegramProviderRateLimited(7), "telegram:101:501"]
    core.respond.return_value = TelegramCoreReply(
        "telegram:101", "telegram:101:41", "Klaar", hashlib.sha256(b"Klaar").hexdigest())

    def poll(seconds, bindings):
        store = PostgresTelegramIngressStore(timeline_engine, **scope)
        worker = TelegramIngressWorker(api, core, store, bindings, bindings_reader=lambda: bindings,
                                       on_private_delivery=observed)
        monkeypatch.setattr(worker, "_now", lambda: NOW + timedelta(seconds=seconds))
        return worker.run_once()

    with pytest.raises(TelegramProviderRateLimited):
        poll(0, _private_bindings(original_id))
    restarted = PostgresTelegramIngressStore(timeline_engine, **scope)
    saved = restarted.admit(msg, principal_id="first")
    assert saved is not None and saved.reply is not None
    assert saved.reply.private_binding_id == original_id
    assert poll(7, _private_bindings(binding_id)) == "processed"
    assert restarted.next_offset() == msg.update_id + 1
    assert poll(8, _private_bindings(original_id)) == "idle"
    core.respond.assert_called_once()
    expected = 2 if binding_id == original_id else 1
    assert [call.args for call in api.send_reply.call_args_list] == [(msg, "Klaar")] * expected
    if binding_id == original_id:
        observed.assert_called_once_with("first", "101")
    else:
        observed.assert_not_called()
        assert restarted._timeline.events("telegram-inbound:94")[-1].event_type == "TELEGRAM_INGRESS_REJECTED_AFTER_ADMISSION"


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


@pytest.mark.parametrize(("interruption", "change"), [
    ("core", "renewed"),
    ("core", "reassigned"),
    ("core", "revoked"),
    ("core", "unchanged"),
    ("rate_limit", "static_to_dynamic"),
    ("claimed", "renewed"),
])
def test_private_restart_keeps_original_grant_before_retrying_core_or_delivery(
        timeline_engine, monkeypatch, interruption, change):
    scope = _Scope(tenant_id="test", installation_id=f"restart-{interruption}-{change}")
    old = TelegramInboundMessage(501, "101", 41, 101, NOW, "Controleer dit")
    following = TelegramInboundMessage(502, "102", 42, 102, NOW, "Volgende vraag")
    api, core, observed, dynamic = Mock(), Mock(), Mock(), Mock()
    api.poll.return_value = (old,)
    dynamic.resolve.return_value = None

    def respond(message, **kwargs):
        if interruption == "core" and core.respond.call_count == 1:
            raise ConnectionError("core unavailable")
        return TelegramCoreReply(f"telegram:{message.chat_id}", f"telegram:{message.chat_id}:{message.message_id}",
                                 "Klaar", hashlib.sha256(b"Klaar").hexdigest())

    def send(message, text):
        if interruption == "rate_limit" and api.send_reply.call_count == 1:
            raise TelegramProviderRateLimited(7)
        return f"telegram:{message.chat_id}:501"

    core.respond.side_effect = respond
    api.send_reply.side_effect = send

    def poll(seconds, grant):
        store = PostgresTelegramIngressStore(timeline_engine, **scope)
        bindings = TelegramPrincipalBindings((*grant, TelegramPrincipalBinding(102, "next", ("102",))))
        worker = TelegramIngressWorker(api, core, store, bindings, bindings_reader=lambda: bindings,
                                       dynamic_bindings=dynamic, on_private_delivery=observed)
        monkeypatch.setattr(worker, "_now", lambda: NOW + timedelta(seconds=seconds))
        if interruption == "claimed" and seconds == 0:
            claim = store.claim_delivery

            def interrupt(job, *, now):
                assert claim(job, now=now) is not None
                raise ConnectionError("lost after delivery claim")

            monkeypatch.setattr(store, "claim_delivery", interrupt)
        return worker.run_once()

    original = _private_bindings(None if interruption == "rate_limit" else _PRIVATE_BINDING).bindings
    if interruption == "core":
        assert poll(0, original) == "processing_failed"
    elif interruption == "rate_limit":
        with pytest.raises(TelegramProviderRateLimited):
            poll(0, original)
    else:
        with pytest.raises(ConnectionError, match="lost after delivery claim"):
            poll(0, original)
    store = PostgresTelegramIngressStore(timeline_engine, **scope)
    assert store.next_offset() == old.update_id
    thread = "telegram-inbound:501"
    assert store._timeline.events(thread)[-1].event_type == {
        "core": "RECOVERY_FAILED", "rate_limit": "TELEGRAM_DELIVERY_RATE_LIMITED",
        "claimed": "TELEGRAM_DELIVERY_CLAIMED",
    }[interruption]

    current = original
    if change == "renewed":
        current = _private_bindings(_RENEWED_BINDING).bindings
    elif change == "reassigned":
        current = _private_bindings(_RENEWED_BINDING, principal="other").bindings
    elif change in {"revoked", "static_to_dynamic"}:
        current = ()
        if change == "static_to_dynamic":
            dynamic.resolve.side_effect = lambda **kwargs: "first" if kwargs["telegram_user_id"] == 101 else None
    # The next update arrives after restart, behind the unfinished one.
    api.poll.side_effect = lambda offset: tuple(m for m in (old, following) if m.update_id >= offset)
    assert poll(40, current) == "processed"
    assert store.next_offset() == following.update_id + 1
    assert poll(41, original) == "idle"
    # Even a duplicate from Telegram after the original grant returns stays terminal.
    api.poll.side_effect = None
    assert poll(42, original) == "processed"
    retries = int(change == "unchanged")
    assert [(c.args[0], c.kwargs["principal_id"]) for c in core.respond.call_args_list] == (
        [(old, "first")] * (1 + retries) + [(following, "next")])
    assert [c.args for c in api.send_reply.call_args_list] == (
        [(old, "Klaar")] * (retries + int(interruption == "rate_limit")) + [(following, "Klaar")])
    assert [c.args for c in observed.call_args_list] == [("first", "101")] * retries + [("next", "102")]
    if interruption == "claimed":
        assert store._timeline.load(thread).status == "needs_help"
    elif change != "unchanged":
        assert store._timeline.events(thread)[-1].event_type == "TELEGRAM_INGRESS_REJECTED_AFTER_ADMISSION"
        assert store._timeline.load(thread).status == "completed"


@pytest.mark.parametrize("legacy", ["failed", "matching_reply", "renewed_reply", "failed_after_claim", "same_after_claim"])
def test_private_restart_after_upgrade_requires_proof_for_older_admissions(timeline_engine, monkeypatch, legacy):
    scope = _Scope(tenant_id="test", installation_id=f"upgrade-{legacy}")
    old = TelegramInboundMessage(601, "101", 41, 101, NOW, "Controleer dit")
    store = PostgresTelegramIngressStore(timeline_engine, **scope)
    # Before the upgrade, only a prepared v2 reply could prove the original binding.
    job = store.admit(old, principal_id="first")
    assert job is not None
    thread = "telegram-inbound:601"
    original = store._timeline.events(thread)[0].payload["data"]
    assert isinstance(original, dict) and "private_grant" not in original
    if legacy != "failed":
        job = store.prepare_reply(job, TelegramCoreReply(
            "telegram:101", "telegram:101:41", "Klaar", hashlib.sha256(b"Klaar").hexdigest(),
            private_binding_id=_PRIVATE_BINDING), now=NOW)
    if legacy in {"failed_after_claim", "same_after_claim"}:
        job = store.claim_delivery(job, now=NOW)
        assert job is not None
    if legacy in {"failed", "failed_after_claim", "same_after_claim"}:
        store.fail_processing(job, ConnectionError("interrupted"), now=NOW)
        assert store._timeline.events(thread)[-1].event_type == "RECOVERY_FAILED"

    api, core = Mock(), Mock()
    api.poll.side_effect = lambda offset: (old,) if offset <= old.update_id else ()
    api.send_reply.return_value = "telegram:101:502"
    current = _private_bindings(_PRIVATE_BINDING if legacy in {"matching_reply", "same_after_claim"} else _RENEWED_BINDING)
    restarted = PostgresTelegramIngressStore(timeline_engine, **scope)
    worker = TelegramIngressWorker(api, core, restarted, current, bindings_reader=lambda: current)
    monkeypatch.setattr(worker, "_now", lambda: NOW + timedelta(seconds=40))
    assert worker.run_once() == "processed"
    assert restarted.next_offset() == old.update_id + 1
    assert worker.run_once() == "idle"
    core.respond.assert_not_called()
    if legacy == "matching_reply":
        api.send_reply.assert_called_once_with(old, "Klaar")
    else:
        api.send_reply.assert_not_called()
    assert restarted._timeline.load(thread).status == ("needs_help" if legacy in {"failed_after_claim", "same_after_claim"} else "completed")


def test_changed_message_cannot_retire_original_update_on_rebinding(timeline_engine):
    store = PostgresTelegramIngressStore(timeline_engine, tenant_id="test", installation_id="collision")
    original = TelegramInboundMessage(701, "101", 41, 101, NOW, "Controleer dit")
    changed = TelegramInboundMessage(701, "101", 41, 101, NOW, "Ander bericht")
    grant = f"static:{_PRIVATE_BINDING}"
    job = store.admit(original, principal_id="first", private_grant=grant)
    assert job is not None
    with pytest.raises(RuntimeError, match="identity collision"):
        store.admit(changed, principal_id="other", private_grant=f"static:{_RENEWED_BINDING}")
    assert store.admit(original, principal_id="first", private_grant=grant) == job
    assert len(store._timeline.events("telegram-inbound:701")) == 1


@pytest.mark.parametrize("change", ["legacy_to_dynamic", "before_prepare", "during_claim", "read_failure"])
def test_private_grant_survives_interruption_and_is_checked_at_send(timeline_engine, monkeypatch, change):
    scope = _Scope(tenant_id="test", installation_id=f"grant-{change}")
    msg = TelegramInboundMessage(95, "101", 41, 101, NOW, "Controleer dit")
    api, core, dynamic = Mock(), Mock(), Mock()
    api.poll.side_effect = lambda offset: (msg,) if offset <= msg.update_id else ()
    api.send_reply.return_value = "telegram:101:501"
    core.respond.return_value = TelegramCoreReply(
        "telegram:101", "telegram:101:41", "Klaar", hashlib.sha256(b"Klaar").hexdigest())
    live = _private_bindings(None if change == "legacy_to_dynamic" else _PRIVATE_BINDING)
    dynamic.resolve.return_value = None
    store = PostgresTelegramIngressStore(timeline_engine, **scope)

    def read():
        if live is None:
            raise OSError("unavailable")
        return live

    def poll(store, seconds=0):
        worker = TelegramIngressWorker(api, core, store, read(), bindings_reader=read, dynamic_bindings=dynamic)
        monkeypatch.setattr(worker, "_now", lambda: NOW + timedelta(seconds=seconds))
        return worker.run_once()

    class Interrupted(BaseException):
        pass

    if change == "before_prepare":
        admit = store.admit

        def interrupt(*args, **kwargs):
            assert admit(*args, **kwargs) is not None
            raise Interrupted

        monkeypatch.setattr(store, "admit", interrupt)
        with pytest.raises(Interrupted):
            poll(store)
        live = _private_bindings(_RENEWED_BINDING)
    elif change == "legacy_to_dynamic":
        api.send_reply.side_effect = [TelegramProviderRateLimited(7), "telegram:101:501"]
        with pytest.raises(TelegramProviderRateLimited):
            poll(store)
        api.send_reply.reset_mock()
        live = TelegramPrincipalBindings((TelegramPrincipalBinding(202, "other", ("202",)),))
        dynamic.resolve.return_value = "first"
    else:
        original = store.claim_delivery

        def switch(*args, **kwargs):
            nonlocal live
            job = original(*args, **kwargs)
            live = None if change == "read_failure" else _private_bindings(_RENEWED_BINDING)
            return job

        monkeypatch.setattr(store, "claim_delivery", switch)
        if change == "read_failure":
            with pytest.raises(OSError):
                poll(store)
            api.send_reply.assert_not_called()
            live = _private_bindings()
        else:
            assert poll(store) == "processed"
    restarted = PostgresTelegramIngressStore(timeline_engine, **scope)
    poll(restarted, 10)
    if change == "read_failure":
        api.send_reply.assert_called_once_with(msg, "Klaar")
    else:
        api.send_reply.assert_not_called()
    if change == "before_prepare":
        core.respond.assert_not_called()
    else:
        core.respond.assert_called_once()
    assert restarted.next_offset() == msg.update_id + 1
    assert poll(restarted, 11) == "idle"


@pytest.mark.parametrize("revert", [False, True])
def test_pair_confirmation_cannot_use_an_old_owner_after_poll(timeline_engine, monkeypatch, revert):
    from eva.application.telegram_pairing import TelegramPairingChallenge, derive_pairing_code, pairing_expiry
    from eva.bootstrap.telegram_ingress import _compose_worker
    from eva.adapters.postgres.telegram_pairing import PostgresTelegramPairingStore

    for key in ("EVA_DELEGATED_WORK_OWNER_PRINCIPAL_ID", "EVA_DELEGATED_WORK_OWNER_BINDING_ID"):
        monkeypatch.delenv(key, raising=False)
    scope = _Scope(tenant_id="test", installation_id=f"pair-live-{revert}")
    api, core = Mock(), Mock()
    secret = b"p" * 32
    live = _private_bindings()
    store = PostgresTelegramPairingStore(timeline_engine, trusted_bindings=live, **scope)
    challenge = TelegramPairingChallenge(
        derive_pairing_code(secret, telegram_user_id=404, update_id=81001), 404, "404", pairing_expiry(NOW))
    store.start(challenge, update_id=81001, now=NOW)
    worker = _compose_worker(engine=timeline_engine, provider=api, core=core,
        bindings_reader=lambda: live, pairing_secret=secret, **scope)
    monkeypatch.setattr(worker, "_now", lambda: NOW)
    live = _private_bindings(_RENEWED_BINDING, principal="second")
    if revert:
        ingress = worker._store
        admit = ingress.admit

        def switch(*args, **kwargs):
            nonlocal live
            job = admit(*args, **kwargs)
            live = _private_bindings()
            return job

        monkeypatch.setattr(ingress, "admit", switch)
    msg = TelegramInboundMessage(96, "101", 41, 101, NOW, "/link " + challenge.code)
    api.poll.return_value = (msg,)
    api.send_reply.return_value = "telegram:101:501"
    assert worker.run_once() == "processed"
    assert store.resolve(telegram_user_id=404, chat_id="404") is None
    core.respond.assert_not_called()


@pytest.mark.parametrize("route", ["normal", "rate_limit", "ambiguous", "revoked"])
def test_observation_waits_for_confirmed_private_receipt(timeline_engine, monkeypatch, tmp_path, route):
    from types import SimpleNamespace
    from eva.application.conversation import ConversationModelUsage, GroundedReply
    from eva.application.household_head_settings import HouseholdHeadSettings
    from eva.application.household_observation import HouseholdObservationLedger
    from eva.bootstrap.telegram_ingress import InProcessLivingCoreTurnAdapter

    path = tmp_path / "ledger.json"
    ledger = HouseholdObservationLedger(state_file=path, release_id="sample")
    msg = TelegramInboundMessage(97, "101", 41, 101, NOW, "PrivateQuestion")
    current = _private_bindings()
    api = Mock()
    api.poll.side_effect = lambda offset: (msg,) if offset <= msg.update_id else ()
    ctx = dict(allowed=True, person_principal_id="first", speaker_role="gezinshoofd")
    monkeypatch.setattr(HouseholdHeadSettings, "build_turn_context", lambda *_a, **_kw: ctx)
    calls = []

    def respond(turn, *_):
        nonlocal current
        calls.append(True)
        if route == "revoked":
            current = _private_bindings(_RENEWED_BINDING)
        return GroundedReply(turn.conversation_id, turn.message_id, "PrivateAnswer", (), turn.occurred_at,
            "synthetic", model_usage=ConversationModelUsage.measured(
                model_attempts=2, tool_calls=1, input_tokens=81, output_tokens=7))

    runtime = SimpleNamespace(_household_observation=ledger, _dashboard_owner_principal_id="first",
                              admit_turn_audience=lambda *_: None, respond=respond, after_response=lambda *_: None)
    core = InProcessLivingCoreTurnAdapter(runtime, tenant_id="test", installation_id="proof")

    def snapshot():
        return ledger.snapshot(include_external_probe=False)["daily_measurements"]

    def send(*args):
        assert not snapshot()
        if route == "rate_limit" and api.send_reply.call_count == 1:
            raise TelegramProviderRateLimited(7)
        if route == "ambiguous":
            raise TimeoutError("lost confirmation")
        return "telegram:101:501"

    api.send_reply.side_effect = send

    def resume(seconds):
        store = PostgresTelegramIngressStore(timeline_engine, tenant_id="test", installation_id=f"measure-{route}")
        worker = TelegramIngressWorker(api, core, store, current, bindings_reader=lambda: current,
                                       on_private_measurement=core.observe_private_delivery)
        monkeypatch.setattr(worker, "_now", lambda: NOW + timedelta(seconds=seconds))
        return worker.run_once()

    if route == "rate_limit":
        with pytest.raises(TelegramProviderRateLimited):
            resume(0)
        assert not snapshot()
        assert resume(7) == "processed"
    else:
        assert resume(0) == ("delivery_ambiguous" if route == "ambiguous" else "processed")
    assert calls == [True]
    if route in {"ambiguous", "revoked"}:
        assert not snapshot()
        return
    assert resume(10) == "idle"
    day, = snapshot()
    assert day["turns"] == 1 and day["cost_eur"] is None
    if route == "normal":
        assert day["mean_reply_ms"] >= 0 and day["complete"] is True
        assert (day["model_attempts"], day["input_tokens"], day["output_tokens"]) == (2, 81, 7)
    else:
        assert day["mean_reply_ms"] is day["model_attempts"] is day["input_tokens"] is None
        assert day["complete"] is False
    assert not any(word in path.read_text() for word in ("PrivateQuestion", "PrivateAnswer", "first"))


def test_finished_batch_checks_once_and_duplicate_ids_still_recheck(timeline_engine, monkeypatch):
    from dataclasses import replace
    from sqlalchemy import event

    store = PostgresTelegramIngressStore(timeline_engine, tenant_id="test", installation_id="batch-positions")
    first = TelegramInboundMessage(51, "101", 41, 101, NOW, "Controleer dit")
    second = replace(first, update_id=52, message_id=42)
    third = replace(first, update_id=53, message_id=43)
    store.reject(first, reason="unsupported_non_text_message")
    store.admit(second, principal_id="first")
    assert store.finished_updates([first, second, third]) == {51}
    assert store.finished_updates([third, third]) is None
    other = PostgresTelegramIngressStore(timeline_engine, tenant_id="test", installation_id="other-batch")
    assert other.finished_updates([first, second, third]) == set()

    provider, core = Mock(), Mock()
    provider.poll.return_value = (third, third)
    provider.send_reply.return_value = "telegram:101:501"
    core.respond.return_value = TelegramCoreReply(
        "telegram:101", "telegram:101:43", "Klaar", hashlib.sha256(b"Klaar").hexdigest())
    worker = TelegramIngressWorker(provider, core, store, _private_bindings())
    assert worker.run_once() == "processed"
    provider.send_reply.assert_called_once_with(third, "Klaar")
    provider.poll.return_value = (first, third)
    queries = []

    def observe(conn, cursor, statement, params, context, many):
        if "timeline_payload" in statement:
            queries.append(statement)

    monkeypatch.setattr(store, "update_finished", lambda _: pytest.fail("individual lookup"))
    event.listen(timeline_engine, "before_cursor_execute", observe)
    try:
        assert worker.run_once() == "processed"
    finally:
        event.remove(timeline_engine, "before_cursor_execute", observe)
    assert len(queries) == 1
    provider.send_reply.assert_called_once()
    core.respond.assert_called_once()


def test_legacy_grant_and_prepared_reply_share_one_checked_snapshot(timeline_engine, monkeypatch):
    store = PostgresTelegramIngressStore(timeline_engine, tenant_id="test", installation_id="legacy-proof")
    msg = TelegramInboundMessage(411, "101", 41, 101, NOW, "Controleer dit")
    job = store.admit(msg, principal_id="first")
    assert job is not None
    reply = TelegramCoreReply("telegram:101", "telegram:101:41", "Klaar", hashlib.sha256(b"Klaar").hexdigest(),
                              private_binding_id=_PRIVATE_BINDING)
    prepared = store.prepare_reply(job, reply, now=NOW)
    read = Mock(wraps=store._timeline.load_with_events)
    monkeypatch.setattr(store._timeline, "load_with_events", read)
    monkeypatch.setattr(store._timeline, "events", lambda *_: pytest.fail("duplicate history read"))
    monkeypatch.setattr(store._timeline, "load", lambda *_: pytest.fail("duplicate checkpoint read"))
    assert store.admit(msg, principal_id="first", private_grant="static:" + _PRIVATE_BINDING) == prepared
    read.assert_called_once_with("telegram-inbound:411")
    assert store.admit(msg, principal_id="first", private_grant="static:" + _RENEWED_BINDING) is None


def test_rejection_only_replays_the_same_group_decision(timeline_engine):
    from dataclasses import replace

    store = PostgresTelegramIngressStore(timeline_engine, tenant_id="test", installation_id="reject-proof")
    group = TelegramInboundMessage(421, "-101", 41, 101, NOW, "Controleer dit")
    job = store.admit(group, principal_id="first")
    assert job is not None

    def reject(item):
        return store.reject_admitted(item, reason="group_consent_required", now=NOW)

    with pytest.raises(RuntimeError, match="revision differs"):
        reject(replace(job, revision=job.revision + 1))
    assert reject(job) == "rejected"
    assert reject(job) == "already_rejected"
    with pytest.raises(RuntimeError, match="already completed"):
        reject(replace(job, principal_id="other"))
    private = store.admit(replace(group, update_id=422, chat_id="101"), principal_id="first")
    with pytest.raises(RuntimeError, match="cannot be rejected"):
        reject(private)
