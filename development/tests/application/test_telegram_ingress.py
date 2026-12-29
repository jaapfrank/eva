from __future__ import annotations

from datetime import UTC, datetime
import hashlib
from uuid import UUID
from typing import Never

from eva.application.telegram_pairing import TelegramPairingResponder
import pytest

from eva.application.conversation import GroundedReply
from eva.application.telegram_ingress import (
    TelegramCoreReply,
    TelegramInboundMessage,
    TelegramIngressJob,
    TelegramIngressWorker,
    TelegramPrincipalBinding,
    TelegramPrincipalBindings,
    TelegramProviderRateLimited,
)
from eva.application.memory_audience import TelegramGroupConsentReference


def _unexpected(*args: object, **kwargs: object) -> Never:
    raise AssertionError((args, kwargs))


class _NoStop:
    stop_pending = _unexpected


class _NoLateRejection:
    reject_admitted = _unexpected


class _NoDelivery:
    prepare_reply = fail_processing = claim_delivery = _unexpected
    acknowledge_delivery = mark_delivery_ambiguous = _unexpected


class _NoPairing(TelegramPairingResponder):
    def __init__(self) -> None:
        pass

    begin = confirm = _unexpected


NOW = datetime(2026, 8, 24, 12, 0, tzinfo=UTC)


def _message(
    update_id: int, sender_id: int, text: str | None = "Hoi"
) -> TelegramInboundMessage:
    return TelegramInboundMessage(
        update_id, str(sender_id), update_id + 100, sender_id, NOW, text
    )


def test_worker_binds_each_sender_to_its_own_principal_and_rejects_unknown() -> None:
    messages = (
        _message(1, 101, "Laat een onderzoeker dit uitzoeken"),
        _message(2, 202),
        _message(3, 303),
    )
    calls: list[tuple[int, str]] = []
    rejected: list[tuple[int, str]] = []
    delivered: list[tuple[int, str]] = []

    class Provider:
        def poll(self, *, offset: int):  # type: ignore[no-untyped-def]
            assert offset == 0
            return messages

        def send_reply(self, message, text):  # type: ignore[no-untyped-def]
            delivered.append((message.update_id, text))
            return f"telegram:{message.chat_id}:900{message.update_id}"

    class Core(_NoStop):
        def respond(self, message, *, principal_id, audience):  # type: ignore[no-untyped-def]
            calls.append((message.update_id, principal_id))
            text = f"Dag {principal_id}"
            import hashlib

            return TelegramCoreReply(
                f"telegram:{message.chat_id}",
                f"telegram:{message.chat_id}:{message.message_id}",
                text,
                hashlib.sha256(text.encode()).hexdigest(),
            )

    class Store(_NoLateRejection):
        def next_offset(self):  # type: ignore[no-untyped-def]
            return 0

        def reject(self, message, *, reason):  # type: ignore[no-untyped-def]
            rejected.append((message.update_id, reason))
            return "rejected"

        def admit(self, message, *, principal_id, private_grant: str | None = None):  # type: ignore[no-untyped-def]
            return TelegramIngressJob(message, principal_id, "ingress_admitted", 1)

        def prepare_reply(self, job, reply, *, now):  # type: ignore[no-untyped-def]
            return TelegramIngressJob(
                job.message, job.principal_id, "reply_prepared", 2, reply
            )

        def fail_processing(self, job, error, *, now):  # type: ignore[no-untyped-def]
            raise AssertionError((job, error, now))

        def claim_delivery(self, job, *, now):  # type: ignore[no-untyped-def]
            return TelegramIngressJob(
                job.message, job.principal_id, "delivery_claimed", 3, job.reply
            )

        def acknowledge_delivery(self, job, provider_message_id, *, now):  # type: ignore[no-untyped-def]
            assert provider_message_id.endswith(f"900{job.message.update_id}")

        def mark_delivery_ambiguous(self, job, error, *, now):  # type: ignore[no-untyped-def]
            raise AssertionError((job, error, now))

    observed: list[tuple[str, str]] = []

    def observe(person: str, chat: str) -> None:
        observed.append((person, chat))
        raise OSError("offline ledger")

    class Commands:
        def handle(  # type: ignore[no-untyped-def]
            self, turn, *, principal_binding_id
        ):
            if principal_binding_id != UUID(
                "44444444-4444-4444-4444-444444444444"
            ):
                return None
            assert turn.principal_id == "person:jaap"
            assert turn.conversation_id == "telegram:101"
            return GroundedReply(
                conversation_id=turn.conversation_id,
                message_id=turn.message_id,
                text="Onderzoek gestart",
                evidence_memory_ids=(),
                generated_at="2026-08-24T12:00:00Z",
                provider="test-command",
            )

    bindings = TelegramPrincipalBindings(
        (
            TelegramPrincipalBinding(
                101,
                "person:jaap",
                ("101",),
                "44444444-4444-4444-4444-444444444444",
            ),
            TelegramPrincipalBinding(202, "person:frank", ("202",)),
        )
    )
    worker = TelegramIngressWorker(  # type: ignore[arg-type]
        Provider(),
        Core(),
        Store(),
        bindings,
        delegated_work_commands=Commands(),
        on_private_delivery=observe,
        tenant_id="11111111-1111-1111-1111-111111111111",
        installation_id="22222222-2222-2222-2222-222222222222",
    )

    assert worker.run_once() == "processed"
    assert observed == [("person:jaap", "101"), ("person:frank", "202")]
    assert calls == [(2, "person:frank")]
    assert delivered == [(1, "Onderzoek gestart"), (2, "Dag person:frank")]
    assert rejected == [(3, "sender_or_chat_not_authorized")]


def test_binding_requires_both_trusted_sender_and_allowed_chat() -> None:
    bindings = TelegramPrincipalBindings(
        (TelegramPrincipalBinding(101, "person:jaap", ("-42", "101")),)
    )

    assert bindings.resolve(101, "101") == "person:jaap"
    assert bindings.resolve(101, "-42") == "person:jaap"
    assert bindings.resolve(101, "999") is None
    assert bindings.resolve(202, "101") is None


def test_one_person_can_bind_multiple_distinct_telegram_accounts() -> None:
    bindings = TelegramPrincipalBindings(
        (
            TelegramPrincipalBinding(101, "person:jaap", ("101",)),
            TelegramPrincipalBinding(404, "person:jaap", ("404",)),
            TelegramPrincipalBinding(202, "person:frank", ("202",)),
        )
    )

    assert bindings.resolve(101, "101") == "person:jaap"
    assert bindings.resolve(404, "404") == "person:jaap"
    assert bindings.resolve(202, "202") == "person:frank"
    assert bindings.resolve(404, "101") is None


