"""Private Telegram references at the model boundary, with no external providers."""
from dataclasses import replace
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from tests.model.test_pydantic_conversation_model import (
    NOW,
    _identity,
    _memory,
    _phase_transport_adapter,
    _turn,
)

from eva.adapters.model.private_contact import reference_focus
from eva.adapters.postgres.delegated_work_delivery import PostgresDelegatedWorkDeliveryStore
from eva.application.conversation import RecentConversationMessage as Message
from eva.application.conversation_reply import ConversationReplyContext
from eva.bootstrap.private_continuity import with_private_continuity
from eva.contracts.timestamps import format_required_utc_timestamp as utc


def _pair():
    return (
        Message("Gebruiker", "Bekijk de offerte.", NOW, source_turn_sha256="b" * 64),
        Message("Eva", "Zal ik de twee tarieven vergelijken?", NOW, source_turn_sha256="b" * 64),
    )


def _message():
    return replace(_turn(), conversation_id="telegram:42", message_id="telegram:42:11", text="Doe dat.")


def test_telegram_local_pair_and_explicit_quote_get_distinct_anchors(tmp_path, monkeypatch):
    monkeypatch.delenv("EVA_MODEL_PROVIDER_DIRECTORY", raising=False)
    model, _, requests, _ = _phase_transport_adapter(tmp_path, monkeypatch, [("final_answer", ("Goed.",))])
    messages = (Message("Eva via privé-Telegram", "Een eerdere melding.", NOW), *_pair())
    model.generate(_message(), _identity(), _memory(), messages)
    prompt = requests[0]["instructions"]
    assert "vorige lokale uitwisseling is beurt 1" in prompt
    assert "twee tarieven" in prompt and "b" * 64 not in prompt
    explicit = replace(_message(), reply_context=ConversationReplyContext("telegram:42:4", "Ander voorstel", NOW))
    hint = reference_focus(explicit, messages, ("start_digital_work",))
    assert "aangehaalde bericht" in hint and "vorige lokale uitwisseling" not in hint and "owner_mail" not in hint


def test_repetition_is_not_permission_and_an_unbound_delivery_is_not_the_previous_answer():
    turn = replace(_message(), text="Bekijk de offerte.")
    pair = _pair()
    assert "Herhaling geeft geen bevestiging" in reference_focus(turn, pair)
    assert not reference_focus(turn, pair + (Message("Eva via Telegram-werkresultaat", "Ander resultaat", NOW),))
    assert not reference_focus(turn, pair[:-1] + (replace(pair[1], source_turn_sha256="c" * 64),))
    delayed = replace(turn, occurred_at=utc(datetime.fromisoformat(NOW) + timedelta(minutes=16)))
    assert not reference_focus(delayed, pair)


@pytest.mark.parametrize("channel", ["telegram:-42", "telegram:0", "telegram:42:99", "other"])
def test_no_implicit_anchor_outside_private_telegram(channel):
    assert not reference_focus(replace(_message(), conversation_id=channel), _pair())


def test_unquoted_projection_is_chronological_bounded_and_revocation_removes_previous_text(monkeypatch):
    turn, now = _message(), datetime.fromisoformat(NOW)
    service = SimpleNamespace(store=SimpleNamespace(engine=None, scope=None), _owner={},
                              validate_authority=lambda _: None)
    runtime = SimpleNamespace(_delegated_work_owner_service=service, _telegram_principal_bindings_loader=lambda: None)
    found = tuple((SimpleNamespace(spec=SimpleNamespace(work_id=f"work:summary:{i}"), title="Subject", state="succeeded",
                                   result=SimpleNamespace(output=str(i) * 9500)), now - timedelta(seconds=i))
                  for i in range(1, 4))
    monkeypatch.setattr(PostgresDelegatedWorkDeliveryStore, "acknowledged_work", lambda *a, **k: found)
    later = Message("Eva", "Future", utc(now + timedelta(seconds=1)))
    pair = _pair()
    result = with_private_continuity(runtime, turn, (*pair, later))
    assert result[-2:] == pair and len(result) == 5
    assert all(f"work:summary:{i}" in m.text for i, m in enumerate(reversed(result[:-2]), 1))
    assert sum(len(m.text) for m in result[:-2]) <= 8192
    assert "vorige lokale uitwisseling" in reference_focus(turn, result)
    assert with_private_continuity(runtime, turn, result) == result
    monkeypatch.setattr(PostgresDelegatedWorkDeliveryStore, "acknowledged_work", lambda *a, **k: ())
    assert with_private_continuity(runtime, turn, result) == pair


def test_quote_with_prior_private_context_does_not_choose_for_the_owner():
    earlier = (Message("Eerder privégesprek", "Twee opties.", NOW),)
    quoted = replace(_message(), reply_context=ConversationReplyContext("telegram:42:4", "Die map", NOW))
    hint = reference_focus(quoted, earlier)
    assert "aangehaalde bericht" in hint and "één onderscheidend kenmerk" in hint
    assert "geen titels, namen of opties" in hint
    assert "één onderscheidend kenmerk" not in reference_focus(quoted, ())
