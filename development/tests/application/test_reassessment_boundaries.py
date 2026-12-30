"""Independent, synthetic checks for evidence, audience and restart boundaries."""
import json
from copy import copy, deepcopy
from dataclasses import replace
from email.message import Message
from io import BytesIO
from unittest.mock import create_autospec
from urllib.error import HTTPError
from uuid import UUID

import pytest
from tests.application import test_home_effect_recovery as home_recovery
from tests.application.test_fast_smart_home_and_stage_show import _private_turn
from tests.application.test_home_effect_recovery import _row, _run
from tests.application.test_turn_recovery import JOB, Timers, _conversation, turn
from tests.bootstrap import test_verified_read_resume as read_resume

from eva.adapters.connectors.agentmail import AgentMailConfig
from eva.adapters.connectors.agentmail_send import (
    AgentMailAcceptance,
    AgentMailRejected,
    AgentMailSendAdapter,
    AgentMailSubmissionUncertain,
    OutboundEmail,
)
from eva.adapters.postgres.external_conversation_tools import PostgresExternalConversationTools
from eva.adapters.projection.hindsight import ActiveHouseholdConsentResolver
from eva.application.conversation import ConversationStopped, ConversationTurn
from eva.application.memory_audience import (
    HouseholdConsentReference,
    MemoryAudience,
    TelegramGroupConsentReference,
    memory_audience_from_wire,
    memory_audience_to_wire,
)
from eva.application.telegram_group_consent import TelegramGroupConsentStorePort
from eva.bootstrap.runtime import PostgresHindsightMemoryRuntime
from eva.bootstrap.verified_read_resume import reconcile_stopped_reads

home_fixture = home_recovery.home
stopped_case = read_resume.case


@pytest.mark.parametrize(("level", "expected"), [(25, "effect_unconfirmed"), (128, "verified")])
def test_lost_post_and_conflicting_read_need_the_right_device_and_level(
    monkeypatch, home_fixture, level, expected
):
    """A nearby lamp already has the desired brightness in both snapshots."""
    calls = []
    target = "light.studio"
    other = _row("light.attic", "on", brightness=128)

    def request(method, path, body=None):
        calls.append(method)
        if len(calls) == 1:
            return [other, _row(target, "off", brightness=25)]
        if method == "POST":
            raise TimeoutError
        if path.endswith(target):
            return _row(target, "on", brightness=25)
        return [other, _row(target, "on", brightness=level)]

    monkeypatch.setattr(home_fixture, "_ha_request", request)
    result = _run(home_fixture, operation="control_lights", target=target, state="on", brightness_pct=50)
    assert calls == ["GET", "POST", "GET", "GET"]
    assert result.output["status"] == expected
    assert "light.attic" not in repr(result)
    if expected == "effect_unconfirmed":
        guard = home_fixture.reply_guard(_private_turn("test"), (result,))
        assert guard and "niet bevestigd" in guard("Het is gelukt.")


@pytest.mark.parametrize("response", ["denied", "contradictory", "negative", "accepted"])
def test_agentmail_does_not_retry_or_trust_ids_in_negative_receipts(monkeypatch, response):
    sender = AgentMailSendAdapter(AgentMailConfig("sender@example.test", "synthetic"))
    mail = OutboundEmail("recipient@example.test", "Verslag", "Proefbericht")
    approval = UUID(int=42)
    submissions = []

    def submit(request, timeout):
        submissions.append((request.get_method(), request.get_header("Idempotency-key")))
        ids = {"message_id": "mail-42", "thread_id": "thread-42"}
        if response in {"denied", "contradictory"}:
            denial = {"name": "MessageRejectedError", "code": "message_rejected",
                      "message": f"{mail.recipient} suppressed by AgentMail"}
            if response == "contradictory":
                denial.update(ids)
            raise HTTPError(request.full_url, 403, "denied", Message(), BytesIO(json.dumps(denial).encode()))
        return BytesIO(json.dumps(dict(ids, ok=response == "accepted")).encode())

    monkeypatch.setattr(sender._opener, "open", submit)
    if response == "accepted":
        assert sender.submit(mail, approval) == AgentMailAcceptance("mail-42", "thread-42")
    else:
        error = AgentMailRejected if response == "denied" else AgentMailSubmissionUncertain
        with pytest.raises(error) as failure:
            sender.submit(mail, approval)
        assert mail.recipient not in str(failure.value)
        if response == "denied":
            assert isinstance(failure.value, AgentMailRejected)
            assert failure.value.reason == "recipient_suppressed"
    assert submissions == [("POST", str(approval))]