def test_dynamic_private_binding_reaches_normal_core_without_static_fallback() -> None:
    original = _message(10, 303, "Ken je mij nog?")
    core_calls = []
    delivered: list[str] = []

    class Provider:
        def poll(self, *, offset):  # type: ignore[no-untyped-def]
            assert offset == 0
            return (original,)

        def send_reply(self, message, text):  # type: ignore[no-untyped-def]
            assert message == original
            delivered.append(text)
            return "telegram:303:910"

    class Core(_NoStop):
        def respond(self, message, *, principal_id, audience):  # type: ignore[no-untyped-def]
            core_calls.append((message, principal_id, audience))
            import hashlib

            text = "Ja, jij bent dezelfde persoon."
            return TelegramCoreReply(
                "telegram:303",
                "telegram:303:110",
                text,
                hashlib.sha256(text.encode()).hexdigest(),
            )

    class Store(_NoLateRejection):
        def next_offset(self):  # type: ignore[no-untyped-def]
            return 0

        def reject(self, message, *, reason):  # type: ignore[no-untyped-def]
            raise AssertionError((message, reason))

        def admit(self, message, *, principal_id, private_grant: str | None = None):  # type: ignore[no-untyped-def]
            assert private_grant == "dynamic"
            assert principal_id == "person:jaap"
            return TelegramIngressJob(message, principal_id, "admitted", 1)

        def prepare_reply(self, job, reply, *, now):  # type: ignore[no-untyped-def]
            return TelegramIngressJob(
                job.message, job.principal_id, "prepared", 2, reply
            )

        def fail_processing(self, *args, **kwargs):  # type: ignore[no-untyped-def]
            raise AssertionError((args, kwargs))

        def claim_delivery(self, job, *, now):  # type: ignore[no-untyped-def]
            return TelegramIngressJob(
                job.message, job.principal_id, "claimed", 3, job.reply
            )

        def acknowledge_delivery(self, job, provider_message_id, *, now):  # type: ignore[no-untyped-def]
            assert provider_message_id == "telegram:303:910"

        def mark_delivery_ambiguous(self, *args, **kwargs):  # type: ignore[no-untyped-def]
            raise AssertionError((args, kwargs))

    class DynamicBindings:
        def resolve(self, *, telegram_user_id, chat_id):  # type: ignore[no-untyped-def]
            assert (telegram_user_id, chat_id) == (303, "303")
            return "person:jaap"

    static_bindings = TelegramPrincipalBindings(
        (TelegramPrincipalBinding(101, "person:jaap", ("101",)),)
    )
    assert static_bindings.resolve(303, "303") is None
    worker = TelegramIngressWorker(
        Provider(),
        Core(),
        Store(),
        static_bindings,
        dynamic_bindings=DynamicBindings(),
    )  # type: ignore[arg-type]

    assert worker.run_once() == "processed"
    assert len(core_calls) == 1
    assert core_calls[0][1] == "person:jaap"
    assert core_calls[0][2].kind == "private_person"
    assert core_calls[0][2].principal_id == "person:jaap"
    assert delivered == ["Ja, jij bent dezelfde persoon."]


def test_group_only_static_sender_conflicts_with_private_dynamic_binding() -> None:
    message = _message(29, 404, "Dit ben ik privé")
    rejected: list[tuple[int, str]] = []

    class Provider:
        def poll(self, *, offset):  # type: ignore[no-untyped-def]
            return (message,)

        def send_reply(self, message, text):  # type: ignore[no-untyped-def]
            raise AssertionError((message, text))

    class Core(_NoStop):
        def respond(self, *args, **kwargs):  # type: ignore[no-untyped-def]
            raise AssertionError((args, kwargs))

    class Store(_NoDelivery, _NoLateRejection):
        def next_offset(self):  # type: ignore[no-untyped-def]
            return 0

        def reject(self, message, *, reason):  # type: ignore[no-untyped-def]
            rejected.append((message.update_id, reason))
            return "rejected"

        def admit(self, *args, **kwargs):  # type: ignore[no-untyped-def]
            raise AssertionError((args, kwargs))

    class DynamicBindings:
        def resolve(self, *, telegram_user_id, chat_id):  # type: ignore[no-untyped-def]
            assert (telegram_user_id, chat_id) == (404, "404")
            return "person:jaap"

    static_bindings = TelegramPrincipalBindings(
        (TelegramPrincipalBinding(404, "person:frank", ("-42",)),)
    )
    assert static_bindings.resolve_sender(404) == "person:frank"
    assert static_bindings.resolve(404, "404") is None
    worker = TelegramIngressWorker(
        Provider(),
        Core(),
        Store(),
        static_bindings,
        pairing=_NoPairing(),
        dynamic_bindings=DynamicBindings(),
    )  # type: ignore[arg-type]

    assert worker.run_once() == "processed"
    assert rejected == [(29, "sender_or_chat_not_authorized")]


def test_dynamic_binding_never_grants_group_access_and_conflicts_fail_closed() -> None:
    messages = (
        _message(30, 303, "/link"),
        _message(31, 303, "Privéconflict"),
        TelegramInboundMessage(32, "-42", 132, 303, NOW, "Groepsconflict"),
        TelegramInboundMessage(33, "-42", 133, 404, NOW, "Geen groepsrecht"),
        _message(34, 505, "Onbekend"),
    )
    rejected: list[tuple[int, str]] = []
    resolutions: list[tuple[int, str]] = []

    class Provider:
        def poll(self, *, offset):  # type: ignore[no-untyped-def]
            return messages

        def send_reply(self, message, text):  # type: ignore[no-untyped-def]
            raise AssertionError((message, text))

    class Core(_NoStop):
        def respond(self, *args, **kwargs):  # type: ignore[no-untyped-def]
            raise AssertionError((args, kwargs))

    class Store(_NoDelivery, _NoLateRejection):
        def next_offset(self):  # type: ignore[no-untyped-def]
            return 0

        def reject(self, message, *, reason):  # type: ignore[no-untyped-def]
            rejected.append((message.update_id, reason))
            return "rejected"

        def admit(self, *args, **kwargs):  # type: ignore[no-untyped-def]
            raise AssertionError((args, kwargs))

    class DynamicBindings:
        def resolve(self, *, telegram_user_id, chat_id):  # type: ignore[no-untyped-def]
            resolutions.append((telegram_user_id, chat_id))
            return {
                303: "person:jaap",
                404: "person:jaap",
            }.get(telegram_user_id)

    worker = TelegramIngressWorker(
        Provider(),
        Core(),
        Store(),
        TelegramPrincipalBindings(
            (
                TelegramPrincipalBinding(303, "person:frank", ("-42", "303")),
                TelegramPrincipalBinding(101, "person:jaap", ("101",)),
            )
        ),
        pairing=_NoPairing(),
        dynamic_bindings=DynamicBindings(),
    )  # type: ignore[arg-type]

    assert worker.run_once() == "processed"
    assert rejected == [
        (30, "sender_or_chat_not_authorized"),
        (31, "sender_or_chat_not_authorized"),
        (32, "sender_or_chat_not_authorized"),
        (33, "sender_or_chat_not_authorized"),
        (34, "sender_or_chat_not_authorized"),
    ]
    assert resolutions == [
        (303, "303"),
        (303, "303"),
        (303, "303"),
        (404, "404"),
        (505, "505"),
    ]


