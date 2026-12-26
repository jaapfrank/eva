"""Private correction guidance at the provider boundary. No provider or real tool."""
from dataclasses import replace
import json
from types import SimpleNamespace

import pytest
from tests.model.test_pydantic_conversation_model import NOW, _identity, _memory, _phase_transport_adapter, _turn

from eva.adapters.model.private_contact import reference_focus
from eva.adapters.model.pydantic_conversation import PydanticConversationModel
from eva.application.conversation import (
    ConversationActionCall as Call,
    ConversationActionReceipt as Receipt,
    ConversationToolDescriptor,
    RecentConversationMessage as Message,
)
from eva.application.conversation_reply import ConversationReplyContext
from eva.application.direct_contact import UNBOUND_TURN

READ, UPDATE = "read_sample", "update_sample"
WORK = ("search_delegated_work", "get_delegated_work", "start_digital_work")
CHECK = "vergelijk de huidige toestand"
PAIR = (Message("Gebruiker", "Zet het proefniveau op drie.", NOW, source_turn_sha256="b" * 64),
        Message("Eva", "Dat is gedaan.", NOW, source_turn_sha256="b" * 64))


def correction(channel="dashboard:sample"):
    return replace(_turn(), conversation_id=channel, text="Ik bedoelde vier. Pas het aan.")


def quoted(turn, text):
    quote = ConversationReplyContext(turn.conversation_id + ":earlier", text, NOW)
    return replace(turn, reply_context=quote, reply_context_sha256=quote.context_sha256)


@pytest.mark.parametrize("channel", ["dashboard:sample", "telegram:123"])
def test_source_comparison_and_proof_guidance_survive_every_step_and_tool_restrictions(tmp_path, monkeypatch, channel):
    turn = correction(channel)
    history = (
        Receipt(Call("lookup", READ, {}), {"status": "verified", "result": {"level": 3}}),
        Receipt(Call("change", UPDATE, {}), {"status": "verified", "result": {"accepted": True}}),
        Receipt(Call("check", READ, {}), {"status": "verified", "result": {"level": 4}}),
    )
    tools = tuple(ConversationToolDescriptor(name, "Synthetic sample", {
        "type": "object", "properties": {}, "required": [], "additionalProperties": False,
    }) for name in (READ, UPDATE))
    monkeypatch.delenv("EVA_MODEL_PROVIDER_DIRECTORY", raising=False)
    _, _, requests, _ = _phase_transport_adapter(tmp_path, monkeypatch, [("final_answer", ("Fictief.",))])
    model = PydanticConversationModel(auth_file=tmp_path / "offline", model="gpt-6-astra",
                                      conversation_tools=tools)
    for index, available in enumerate(((READ,), (READ, UPDATE), (READ,), (READ,))):
        model.generate(turn, _identity(), _memory(), PAIR, available_actions=available,
                       completed_action=history[index-1] if index else None,
                       prior_actions=history[:index-1] if index else ())
        captured = requests[-1]
        assert tuple(t["name"] for t in captured["tools"] if t.get("name") in (READ, UPDATE)) == available
        prompt = captured["instructions"]
        assert prompt and CHECK in prompt and "actuele bron" in prompt
        assert "bewijst geen uitvoering of toestemming" in prompt
        assert "zonder opnieuw te schrijven" in prompt
        assert "duidelijke opdracht en actuele bevoegdheid" in prompt
        assert "conflict niets wijzigen" in prompt
        assert "pas na teruglezing van hetzelfde doel" in prompt
        assert "correctie op je uitleg" in prompt
        assert turn.text in json.dumps(captured["input"])


@pytest.mark.parametrize("channel", ["dashboard:sample", "telegram:123"])
def test_bound_quote_and_local_pair_are_distinct_references(channel):
    turn = correction(channel)
    explicit = quoted(turn, "Ander fictief onderwerp.")
    hint = reference_focus(explicit, PAIR)
    assert CHECK in hint and "aangehaalde bericht" in hint and "vorige lokale" not in hint
    assert CHECK not in reference_focus(replace(explicit, reply_context_sha256=None), PAIR)
    assert CHECK not in reference_focus(turn, PAIR + (Message("Eva via privé-Telegram", "Ander werk", NOW),))
    for answer in (replace(PAIR[-1], source_turn_sha256="a" * 64),
                   replace(PAIR[-1], playback_status="unconfirmed"),
                   replace(PAIR[-1], playback_status="interrupted")):
        assert CHECK not in reference_focus(turn, (PAIR[0], answer))


