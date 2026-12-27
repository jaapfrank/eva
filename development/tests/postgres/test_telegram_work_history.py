"""Private Telegram return context with synthetic messages on disposable PostgreSQL."""

from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace

import pytest
from tests.postgres.test_delegated_delivery_store import NOW, admit, succeed
from tests.postgres.test_delivered_work_conversation_context import prepared
from tests.postgres.test_scheduled_failure_return import database as database  # noqa: PLC0414

from eva.application.conversation import RecentConversationMessage
from eva.application.conversation_reply import ConversationReplyContext
from eva.application.telegram_ingress import TelegramPrincipalBindings
from eva.bootstrap.delegated_work_owner_service import DelegatedWorkOwnerService
from eva.bootstrap.private_continuity import _with_delivered_work
from eva.contracts.timestamps import format_required_utc_timestamp as utc


def _results(engine, label, messages, *, failed=False):
    store, spec, destination, delivery, bindings, auth, turn, journal = prepared(engine, label)
    ids = []
    for i, (number, after) in enumerate(messages):
        task = spec
        if i:
            task = spec.model_copy(update={"work_id": f"{spec.work_id}:{i}"})
            admit(store, task, destination)
            if failed:
                from tests.postgres.test_delegated_delivery_store import _release, _usage
                claimed = store.claim_next(worker_id="worker:test", release=_release(task),
                                           now=NOW + timedelta(seconds=7))
                assert claimed is not None
                started = store.start_call(claimed, now=NOW + timedelta(seconds=8))
                assert started is not None
                store.record_failure(started, usage=_usage(), error_code="internal_error",
                                     error_fingerprint="ab"*32, ambiguous=True, now=NOW + timedelta(seconds=9))
            else:
                succeed(store, task)
        ids.append(task.work_id)
        at = NOW + timedelta(seconds=after)
        claim = delivery.claim_next(now=at)
        assert claim is not None and claim.work_id == task.work_id
        assert delivery.acknowledge(claim, f"telegram:42:{number}", now=at) == "acknowledged"

    def bridge():
        return bindings[0].private_bridge_principal(principal_id=str(auth["owner_principal_id"]),
                                                    principal_binding_id=auth["principal_binding_id"])

    now = NOW + timedelta(seconds=22)
    service = DelegatedWorkOwnerService(
        store, owner_principal_id=auth["owner_principal_id"], principal_binding_id=auth["principal_binding_id"],
        clock=lambda: now, private_bridge_principal_loader=bridge)
    runtime = SimpleNamespace(_delegated_work_owner_service=service, _telegram_principal_bindings_loader=lambda: bindings[0])
    request = replace(turn, message_id="telegram:42:101", occurred_at=utc(now), text="En het eerste resultaat?")
    return runtime, service, request, journal, bindings, ids


def _quoted(turn, number):
    return replace(turn, reply_context=ConversationReplyContext(
        f"telegram:42:{number}", "The quotation cannot determine which task.", utc(NOW)))


def test_multiple_acknowledgements_share_one_source_but_only_the_quoted_result_is_bound(database):
    runtime, service, turn, journal, bindings, ids = _results(database, "telegram-result-siblings", [(9, 6), (10, 6)])
    local = RecentConversationMessage("Gebruiker", "Eerdere vraag", utc(NOW))
    messages = _with_delivered_work(runtime, turn, (local,), now=service.now())
    assert len(messages) == 3 and messages[0] == local
    assert ids[0] in messages[1].text and ids[1] in messages[2].text
    assert "reply_work_id" not in service.active_work_metadata(turn)
    for i, number in enumerate((9, 10)):
        quoted = _quoted(turn, number)
        assert service.active_work_metadata(quoted)["reply_work_id"] == ids[i]
        assert _with_delivered_work(runtime, quoted, (local,), now=service.now()) == (local,)
    assert service.replied_work(_quoted(turn, 11)) == ()
    journal.erase_message_content(principal_id=turn.principal_id, message_id="telegram:42:1",
        operation_sha256="b" * 64, erased_at=service.now())
    assert service.replied_work(_quoted(turn, 9)) == ()
    assert not _with_delivered_work(runtime, turn, (), now=service.now())


def test_recent_window_binding_and_cutoff_are_rechecked_before_exposing_context(database):
    runtime, service, turn, _, bindings, ids = _results(database, "telegram-result-window",
                                                        [(6, 5), (7, 7), (8, 8), (9, 9)])
    recent = _with_delivered_work(runtime, turn, (), now=service.now())
    assert len(recent) == 3 and sum(len(item.text) for item in recent) <= 8192
    assert all(f"work_id {work_id})" in item.text for work_id, item in zip(ids[1:], recent, strict=True))
    earlier = replace(turn, occurred_at=utc(NOW + timedelta(seconds=6)))
    first, = _with_delivered_work(runtime, earlier, (), now=service.now())
    assert f"work_id {ids[0]})" in first.text and service.replied_work(_quoted(earlier, 9)) == ()
    bindings[0] = TelegramPrincipalBindings((replace(bindings[0].bindings[0], allowed_chat_ids=("99",)),))
    assert not _with_delivered_work(runtime, turn, (), now=service.now())
    with pytest.raises(RuntimeError):
        service.replied_work(_quoted(turn, 6))


def test_failed_notice_anchors_the_original_work_without_a_fake_result(database):
    runtime, service, turn, _, _, ids = _results(database, "telegram-result-failure",
                                                 [(9, 6), (10, 11)], failed=True)
    recent = _with_delivered_work(runtime, turn, (), now=service.now())
    assert len(recent) == 2 and ids[-1] in recent[-1].text
    assert "onafgerond" in recent[-1].text and "internal_error" not in recent[-1].text
    assert service.active_work_metadata(_quoted(turn, 10))["reply_work_id"] == ids[-1]


def test_duplicate_telegram_receipts_never_choose_one_of_two_jobs(database):
    runtime, service, turn, _, _, _ = _results(database, "telegram-result-collision", [(7, 6), (7, 7)])
    assert not _with_delivered_work(runtime, turn, (), now=service.now())
    assert not service.replied_work(_quoted(turn, 7))