def test_dynamic_private_binding_does_not_inherit_static_group_consent_scope() -> None:
    message = _message(35, 303, "/share -42")
    delivered: list[str] = []

    class Provider:
        def poll(self, *, offset):  # type: ignore[no-untyped-def]
            return (message,)

        def send_reply(self, message, text):  # type: ignore[no-untyped-def]
            delivered.append(text)
            return "telegram:303:935"

    class Core(_NoStop):
        def respond(self, *args, **kwargs):  # type: ignore[no-untyped-def]
            raise AssertionError((args, kwargs))

    class Store(_NoLateRejection):
        def next_offset(self):  # type: ignore[no-untyped-def]
            return 0

        def reject(self, *args, **kwargs):  # type: ignore[no-untyped-def]
            raise AssertionError((args, kwargs))

        def admit(self, message, *, principal_id, private_grant: str | None = None):  # type: ignore[no-untyped-def]
            return TelegramIngressJob(message, principal_id, "admitted", 1)

        def prepare_reply(self, job, reply, *, now):  # type: ignore[no-untyped-def]
            return TelegramIngressJob(
                job.message, job.principal_id, "prepared", 2, reply
            )

        def fail_processing(self, *args, **kwargs):  # type: ignore[no-untyped-def]
            raise AssertionError((args, kwargs))

        def claim_delivery(self, job, *, now):  # type: ignore[no-untyped-def]
            return TelegramIngressJob(
                job.message, job.principal_id, "claimed", 3, job.reply
            )

        def acknowledge_delivery(self, job, provider_message_id, *, now):  # type: ignore[no-untyped-def]
            assert provider_message_id == "telegram:303:935"

        def mark_delivery_ambiguous(self, *args, **kwargs):  # type: ignore[no-untyped-def]
            raise AssertionError((args, kwargs))

    class ConsentStore:
        def grant(self, *args, **kwargs):  # type: ignore[no-untyped-def]
            raise AssertionError((args, kwargs))

        def revoke(self, *args, **kwargs):  # type: ignore[no-untyped-def]
            raise AssertionError((args, kwargs))

        def permits(self, *args, **kwargs):  # type: ignore[no-untyped-def]
            return False

        def active_reference(self, *args, **kwargs):  # type: ignore[no-untyped-def]
            return None

    class DynamicBindings:
        def resolve(self, *, telegram_user_id, chat_id):  # type: ignore[no-untyped-def]
            return (
                "person:jaap" if (telegram_user_id, chat_id) == (303, "303") else None
            )

    from eva.application.telegram_group_consent import TelegramGroupConsentResponder

    worker = TelegramIngressWorker(
        Provider(),
        Core(),
        Store(),
        TelegramPrincipalBindings(
            (TelegramPrincipalBinding(101, "person:jaap", ("-42", "101")),)
        ),
        group_consent=TelegramGroupConsentResponder(ConsentStore()),
        dynamic_bindings=DynamicBindings(),
    )  # type: ignore[arg-type]

    assert worker.run_once() == "processed"
    assert delivered == ["Die groep hoort niet bij jouw gekoppelde Telegram-account."]


def test_pairing_commands_bypass_core_but_use_the_normal_delivery_ledger() -> None:
    messages = (
        _message(11, 303, "/link"),
        _message(12, 101, "/link EVA-ABCDEFGHJKLM"),
        _message(13, 101, "Hoe gaat het?"),
    )
    calls: list[tuple[str, int]] = []

    class Provider:
        def poll(self, *, offset):  # type: ignore[no-untyped-def]
            return messages

        def send_reply(self, message, text):  # type: ignore[no-untyped-def]
            calls.append(("send", message.update_id))
            return f"telegram:{message.chat_id}:{message.message_id}"

    class Core(_NoStop):
        def respond(self, message, *, principal_id, audience):  # type: ignore[no-untyped-def]
            calls.append(("core", message.update_id))
            import hashlib

            text = "Normaal antwoord"
            return TelegramCoreReply(
                f"telegram:{message.chat_id}",
                f"telegram:{message.chat_id}:{message.message_id}",
                text,
                hashlib.sha256(text.encode()).hexdigest(),
            )

    class Store(_NoLateRejection):
        def next_offset(self):  # type: ignore[no-untyped-def]
            return 0

        def reject(self, message, *, reason):  # type: ignore[no-untyped-def]
            raise AssertionError((message, reason))

        def admit(self, message, *, principal_id, private_grant: str | None = None):  # type: ignore[no-untyped-def]
            assert private_grant == (None if message.update_id == 11 else "static:v1")
            calls.append(("admit", message.update_id))
            return TelegramIngressJob(message, principal_id, "admitted", 1)

        def prepare_reply(self, job, reply, *, now):  # type: ignore[no-untyped-def]
            calls.append(("prepare", job.message.update_id))
            return TelegramIngressJob(
                job.message, job.principal_id, "prepared", 2, reply
            )

        def fail_processing(self, *args, **kwargs):  # type: ignore[no-untyped-def]
            raise AssertionError((args, kwargs))

        def claim_delivery(self, job, *, now):  # type: ignore[no-untyped-def]
            calls.append(("claim", job.message.update_id))
            return TelegramIngressJob(
                job.message, job.principal_id, "claimed", 3, job.reply
            )

        def acknowledge_delivery(self, job, provider_message_id, *, now):  # type: ignore[no-untyped-def]
            calls.append(("ack", job.message.update_id))

        def mark_delivery_ambiguous(self, *args, **kwargs):  # type: ignore[no-untyped-def]
            raise AssertionError((args, kwargs))

    class Pairing:
        def begin(self, **kwargs):  # type: ignore[no-untyped-def]
            calls.append(("begin", kwargs["update_id"]))
            return "Koppelcode"

        def confirm(self, **kwargs):  # type: ignore[no-untyped-def]
            calls.append(("confirm", kwargs["sender_id"]))
            return "Gekoppeld."

    bindings = TelegramPrincipalBindings(
        (TelegramPrincipalBinding(101, "person:jaap", ("101",)),)
    )
    worker = TelegramIngressWorker(Provider(), Core(), Store(), bindings, Pairing())  # type: ignore[arg-type]

    assert worker.run_once() == "processed"
    assert ("core", 11) not in calls and ("core", 12) not in calls
    assert calls.count(("core", 13)) == 1
    for update_id in (11, 12, 13):
        assert [
            (name, event)
            for name, event in calls
            if event == update_id
            and name in {"admit", "prepare", "claim", "send", "ack"}
        ] == [
            ("admit", update_id),
            ("prepare", update_id),
            ("claim", update_id),
            ("send", update_id),
            ("ack", update_id),
        ]


