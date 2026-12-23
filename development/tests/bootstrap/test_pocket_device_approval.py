"""Synthetic owner/device bindings exercise the approval policy without sending."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from threading import Barrier, Lock
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest
from sqlalchemy import create_engine

from eva.adapters.postgres.operational_timeline import CheckpointConflict, TimelineNotFound
from eva.application.conversation import ConversationTurn
from eva.bootstrap.pocket_device_approval import (
    PocketDeviceApproval, PocketDeviceApprovalError, PocketPairing, _token,
)
from eva.adapters.postgres.operational_timeline import CheckpointState, TimelineEvent


class FakeTimeline:
    """Atomic synthetic store adapter, no calls to a configured database."""

    def __init__(self):
        self.rows = {}
        self.lock = Lock()

    def create_thread(self, *, thread_id, checkpoint_id, occurred_at, data, event_type, phase, deadline):
        with self.lock:
            if thread_id in self.rows:
                raise CheckpointConflict("duplicate")
            state = CheckpointState(thread_id, checkpoint_id, None, phase, "active",
                0, None, deadline, 1, occurred_at)
            self.rows[thread_id] = (state, (self.event(state, data, event_type),))
            return state

    def transition(self, *, thread_id, expected_revision, checkpoint_id, phase, status,
                   event_type, occurred_at, data, deadline, retry_count, require_unexpired):
        with self.lock:
            current, events = self.rows[thread_id]
            if (current.revision != expected_revision or
                    (require_unexpired and (current.deadline is None or occurred_at >= current.deadline))):
                raise CheckpointConflict("conflict")
            state = replace(current, revision=current.revision + 1, phase=phase, status=status,
                retry_count=retry_count, checkpoint_id=checkpoint_id, deadline=deadline, updated_at=occurred_at)
            self.rows[thread_id] = (state, (*events, self.event(state, data, event_type)))
            return state

    def load(self, thread_id):
        with self.lock:
            if thread_id not in self.rows:
                raise TimelineNotFound("not found")
            return self.rows[thread_id]

    @staticmethod
    def event(state, data, event_type):
        return TimelineEvent(uuid4(), state.thread_id, state.revision, state.checkpoint_id,
            None, event_type, {"data": data}, "a" * 64, state.updated_at)


@pytest.fixture
def device(monkeypatch):
    stamp = [datetime(2026, 12, 4, 15, 0, tzinfo=UTC)]
    owner = [uuid4()]
    trusted = [True]
    pairing = PocketPairing.from_owner_pocket_record(
        grant_id=f"aps_{uuid4().hex}", form_factor="owner_pocket",
        expires_at_epoch=int((stamp[0] + timedelta(days=90)).timestamp()),
    )
    pairings = {pairing.device_id: pairing}
    fixture = FakeTimeline()
    store = PocketDeviceApproval(create_engine("postgresql+psycopg://localhost/synthetic"),
        tenant_id="test-tenant", installation_id="test-install",
        load_pairing=pairings.get, current_owner_binding=lambda: owner[0],
        verify_telegram_owner=lambda _turn, user, _chat: owner[0] if trusted[0] and user == 100 else None,
        clock=lambda: stamp[0])
    monkeypatch.setattr(store.timeline, "load_with_events", fixture.load)
    monkeypatch.setattr(store.timeline, "create_thread", fixture.create_thread)
    monkeypatch.setattr(store.timeline, "transition", fixture.transition)
    return store, fixture, pairing, pairings, stamp, owner, trusted


def confirm(store, code, word="JA", *, user=100, chat="100", source=None):
    principal = f"telegram:{user}"
    turn = ConversationTurn.private("test-tenant", "test-install", principal,
        source or principal, "fixture-message", f"POCKET {word} {code}", "2026-12-04T15:00:00Z")
    return store.confirm_message(turn, telegram_user_id=user, chat_id=chat)


def test_one_confirmation_is_pairing_bound_replay_safe_and_not_logged(device):
    store, timeline, pairing, _, _, _, _ = device
    with pytest.raises(PocketDeviceApprovalError):
        store.require_current(pairing)
    challenge = store.begin(pairing)
    assert challenge.code not in repr(challenge)
    with pytest.raises(PocketDeviceApprovalError, match="already exists"):
        store.begin(pairing)
    assert confirm(store, challenge.code) == "approved"
    assert confirm(store, challenge.code) == "invalid"
    assert store.require_current(pairing).device_id == pairing.device_id
    assert challenge.code not in repr(timeline.rows)
    assert pairing.pairing_id.hex not in repr(timeline.rows)


def test_genuine_owner_private_telegram_required_and_ordinary_messages_are_untouched(device):
    store, _, pairing, _, _, _, trusted = device
    challenge = store.begin(pairing)
    assert confirm(store, challenge.code, user=101, chat="101") == "invalid"
    assert confirm(store, challenge.code, chat="-100") == "invalid"
    assert confirm(store, challenge.code, source="dashboard:fixture") == "invalid"
    trusted[0] = False
    assert confirm(store, challenge.code) == "invalid"
    trusted[0] = True
    assert confirm(store, challenge.code, word="NEE") == "denied"
    assert confirm(store, challenge.code) == "invalid"
    ordinary = ConversationTurn.private("test-tenant", "test-install", "telegram:100",
        "telegram:100", "fixture-message", "Pocket staat aan.", "2026-12-04T15:00:00Z")
    assert store.confirm_message(ordinary, telegram_user_id=100, chat_id="100") is None
    malformed = replace(ordinary, text="POCKET JA\nverkeerde code")
    assert store.confirm_message(malformed, telegram_user_id=100, chat_id="100") == "invalid"


def test_rate_limit_and_expired_code_cannot_approve(device):
    store, _, pairing, _, stamp, _, _ = device
    challenge = store.begin(pairing)
    for _ in range(3):
        assert confirm(store, _token(pairing.device_id)) == "invalid"
    assert confirm(store, challenge.code) == "invalid"
    with pytest.raises(PocketDeviceApprovalError, match="already exists"):
        store.begin(pairing)
    stamp[0] = challenge.expires_at
    assert confirm(store, challenge.code) == "invalid"
    stamp[0] = challenge.expires_at + timedelta(minutes=1)
    renewed = store.begin(pairing)
    stamp[0] = renewed.expires_at
    assert confirm(store, renewed.code) == "invalid"


def test_real_unpair_is_immediate_and_revoke_cannot_target_another_generation(device):
    store, _, pairing, pairings, stamp, owner, _ = device
    challenge = store.begin(pairing)
    assert confirm(store, challenge.code) == "approved"
    pairings.pop(pairing.device_id)
    with pytest.raises(PocketDeviceApprovalError, match="pairing is not current"):
        store.require_current(pairing)
    assert store.revoke(pairing)
    assert not store.revoke(pairing)
    replacement = replace(pairing, pairing_id=uuid4())
    pairings[replacement.device_id] = replacement
    stamp[0] += timedelta(minutes=2)
    assert confirm(store, store.begin(replacement).code) == "approved"
    assert not store.revoke(pairing)
    assert store.require_current(replacement).device_id == replacement.device_id
    owner[0] = uuid4()
    with pytest.raises(PocketDeviceApprovalError, match="approval is not current"):
        store.require_current(replacement)


def test_approval_expires_and_can_be_explicitly_renewed(device):
    store, _, pairing, _, stamp, _, _ = device
    assert confirm(store, store.begin(pairing).code) == "approved"
    grant = store.require_current(pairing)
    stamp[0] = grant.expires_at
    with pytest.raises(PocketDeviceApprovalError, match="not current"):
        store.require_current(pairing)
    assert confirm(store, store.begin(pairing).code) == "approved"
    assert store.require_current(pairing).expires_at > grant.expires_at


def test_late_approval_cannot_outlive_pairing_or_renew_after_unpair(device):
    store, _, pairing, pairings, stamp, _, _ = device
    pairing = replace(pairing, expires_at=stamp[0] + timedelta(days=30))
    pairings[pairing.device_id] = pairing
    stamp[0] += timedelta(days=2)
    assert confirm(store, store.begin(pairing).code) == "approved"
    grant = store.require_current(pairing)
    assert grant.expires_at == pairing.expires_at
    assert grant.expires_at - stamp[0] == timedelta(days=28)
    stamp[0] = pairing.expires_at
    with pytest.raises(PocketDeviceApprovalError, match="pairing is not current"):
        store.require_current(pairing)
    with pytest.raises(PocketDeviceApprovalError, match="pairing is not current"):
        store.begin(pairing)


def test_open_challenge_expires_with_pairing(device):
    store, _, pairing, pairings, stamp, _, _ = device
    pairing = replace(pairing, expires_at=stamp[0] + timedelta(seconds=30))
    pairings[pairing.device_id] = pairing
    challenge = store.begin(pairing)
    assert challenge.expires_at == pairing.expires_at
    stamp[0] = challenge.expires_at
    assert confirm(store, challenge.code) == "invalid"


def test_parallel_confirmation_can_commit_only_once(device):
    store, _, pairing, _, _, _, _ = device
    challenge = store.begin(pairing)
    gate = Barrier(2)

    def verify():
        gate.wait(2)
        return confirm(store, challenge.code)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = [pool.submit(verify), pool.submit(verify)]
        assert sorted(result.result(timeout=3) for result in results) == ["approved", "invalid"]


def test_post_revocation_new_issue_is_rate_limited(device):
    store, _, pairing, _, stamp, _, _ = device
    store.begin(pairing)
    assert store.revoke(pairing)
    with pytest.raises(PocketDeviceApprovalError, match="Wait"):
        store.begin(pairing)
    stamp[0] += timedelta(minutes=1)
    assert store.begin(pairing).expires_at > stamp[0]


def test_only_canonical_exact_owner_pocket_grant_is_adapted():
    grant = uuid4()
    record = PocketPairing.from_owner_pocket_record(
        grant_id=f"aps_{grant.hex}", form_factor="owner_pocket", expires_at_epoch=2_000_000_000,
    )
    assert record.device_id == record.pairing_id == grant
    for invalid_id, form in (
        (grant.hex, "owner_pocket"), (f"aps_{grant.hex}", "main_screen"),
        (f"aps_{grant.hex.upper()}", "owner_pocket"),
        ("ordinary-browser-cookie", "owner_pocket"),
    ):
        with pytest.raises(PocketDeviceApprovalError, match="concrete owner Pocket"):
            PocketPairing.from_owner_pocket_record(
                grant_id=invalid_id, form_factor=form, expires_at_epoch=2_000_000_000,
            )


@pytest.mark.parametrize("route", ["approved", "denied", "unbound", "group", "disabled", "broken", "expired"])
def test_private_pocket_confirmation_stays_out_of_telegram_history(device, route):
    from eva.application.memory_audience import MemoryAudience
    from eva.application.telegram_ingress import (
        TelegramCoreReply,
        TelegramInboundMessage,
        TelegramIngressJob,
        TelegramIngressWorker,
        TelegramPrincipalBinding,
        TelegramPrincipalBindings,
    )
    from eva.bootstrap.telegram_ingress import _pocket_confirmation_handler

    approval, timeline, pairing, _, stamp, owner, _ = device
    challenge = approval.begin(pairing)
    now = stamp[0]
    if route == "expired":
        stamp[0] = challenge.expires_at
    command = "NEE" if route == "denied" else "JA"
    sender = 101 if route == "unbound" else 100
    chat = "-42" if route == "group" else str(sender)
    update = TelegramInboundMessage(10, chat, 20, sender, now, f"/Pocket {command} {challenge.code}")
    principal = "mapped-private-owner"
    seen = []
    replies = []
    handlers = []

    class Provider:
        def poll(self, *, offset: int) -> tuple[TelegramInboundMessage, ...]:
            return (update,)

        def send_reply(self, message: TelegramInboundMessage, text: str) -> str:
            assert message.text == "[Pocket-bevestiging]"
            assert challenge.code not in text
            replies.append(text)
            return "30"

    class Core:
        def respond(
            self, message: TelegramInboundMessage, *,
            principal_id: str, audience: MemoryAudience,
        ) -> TelegramCoreReply:
            pytest.fail("A Pocket confirmation must not go into conversation")

        def stop_pending(
            self, message: TelegramInboundMessage, *, stop_message: TelegramInboundMessage,
            principal_id: str, audience: MemoryAudience,
        ) -> None:
            pytest.fail("A Pocket confirmation is not a stop request")

    class Store:
        def next_offset(self) -> int:
            return 0

        def reject(self, message: TelegramInboundMessage, *, reason: str) -> str:
            seen.append((message.text, reason))
            return "rejected"

        def admit(
            self, message: TelegramInboundMessage, *, principal_id: str, private_grant: str | None = None,
        ) -> TelegramIngressJob:
            seen.append((message.text, principal_id))
            return TelegramIngressJob(message, principal_id, "admitted", 1)

        def reject_admitted(self, job: TelegramIngressJob, *, reason: str, now: datetime) -> str:
            pytest.fail("Group confirmation must be rejected before admission")

        def prepare_reply(
            self, job: TelegramIngressJob, reply: TelegramCoreReply, *, now: datetime,
        ) -> TelegramIngressJob:
            return replace(job, reply=reply)

        def fail_processing(self, job: TelegramIngressJob, error: Exception, *, now: datetime) -> None:
            pytest.fail("A handled confirmation must not enter the processing retry path")

        def claim_delivery(self, job: TelegramIngressJob, *, now: datetime) -> TelegramIngressJob:
            return job

        def acknowledge_delivery(
            self, job: TelegramIngressJob, provider_message_id: str, *, now: datetime,
        ) -> None:
            assert provider_message_id == "30"

        def mark_delivery_ambiguous(
            self, job: TelegramIngressJob, error: Exception, *, now: datetime,
        ) -> None:
            pytest.fail("The synthetic delivery always returns a receipt")

    def verifier(turn, user, observed_chat):
        assert turn.audience.principal_id == principal
        assert turn.principal_id == principal
        handlers.append((user, observed_chat))
        if route == "broken":
            raise RuntimeError(turn.text)
        return owner[0]

    approval._verify_telegram_owner = verifier
    handler = _pocket_confirmation_handler(
        approval, tenant_id="test-tenant", installation_id="test-install",
    )
    bindings = TelegramPrincipalBindings((
        TelegramPrincipalBinding(100, principal, ("-42", "100"), str(owner[0])),
    ))
    worker = TelegramIngressWorker(
        Provider(), Core(), Store(), bindings,
        pocket_confirmation=None if route == "disabled" else handler,
    )

    assert worker.run_once() == "processed"
    assert seen and challenge.code not in repr(seen)
    assert challenge.code not in repr(timeline.rows)
    if route == "approved":
        assert approval.require_current(pairing)
        assert replies == ["Dit Pocket-toestel is als privé bevestigd."]
    else:
        with pytest.raises(PocketDeviceApprovalError):
            approval.require_current(pairing)
    if route in {"unbound", "group"}:
        assert handlers == [] and replies == []
    elif route == "denied":
        assert replies == ["De Pocket-aanvraag is afgewezen."]
    elif route == "broken":
        assert replies == ["De Pocket-bevestiging is tijdelijk niet te controleren."]
    elif route == "expired":
        assert "ongeldig, verlopen of al verwerkt" in replies[0]
    elif route == "disabled":
        assert replies == ["Privé-Pocket bevestigen is nog niet beschikbaar."]