def test_fresh_mandate_for_same_household_does_not_reauthorize_saved_turn():
    principal = "household-device:board"
    old = HouseholdConsentReference(principal, "home", "household-consent:1")
    audience = MemoryAudience.household(principal_id=principal, household_id="home", consent_ref=old)
    saved = json.dumps(memory_audience_to_wire(audience))
    request = ConversationTurn(
        "tenant", "installation", principal, "household:home:conversation:one",
        "household:home:conversation:one:request:1", "Hallo", "2026-09-08T21:00:00Z",
        memory_audience_from_wire(json.loads(saved)),
    )
    runtime = object.__new__(PostgresHindsightMemoryRuntime)
    runtime._runtime_tenant_id = "tenant"
    runtime._runtime_installation_id = "installation"
    resolver = create_autospec(ActiveHouseholdConsentResolver, instance=True, spec_set=True)
    resolver.active_reference.return_value = old
    runtime._household_consent = resolver
    runtime.admit_turn_audience(request)
    active = replace(old, operation_id="household-consent:2")
    resolver.active_reference.return_value = active
    with pytest.raises(ValueError, match="not active and exact"):
        runtime.admit_turn_audience(request)
    fresh = replace(audience, household_consent_ref=active)
    runtime.admit_turn_audience(replace(request, audience=fresh))


@pytest.mark.parametrize("change", [{"principal_id": "person:else"}, {"group_chat_id": "-402"},
                                    {"operation_id": "telegram-group-consent:4"}])
def test_saved_group_turn_cannot_reuse_another_consent(change):
    original = TelegramGroupConsentReference("person:one", "-401", "telegram-group-consent:3")
    audience = MemoryAudience.telegram_group(
        principal_id=original.principal_id, group_chat_id=original.group_chat_id, consent_ref=original,
    )
    request = ConversationTurn(
        "tenant", "installation", original.principal_id, "telegram:-401",
        "telegram:-401:15", "Hallo", "2026-09-08T21:00:00Z",
        memory_audience_from_wire(memory_audience_to_wire(audience)),
    )
    runtime = object.__new__(PostgresHindsightMemoryRuntime)
    runtime._runtime_tenant_id = "tenant"
    runtime._runtime_installation_id = "installation"
    resolver = create_autospec(TelegramGroupConsentStorePort, instance=True, spec_set=True)
    resolver.active_reference.return_value = original
    runtime._group_consent = resolver
    runtime.admit_turn_audience(request)
    resolver.active_reference.return_value = replace(original, **change)
    with pytest.raises(ValueError, match="not active and exact"):
        runtime.admit_turn_audience(request)


@pytest.mark.parametrize("changed", ["dispatch", "source", "observation"])
def test_stopped_read_rechecks_entire_chain_after_reload(stopped_case, changed, monkeypatch):
    monkeypatch.setattr(PostgresExternalConversationTools, "pending",
                        lambda *_args, **_kwargs: pytest.fail("reassessment must not dispatch"))
    case = stopped_case
    case.work.usage.tool_calls = 2
    case.slots.append((1, read_resume.READ, "second"))
    case.bind(1, "second")
    receipt = case.check()
    assert receipt["verified_reads"] == 2

    # Rebuild history from separate objects and check again, even for an identical work ID.
    case.chains = deepcopy(case.chains)
    owner, work = copy(case.owner), copy(case.work)
    assert reconcile_stopped_reads(owner, work) == receipt
    _, first = case.chains["tool:" + case.events[0].operation_id]
    if changed == "dispatch":
        first[2].payload["data"]["dispatch"]["details"] = {"ok": False}
    elif changed == "source":
        first[0].payload["data"]["source_message_id"] = "unrelated"
    else:
        first[3].payload["data"]["proof"]["evidence"]["observation"] = {"isError": True}
    assert reconcile_stopped_reads(owner, work) is None


def test_new_conversation_after_saved_timer_receipt_never_schedules_again(monkeypatch):
    actions = Timers()
    request = turn(text="Maak morgen om elf uur een dagoverzicht")
    original, _ = _conversation(actions, JOB)

    def stop_after_receipt(_turn, _usage):
        if actions.saved is not None:
            raise ConversationStopped

    with pytest.raises(ConversationStopped):
        original.respond(request, before_step=stop_after_receipt)
    assert len(actions.jobs) == 1

    restored = Timers()
    restored.saved = deepcopy(actions.saved)
    restored.jobs = deepcopy(actions.jobs)
    monkeypatch.setattr(restored, "execute", lambda *_: pytest.fail("duplicate dispatch after restart"))
    restarted, model = _conversation(restored, JOB)
    assert restarted.respond(request).text == "Het staat ingepland."
    assert len(model.calls) == 1
    assert restored.jobs == actions.jobs