def test_group_message_requires_private_person_consent_before_core_or_memory() -> None:
    private = _message(21, 101, "/share -100123")
    group = TelegramInboundMessage(
        22, "-100123", 122, 101, NOW, "Onthoud dit voor de groep"
    )
    calls: list[tuple[str, int | str]] = []
    audiences = []

    class Provider:
        def poll(self, *, offset):  # type: ignore[no-untyped-def]
            return (private, group)

        def send_reply(self, message, text):  # type: ignore[no-untyped-def]
            calls.append(("send", message.update_id))
            return f"telegram:{message.chat_id}:{message.message_id}"

    class Core(_NoStop):
        def respond(self, message, *, principal_id, audience):  # type: ignore[no-untyped-def]
            calls.append(("core", message.update_id))
            audiences.append(audience)
            import hashlib

            return TelegramCoreReply(
                f"telegram:{message.chat_id}",
                f"telegram:{message.chat_id}:{message.message_id}",
                "Groepsantwoord",
                hashlib.sha256(b"Groepsantwoord").hexdigest(),
            )

    class NoPrivateDraft:
        respond_stream = _unexpected

        def send_reply_draft(self, *args, **kwargs):  # type: ignore[no-untyped-def]
            raise AssertionError((args, kwargs))

    class Store(_NoLateRejection):
        def next_offset(self):  # type: ignore[no-untyped-def]
            return 0

        def reject(self, message, *, reason):  # type: ignore[no-untyped-def]
            calls.append((reason, message.update_id))
            return "rejected"

        def admit(self, message, *, principal_id, private_grant: str | None = None):  # type: ignore[no-untyped-def]
            assert private_grant == (None if message == group else "static:v1")
            return TelegramIngressJob(message, principal_id, "admitted", 1)

        def prepare_reply(self, job, reply, *, now):  # type: ignore[no-untyped-def]
            return TelegramIngressJob(
                job.message, job.principal_id, "prepared", 2, reply
            )

        def fail_processing(self, *args, **kwargs):  # type: ignore[no-untyped-def]
            raise AssertionError((args, kwargs))

        def claim_delivery(self, job, *, now):  # type: ignore[no-untyped-def]
            return TelegramIngressJob(
                job.message, job.principal_id, "claimed", 3, job.reply
            )

        def acknowledge_delivery(self, job, provider_message_id, *, now):  # type: ignore[no-untyped-def]
            calls.append(("ack", job.message.update_id))

        def mark_delivery_ambiguous(self, *args, **kwargs):  # type: ignore[no-untyped-def]
            raise AssertionError((args, kwargs))

    class ConsentStore:
        def __init__(self):
            self.active: tuple[str, str] | None = None
            self.operation_id: str | None = None

        def grant(self, consent, *, operation_id):  # type: ignore[no-untyped-def]
            self.active = (consent.principal_id, consent.group_chat_id)
            self.operation_id = operation_id
            return consent

        def revoke(  # type: ignore[no-untyped-def]
            self, *, principal_id, group_chat_id, operation_id, now
        ):
            if self.active != (principal_id, group_chat_id):
                return False
            self.active = None
            self.operation_id = None
            return True

        def permits(self, *, principal_id, group_chat_id, now):  # type: ignore[no-untyped-def]
            return self.active == (principal_id, group_chat_id)

        def active_reference(self, *, principal_id, group_chat_id, now):  # type: ignore[no-untyped-def]
            if self.active != (principal_id, group_chat_id):
                return None
            assert self.operation_id is not None
            return TelegramGroupConsentReference(
                principal_id=principal_id,
                group_chat_id=group_chat_id,
                operation_id=self.operation_id,
            )

    from eva.application.telegram_group_consent import TelegramGroupConsentResponder

    worker = TelegramIngressWorker(
        Provider(),
        Core(),
        Store(),
        TelegramPrincipalBindings(
            (TelegramPrincipalBinding(101, "person:jaap", ("-100123", "101")),)
        ),
        group_consent=TelegramGroupConsentResponder(ConsentStore()),
        reply_drafts=NoPrivateDraft(),
        streaming_core=NoPrivateDraft(),
    )  # type: ignore[arg-type]

    assert worker.run_once() == "processed"
    assert ("core", 21) not in calls
    assert ("core", 22) in calls
    assert len(audiences) == 1
    assert audiences[0].kind == "telegram_group"
    assert audiences[0].group_chat_id == "-100123"
    assert audiences[0].consent_ref.operation_id == "telegram-group-consent:21"


def test_group_message_without_consent_never_reaches_core() -> None:
    message = TelegramInboundMessage(23, "-100123", 123, 101, NOW, "Hallo groep")
    rejected: list[str] = []

    class Provider:
        def poll(self, *, offset):  # type: ignore[no-untyped-def]
            return (message,)

        def send_reply(self, message, text):  # type: ignore[no-untyped-def]
            raise AssertionError((message, text))

    class Core(_NoStop):
        def respond(self, message, *, principal_id, audience):  # type: ignore[no-untyped-def]
            raise AssertionError((message, principal_id))

    class Store(_NoDelivery):
        def next_offset(self):  # type: ignore[no-untyped-def]
            return 0

        def reject(self, message, *, reason):  # type: ignore[no-untyped-def]
            raise AssertionError((message, reason))

        def admit(self, message, *, principal_id, private_grant: str | None = None):  # type: ignore[no-untyped-def]
            assert private_grant is None
            return TelegramIngressJob(message, principal_id, "admitted", 1)

        def reject_admitted(self, job, *, reason, now):  # type: ignore[no-untyped-def]
            rejected.append(reason)
            return "rejected"

    worker = TelegramIngressWorker(
        Provider(),
        Core(),
        Store(),
        TelegramPrincipalBindings(
            (TelegramPrincipalBinding(101, "person:jaap", ("-100123", "101")),)
        ),
    )  # type: ignore[arg-type]
    assert worker.run_once() == "processed"
    assert rejected == ["group_consent_required"]


