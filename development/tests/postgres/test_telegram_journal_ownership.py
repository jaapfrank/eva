"""Two independent Core instances, one synthetic update and a disposable journal."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from eva.adapters.postgres.telegram_ingress import PostgresTelegramIngressStore
from eva.application.conversation import ConversationConflict, ConversationTurn
from eva.application.telegram_ingress import TelegramInboundMessage, TelegramIngressWorker
from eva.bootstrap.private_continuity import with_private_continuity
from eva.bootstrap.telegram_ingress import InProcessLivingCoreTurnAdapter
from tests.application.test_contact_model import Model
from tests.postgres.test_journal_pairing_restore import SCOPE, _runtime, _verify
from tests.postgres.test_operational_timeline import NOW, _pairing_bindings, timeline_engine  # noqa: F401


def test_concurrent_redelivery_preserves_owner_journal_and_offset(timeline_engine, monkeypatch, tmp_path):
    monkeypatch.setenv("EVA_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("EVA_MODEL_PROVIDER_DIRECTORY", str(tmp_path / "test" / "models"))
    (tmp_path / "test" / "models").mkdir(parents=True)
    provider = Mock(spec=["poll", "send_reply"])
    inbound = TelegramInboundMessage(81101, "101", 904, 101, NOW, "Wat is het proefwoord?")
    provider.poll.return_value = (inbound,)
    provider.send_reply.return_value = "telegram:101:9904"
    started, release = Event(), Event()

    def answer(turn, kwargs):
        started.set()
        assert release.wait(15)
        return "Karton."

    model = Model(answer)
    other_model = Model(lambda *_: pytest.fail("another worker repeated the model call"))

    def compose(instance):
        core, pairs = _runtime(timeline_engine, instance, monkeypatch)
        store = PostgresTelegramIngressStore(timeline_engine, tenant_id=SCOPE["tenant_id"],
            installation_id=SCOPE["installation_id"])
        adapter = InProcessLivingCoreTurnAdapter(core, **SCOPE)
        return core, store, TelegramIngressWorker(provider, adapter, store, _pairing_bindings(), dynamic_bindings=pairs)

    first, store, owner = compose(model)
    second, replay_store, duplicate = compose(other_model)
    with ThreadPoolExecutor(max_workers=1) as pool:
        running = pool.submit(owner.run_once)
        try:
            assert started.wait(10)
            turn = model.calls[0][0][0]
            assert turn.message_id == "telegram:101:904"
            assert replay_store.next_offset() == inbound.update_id
            with pytest.raises(ConversationConflict, match="already running"):
                second._respond_admitted(turn)
            outcome = duplicate.run_once()
            assert replay_store.next_offset() == inbound.update_id
            provider.send_reply.assert_not_called()
        finally:
            release.set()
        assert running.result(timeout=10) == "processed"
    assert outcome == "busy"
    assert duplicate.run_once() == "processed"
    assert replay_store.next_offset() == inbound.update_id + 1
    assert second.respond(turn).text == "Karton."
    _verify(first, turn, "Karton.")
    _verify(second, turn, "Karton.")
    with pytest.raises(ConversationConflict):
        second._respond_admitted(replace(turn, text="Dit is een andere vraag."))
    other = ConversationTurn.private(turn.tenant_id, turn.installation_id, "person:frank",
        turn.conversation_id, turn.message_id, turn.text, turn.occurred_at)
    with pytest.raises(ConversationConflict):
        second._respond_admitted(other)
    assert not second._journal(other).recent(other)
    assert len(model.calls) == 1 and not other_model.calls
    provider.send_reply.assert_called_once_with(inbound, "Karton.")

    # Simulate the permitted source selection, keeping the real Core journal
    # lookup. The dashboard should project this reply without a second turn.
    source = SimpleNamespace(tenant_id=turn.tenant_id, installation_id=turn.installation_id,
        principal_id=turn.principal_id, conversation_id=turn.conversation_id, source_ref=turn.message_id,
        content=turn.text, occurred_at=turn.occurred_at, audience=turn.audience, project_id=turn.project_id)
    reader = Mock(spec=["recent_channel_exchanges"])
    reader.recent_channel_exchanges.return_value = ((source, None),)
    monkeypatch.setattr(second, "private_person_memory_sources", lambda principal: reader)
    dashboard = ConversationTurn.private(turn.tenant_id, turn.installation_id, turn.principal_id,
        "dashboard:test", "dashboard:followup", "En die?", max(turn.occurred_at, second.respond(turn).generated_at))
    projected, = with_private_continuity(second, dashboard, ())
    assert "Telegram" in projected.text and turn.text in projected.text and "Karton." in projected.text
    assert not second._journal(dashboard).recent(dashboard)
    source.source_ref = "telegram:101:905"
    rejected, = with_private_continuity(second, dashboard, ())
    assert "Karton." not in rejected.text

    # The transport keeps retry material separately from the Core conversation.
    events = store._timeline.events(store._thread_id(inbound.update_id))
    assert [row.event_type for row in events] == [
        "TELEGRAM_INGRESS_ADMITTED", "TELEGRAM_REPLY_PREPARED",
        "TELEGRAM_DELIVERY_CLAIMED", "TELEGRAM_REPLY_DELIVERED",
    ]
    def payload(event):
        data = event.payload["data"]
        assert isinstance(data, dict)
        return data

    admitted, prepared, claimed, delivered = map(payload, events)
    assert admitted["text"] == turn.text
    assert prepared["reply_text"] == "Karton."
    assert claimed["reply_text_sha256"] == prepared["reply_text_sha256"]
    assert delivered["provider_message_id"] == provider.send_reply.return_value


def test_batch_lock_is_released_on_failure_and_scoped_to_one_installation(timeline_engine):
    first = PostgresTelegramIngressStore(timeline_engine, tenant_id=SCOPE["tenant_id"],
        installation_id=SCOPE["installation_id"])
    second = PostgresTelegramIngressStore(timeline_engine, tenant_id=SCOPE["tenant_id"],
        installation_id=SCOPE["installation_id"])
    independent = PostgresTelegramIngressStore(timeline_engine, tenant_id=SCOPE["tenant_id"], installation_id="other")
    with pytest.raises(RuntimeError, match="simulated processing failure"):
        with first.processing_batch() as acquired:
            assert acquired
            with second.processing_batch() as duplicate, independent.processing_batch() as unrelated:
                assert not duplicate and unrelated
            raise RuntimeError("simulated processing failure")
    with second.processing_batch() as restarted:
        assert restarted
