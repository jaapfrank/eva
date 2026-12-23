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
