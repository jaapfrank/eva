"""Check the real guest request boundary with fictional context and a scripted model."""
from eva.application.conversation import ConversationTurn, RecentConversationMessage
from eva.application.guest_conversation import GUEST_INSTRUCTIONS, guest_reply
from tests.model.test_pydantic_conversation_model import NOW, TOOL, _adapter, _identity, _memory
from tests.support.scripted_pydantic_conversation import ScriptedPhase, ScriptedPydanticConversation


def test_guest_correction_distinguishes_understanding_from_changing_prior_work():
    assert "verbetering van je uitleg" in GUEST_INSTRUCTIONS
    assert "wijzigen, intrekken of herstellen" in GUEST_INSTRUCTIONS
    assert "nu niets hebt gewijzigd" in GUEST_INSTRUCTIONS
    assert "huidige stand van die opdracht niet kent" in GUEST_INSTRUCTIONS
    assert "losse instemming" in GUEST_INSTRUCTIONS
    assert GUEST_INSTRUCTIONS in guest_reply(35)


def test_unconfirmed_speaker_cannot_turn_a_correction_into_a_confirmation(tmp_path, monkeypatch):
    monkeypatch.setenv("EVA_MODEL_PROVIDER_DIRECTORY", str(tmp_path))
    text = "Nee, ik bedoelde de dag erna. Verander dat even."
    turn = ConversationTurn.private("tenant", "installation", "guest-room-visitor",
                                    "household:guest:fiction", "msg", text, NOW)
    prior = (RecentConversationMessage("Eva", "FictiefPrivéDoel is geregeld.", NOW),)
    answer = "Ik begrijp je. Ik heb niets veranderd en weet niet hoe die opdracht ervoor staat."
    scripted = ScriptedPydanticConversation((ScriptedPhase.text(answer),))
    result = _adapter(tmp_path, scripted).generate(
        turn, _identity(), _memory(), prior, self_context=("FictiefPrivéDoel",), available_actions=(TOOL.name,))
    request, = scripted.captures
    assert request.instructions and GUEST_INSTRUCTIONS in request.instructions
    assert text in str(request.messages) and "FictiefPrivéDoel" not in repr(request)
    assert not request.offered_tool_names
    assert result.text == answer


def test_private_quote_and_media_are_not_part_of_a_guest_question(tmp_path, monkeypatch):
    from dataclasses import replace
    from eva.application.conversation import ConversationObservationBinding
    from eva.application.conversation_media import ConversationMediaContext
    from eva.application.conversation_reply import ConversationReplyContext

    monkeypatch.setenv("EVA_MODEL_PROVIDER_DIRECTORY", str(tmp_path))
    owner = ConversationTurn.private("tenant", "installation", "owner", "telegram:7", "telegram:7:2",
        "Kun je dat toelichten?", NOW,
        reply_context=ConversationReplyContext("telegram:7:1", "FictiefCitaat", NOW),
        media_context=ConversationMediaContext("telegram:7:2", "a" * 64, "image/png", "FictieveFoto"),
        observation_binding=ConversationObservationBinding("FictiefBeeld", "a" * 64, "b" * 64, "image/png", "telegram:7:2"))
    guest = replace(owner, principal_id="guest-room-visitor",
                    audience=type(owner.audience).private_person(principal_id="guest-room-visitor"))
    assert "FictiefCitaat" in owner.grounded_text and "FictieveFoto" in owner.grounded_text
    scripted = ScriptedPydanticConversation((ScriptedPhase.text("Waar doel je op?"),))
    _adapter(tmp_path, scripted).generate(guest, _identity(), _memory(), ())
    request, = scripted.captures
    assert guest.text in str(request.messages)
    assert all(value not in repr(request) for value in ("FictiefCitaat", "FictieveFoto", "FictiefBeeld"))
    assert guest.grounded_text == guest.text