def test_private_core_uses_ephemeral_drafts_but_keeps_one_final_delivery() -> None:
    messages = (
        _message(40, 101, "Vertel rustig wat je doet"),
        _message(41, 202, "Blijf antwoorden als drafts niet werken"),
        _message(42, 303, "Respecteer Telegrams afkoelperiode"),
    )
    events: list[tuple[str, int, str]] = []

    class Clock:
        value = 0.0

        def __call__(self) -> float:
            return self.value

        def advance(self) -> None:
            self.value += 1.0

    clock = Clock()

    class Provider:
        def poll(self, *, offset):  # type: ignore[no-untyped-def]
            return messages

        def send_reply(self, message, text):  # type: ignore[no-untyped-def]
            events.append(("final", message.sender_id, text))
            return f"telegram:{message.chat_id}:{9000 + message.message_id}"

    class Drafts:
        def send_reply_draft(self, message, text):  # type: ignore[no-untyped-def]
            if message.sender_id == 202:
                raise TelegramProviderRateLimited(30)
            if message.sender_id == 303:
                raise AssertionError("rate-limited draft route was called again")
            events.append(("draft", message.sender_id, text))

    class Core(_NoStop):
        def respond(self, message, *, principal_id, audience):  # type: ignore[no-untyped-def]
            assert message.sender_id in {202, 303}
            text = (
                "Definitief zonder draft."
                if message.sender_id == 202
                else "Definitief tijdens afkoelen."
            )
            return TelegramCoreReply(
                f"telegram:{message.chat_id}",
                f"telegram:{message.chat_id}:{message.message_id}",
                text,
                hashlib.sha256(text.encode()).hexdigest(),
            )

    class StreamingCore:
        calls = 0

        def respond_stream(  # type: ignore[no-untyped-def]
            self, message, *, principal_id, audience, on_delta
        ):
            self.calls += 1
            parts = ("E", "x" * 255, "y")
            on_delta(parts[0])
            clock.advance()
            on_delta(parts[1])
            clock.advance()
            on_delta(parts[2])
            text = "".join(parts)
            return TelegramCoreReply(
                f"telegram:{message.chat_id}",
                f"telegram:{message.chat_id}:{message.message_id}",
                text,
                hashlib.sha256(text.encode()).hexdigest(),
            )

    class Store(_NoLateRejection):
        def next_offset(self):  # type: ignore[no-untyped-def]
            return 0

        def reject(self, *args, **kwargs):  # type: ignore[no-untyped-def]
            raise AssertionError((args, kwargs))

        def admit(self, message, *, principal_id, private_grant: str | None = None):  # type: ignore[no-untyped-def]
            return TelegramIngressJob(message, principal_id, "admitted", 1)

        def prepare_reply(self, job, reply, *, now):  # type: ignore[no-untyped-def]
            return TelegramIngressJob(
                job.message, job.principal_id, "prepared", 2, reply
            )

        def fail_processing(self, *args, **kwargs):  # type: ignore[no-untyped-def]
            raise AssertionError((args, kwargs))

        def claim_delivery(self, job, *, now):  # type: ignore[no-untyped-def]
            return TelegramIngressJob(
                job.message, job.principal_id, "claimed", 3, job.reply
            )

        def acknowledge_delivery(self, job, provider_message_id, *, now):  # type: ignore[no-untyped-def]
            assert provider_message_id.startswith(f"telegram:{job.message.chat_id}:")

        def mark_delivery_ambiguous(self, *args, **kwargs):  # type: ignore[no-untyped-def]
            raise AssertionError((args, kwargs))

    streaming = StreamingCore()
    worker = TelegramIngressWorker(
        Provider(),
        Core(),
        Store(),
        TelegramPrincipalBindings(
            (
                TelegramPrincipalBinding(101, "person:jaap", ("101",)),
                TelegramPrincipalBinding(202, "person:lola", ("202",)),
                TelegramPrincipalBinding(303, "person:frank", ("303",)),
            )
        ),
        reply_drafts=Drafts(),
        streaming_core=streaming,
        draft_clock=clock,
    )  # type: ignore[arg-type]

    assert worker.run_once() == "processed"
    growing = "E" + "x" * 255 + "y"
    assert events == [
        ("draft", 101, ""),
        ("draft", 101, growing[:-1]),
        ("final", 101, growing),
        ("final", 202, "Definitief zonder draft."),
        ("final", 303, "Definitief tijdens afkoelen."),
    ]
    assert streaming.calls == 1



def test_poll_rate_limit_preserves_offset_and_can_be_interrupted():
    from threading import Event
    from unittest.mock import Mock, call

    provider, core, store = Mock(), Mock(), Mock()
    store.next_offset.return_value = 41
    provider.poll.side_effect = [TelegramProviderRateLimited(31), ()]
    worker = TelegramIngressWorker(provider, core, store, TelegramPrincipalBindings((
        TelegramPrincipalBinding(101, "owner", ("101",)),
    )))
    waits = []

    class Shutdown(Event):
        def wait(self, timeout=None):
            if timeout == 31:
                waits.append(timeout)
                self.set()
            return super().wait(timeout)

    assert worker.run_once_interruptible(Shutdown()) == "rate_limited"
    assert waits == [31]
    assert provider.poll.call_args_list == [call(offset=41)]
    assert worker.run_once_interruptible(Event()) == "idle"
    assert provider.poll.call_args_list == [call(offset=41)] * 2
    assert not core.mock_calls
    provider.send_reply.assert_not_called()
    store.admit.assert_not_called()


