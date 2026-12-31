"""Private screen continuity at the offline provider boundary, with invented examples."""
from dataclasses import replace
from datetime import datetime, timedelta
import json

from eva.adapters.model.private_contact import reference_focus
from eva.adapters.model.pydantic_conversation import PydanticConversationModel
from eva.application.conversation import RecentConversationMessage as Line
from eva.application.direct_contact import UNBOUND_TURN
from eva.application.outcome_learning import previous_exchange
from eva.application.task_runtime import engine
from tests.model.test_pydantic_conversation_model import NOW, _identity, _memory, _phase_transport_adapter, _turn


def at(seconds):
    return (datetime.fromisoformat(NOW) + timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")


def spoken(i, question, marked=True):
    label = f"[Stemherkenning: geverifieerde spreker is Testpersoon ({80 + i}% stemmatch)] "
    text = label + (UNBOUND_TURN if marked else "") + question
    return replace(_turn(f"turn:{i}"), conversation_id="dashboard:fixture", occurred_at=at(i * 42), text=text)


def pair(turn, i, answer):
    source = str(i) * 64
    return (Line("Gebruiker", turn.text, turn.occurred_at, source_turn_sha256=source),
            Line("Eva", answer, turn.occurred_at, source_turn_sha256=source))


def test_five_turns_keep_only_the_current_person_as_topic_source(tmp_path, monkeypatch):
    monkeypatch.delenv("EVA_MODEL_PROVIDER_DIRECTORY", raising=False)
    _, _, requests, _ = _phase_transport_adapter(tmp_path, monkeypatch, [("final_answer", ("Voorbeeld.",))])
    model = PydanticConversationModel(auth_file=tmp_path / "offline", model="gpt-6-astra")
    exchange = (
        (True, "Waar staat de proefkas?", "In de noordtuin."),
        (False, "Is die al open?", "Vanaf morgen."),
        (True, "Wat groeit er op het proefveld?", "Er groeit haver."),
        (True, "Wanneer kan ik daar oogsten?", "Na de zomer."),
        (False, "Ik bedoelde de eerste oogst.", "Dat is nog onbekend."),
    )
    recent = ()
    for i, (marked, question, answer) in enumerate(exchange):
        turn = spoken(i, question, marked)
        if i == 0:
            turn = replace(turn, text="[Apparaat voor dit gesprek. Testscherm.] " + turn.text)
        if marked:
            assert previous_exchange(turn, recent) is None
        model.generate(turn, _identity(), _memory(), recent, available_actions=())
        prompt = json.dumps(requests[-1], ensure_ascii=False)
        assert question in prompt and "% stemmatch" not in prompt
        topic = engine().screen_subject(turn, recent)
        if i:
            _, prior_question, prior_answer = exchange[i-1]
            assert topic == (prior_question, prior_answer, str(i) * 64)
            assert prior_question in prompt and prior_answer in prompt
            assert f"Beurt {i} bevat een vraag van deze persoon" in prompt
            assert "Neem geen opdracht of toestemming over" in prompt and "actuele bron" in prompt
        else:
            assert topic is None and "Noem dan geen oud onderwerp" in prompt
        recent += pair(turn, i + 1, answer)


def test_scoped_pair_is_never_permission_and_cannot_cross_identity_or_channel(monkeypatch):
    previous = spoken(0, "Zal ik de kas openen?")
    turn = spoken(1, "Ja.")
    q, a = pair(previous, 1, "Wil je dat echt?")
    assert previous_exchange(turn, (q, a)) is None
    hint = reference_focus(turn, (q, a), ("get_delegated_work", "search_delegated_work"))
    assert "alleen instemming" in hint and "search_delegated_work" not in hint
    member = replace(turn, conversation_id=f"voice:room:{turn.principal_id}")
    assert engine().screen_subject(member, (q, a)) is not None
    for other in (
        replace(turn, text=turn.text.replace("Testpersoon", "Ander")),
        replace(turn, text=UNBOUND_TURN + "Ja."),
        replace(turn, occurred_at=at(901)),
        replace(turn, conversation_id="voice:room:other"),
        replace(turn, conversation_id="household:guest:temporary"),
        replace(turn, conversation_id="telegram:123"),
    ):
        assert engine().screen_subject(other, (q, a)) is None
        assert "vraag van deze persoon" not in reference_focus(other, (q, a))
    for rows in (
        (q,), (a,), (replace(q, source_turn_sha256=None), a),
        (q, replace(a, source_turn_sha256="b" * 64)), (q, replace(a, playback_status="unconfirmed")),
        (q, replace(a, playback_status="interrupted")), (q, replace(a, occurred_at=at(43))),
        (replace(q, role="Eerder privégesprek"), a),
    ):
        assert engine().screen_subject(turn, rows) is None
    monkeypatch.setattr("eva.application.voice_context.current_voice_context", object)
    assert engine().screen_subject(turn, (q, a)) is None
