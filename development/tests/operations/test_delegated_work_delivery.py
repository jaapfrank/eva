from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from eva.operations.delegated_work_delivery import DelegatedWorkDeliveryWorker, result_messages

NOW = datetime(2026, 9, 22, tzinfo=UTC)


class Store:
    def __init__(self, output='Resultaat met bron'):
        self.claim = SimpleNamespace(work_id='work:example', owner_principal_id='owner',
            principal_binding_id='binding', operation_id='operation', deadline=NOW+timedelta(seconds=120))
        self.result = SimpleNamespace(operation_id='operation', output=output,
            outcome='completed', destination=SimpleNamespace(chat_id='42', telegram_message_id=1))
        self.calls = []
    def claim_next(self, **kwargs):
        self.calls.append('claim')
        return self.claim
    def authorize_delivery(self, *args, **kwargs):
        self.calls.append('authorize')
        return self.result
    def acknowledge(self, claim, receipt, **kwargs):
        self.calls.append(('ack', receipt))
        return 'acknowledged'
    def mark_ambiguous(self, claim, code, **kwargs):
        self.calls.append(('ambiguous', code))


@pytest.mark.parametrize('output', ['Kort resultaat', '😀Bron\n'*6000])
def test_complete_result_preserved_in_bounded_messages(output):
    messages = result_messages('work:example', output)
    assert ''.join(messages) == output
    assert all(len(message.encode('utf-16-le')) // 2 <= 4096 for message in messages)


def test_claim_precedes_effect_and_all_parts_precede_ack():
    store = Store('a'*7000)
    def send(text, *, expected_chat_id, reply_to_message_id):
        assert store.calls[0] == 'claim'
        assert expected_chat_id == '42'
        assert reply_to_message_id == 1
        store.calls.append('send')
        return 'telegram:42:7'
    worker = DelegatedWorkDeliveryWorker(store, SimpleNamespace(deliver_text=send), clock=lambda:NOW)
    assert worker.run_once() == 'acknowledged'
    assert store.calls.count('send') == 3
    assert store.calls[-1] == ('ack', 'telegram:42:7')


def test_revocation_between_parts_stops_remaining_result():
    store = Store('a'*7000)
    sent = []
    def send(text, **kwargs):
        sent.append(text)
        store.result = None
        return 'telegram:42:7'
    worker = DelegatedWorkDeliveryWorker(store, SimpleNamespace(deliver_text=send), clock=lambda:NOW)
    assert worker.run_once() == 'ambiguous'
    assert len(sent) == 1
    assert not any(isinstance(item, tuple) and item[0] == 'ack' for item in store.calls)


def test_unknown_acceptance_never_retries_in_worker():
    store = Store()
    sent = []
    def send(*args, **kwargs):
        sent.append(1)
        raise TimeoutError('sensitive transport detail')
    worker = DelegatedWorkDeliveryWorker(store, SimpleNamespace(deliver_text=send), clock=lambda:NOW)
    assert worker.run_once() == 'ambiguous'
    assert sent == [1]
    assert store.calls[-1] == ('ambiguous', 'TimeoutError')


def test_expired_claim_cannot_send_another_part():
    store = Store('a'*7000)
    now = [NOW]
    sent = []
    def send(*args, **kwargs):
        sent.append(1)
        now[0] = store.claim.deadline
        return 'telegram:42:7'
    worker = DelegatedWorkDeliveryWorker(store, SimpleNamespace(deliver_text=send), clock=lambda:now[0])
    assert worker.run_once() == 'ambiguous'
    assert sent == [1]


def test_ack_failure_does_not_repeat_the_provider_effect():
    store = Store()
    sent = []
    def send(*args, **kwargs):
        sent.append(1)
        return 'telegram:42:7'
    def unavailable(*args, **kwargs):
        raise ConnectionError('database receipt uncertain')
    store.acknowledge = unavailable
    worker = DelegatedWorkDeliveryWorker(store, SimpleNamespace(deliver_text=send), clock=lambda:NOW)
    assert worker.run_once() == 'ambiguous'
    assert sent == [1]
    assert store.calls[-1] == ('ambiguous', 'ConnectionError')


def test_short_saved_reply_reaches_chat_without_internal_work_envelope():
    text = "UniFi is al aangesloten via Home Assistant. Ik kan de gegevens daar lezen."
    assert result_messages("work:private-internal-id", text) == (text,)


def _receipt_worker(store, send, clock):
    from eva.adapters.connectors.telegram import TelegramProactiveDelivery
    from unittest.mock import create_autospec
    transport = create_autospec(TelegramProactiveDelivery, instance=True)
    transport.deliver_text.side_effect = send
    return DelegatedWorkDeliveryWorker(store, transport, clock=clock)


def test_multipart_ack_failure_only_retries_the_final_receipt_with_fresh_time(monkeypatch):
    store = Store('a' * 7000)
    now = [NOW]
    sent, writes = [], []

    def send(text, **kwargs):
        sent.append(text)
        return 'telegram:42:' + str(len(sent))

    def acknowledge(claim, receipt, **kwargs):
        writes.append((claim, receipt, kwargs['now']))
        if len(writes) == 1:
            now[0] = claim.deadline
            raise TimeoutError('transaction aborted')
        return 'ambiguous' if kwargs['now'] >= claim.deadline else 'acknowledged'

    monkeypatch.setattr(store, 'acknowledge', acknowledge)
    worker = _receipt_worker(store, send, lambda: now[0])
    assert worker.run_once() == 'ambiguous'
    assert writes == [(store.claim, 'telegram:42:3', NOW), (store.claim, 'telegram:42:3', store.claim.deadline)]
    assert ''.join(sent) == store.result.output


def test_ack_content_conflict_is_never_retried(monkeypatch):
    store = Store()
    writes = []

    def reject(claim, receipt, **kwargs):
        writes.append(receipt)
        raise ValueError('inconsistent proof')

    monkeypatch.setattr(store, 'acknowledge', reject)
    worker = _receipt_worker(store, lambda *a, **k: 'telegram:42:1', lambda: NOW)
    assert worker.run_once() == 'ambiguous'
    assert writes == ['telegram:42:1']
    assert store.calls[-1] == ('ambiguous', 'ValueError')


def test_database_loss_cannot_replay_or_leak_provider_details(monkeypatch, caplog):
    store = Store()
    sent, writes = [], []

    def lost(*args, **kwargs):
        writes.append(1)
        raise ConnectionError('private database connection detail')

    def send(text, **kwargs):
        sent.append(text)
        return 'telegram:42:2'

    monkeypatch.setattr(store, 'acknowledge', lost)
    monkeypatch.setattr(store, 'mark_ambiguous', lost)
    assert _receipt_worker(store, send, lambda: NOW).run_once() == 'ambiguous'
    assert len(sent) == 1 and len(writes) == 4
    assert 'ConnectionError' in caplog.text
    assert 'private database connection detail' not in caplog.text


@pytest.mark.parametrize("outcome", ["recovered", "expired", "revoked", "unavailable"])
def test_authority_interruption_after_first_part_never_replays_that_part(monkeypatch, outcome):
    store = Store("a" * 3000 + "b" * 3000 + "c" * 1000)
    now = [NOW]
    sent = []
    interrupted = []
    original = store.authorize_delivery

    def authorize(*args, **kwargs):
        if outcome == "revoked" and interrupted:
            return None
        if len(sent) == 1 and (not interrupted or outcome == "unavailable"):
            interrupted.append(True)
            if outcome == "expired":
                now[0] = store.claim.deadline
            raise ConnectionError("read interrupted")
        return original(*args, **kwargs)

    def send(text, **kwargs):
        sent.append(text)
        return f"telegram:42:{len(sent)}"

    monkeypatch.setattr(store, "authorize_delivery", authorize)
    worker = _receipt_worker(store, send, lambda: now[0])
    assert worker.run_once() == ("acknowledged" if outcome == "recovered" else "ambiguous")
    assert len(interrupted) == (3 if outcome == "unavailable" else 1)
    if outcome == "recovered":
        assert "".join(sent) == store.result.output
        assert store.calls[-1] == ("ack", f"telegram:42:{len(sent)}")
    else:
        assert len(sent) == 1
        assert store.calls[-1][0] == "ambiguous"