@pytest.mark.parametrize("transient", [False, True, "limited"])
def test_interruptible_poller_stops_exact_pending_turn_without_acknowledging_ahead(transient):
    from threading import Event
    from dataclasses import replace
    active, middle, stop, stranger = (_message(1, 101, "Werk"), _message(2, 101, "Later"),
                                     _message(3, 101, "/stop"), _message(4, 999, "/stop"))
    released = Event()
    middle_entered, middle_release, middle_polled = Event(), Event(), Event()
    admitted, delivered, stopped, rejected, offsets = [], [], [], [], []
    class Provider:
        first = True
        failed = False
        def poll(self, *, offset):
            offsets.append(offset)
            if self.first:
                self.first = False
                return (active,)
            if transient and not self.failed:
                self.failed = True
                if transient == "limited":
                    raise TelegramProviderRateLimited(17)
                raise RuntimeError("temporary poll failure")
            if middle_entered.is_set():
                middle_polled.set()
            return tuple(m for m in (active, middle, stop, stranger) if m.update_id >= offset)
        def send_reply(self, message, text):
            delivered.append(message.update_id)
            return str(message.update_id)
    class Core:
        def respond(self, message, *, principal_id, audience):
            if message == active:
                assert released.wait(4), "control poll must run during pending core request"
            if message == middle:
                middle_entered.set()
                assert middle_release.wait(3)
            return TelegramCoreReply("telegram:101", str(message.message_id), "Klaar", hashlib.sha256(b"Klaar").hexdigest())
        def stop_pending(self, message, *, stop_message, principal_id, audience):
            assert admitted == [1] and delivered == []
            assert message == active and principal_id == "owner"
            stopped.append(message.update_id)
            released.set()
    class Store:
        def next_offset(self):
            return max(delivered, default=0) + 1
        def admit(self, message, *, principal_id, private_grant: str | None = None):
            admitted.append(message.update_id)
            return TelegramIngressJob(message, principal_id, "admitted", 1)
        def prepare_reply(self, job, reply, *, now):
            return replace(job, reply=reply)
        def claim_delivery(self, job, *, now):
            return job
        def acknowledge_delivery(self, *args, **kwargs): pass
        def reject(self, message, *, reason):
            rejected.append(message.update_id)
            return "rejected"
        def reject_admitted(self, job, *, reason, now):
            raise AssertionError("unexpected rejection")
        def fail_processing(self, job, error, *, now): raise error
        def mark_delivery_ambiguous(self, job, error, *, now): raise error
    worker = TelegramIngressWorker(Provider(), Core(), Store(), TelegramPrincipalBindings((
        TelegramPrincipalBinding(101, "owner", ("101",)),
    )))
    waits = []

    class ControlWait(Event):
        def wait(self, timeout=None):
            if timeout == 17:
                waits.append(timeout)
                return False
            return super().wait(timeout)

    assert worker.run_once_interruptible(ControlWait()) == "processed"
    assert waits == ([17] if transient == "limited" else [])
    assert stopped == [1] and delivered == [1] and admitted == [1]
    assert len(offsets) >= 2 and set(offsets) == {1}  # No acknowledgement ahead.
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=1) as executor:
        pending = executor.submit(worker.run_once_interruptible, Event())
        try:
            assert middle_entered.wait(2)
            assert middle_polled.wait(2)
            assert stopped == [1], "one stop must not target both A and B"
        finally:
            middle_release.set()
        assert pending.result(timeout=2) == "processed"
    assert admitted == [1, 2, 3] and delivered == [1, 2, 3]
    assert rejected == [4]


def test_native_stop_http_adapter_requires_an_exact_target_receipt(monkeypatch):
    import io
    import json
    import pytest
    from eva.adapters.connectors.telegram import LivingCoreTurnHttpAdapter
    from eva.application.memory_audience import MemoryAudience
    from eva.adapters.connectors import telegram
    adapter = LivingCoreTurnHttpAdapter(base_url="http://core:8080", tenant_id="family", installation_id="home")
    message = _message(1, 101, "Werk")
    wrong = False
    def urlopen(request, *, timeout):
        assert request.full_url == "http://core:8080/internal/v1/turns/stop"
        payload = json.loads(request.data)
        assert payload["principal_id"] == "owner"
        return io.BytesIO(json.dumps({"contract": "EvaTurnStop/v1",
            "conversation_id": payload["conversation_id"],
            "message_id": "other" if wrong else payload["message_id"],
            "stop_request_message_id": payload["stop_request_message_id"]}).encode())
    monkeypatch.setattr(telegram.urllib_request, "urlopen", urlopen)
    adapter.stop_pending(message, stop_message=_message(2, 101, "/stop"), principal_id="owner", audience=MemoryAudience.private_person(principal_id="owner"))
    wrong = True
    with pytest.raises(RuntimeError, match="not confirmed"):
        adapter.stop_pending(message, stop_message=_message(2, 101, "/stop"), principal_id="owner", audience=MemoryAudience.private_person(principal_id="owner"))


@pytest.mark.parametrize("outcome", ["slow", "rate", "broken", "core_error"])
def test_real_adapter_drafts_overlap_work_but_never_outlive_final_delivery(outcome, monkeypatch):
    from threading import Event
    from unittest.mock import Mock
    from eva.application.memory_audience import MemoryAudience
    from eva.adapters.connectors.telegram import TelegramBotApiAdapter

    bot = TelegramBotApiAdapter(bot_token="123456:fixture")
    started, release, settled = Event(), Event(), Event()
    calls = []
    tick = [1.0]
    resp = TelegramCoreReply("telegram:101", "telegram:101:102", "Klaar", hashlib.sha256(b"Klaar").hexdigest())

    def network(method, payload, **kw):
        assert method == "sendMessageDraft"
        calls.append(payload["text"])
        started.set()
        try:
            if not release.wait(2):
                calls.append("blocked the core")
            if outcome == "rate":
                raise TelegramProviderRateLimited(30)
            if outcome == "broken":
                raise OSError()
            return True
        finally:
            settled.set()

    def stream(message, *, principal_id, audience, on_delta):
        assert started.wait(1)
        assert not settled.is_set()
        tick[0] += 2
        on_delta("Klaar")
        assert not settled.is_set()
        release.set()
        if outcome == "core_error":
            raise ValueError("core failure")
        return resp

    monkeypatch.setattr(bot, "_call", network)
    core = Mock()
    core.respond_stream.side_effect = stream
    core.respond.return_value = resp
    worker = TelegramIngressWorker(bot, core, Mock(), TelegramPrincipalBindings((
        TelegramPrincipalBinding(101, "person:p", ("101",)),)),
        reply_drafts=bot, streaming_core=core, draft_clock=lambda: tick[0])

    def invoke():
        return worker._respond_core(_message(2, 101), principal_id="person:p",
            audience=MemoryAudience.private_person(principal_id="person:p"))

    if outcome == "core_error":
        with pytest.raises(ValueError, match="core failure"):
            invoke()
    else:
        assert invoke() is resp
    assert settled.is_set() and calls == [""]
    core.respond.assert_not_called()
    if outcome == "rate":
        tick[0] += 20
        assert invoke() is resp
        core.respond.assert_called_once()
    core.respond_stream.assert_called_once()


def test_draft_worker_failure_still_answers_once(monkeypatch):
    from unittest.mock import Mock
    from eva.application.memory_audience import MemoryAudience
    from eva.application import telegram_ingress as ingress

    def exhausted(*args, **kwargs):
        raise RuntimeError("no draft thread available")

    monkeypatch.setattr(ingress.ThreadPoolExecutor, "submit", exhausted)
    core, bot = Mock(), Mock(concurrent_reply_drafts=True)
    worker = TelegramIngressWorker(bot, core, Mock(), TelegramPrincipalBindings((
        TelegramPrincipalBinding(101, "person:p", ("101",)),)), reply_drafts=bot, streaming_core=core)
    assert worker._respond_core(_message(2, 101), principal_id="person:p",
        audience=MemoryAudience.private_person(principal_id="person:p")) is core.respond.return_value
    core.respond.assert_called_once()
    core.respond_stream.assert_not_called()