@pytest.mark.parametrize("channel", ["dashboard:sample", "telegram:123", "voice:sample"])
def test_unbound_reference_wins_over_history_and_task_lookup_even_one_turn_later(channel):
    turn = correction(channel)
    marked = "[Stemherkenning: geverifieerde spreker is Alex (90% stemmatch)] " + UNBOUND_TURN + "Die dan."
    for current, recent in (
        (replace(turn, text=marked), PAIR),
        (turn, (replace(PAIR[0], text=marked), PAIR[-1])),
        (quoted(turn, marked), PAIR),
    ):
        hint = reference_focus(current, recent, WORK)
        assert "Noem dan geen oud onderwerp" in hint and "complete nieuwe vraag" in hint
        assert CHECK not in hint and "vorige lokale uitwisseling" not in hint
        assert all(name not in hint for name in WORK)
        assert "Alex" not in hint and "Die dan" not in hint


def test_guest_or_unverified_identity_never_gets_private_correction_guidance(monkeypatch):
    turn = correction()
    guest = replace(turn, principal_id="guest-room-visitor",
                    audience=turn.audience.private_person(principal_id="guest-room-visitor"))
    assert not reference_focus(guest, PAIR, WORK)
    assert not reference_focus(correction("household:guest:temporary"), PAIR, WORK)
    monkeypatch.setattr("eva.application.voice_context.current_voice_context",
                        lambda: SimpleNamespace(request_identity=object()))
    assert CHECK not in reference_focus(turn, PAIR, WORK)


@pytest.mark.parametrize("device", ["", "[Apparaat voor dit gesprek. Je spreekt via het webdashboard van Eva.] "])
@pytest.mark.parametrize("unbound", [False, True])
def test_voice_score_stays_in_journal_and_out_of_current_and_recent_prompts(tmp_path, monkeypatch, unbound, device):
    label = device + "[Stemherkenning: geverifieerde spreker is Alex (83% stemmatch)] "
    words = "De accu is 72% vol. Hoeveel ontbreekt er?"
    turn = replace(correction(), text=label + (UNBOUND_TURN if unbound else "") + words)
    recent = (replace(PAIR[0], text=label + PAIR[0].text), PAIR[1])
    monkeypatch.delenv("EVA_MODEL_PROVIDER_DIRECTORY", raising=False)
    _, _, requests, _ = _phase_transport_adapter(tmp_path, monkeypatch, [("final_answer", ("Fictief.",))])
    model = PydanticConversationModel(auth_file=tmp_path / "offline", model="gpt-6-astra")
    model.generate(turn, _identity(), _memory(), recent, available_actions=())
    payload = json.dumps(requests[-1], ensure_ascii=False)
    assert "83% stemmatch" not in payload and words in payload
    assert device in payload and "Alex" in payload and PAIR[0].text in payload
    assert ("Noem dan geen oud onderwerp" in payload) == unbound
    assert turn.text.startswith(label) and recent[0].text.startswith(label)


@pytest.mark.parametrize("route", ["Voice PE", "deze spreekbeurt"])
def test_wall_history_never_quotes_internal_match_but_keeps_user_numbers(route):
    from eva.adapters.model.pydantic_conversation import _recent_message_line
    prefix = f"[Stemherkenning {route}: de huidige spreker is Alex (92% stemmatch)] "
    text = "Hoe laat was het 92%?"
    line = _recent_message_line(replace(PAIR[0], role="Onbekende spreker", text=prefix + text))
    assert "stemmatch" not in line and text in line
    assert prefix in _recent_message_line(replace(PAIR[0], text="Voorbeeld " + prefix))
