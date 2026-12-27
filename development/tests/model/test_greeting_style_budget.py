"""Measure SDK input without a real profile, outbound requests or prompt logs."""
import json
from dataclasses import replace

from eva.adapters.model.pydantic_conversation import _input_tokenizer
from eva.application.conversation import LivingConversation, RecentConversationMessage
from tests.application.test_current_person_context import engine, source, NOW
from tests.application.test_contact_model import IDENTITY, turn
from tests.model.test_pydantic_conversation_model import _phase_transport_adapter


def _capture(tmp_path, monkeypatch, records, text="Hallo Eva!", *, hint=None, recent=(), guest=False):
    monkeypatch.setenv("EVA_MODEL_PROVIDER_DIRECTORY", str(tmp_path))
    (tmp_path / "eva-character-live.json").write_text(json.dumps({
        "persona_summary": "Opgewekte huisgenoot.", "tone_guidelines": "Kies alledaagse woorden."}))
    model, _, requests, _ = _phase_transport_adapter(tmp_path, monkeypatch, [("final_answer", ("Hoi!",))])
    memory = engine(records)
    if hint:
        read = memory.read_contact_context
        monkeypatch.setattr(memory, "read_contact_context", lambda query: replace(read(query), preference_hint=hint))
    conversation = LivingConversation(memory, model, IDENTITY, contact_model=model)
    message = replace(turn("greeting", text, "guest-room-visitor" if guest else "jaap"), occurred_at=NOW)
    answer = conversation.respond(message, recent_messages=recent)
    assert answer.text == "Hoi!"
    request, = requests
    assert not request.get("tools")
    prompt = request["instructions"]
    encode = _input_tokenizer().encode_ordinary
    total = len(encode(prompt)) + len(encode(json.dumps(request["input"], ensure_ascii=False)))
    print("instructions + input", total)
    return prompt, total


def test_greeting_with_full_private_context_and_one_current_style(tmp_path, monkeypatch):
    style = source("preference", "2026-10-20T11:40:00Z", kind="personality_delta",
                   text="Spreek me in een begroeting kort aan.")
    records = [source(str(i), f"2026-10-20T10:0{i}:00Z", text="Onverwante aanname " + str(i)) for i in range(7)]
    prompt, total = _capture(tmp_path, monkeypatch, [*records, style])
    assert total < 1600
    assert prompt.count("Opgewekte huisgenoot.") == prompt.count("Kies alledaagse woorden.") == 1
    assert prompt.count("Spreek me in een begroeting kort aan.") == 1
    assert "Onverwante aanname" not in prompt
    assert "model_inference_unconfirmed" in prompt


def test_corrected_or_erased_greeting_does_not_restore_previous_style(tmp_path, monkeypatch):
    old = source("before", "2026-10-20T11:10:00Z", kind="personality_delta", text="Begroet me uitgebreid.")
    new = source("after", "2026-10-20T11:20:00Z", kind="personality_delta",
                 previous=old, text="Begroet me bondig.")
    current, _ = _capture(tmp_path, monkeypatch, [old, new])
    assert current.count("Begroet me bondig.") == current.count('"style_mirror"') == 1
    assert "Begroet me uitgebreid." not in current
    erased, _ = _capture(tmp_path, monkeypatch, [])
    assert "Begroet me" not in erased and '"style_mirror"' not in erased


def test_conflicting_greeting_styles_do_not_get_chosen_by_rank(tmp_path, monkeypatch):
    a = source("a", "2026-10-20T11:10:00Z", kind="personality_delta", text="Spreek formeel.")
    b = source("b", "2026-10-20T11:20:00Z", kind="personality_delta", text="Spreek informeel.")
    prompt, _ = _capture(tmp_path, monkeypatch, [a, b])
    assert "Spreek formeel." not in prompt and "Spreek informeel." not in prompt
    assert '"style_mirror"' not in prompt


def test_social_news_keeps_its_context(tmp_path, monkeypatch):
    pattern = source("news", "2026-10-20T11:00:00Z", text="Tentatieve context voor het goede nieuws.")
    prompt, _ = _capture(tmp_path, monkeypatch, [pattern], text="Ik ben geslaagd!")
    assert "Tentatieve context voor het goede nieuws." in prompt


def test_refuted_adjustment_does_not_hide_unrelated_current_style(tmp_path, monkeypatch):
    old = source("before", "2026-10-20T11:10:00Z", kind="personality_delta", text="Begroet me uitgebreid.")
    revoked = source("no", "2026-10-20T11:20:00Z", kind="personality_delta",
                     previous=old, outcome="refuted", text="Ingetrokken aanspreking.")
    fresh = source("fresh", "2026-10-20T11:25:00Z", kind="personality_delta", text="Spreek informeel.")
    recent = (RecentConversationMessage("user", "Ik heb net gewonnen!", NOW),
              RecentConversationMessage("Eva", "Wat leuk!", NOW))
    prompt, total = _capture(tmp_path, monkeypatch, [old, revoked, fresh], recent=recent)
    assert total < 1600
    assert "Ik heb net gewonnen!" in prompt and prompt.count("Spreek informeel.") == 1
    assert "Ingetrokken aanspreking." not in prompt and "Begroet me uitgebreid." not in prompt


def test_repeated_same_goal_feedback_beats_a_general_style(tmp_path, monkeypatch):
    old = source("previous", "2026-10-20T11:10:00Z", kind="personality_delta", text="Begroet me uitgebreid.")
    hint = "Deze persoon accepteerde twee keer een korte begroeting."
    prompt, _ = _capture(tmp_path, monkeypatch, [old], hint=hint)
    assert prompt.count(hint) == 1 and "Begroet me uitgebreid." not in prompt


def test_guest_gets_no_private_style_or_character_text(tmp_path, monkeypatch):
    style = source("preference", "2026-10-20T11:40:00Z", kind="personality_delta",
                   text="Spreek me in een begroeting kort aan.")
    prompt, _ = _capture(tmp_path, monkeypatch, [style], guest=True)
    assert "gast-/visitegrens" in prompt
    assert "Opgewekte huisgenoot." not in prompt and "Kies alledaagse woorden." not in prompt
    assert "Spreek me in een begroeting kort aan." not in prompt and '"style_mirror"' not in prompt