@pytest.mark.parametrize("concurrent", [False, True])
@pytest.mark.parametrize("change", ["revoked", "replaced", "unreadable", "dynamic_conflict"])
def test_private_stream_rechecks_recipient_before_sending_content(concurrent, change):
    from threading import Event
    from unittest.mock import Mock

    principal = "person:first"
    original = TelegramPrincipalBindings((TelegramPrincipalBinding(
        101, principal, ("101",), "12345678-0000-4000-8000-000000000001",
    ),))
    live = original
    dynamic = Mock()
    dynamic.resolve.return_value = None
    opened = Event()
    tick = [0.0]
    message = _message(2, 101)
    provider, core, store = Mock(concurrent_reply_drafts=concurrent), Mock(), Mock()
    provider.poll.return_value = (message,)
    provider.send_reply_draft.side_effect = lambda *args: opened.set()
    store.admit.return_value = TelegramIngressJob(message, principal, "admitted", 1)
    store.prepare_reply.side_effect = lambda job, reply, **kw: TelegramIngressJob(
        message, principal, "reply_prepared", 2, reply)

    def read():
        if live is None:
            raise OSError("private file temporarily unavailable")
        return live

    def stream(message, *, principal_id, audience, on_delta):
        nonlocal live
        assert opened.wait(2)
        if change == "revoked":
            live = TelegramPrincipalBindings((TelegramPrincipalBinding(202, "person:other", ("202",)),))
        elif change == "replaced":
            live = TelegramPrincipalBindings((TelegramPrincipalBinding(
                101, principal, ("101",), "12345678-0000-4000-8000-000000000002",
            ),))
        elif change == "dynamic_conflict":
            dynamic.resolve.return_value = "person:other"
        else:
            live = None
        tick[0] += 2
        on_delta("private result")
        return TelegramIngressWorker._local_reply(message, "private result")

    core.respond_stream.side_effect = stream
    worker = TelegramIngressWorker(
        provider, core, store, original, reply_drafts=provider, streaming_core=core,
        draft_clock=lambda: tick[0], dynamic_bindings=dynamic, bindings_reader=read,
    )
    if change == "unreadable":
        with pytest.raises(OSError):
            worker.run_once()
        store.reject.assert_not_called()
    else:
        assert worker.run_once() == "processed"
        store.reject.assert_called_once_with(message, reason="sender_or_chat_not_authorized")
    provider.send_reply_draft.assert_called_once_with(message, "")
    provider.send_reply.assert_not_called()
    store.claim_delivery.assert_not_called()
    store.prepare_reply.assert_called_once()


@pytest.mark.parametrize("change", ["revoked", "renewed", "reassigned", "dynamic", "unchanged"])
def test_stop_during_private_turn_rechecks_the_admitted_binding_after_poll(change):
    from unittest.mock import Mock
    from eva.application.memory_audience import MemoryAudience

    active, stop = _message(1, 101, "Werk"), _message(2, 101, "/stop")
    original = TelegramPrincipalBindings((TelegramPrincipalBinding(
        101, "owner", ("101",), "12345678-0000-4000-8000-000000000001",
    ),))
    live = original
    provider, core, store, dynamic = Mock(), Mock(), Mock(), Mock()
    dynamic.resolve.return_value = None
    store.next_offset.return_value = 1

    def poll(*, offset):
        nonlocal live
        if change in {"revoked", "dynamic"}:
            live = TelegramPrincipalBindings((TelegramPrincipalBinding(202, "other", ("202",)),))
            if change == "dynamic":
                dynamic.resolve.return_value = "owner"
        elif change in {"renewed", "reassigned"}:
            live = TelegramPrincipalBindings((TelegramPrincipalBinding(
                101, "owner" if change == "renewed" else "other", ("101",),
                "12345678-0000-4000-8000-000000000002",
            ),))
        return (stop,)

    provider.poll_control = Mock(side_effect=poll)
    worker = TelegramIngressWorker(provider, core, store, original, dynamic_bindings=dynamic,
                                   bindings_reader=lambda: live)
    audience = MemoryAudience.private_person(principal_id="owner")
    worker._active_reply = (active, "owner", audience)
    worker._poll_pending_stop()
    provider.poll_control.assert_called_once_with(offset=1)
    if change == "unchanged":
        core.stop_pending.assert_called_once_with(active, stop_message=stop, principal_id="owner", audience=audience)
    else:
        core.stop_pending.assert_not_called()
    store.admit.assert_not_called()


@pytest.mark.parametrize("change", ["chat_removed", "consent_replaced", "unchanged"])
def test_stop_during_group_turn_needs_current_chat_access_and_original_consent(change):
    from unittest.mock import Mock
    from eva.application.memory_audience import MemoryAudience

    active = TelegramInboundMessage(1, "-109", 41, 101, NOW, "Werk")
    stop = TelegramInboundMessage(2, "-109", 42, 101, NOW, "/stop")
    original = TelegramPrincipalBindings((TelegramPrincipalBinding(101, "owner", ("-109", "101")),))
    private_only = TelegramPrincipalBindings((TelegramPrincipalBinding(101, "owner", ("101",)),))
    consent = TelegramGroupConsentReference("owner", "-109", "telegram-group-consent:1")
    audience = MemoryAudience.telegram_group(principal_id="owner", group_chat_id="-109", consent_ref=consent)
    provider, core, group = Mock(), Mock(), Mock()
    provider.poll_control = Mock(return_value=(stop,))
    group.active_reference.return_value = (TelegramGroupConsentReference("owner", "-109", "telegram-group-consent:2")
                                           if change == "consent_replaced" else consent)
    worker = TelegramIngressWorker(provider, core, Mock(), original, group_consent=group,
                                   bindings_reader=lambda: private_only if change == "chat_removed" else original)
    worker._active_reply = (active, "owner", audience)
    worker._poll_pending_stop()
    if change == "unchanged":
        core.stop_pending.assert_called_once_with(active, stop_message=stop, principal_id="owner", audience=audience)
    else:
        core.stop_pending.assert_not_called()


