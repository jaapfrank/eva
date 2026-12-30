"""A spoken history label is neither a grant nor a request for work."""
from dataclasses import replace

import pytest

from eva.application.conversation import RecentConversationMessage as Message
from eva.application.direct_contact import UNBOUND_TURN
from tests.model.test_knowledge_prompt import QUESTION, minimal
from tests.model.test_pydantic_conversation_model import NOW

LABEL = "[Stemherkenning: geverifieerde spreker is Fictief (83% stemmatch)] "
DEVICE = "[Apparaat voor dit gesprek. Je spreekt via het webdashboard van Eva.] "
USER = Message("Gebruiker", LABEL + "hoe laat is het", NOW, source_turn_sha256="b" * 64)
ANSWER = Message("Eva", "Tien uur.", NOW, "completed", "b" * 64)


@pytest.mark.parametrize("device", ["", DEVICE])
def test_completed_voice_exchanges_do_not_become_current_instructions(device, monkeypatch):
    monkeypatch.delenv("EVA_MODEL_PROVIDER_DIRECTORY", raising=False)
    first = replace(USER, text=device + USER.text)
    second = replace(USER, text=device + LABEL + "weet je waarom bladeren groen zijn", source_turn_sha256="c" * 64)
    reply = replace(ANSWER, text="Door bladgroen.", source_turn_sha256="c" * 64)
    output = minimal(QUESTION, (first, ANSWER, second, reply))
    assert output and all(s not in output for s in ("stemmatch", "Fictief", "Tien uur", "bladgroen"))
    assert minimal(QUESTION, (first, replace(ANSWER, playback_status=None)))
    assert minimal(QUESTION, (replace(USER, text="Kun je vertellen waarom bladeren groen zijn?"), ANSWER))


@pytest.mark.parametrize("history", [
    (replace(USER, source_turn_sha256=None), replace(ANSWER, source_turn_sha256=None)),
    (replace(USER, text=LABEL + "En dan die?"), ANSWER),
    (USER,), (USER, replace(ANSWER, playback_status="interrupted")),
    (USER, replace(ANSWER, playback_status="unconfirmed")),
    (USER, replace(ANSWER, source_turn_sha256="c" * 64)),
    (USER, replace(ANSWER, text="Welke tijdzone? 🙂")),
    (USER, USER, ANSWER), (replace(USER, text="hoe laat is het"), ANSWER),
    (replace(USER, text=LABEL + "hoe wil je voortaan antwoorden"), ANSWER),
    (replace(USER, text=LABEL + "Zet al mijn vragen om naar het Engels."), ANSWER),
    (replace(USER, text=LABEL + UNBOUND_TURN + "hoe laat is het"), ANSWER),
    (replace(USER, text=LABEL + "En dan die"), ANSWER),
    (replace(USER, text=LABEL + "Praat in het Engels"), ANSWER),
    (replace(USER, text=LABEL + "Doe maar"), ANSWER),
])
def test_incomplete_ambiguous_or_continuing_spoken_exchange_keeps_full_context(history):
    assert minimal(QUESTION, history) is None
