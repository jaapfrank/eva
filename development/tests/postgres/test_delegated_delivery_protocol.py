"""Regression coverage for the shared delivery fence and safe rejection handling."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import timedelta

import pytest
import sqlalchemy as sa

from eva.adapters.postgres import delegated_work_delivery as delivery_module
from eva.adapters.postgres.delegated_work_delivery import PostgresDelegatedWorkDeliveryStore
from eva.adapters.postgres.operational_timeline import operational_checkpoints, operational_events
from eva.contracts.canonical_json import canonical_sha256
from tests.postgres.test_delegated_delivery_store import NOW, setup, admit, succeed
from tests.postgres.test_delegated_work_store import delegated_engine, principal_bindings


def test_revoked_summary_is_not_claimed_and_error_log_contains_no_private_data(delegated_engine, caplog):
    store, spec, destination, delivery, current, authority = setup(delegated_engine, 'shared-claim-revoked')
    admit(store, spec, destination)
    succeed(store, spec)
    with delegated_engine.begin() as connection:
        connection.execute(sa.update(principal_bindings).where(
            principal_bindings.c.tenant_id == store.scope.tenant_id,
            principal_bindings.c.principal_binding_id == authority['principal_binding_id']
        ).values(status='revoked'))
    assert delivery.claim_next(now=NOW + timedelta(seconds=4)) is None
    assert 'summary_claim' in caplog.text
    assert canonical_sha256({'work_id': spec.work_id}) in caplog.text
    assert spec.work_id not in caplog.text
    assert str(authority['owner_principal_id']) not in caplog.text


def test_interrupted_claim_rolls_back_insert_and_can_be_claimed_after_recovery(delegated_engine, monkeypatch, caplog):
    store, spec, destination, delivery, current, authority = setup(delegated_engine, 'shared-claim-interrupted')
    admit(store, spec, destination)
    succeed(store, spec)
    original = delivery_module.insert_initial_timeline_thread
    private_error = 'PRIVATE RESULT secret-token=never-log-this'
    def interrupted(connection, *args, **kwargs):
        original(connection, *args, **kwargs)
        if kwargs.get('event_type') == 'DELEGATED_DELIVERY_CLAIMED':
            raise RuntimeError(private_error)
    monkeypatch.setattr(delivery_module, 'insert_initial_timeline_thread', interrupted)
    assert delivery.claim_next(now=NOW + timedelta(seconds=4)) is None
    thread = delivery._delivery_thread(spec.work_id)
    with store.delivery_transaction() as connection:
        assert connection.scalar(sa.select(sa.func.count()).select_from(operational_checkpoints).where(
            operational_checkpoints.c.thread_id == thread)) == 0
        assert connection.scalar(sa.select(sa.func.count()).select_from(operational_events).where(
            operational_events.c.thread_id == thread)) == 0
    assert private_error not in caplog.text
    assert 'RuntimeError' in caplog.text
    monkeypatch.setattr(delivery_module, 'insert_initial_timeline_thread', original)
    claim = delivery.claim_next(now=NOW + timedelta(seconds=5))
    assert claim is not None and claim.work_id == spec.work_id


def test_destination_authority_is_injected_and_rechecked_before_claim(delegated_engine):
    store, spec, destination, _, current, authority = setup(delegated_engine, 'shared-claim-injected-authority')
    admit(store, spec, destination)
    succeed(store, spec)
    class DestinationAuthority:
        def __init__(self):
            self.checked = []
        def validate(self, route, *, now):
            self.checked.append((route, now))
    adapter = DestinationAuthority()
    delivery = PostgresDelegatedWorkDeliveryStore(store, destination_authority=adapter,
        clock=lambda: NOW + timedelta(seconds=4))
    claim = delivery.claim_next(now=NOW + timedelta(seconds=4))
    assert claim is not None
    assert adapter.checked == [(destination, NOW + timedelta(seconds=4))] * 2


def test_changed_destination_authority_during_claim_does_not_create_a_send(delegated_engine, caplog):
    store, spec, destination, _, current, authority = setup(delegated_engine, 'shared-claim-authority-race')
    admit(store, spec, destination)
    succeed(store, spec)
    class RevokedAuthority:
        calls = 0
        def validate(self, route, *, now):
            self.calls += 1
            if self.calls > 1:
                raise ValueError('PRIVATE revoked account details')
    adapter = RevokedAuthority()
    delivery = PostgresDelegatedWorkDeliveryStore(store, destination_authority=adapter)
    assert delivery.claim_next(now=NOW + timedelta(seconds=4)) is None
    assert adapter.calls == 2
    assert 'PRIVATE revoked account details' not in caplog.text
    with store.delivery_transaction() as connection:
        assert connection.scalar(sa.select(sa.func.count()).select_from(operational_checkpoints).where(
            operational_checkpoints.c.thread_id == delivery._delivery_thread(spec.work_id))) == 0


def test_rejected_summary_does_not_starve_a_later_authorized_result(delegated_engine, caplog):
    store, first, destination, _, current, authority = setup(delegated_engine, 'shared-claim-starvation')
    admit(store, first, destination)
    succeed(store, first)
    second = first.model_copy(update={'work_id': first.work_id + ':next'})
    next_destination = replace(destination, origin_message_id='telegram:42:2')
    admit(store, second, next_destination)
    succeed(store, second)
    class SelectiveAuthority:
        def validate(self, route, *, now):
            if route.origin_message_id == destination.origin_message_id:
                raise ValueError('PRIVATE unavailable original route')
    delivery = PostgresDelegatedWorkDeliveryStore(store, destination_authority=SelectiveAuthority())
    claim = delivery.claim_next(now=NOW + timedelta(seconds=4))
    assert claim is not None and claim.work_id == second.work_id
    assert canonical_sha256({'work_id': first.work_id}) in caplog.text
    assert 'PRIVATE unavailable original route' not in caplog.text
    with store.delivery_transaction() as connection:
        assert connection.scalar(sa.select(sa.func.count()).select_from(operational_checkpoints).where(
            operational_checkpoints.c.thread_id == delivery._delivery_thread(first.work_id))) == 0


def test_concurrent_explicit_artifact_claim_and_restart_never_replay(delegated_engine):
    from tests.postgres.test_saved_work_artifact_delivery import saved_chain
    store, spec, delivery, bindings, authority, summary = saved_chain(delegated_engine, 'shared-artifact-concurrency')
    with ThreadPoolExecutor(max_workers=2) as pool:
        claims = list(pool.map(lambda _: delivery.claim_next(now=NOW + timedelta(seconds=14),
            lease_seconds=1, saved_document_work_id=spec.work_id), range(2)))
    claim, = [item for item in claims if item is not None]
    assert claim.artifact_sha256 is not None
    restarted = PostgresDelegatedWorkDeliveryStore(store,
        destination_authority=delivery._destination_authority, clock=lambda: NOW + timedelta(seconds=16))
    assert restarted.claim_next(now=NOW + timedelta(seconds=16), saved_document_work_id=spec.work_id) is None
    assert restarted.status(spec.work_id, **authority) == 'delivery_ambiguous'
    assert restarted.claim_next(now=NOW + timedelta(seconds=180), saved_document_work_id=spec.work_id) is None


def test_document_destination_cannot_substitute_another_owner(delegated_engine, monkeypatch):
    from types import SimpleNamespace
    from uuid import UUID
    store, spec, destination, _, current, authority = setup(delegated_engine, 'shared-document-owner')
    wrong_destination = replace(destination, owner_principal_id=UUID(int=99), principal_binding_id=UUID(int=98))
    result = SimpleNamespace(binding={'channel': 'telegram_private',
        'owner_principal_id': str(authority['owner_principal_id']),
        'principal_binding_id': str(authority['principal_binding_id']),
        'destination': wrong_destination.to_payload()})
    class DestinationAuthority:
        def accepts_route(self, route):
            return True
        def validate(self, route, *, now):
            pytest.fail('a mismatched document owner must be rejected before channel authority')
    delivery = PostgresDelegatedWorkDeliveryStore(store, destination_authority=DestinationAuthority())
    monkeypatch.setattr(delivery, "_documents", SimpleNamespace(load=lambda work_id, *, connection: result))
    with pytest.raises(ValueError, match='destination owner differs'):
        delivery.authorize_delivery('document-task:wrong-owner', **authority)


@pytest.mark.parametrize("kind", ["summary", "document"])
@pytest.mark.parametrize("committed", [False, True])
@pytest.mark.parametrize("losses", [1, 2])
def test_receipt_write_interruption_recovers_without_resending(delegated_engine, monkeypatch, kind, committed, losses):
    from contextlib import contextmanager
    from sqlalchemy.exc import OperationalError
    from eva.adapters.connectors.telegram import TelegramProactiveDelivery
    from eva.operations.delegated_work_delivery import DelegatedWorkDeliveryWorker

    label = f"receipt-{kind}-{committed}-{losses}"
    if kind == "document":
        from tests.postgres.test_saved_work_artifact_delivery import saved_chain
        store, spec, delivery, _, authority, _ = saved_chain(delegated_engine, label)
        requested = spec.work_id
    else:
        store, spec, destination, delivery, _, authority = setup(delegated_engine, label)
        admit(store, spec, destination)
        succeed(store, spec)
        requested = None
    clock = lambda: NOW + timedelta(seconds=14)
    sent = []
    interrupted = []
    transaction = store.delivery_transaction

    @contextmanager
    def lose_response():
        fail = bool(sent) and len(interrupted) < losses
        with transaction() as connection:
            yield connection
            if fail:
                interrupted.append(True)
                if not committed:
                    raise OperationalError(None, None, ConnectionError())
        if fail:
            raise ConnectionError("ack committed, response lost")

    monkeypatch.setattr(store, "delivery_transaction", lose_response)

    def send(text, *, expected_chat_id, reply_to_message_id):
        sent.append((expected_chat_id, reply_to_message_id))
        return "telegram:42:91"

    transport = TelegramProactiveDelivery(bot_token="123456:fixture", chat_id="42")
    monkeypatch.setattr(transport, "deliver_text", send)
    monkeypatch.setattr(transport, "deliver_document", send)
    worker = DelegatedWorkDeliveryWorker(delivery, transport, clock=clock)
    assert worker.run_once(saved_document_work_id=requested) == "acknowledged"
    assert interrupted == [True] * losses
    restarted = PostgresDelegatedWorkDeliveryStore(store,
        destination_authority=delivery._destination_authority, clock=clock)
    assert restarted.status(spec.work_id, **authority) == "delivery_acknowledged"
    assert DelegatedWorkDeliveryWorker(restarted, transport, clock=clock).run_once(
        saved_document_work_id=requested) == "idle"
    assert sent == [("42", 1)]
    with store.delivery_transaction() as connection:
        receipts = connection.scalars(sa.select(operational_events.c.payload).where(
            operational_events.c.tenant_id == store.scope.tenant_id,
            operational_events.c.installation_id == store.scope.installation_id,
            operational_events.c.event_type == "DELEGATED_DELIVERY_ACKNOWLEDGED"))
        assert [event["data"]["receipt"] for event in receipts].count("telegram:42:91") == 1


@pytest.mark.parametrize("conflict", ["expired", "different", "unreachable"])
def test_worker_claims_success_only_on_matching_receipt(delegated_engine, monkeypatch, conflict):
    from eva.adapters.connectors.telegram import TelegramProactiveDelivery
    from eva.operations.delegated_work_delivery import DelegatedWorkDeliveryWorker

    store, spec, dest, delivery, _, authority = setup(delegated_engine, "conflict-" + conflict)
    admit(store, spec, dest)
    succeed(store, spec)
    now = [NOW + timedelta(seconds=4)]
    sent, writes = [], []
    record = delivery.acknowledge

    def send(text, **kwargs):
        sent.append(text)
        if conflict == "expired":
            now[0] += timedelta(seconds=121)
        return "telegram:42:91"

    def lose_response(claim, receipt, **kwargs):
        writes.append(receipt)
        record(claim, "telegram:42:92" if conflict == "different" and len(writes) == 1 else receipt, **kwargs)
        raise ConnectionError("response lost")

    transport = TelegramProactiveDelivery(bot_token="123456:fixture", chat_id="42")
    monkeypatch.setattr(transport, "deliver_text", send)
    monkeypatch.setattr(delivery, "acknowledge", lose_response)
    worker = DelegatedWorkDeliveryWorker(delivery, transport, clock=lambda: now[0])
    assert worker.run_once() == "ambiguous"
    assert len(writes) == (3 if conflict == "unreachable" else 2)
    assert delivery.status(spec.work_id, **authority) == (
        "delivery_ambiguous" if conflict == "expired" else "delivery_acknowledged")
    assert worker.run_once() == "idle"
    assert len(sent) == 1


def test_rejected_page_cannot_permanently_hide_later_results(delegated_engine):
    store, first, destination, _, _, _ = setup(delegated_engine, 'private-queue-pages')
    blocked = True

    class SelectiveAuthority:
        def validate(self, route, *, now):
            if blocked and route.telegram_message_id == 1:
                raise ValueError('unavailable destination')

    delivery = PostgresDelegatedWorkDeliveryStore(store, destination_authority=SelectiveAuthority())
    for i in range(33):
        spec = first.model_copy(update={'work_id': f'{first.work_id}:{i:02}'})
        admit(store, spec, destination if i < 32 else replace(destination, origin_message_id='telegram:42:2'))
        succeed(store, spec)
    now = NOW + timedelta(seconds=4)
    for _ in range(2):
        assert delivery.claim_next(now=now) is None
    claim = delivery.claim_next(now=now)
    assert claim is not None and claim.work_id == spec.work_id
    assert delivery.acknowledge(claim, 'telegram:42:3', now=now) == 'acknowledged'
    blocked = False
    recovered = delivery.claim_next(now=now)
    assert recovered is not None and recovered.work_id == first.work_id + ':00'


@pytest.mark.parametrize("kind", ["summary", "document"])
@pytest.mark.parametrize("revoke", [False, True])
def test_authority_read_recovers_before_dispatch_and_rechecks_binding(
        delegated_engine, monkeypatch, kind, revoke):
    from contextlib import contextmanager
    from sqlalchemy.exc import OperationalError
    from eva.adapters.connectors.telegram import TelegramProactiveDelivery
    from eva.application.telegram_ingress import TelegramPrincipalBindings
    from eva.operations.delegated_work_delivery import DelegatedWorkDeliveryWorker

    label = f"read-recovery-{kind}-{revoke}"
    if kind == "document":
        from tests.postgres.test_saved_work_artifact_delivery import saved_chain
        store, spec, delivery, bindings, owner, _ = saved_chain(delegated_engine, label)
        requested = spec.work_id
    else:
        store, spec, destination, delivery, bindings, owner = setup(delegated_engine, label)
        admit(store, spec, destination)
        succeed(store, spec)
        requested = None

    claim_next = delivery.claim_next
    transaction = store.delivery_transaction
    losses, sent = [], []

    @contextmanager
    def interrupted():
        if len(losses) < 2:
            losses.append(1)
            if revoke:
                bindings[0] = TelegramPrincipalBindings(())
            raise OperationalError(None, None, ConnectionError())
        with transaction() as connection:
            yield connection

    def claim_then_interrupt(**kwargs):
        claim = claim_next(**kwargs)
        assert claim is not None
        monkeypatch.setattr(store, "delivery_transaction", interrupted)
        return claim

    def send(text, *, expected_chat_id, reply_to_message_id):
        sent.append((expected_chat_id, reply_to_message_id))
        return "telegram:42:91"

    monkeypatch.setattr(delivery, "claim_next", claim_then_interrupt)
    transport = TelegramProactiveDelivery(bot_token="123456:fixture", chat_id="42")
    monkeypatch.setattr(transport, "deliver_text", send)
    monkeypatch.setattr(transport, "deliver_document", send)
    now = NOW + timedelta(seconds=14)
    worker = DelegatedWorkDeliveryWorker(delivery, transport, clock=lambda: now)
    assert worker.run_once(saved_document_work_id=requested) == ("ambiguous" if revoke else "acknowledged")
    assert len(losses) == 2
    assert sent == ([] if revoke else [("42", 1)])
    if not revoke:
        assert delivery.status(spec.work_id, **owner) == "delivery_acknowledged"
    assert claim_next(now=now + timedelta(seconds=180), saved_document_work_id=requested) is None


def test_missing_document_is_rechecked_on_later_explicit_request(delegated_engine, monkeypatch):
    from eva.adapters.postgres import saved_work_artifacts as artifacts
    from tests.postgres.test_saved_work_artifact_delivery import saved_chain

    _, spec, delivery, _, _, _ = saved_chain(delegated_engine, "late-document")
    now = NOW + timedelta(seconds=14)
    with monkeypatch.context() as missing:
        missing.setattr(artifacts, "saved_work_artifacts", lambda *args: None)
        assert delivery.claim_next(now=now, saved_document_work_id=spec.work_id) is None
    assert delivery.claim_next(now=now) is None
    claim = delivery.claim_next(now=now, saved_document_work_id=spec.work_id)
    assert claim is not None and claim.artifact_sha256
    assert delivery.claim_next(now=now, saved_document_work_id=spec.work_id) is None