@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("revoked", [False, True])
def test_model_rate_limit_delivers_one_notice_without_repeating_turn(streaming, revoked, monkeypatch):
    from unittest.mock import Mock
    from eva.adapters.model.contracts import ConversationModelRateLimited
    from eva.bootstrap.telegram_ingress import InProcessLivingCoreTurnAdapter

    message = _message(81, 101)
    runtime = Mock()
    runtime.respond_telegram_delegated_work.return_value = None
    original = TelegramPrincipalBindings((TelegramPrincipalBinding(101, "person:owner", ("101",)),))
    current = original

    def refuse(*args):
        nonlocal current
        if revoked:
            current = TelegramPrincipalBindings((TelegramPrincipalBinding(202, "person:other", ("202",)),))
        raise ConversationModelRateLimited("private provider details")

    runtime.respond.side_effect = refuse
    adapter = InProcessLivingCoreTurnAdapter(runtime, tenant_id="tenant", installation_id="installation")
    monkeypatch.setattr(adapter, "_local_report", lambda *args: None)
    provider = Mock()
    provider.poll.return_value = (message,)
    provider.send_reply.return_value = "telegram:101:901"
    store = Mock()
    store.next_offset.return_value = 0
    store.admit.return_value = TelegramIngressJob(message, "person:owner", "ingress_admitted", 1)
    store.prepare_reply.side_effect = lambda job, reply, **kw: TelegramIngressJob(
        job.message, job.principal_id, "reply_prepared", 2, reply)
    store.claim_delivery.side_effect = lambda job, **kw: job
    worker = TelegramIngressWorker(
        provider, adapter, store,
        original, bindings_reader=lambda: current,
        reply_drafts=Mock() if streaming else None, streaming_core=adapter if streaming else None,
    )
    assert worker.run_once() == "processed"
    runtime.respond.assert_called_once()
    runtime.after_response.assert_not_called()
    store.fail_processing.assert_not_called()
    if revoked:
        store.reject.assert_called_once_with(message, reason="sender_or_chat_not_authorized")
        store.acknowledge_delivery.assert_not_called()
        provider.send_reply.assert_not_called()
        return
    store.acknowledge_delivery.assert_called_once()
    provider.send_reply.assert_called_once()
    reply = store.prepare_reply.call_args.args[1]
    assert reply.message_id == "telegram:101:181"
    assert reply.text_sha256 == hashlib.sha256(reply.text.encode()).hexdigest()
    assert "private provider details" not in reply.text
    assert "tijdelijk" in reply.text


@pytest.mark.parametrize("change", ["revoked", "renewed", "unreadable", "unchanged"])
def test_group_reply_requires_original_consent_after_delivery_claim(change):
    from dataclasses import replace
    from unittest.mock import Mock

    message = TelegramInboundMessage(51, "-109", 41, 101, NOW, "Vraag")
    bindings = TelegramPrincipalBindings((TelegramPrincipalBinding(101, "owner", ("-109", "101")),))
    consent = TelegramGroupConsentReference("owner", "-109", "telegram-group-consent:1")
    reply = replace(TelegramIngressWorker._local_reply(message, "Resultaat"),
                    group_consent_operation=consent.operation_id)
    prepared = TelegramIngressJob(message, "owner", "reply_prepared", 2, reply)
    claimed = replace(prepared, phase="delivery_claimed", revision=3)
    provider, group, store = Mock(), Mock(), Mock()
    store.admit.return_value = prepared
    group.active_reference.return_value = consent

    def claim(job, *, now):
        assert job == prepared
        if change == "revoked":
            group.active_reference.return_value = None
        elif change == "renewed":
            group.active_reference.return_value = replace(consent, operation_id="telegram-group-consent:2")
        elif change == "unreadable":
            group.active_reference.side_effect = OSError("consent unavailable")
        return claimed

    store.claim_delivery.side_effect = claim
    worker = TelegramIngressWorker(provider, Mock(), store, bindings, group_consent=group)
    if change == "unreadable":
        with pytest.raises(OSError):
            worker._process_updates((message,))
    else:
        assert worker._process_updates((message,)) == "processed"
    if change == "unchanged":
        provider.send_reply.assert_called_once_with(message, reply.text)
        store.finish_unsent.assert_not_called()
    else:
        provider.send_reply.assert_not_called()
        store.acknowledge_delivery.assert_not_called()
        store.finish_unsent.assert_called_once()
        assert store.finish_unsent.call_args.args == (claimed,)
        assert store.finish_unsent.call_args.kwargs["retry"] is (change == "unreadable")


def test_recovered_reply_must_match_admission_and_content():
    from types import SimpleNamespace
    from datetime import UTC, datetime
    import hashlib
    import pytest
    from eva.application.telegram_ingress import TelegramInboundMessage, TelegramIngressJob, TelegramCoreReply
    from eva.adapters.postgres.telegram_ingress import PostgresTelegramIngressStore

    msg = TelegramInboundMessage(91, "101", 41, 101, datetime(2026, 12, 1, tzinfo=UTC), "Vraag")
    job = TelegramIngressJob(msg, "owner", "ingress_admitted", 1)
    reply = TelegramCoreReply("telegram:101", "telegram:101:41", "Klaar", hashlib.sha256(b"Klaar").hexdigest())
    store = object.__new__(PostgresTelegramIngressStore)
    events = [SimpleNamespace(event_type="TELEGRAM_INGRESS_ADMITTED",
                              payload={"data": store._message_data(msg, principal_id="owner")})]

    def transition(**record):
        events.append(SimpleNamespace(event_type=record["event_type"], payload={"data": record["data"]}))
        return SimpleNamespace(phase=record["phase"], revision=len(events))

    from unittest.mock import create_autospec
    from eva.adapters.postgres.operational_timeline import PostgresOperationalTimeline

    timeline = create_autospec(PostgresOperationalTimeline, instance=True, spec_set=True)
    timeline.transition.side_effect = transition
    timeline.events.side_effect = lambda _: tuple(events)
    store._timeline = timeline
    store.prepare_reply(job, reply, now=msg.occurred_at)
    assert store._prepared_reply("telegram-inbound:91") == reply
    original = events[-1].payload["data"]
    for field, altered in (("reply_text", "Gewijzigd"), ("principal_id", "namesake"),
                           ("message_id", "telegram:101:42"), ("conversation_id", "telegram:102"),
                           ("update_id", 92)):
        events[-1].payload["data"] = dict(original, **{field: altered})
        with pytest.raises(RuntimeError):
            store._prepared_reply("telegram-inbound:91")
    events[-1].payload["data"] = original
    events.append(events[-1])
    with pytest.raises(RuntimeError):
        store._prepared_reply("telegram-inbound:91")
    claimed = TelegramIngressJob(msg, "owner", "delivery_claimed", 3, reply)
    for receipt in ("telegram:101:0", "telegram:102:1", "telegram:101:01", "telegram:101:1:extra"):
        with pytest.raises(ValueError):
            store.acknowledge_delivery(claimed, receipt, now=msg.occurred_at)
